# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import os
import queue
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from controller.validate import (
    ChecksumMismatchError,
    ValidateProcess,
    ValidateRequest,
)
from ssh import SshcpError


class _SyncQueue(queue.Queue):
    """A queue.Queue with close/join_thread stubs so it can replace
    multiprocessing.Queue in single-process tests (no feeder-thread race)."""

    def close(self):
        pass

    def join_thread(self):
        pass


class TestValidateProcess(unittest.TestCase):
    """
    Tests for ValidateProcess logic.

    These tests call run_init()/run_loop() directly instead of spawning a
    subprocess, because unittest mocks do not survive the 'spawn' start
    method (child re-imports everything, bypassing the mock).

    multiprocessing.Queue is replaced with _SyncQueue to avoid the feeder-
    thread race condition that causes get(block=False) to miss items that
    were just put().
    """

    def setUp(self):
        logger = logging.getLogger()
        self.handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(self.handler)
        logger.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        self.handler.setFormatter(formatter)

        with patch("controller.validate.validate_process.multiprocessing.Queue", _SyncQueue):
            self.process = ValidateProcess()
        self.process.run_init()

    def tearDown(self):
        self.process.close_queues()
        logging.getLogger().removeHandler(self.handler)

    def _make_request(
        self,
        name="test.txt",
        is_dir=False,
        pair_id="pair-1",
        local_path="/local",
        remote_path="/remote",
        algorithm="md5",
    ):
        return ValidateRequest(
            name=name,
            is_dir=is_dir,
            pair_id=pair_id,
            local_path=local_path,
            remote_path=remote_path,
            algorithm=algorithm,
            remote_address="server.com",
            remote_username="user",
            remote_password="pass",
            remote_port=22,
            exclude_patterns="",
        )

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_successful_validation(self, mock_local, mock_remote, mock_ssh, mock_exists):
        req = self._make_request()
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(1, len(completed))
        self.assertEqual("test.txt", completed[0].name)
        self.assertEqual("pair-1", completed[0].pair_id)

        failed = self.process.pop_failed()
        self.assertEqual(0, len(failed))

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="different")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_checksum_mismatch_reports_failure(self, mock_local, mock_remote, mock_ssh, mock_exists):
        req = self._make_request()
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(0, len(completed))

        failed = self.process.pop_failed()
        self.assertEqual(1, len(failed))
        self.assertEqual("test.txt", failed[0].name)
        self.assertIn("mismatch", failed[0].error_message.lower())
        self.assertTrue(failed[0].is_checksum_mismatch)

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", side_effect=Exception("SSH error"))
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_remote_error_reports_failure(self, mock_local, mock_remote, mock_ssh, mock_exists):
        req = self._make_request()
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(0, len(completed))

        failed = self.process.pop_failed()
        self.assertEqual(1, len(failed))
        self.assertIn("SSH error", failed[0].error_message)
        self.assertFalse(failed[0].is_checksum_mismatch)

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_status_shows_active_validation(self, mock_local, mock_remote, mock_ssh, mock_exists):
        # Queue a request but don't run_loop yet — check that initial status is empty
        status = self.process.pop_latest_statuses()
        self.assertIsNone(status)

        req = self._make_request()
        self.process.validate(req)

        # run_loop emits status before the blocking call (with VALIDATING) and
        # after completion (empty). pop_latest_statuses drains the queue and
        # returns the last result — which should be the post-completion empty one.
        self.process.run_loop()

        status = self.process.pop_latest_statuses()
        self.assertIsNotNone(status)
        self.assertEqual(0, len(status.statuses))

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_multiple_validations_processed_sequentially(self, mock_local, mock_remote, mock_ssh, mock_exists):
        req_a = self._make_request(name="a.txt", pair_id="p1")
        req_b = self._make_request(name="b.txt", pair_id="p2")
        self.process.validate(req_a)
        self.process.validate(req_b)

        # First loop processes one
        self.process.run_loop()
        completed = self.process.pop_completed()
        self.assertEqual(1, len(completed))

        # Second loop processes the other
        self.process.run_loop()
        completed = self.process.pop_completed()
        self.assertEqual(1, len(completed))

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_duplicate_request_ignored(self, mock_local, mock_remote, mock_ssh, mock_exists):
        req = self._make_request()
        self.process.validate(req)
        self.process.validate(req)  # duplicate

        self.process.run_loop()
        completed = self.process.pop_completed()
        self.assertEqual(1, len(completed))

        # Second loop should have nothing
        self.process.run_loop()
        completed = self.process.pop_completed()
        self.assertEqual(0, len(completed))

    def test_unsupported_algorithm_reports_failure(self):
        req = self._make_request(algorithm="invalid_algo")
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(0, len(completed))

        failed = self.process.pop_failed()
        self.assertEqual(1, len(failed))
        self.assertIn("Unsupported", failed[0].error_message)

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_sha256_algorithm_accepted(self, mock_local, mock_remote, mock_ssh, mock_exists):
        req = self._make_request(algorithm="sha256")
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(1, len(completed))

    def test_missing_local_file_reports_failure(self):
        req = self._make_request(local_path="/nonexistent/path")
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(0, len(completed))

        failed = self.process.pop_failed()
        self.assertEqual(1, len(failed))
        self.assertIn("does not exist", failed[0].error_message)
        self.assertFalse(failed[0].is_checksum_mismatch)

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch.object(ValidateProcess, "_create_ssh", return_value=MagicMock())
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_cross_pair_same_name_both_processed(self, mock_local, mock_remote, mock_ssh, mock_exists):
        req_a = self._make_request(name="shared.txt", pair_id="pair-A")
        req_b = self._make_request(name="shared.txt", pair_id="pair-B")
        self.process.validate(req_a)
        self.process.validate(req_b)

        self.process.run_loop()
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(2, len(completed))
        pair_ids = {r.pair_id for r in completed}
        self.assertEqual({"pair-A", "pair-B"}, pair_ids)

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch("controller.validate.validate_process.os.path.isdir", return_value=True)
    @patch("controller.validate.validate_process.os.walk")
    @patch.object(ValidateProcess, "_create_ssh")
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_directory_validation_fails_on_remote_only_file(
        self, mock_local_hash, mock_remote_hash, mock_ssh, mock_walk, mock_isdir, mock_exists
    ):
        """A remote file missing locally fails the directory; a local-only file is not reported."""
        # Local has: mydir/a.txt, mydir/b.txt (b.txt is local-only)
        mock_walk.return_value = [
            ("/local/mydir", [], ["a.txt", "b.txt"]),
        ]
        # Remote has: mydir/a.txt, mydir/c.txt (c.txt is remote-only)
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"./a.txt\0./c.txt\0"
        mock_ssh.return_value = ssh_mock

        req = self._make_request(name="mydir", is_dir=True)
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(0, len(completed))

        failed = self.process.pop_failed()
        self.assertEqual(1, len(failed))
        self.assertTrue(failed[0].is_checksum_mismatch)
        self.assertEqual(
            "Directory validation failed for mydir: Remote-only file: mydir/c.txt", failed[0].error_message
        )

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch("controller.validate.validate_process.os.path.isdir", return_value=True)
    @patch("controller.validate.validate_process.os.walk")
    @patch.object(ValidateProcess, "_create_ssh")
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_directory_validation_succeeds_when_all_match(
        self, mock_local_hash, mock_remote_hash, mock_ssh, mock_walk, mock_isdir, mock_exists
    ):
        """_validate_directory should succeed when local and remote file sets match with equal hashes."""
        mock_walk.return_value = [
            ("/local/mydir", [], ["a.txt", "b.txt"]),
        ]
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"./a.txt\0./b.txt\0"
        mock_ssh.return_value = ssh_mock

        req = self._make_request(name="mydir", is_dir=True)
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(1, len(completed))
        self.assertEqual("mydir", completed[0].name)

        failed = self.process.pop_failed()
        self.assertEqual(0, len(failed))

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch("controller.validate.validate_process.os.path.isdir", return_value=True)
    @patch("controller.validate.validate_process.os.walk")
    @patch.object(ValidateProcess, "_create_ssh")
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_directory_validation_tilde_remote_path_matches(
        self, mock_local_hash, mock_remote_hash, mock_ssh, mock_walk, mock_isdir, mock_exists
    ):
        """A tilde-based remote_path must still match local keys (regression for #519).

        The remote shell expands ~ to $HOME, so absolute paths would carry a prefix
        unknown here. find runs inside the directory and emits relative paths instead.
        """
        mock_walk.return_value = [
            ("/local/mydir", [], ["a.txt", "b.txt"]),
        ]
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"./a.txt\0./b.txt\0"
        mock_ssh.return_value = ssh_mock

        req = self._make_request(name="mydir", is_dir=True, remote_path="~/downloads")
        self.process.validate(req)
        self.process.run_loop()

        completed = self.process.pop_completed()
        self.assertEqual(1, len(completed))
        self.assertEqual("mydir", completed[0].name)

        failed = self.process.pop_failed()
        self.assertEqual(0, len(failed))

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch("controller.validate.validate_process.os.path.isdir", return_value=True)
    @patch("controller.validate.validate_process.os.walk")
    @patch.object(ValidateProcess, "_create_ssh")
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_directory_find_command_expands_tilde(
        self, mock_local_hash, mock_remote_hash, mock_ssh, mock_walk, mock_isdir, mock_exists
    ):
        """The find command must expand a leading ~ to $HOME (double-quoted), not single-quote it."""
        mock_walk.return_value = [
            ("/local/mydir", [], ["a.txt"]),
        ]
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"./a.txt\0"
        mock_ssh.return_value = ssh_mock

        req = self._make_request(name="mydir", is_dir=True, remote_path="~/downloads")
        self.process.validate(req)
        self.process.run_loop()

        find_calls = [c.args[0] for c in ssh_mock.shell.call_args_list if "find " in c.args[0]]
        self.assertEqual(1, len(find_calls))
        find_cmd = find_calls[0]
        self.assertIn('"$HOME"/downloads/mydir', find_cmd)
        self.assertNotIn("'~", find_cmd)

    @patch.object(ValidateProcess, "_create_ssh")
    def test_hash_remote_file_expands_tilde(self, mock_ssh):
        """_hash_remote_file must expand a leading ~ to $HOME before issuing the hash command."""
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"abc123  file\n"

        req = self._make_request(name="mydir", is_dir=True, remote_path="~/downloads")
        with patch("controller.validate.validate_process.os.path.getsize", return_value=1):
            result = self.process._hash_remote_file(req, "mydir/a.txt", "md5", ssh_mock)

        self.assertEqual("abc123", result)
        cmd = ssh_mock.shell.call_args.args[0]
        self.assertIn('"$HOME"/downloads/mydir/a.txt', cmd)
        self.assertNotIn("'~", cmd)

    @patch("controller.validate.validate_process.os.path.exists", return_value=True)
    @patch("controller.validate.validate_process.os.path.isdir", return_value=True)
    @patch("controller.validate.validate_process.os.walk")
    @patch.object(ValidateProcess, "_create_ssh")
    @patch.object(ValidateProcess, "_hash_remote_file", return_value="abc123")
    @patch.object(ValidateProcess, "_hash_local_file", return_value="abc123")
    def test_directory_find_command_single_quotes_absolute(
        self, mock_local_hash, mock_remote_hash, mock_ssh, mock_walk, mock_isdir, mock_exists
    ):
        """An absolute remote_path must be single-quoted (no $HOME expansion)."""
        mock_walk.return_value = [
            ("/local/mydir", [], ["a.txt"]),
        ]
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"./a.txt\0"
        mock_ssh.return_value = ssh_mock

        req = self._make_request(name="mydir", is_dir=True)
        self.process.validate(req)
        self.process.run_loop()

        find_calls = [c.args[0] for c in ssh_mock.shell.call_args_list if "find " in c.args[0]]
        self.assertEqual(1, len(find_calls))
        find_cmd = find_calls[0]
        self.assertIn("'/remote/mydir'", find_cmd)
        self.assertNotIn("$HOME", find_cmd)

    def test_remote_hash_timeout_scales_with_file_size(self):
        """Each file is hashed by its own command, which gets 1s extra per 10 MB of that file."""
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"abc123  file\n"

        with patch("controller.validate.validate_process.os.path.getsize", return_value=50_000_000_000) as getsize:
            self.process._hash_remote_file(self._make_request(), "mydir/big.mkv", "md5", ssh_mock)

        getsize.assert_called_once_with("/local/mydir/big.mkv")
        self.assertEqual(5000, ssh_mock.shell.call_args.kwargs["extra_timeout"])

    def test_escaped_remote_hash_output_is_parsed(self):
        """GNU md5sum/sha*sum start the line with a backslash when they escape the filename."""
        local_hash = "60b725f10c9c85c70d97880dfe8191b3"
        name = "a\\b.mkv"
        ssh_mock = MagicMock()
        with (
            patch("controller.validate.validate_process.os.path.exists", return_value=True),
            patch("controller.validate.validate_process.os.path.getsize", return_value=1),
            patch.object(self.process, "_create_ssh", return_value=ssh_mock),
            patch.object(self.process, "_hash_local_file", return_value=local_hash),
        ):
            for remote_hash, passes in ((local_hash, True), ("0" * 32, False)):
                with self.subTest(passes=passes):
                    ssh_mock.shell.return_value = f"\\{remote_hash}  /remote/a\\\\b.mkv\n".encode()
                    self.process.validate(self._make_request(name=name))
                    self.process.run_loop()
                    self.assertEqual(passes, len(self.process.pop_completed()) == 1)
                    failed = self.process.pop_failed()
                    self.assertEqual([] if passes else [True], [f.is_checksum_mismatch for f in failed])

    def _validate_trees(self, remote: dict[str, str], local: dict[str, str], exclude_patterns=""):
        """Validate directory 'mydir' built from {path: content} maps, running the remote
        commands in a local shell. Returns the error message, or None if it passed."""
        with tempfile.TemporaryDirectory() as tmp:
            for side, tree in (("remote", remote), ("local", local)):
                os.makedirs(os.path.join(tmp, side, "mydir"))
                for path, content in tree.items():
                    full = os.path.join(tmp, side, "mydir", path)
                    os.makedirs(os.path.dirname(full), exist_ok=True)
                    with open(full, "w") as f:
                        f.write(content)

            req = self._make_request(
                name="mydir",
                is_dir=True,
                local_path=os.path.join(tmp, "local"),
                remote_path=os.path.join(tmp, "remote"),
            )
            req.exclude_patterns = exclude_patterns
            ssh_mock = MagicMock()
            ssh_mock.shell.side_effect = lambda cmd, **_: subprocess.check_output(["sh", "-c", cmd])

            def hash_remote(req, rel_path, algorithm, _sshcp):
                return ValidateProcess._hash_local_file(os.path.join(req.remote_path, rel_path), algorithm)

            with (
                patch.object(self.process, "_create_ssh", return_value=ssh_mock),
                patch.object(self.process, "_hash_remote_file", side_effect=hash_remote),
            ):
                self.process.validate(req)
                self.process.run_loop()

        failed = self.process.pop_failed()
        self.assertEqual(1, len(failed) + len(self.process.pop_completed()))
        return failed[0].error_message if failed else None

    def test_local_only_files_do_not_fail_directory(self):
        self.assertIsNone(self._validate_trees({"a.rar": "a"}, {"a.rar": "a", "a.mkv": "x", "sub/b.mkv": "y"}))

    def test_excluded_remote_files_are_not_compared(self):
        remote = {"a.mkv": "a", "Info.NFO": "n", "Sample/s.mkv": "s", "sub/deep.nfo": "d"}
        self.assertIsNone(self._validate_trees(remote, {"a.mkv": "a"}, exclude_patterns="*.nfo, sample/"))

    def test_excluded_remote_file_is_compared_when_it_was_downloaded(self):
        """lftp excludes less than the model filter (case, folders without a trailing slash),
        so a file matching a pattern can still have been downloaded."""
        for pattern, path in (("*.nfo", "X.NFO"), ("Sample", "Sample/s.mkv"), ("*sample*", "Movie-Sample.mkv")):
            with self.subTest(pattern=pattern, path=path):
                remote = {"a.mkv": "a", path: "remote"}
                self.assertIsNone(self._validate_trees(remote, remote, pattern))
                self.assertIsNone(self._validate_trees(remote, {"a.mkv": "a"}, pattern))
                error = self._validate_trees(remote, {"a.mkv": "a", path: "broken"}, pattern)
                self.assertIn(f"Checksum mismatch for mydir/{path}:", error or "")

    def test_unreadable_local_folder_is_an_error_even_if_excluded(self):
        """Its files can't be told from files that were never downloaded."""
        scandir = os.scandir

        def deny_sample(path):
            if str(path).endswith("local/mydir/Sample"):
                raise PermissionError(13, "Permission denied", path)
            return scandir(path)

        remote = {"a.mkv": "a", "Sample/s.mkv": "remote"}
        with patch("os.scandir", side_effect=deny_sample):
            error = self._validate_trees(remote, {"a.mkv": "a", "Sample/s.mkv": "broken"}, "Sample/")
        self.assertIn("Permission denied", error or "")

    def test_relative_remote_path_is_not_looked_up_in_cdpath(self):
        with tempfile.TemporaryDirectory() as tmp:
            for path in ("home/dl/mydir/a", "elsewhere/dl/mydir/b"):
                os.makedirs(os.path.join(tmp, os.path.dirname(path)))
                with open(os.path.join(tmp, path), "w"):
                    pass
            home = os.path.join(tmp, "home")
            env = {**os.environ, "HOME": home, "CDPATH": os.path.join(tmp, "elsewhere")}
            ssh_mock = MagicMock()
            ssh_mock.shell.side_effect = lambda cmd: subprocess.check_output(["sh", "-c", cmd], cwd=home, env=env)
            req = self._make_request(name="mydir", is_dir=True, remote_path="dl")
            with (
                patch.object(self.process, "_hash_local_file", return_value="abc"),
                patch.object(self.process, "_hash_remote_file", return_value="abc"),
            ):
                # Raises on a mismatch
                self.process._validate_directory(req, os.path.join(home, "dl", "mydir"), ssh_mock)

    def test_empty_remote_listing_fails_when_there_are_local_files(self):
        error = self._validate_trees({}, {"a.mkv": "a"})
        self.assertEqual("Directory validation failed for mydir: No remote files to compare", error)

    def _validate_with_failing_hash(self, side: str, error: Exception):
        """Validate files a to d, where hashing b fails on `side` and a and c differ.
        Returns the failure and the remote files hashed."""

        def local_hash(path, _):
            name = os.path.basename(path)
            if side == "local" and name == "b":
                raise error
            return "broken" if name in "ac" else "ok"

        def remote_hash(req, rel_path, *_):
            hashed.append(os.path.basename(rel_path))
            if side == "remote" and rel_path == "mydir/b":
                raise error
            return "ok"

        hashed: list[str] = []
        ssh_mock = MagicMock()
        ssh_mock.shell.return_value = b"./a\0./b\0./c\0./d\0"
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "mydir"))
            for name in "abcd":
                with open(os.path.join(tmp, "mydir", name), "w"):
                    pass
            with (
                patch.object(self.process, "_create_ssh", return_value=ssh_mock),
                patch.object(self.process, "_hash_local_file", side_effect=local_hash),
                patch.object(self.process, "_hash_remote_file", side_effect=remote_hash),
            ):
                self.process.validate(self._make_request("mydir", is_dir=True, local_path=tmp))
                self.process.run_loop()
        self.assertEqual([], self.process.pop_completed())
        (failed,) = self.process.pop_failed()
        return failed, hashed

    def test_unreadable_local_file_does_not_hide_mismatches(self):
        """#973"""
        for error in (FileNotFoundError("gone"), PermissionError("denied")):
            with self.subTest(error=error):
                failed, hashed = self._validate_with_failing_hash("local", error)
                self.assertTrue(failed.is_checksum_mismatch)
                self.assertEqual([], failed.missing_files)
                for part in ("mismatch for mydir/a:", "mismatch for mydir/c:", f"Could not compare mydir/b: {error}"):
                    self.assertIn(part, failed.error_message)
                self.assertEqual(["a", "c", "d"], hashed)

    def test_failing_remote_ends_the_check_but_keeps_mismatches_found(self):
        failed, hashed = self._validate_with_failing_hash("remote", SshcpError("Timed out"))
        self.assertTrue(failed.is_checksum_mismatch)
        self.assertIn("mismatch for mydir/a:", failed.error_message)
        self.assertEqual(["a", "b"], hashed)

    def test_folder_passes_when_every_remote_file_is_excluded(self):
        self.assertIsNone(self._validate_trees({"a.nfo": "a"}, {"extra.txt": "x"}, "*.nfo"))

    def test_remote_only_file_not_excluded_still_fails(self):
        error = self._validate_trees({"a.mkv": "a", "b.mkv": "b", "c.nfo": "c"}, {"a.mkv": "a"}, "*.nfo")
        self.assertEqual("Directory validation failed for mydir: Remote-only file: mydir/b.mkv", error)

    def test_names_differing_only_in_whitespace_are_each_compared(self):
        for name in ("a ", " a", "a\n", "a\nb"):
            with self.subTest(name=name):
                remote = {"a": "same", name: "remote"}
                self.assertIsNone(self._validate_trees(remote, remote))
                error = self._validate_trees(remote, {"a": "same", name: "broken"})
                self.assertIn(f"Checksum mismatch for mydir/{name}:", error or "")

    def _validate_raw_names(self, remote: dict[bytes, str], local: dict[bytes, str]):
        """Validate directory 'mydir' built from {raw name: hash} maps without creating the
        files, which macOS can't. The remote only knows a file by its exact bytes."""

        def shell(cmd, **_):
            if "find ." in cmd:
                return b"".join(b"./" + name + b"\0" for name in remote)
            # What exec would put on the ssh command line
            hashes = {b"md5sum '/remote/mydir/" + name + b"'": (name, h) for name, h in remote.items()}
            name, remote_hash = hashes[os.fsencode(cmd)]
            return remote_hash.encode() + b"  /remote/mydir/" + name + b"\n"

        ssh_mock = MagicMock()
        ssh_mock.shell.side_effect = shell
        with (
            patch("controller.validate.validate_process.os.path.exists", return_value=True),
            patch("controller.validate.validate_process.os.path.isdir", return_value=True),
            patch("controller.validate.validate_process.os.path.getsize", return_value=1),
            patch(
                "controller.validate.validate_process.os.walk",
                return_value=[("/local/mydir", [], [os.fsdecode(name) for name in local])],
            ),
            patch.object(self.process, "_create_ssh", return_value=ssh_mock),
            patch.object(
                self.process, "_hash_local_file", side_effect=lambda path, _: local[os.path.basename(os.fsencode(path))]
            ),
        ):
            self.process.validate(self._make_request(name="mydir", is_dir=True))
            self.process.run_loop()

        failed = self.process.pop_failed()
        self.assertEqual(1, len(failed) + len(self.process.pop_completed()))
        return failed[0] if failed else None

    def test_non_utf8_name_that_matches_passes(self):
        """#955"""
        tree = {b"a.mkv": "aa", b"caf\xe9.txt": "bb"}
        self.assertIsNone(self._validate_raw_names(tree, tree))

    def test_non_utf8_name_with_wrong_checksum_is_corrupt(self):
        failed = self._validate_raw_names({b"caf\xe9.txt": "aa"}, {b"caf\xe9.txt": "bb"})
        self.assertTrue(failed and failed.is_checksum_mismatch)
        self.assertIn("Checksum mismatch for mydir/caf\udce9.txt:", failed.error_message)

    def test_names_differing_only_in_undecodable_bytes_are_each_compared(self):
        remote = {b"caf\xe8.txt": "aa", b"caf\xe9.txt": "bb"}
        self.assertIsNone(self._validate_raw_names(remote, remote))

        failed = self._validate_raw_names(remote, {b"caf\xe8.txt": "bb", b"caf\xe9.txt": "aa"})
        self.assertTrue(failed and failed.is_checksum_mismatch)
        self.assertEqual(2, failed.error_message.count("Checksum mismatch for"))

        # Nor does one stand in for the other, or for its lossy or UTF-8 spelling
        for other in (b"caf\xe8.txt", "caf\ufffd.txt".encode(), "caf\xe9.txt".encode()):
            with self.subTest(other=other):
                failed = self._validate_raw_names({b"caf\xe9.txt": "aa"}, {other: "aa"})
                self.assertTrue(failed and failed.is_checksum_mismatch)
                self.assertIn("Remote-only file: mydir/caf\udce9.txt", failed.error_message)

    @unittest.skipUnless(sys.platform == "linux", "macOS can't create such a name")
    def test_non_utf8_names_with_real_files_and_commands(self):
        names = [b"caf\xe8.txt", b"caf\xe9.txt", b"it's \xe9 $HOME.txt"]
        with tempfile.TemporaryDirectory() as tmp:
            for side in ("remote", "local"):
                os.makedirs(os.path.join(tmp, side, "mydir"))
                for name in names:
                    with open(os.path.join(os.fsencode(tmp), side.encode(), b"mydir", name), "wb") as f:
                        f.write(name)
            ssh_mock = MagicMock()
            ssh_mock.shell.side_effect = lambda cmd, **_: subprocess.check_output(["sh", "-c", cmd])
            req = self._make_request("mydir", True, None, os.path.join(tmp, "local"), os.path.join(tmp, "remote"))
            with patch.object(self.process, "_create_ssh", return_value=ssh_mock):
                self.process._validate_file(req)
                with open(os.path.join(os.fsencode(tmp), b"local/mydir", names[1]), "wb") as f:
                    f.write(b"broken")
                with self.assertRaisesRegex(ChecksumMismatchError, "Checksum mismatch for mydir/caf\udce9.txt:"):
                    self.process._validate_file(req)

    def test_same_named_subfolder_passes(self):
        tree = {"a.mkv": "a", "mydir/a.mkv": "nested", "mydir/mydir/b.mkv": "b"}
        self.assertIsNone(self._validate_trees(tree, tree))

    def test_content_mismatch_in_same_named_subfolder_fails(self):
        error = self._validate_trees({"a": "1", "mydir/a": "2"}, {"a": "1", "mydir/a": "bad"})
        self.assertIn("Checksum mismatch for mydir/mydir/a:", error)
        self.assertNotIn("Checksum mismatch for mydir/a:", error)

    def test_close_queues_releases_resources(self):
        # close_queues is also called in tearDown; calling it twice should be safe
        self.process.run_loop()
        self.process.close_queues()
        # Prevent tearDown from calling close_queues again on already-closed queues
        with patch("controller.validate.validate_process.multiprocessing.Queue", _SyncQueue):
            self.process = ValidateProcess()
        self.process.run_init()
