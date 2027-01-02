# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from controller.delete.delete_process import CleanupLocalProcess, DeleteLocalProcess, DeleteRemoteProcess


class TestDeleteLocalProcess(unittest.TestCase):
    """Tests for DeleteLocalProcess.run_once()."""

    def setUp(self):
        logger = logging.getLogger()
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        logger.setLevel(logging.DEBUG)

    @patch("controller.delete.delete_process.shutil.rmtree")
    @patch("controller.delete.delete_process.os.path.isfile", return_value=False)
    @patch("controller.delete.delete_process.os.path.exists", side_effect=lambda p: p == "/base/mydir")
    @patch("controller.delete.delete_process.os.path.realpath")
    def test_directory_uses_rmtree(self, mock_realpath, mock_exists, mock_isfile, mock_rmtree):
        """Directory deletion uses shutil.rmtree."""
        mock_realpath.side_effect = lambda p: p
        proc = DeleteLocalProcess("/base", "mydir")
        proc.run_once()
        mock_rmtree.assert_called_once_with("/base/mydir")

    def test_second_local_path_is_deleted_too(self):
        """A download split between the final dir and staging goes from both."""
        with tempfile.TemporaryDirectory() as root:
            for base in ("local", "staging"):
                os.makedirs(os.path.join(root, base, "Top", "Sub"))
                os.makedirs(os.path.join(root, base, "Other"))

            DeleteLocalProcess(os.path.join(root, "local"), "Top", os.path.join(root, "staging")).run_once()

            self.assertEqual(["Other"], os.listdir(os.path.join(root, "local")))
            self.assertEqual(["Other"], os.listdir(os.path.join(root, "staging")))

    def test_failure_on_one_copy_still_deletes_the_other_and_is_raised(self):
        with tempfile.TemporaryDirectory() as root:
            for base in ("local", "staging"):
                os.makedirs(os.path.join(root, base, "Top"))
            real_rmtree = shutil.rmtree

            def rmtree(path):
                if os.sep + "local" + os.sep in path:
                    raise PermissionError(path)
                real_rmtree(path)

            proc = DeleteLocalProcess(os.path.join(root, "local"), "Top", os.path.join(root, "staging"))
            with patch("controller.delete.delete_process.shutil.rmtree", side_effect=rmtree):
                with self.assertRaises(PermissionError):
                    proc.run_once()

            self.assertEqual([], os.listdir(os.path.join(root, "staging")))

    def test_overlapping_delete_that_ends_first_is_no_failure(self):
        """A second click, or one on the item above or below (#907)"""
        real_rmtree = shutil.rmtree
        for name, other in (("Show", "Show"), ("Show", "Show/Sub"), ("Show/Sub", "Show"), ("Show/Sub/ep1", "Show")):
            with self.subTest(name=name, other=other), tempfile.TemporaryDirectory() as root:
                os.makedirs(os.path.join(root, "Show", "Sub"))
                open(os.path.join(root, "Show", "Sub", "ep1"), "w").close()

                def after_the_other(real, root=root, other=other):
                    def remove(path):
                        real_rmtree(os.path.join(root, other))
                        real(path)

                    return remove

                with (
                    patch("controller.delete.delete_process.shutil.rmtree", side_effect=after_the_other(real_rmtree)),
                    patch("controller.delete.delete_process.os.remove", side_effect=after_the_other(os.remove)),
                ):
                    DeleteLocalProcess(root, name).run_once()

                self.assertFalse(os.path.exists(os.path.join(root, name)))

    def test_missing_part_of_a_folder_that_is_still_there_is_raised(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "Show"))
            with (
                patch("controller.delete.delete_process.shutil.rmtree", side_effect=FileNotFoundError("ep1")),
                self.assertRaises(FileNotFoundError),
            ):
                DeleteLocalProcess(root, "Show").run_once()

    def test_unfinished_download_goes_with_its_temp_and_pget_status_files(self):
        """A stopped download can exist only as <name>.lftp."""
        with tempfile.TemporaryDirectory() as root:
            for name in ("f.bin.lftp", "f.bin.lftp.lftp-pget-status", "f.bin.lftp-pget-status", "f.bin2"):
                open(os.path.join(root, name), "w").close()

            DeleteLocalProcess(root, "f.bin").run_once()

            self.assertEqual(["f.bin2"], os.listdir(root))

    def test_a_directory_named_like_a_temp_file_is_left_alone(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ("Top", "Top.lftp"):
                os.makedirs(os.path.join(root, name, "Sub"))

            DeleteLocalProcess(root, "Top").run_once()

            self.assertEqual(["Top.lftp"], os.listdir(root))

    @patch("controller.delete.delete_process.os.remove")
    @patch("controller.delete.delete_process.os.path.isfile", side_effect=lambda p: p == "/base/myfile.txt")
    @patch("controller.delete.delete_process.os.path.exists", side_effect=lambda p: p == "/base/myfile.txt")
    @patch("controller.delete.delete_process.os.path.realpath")
    def test_regular_file_uses_os_remove(self, mock_realpath, mock_exists, mock_isfile, mock_remove):
        """Regular file deletion uses os.remove."""
        mock_realpath.side_effect = lambda p: p
        proc = DeleteLocalProcess("/base", "myfile.txt")
        proc.run_once()
        mock_remove.assert_called_once_with("/base/myfile.txt")

    @patch("controller.delete.delete_process.os.path.realpath")
    def test_symlink_escaping_base_blocked(self, mock_realpath):
        """Symlink escaping base directory is blocked, logged and raised."""
        mock_realpath.side_effect = lambda p: "/etc/passwd" if "evil" in p else p
        proc = DeleteLocalProcess("/base", "evil_symlink")

        with self.assertLogs(level="ERROR") as log_ctx, self.assertRaises(RuntimeError):
            proc.run_once()

        self.assertTrue(any("Path traversal blocked" in msg for msg in log_ctx.output))

    @patch("controller.delete.delete_process.os.path.realpath")
    def test_path_traversal_blocked(self, mock_realpath):
        """../../etc/passwd style paths are blocked."""
        mock_realpath.side_effect = lambda p: "/etc/passwd" if "etc" in p else "/base"
        proc = DeleteLocalProcess("/base", "../../etc/passwd")

        with self.assertLogs(level="ERROR") as log_ctx, self.assertRaises(RuntimeError):
            proc.run_once()

        self.assertTrue(any("Path traversal blocked" in msg for msg in log_ctx.output))

    def test_split_folder_with_one_escaping_copy_deletes_neither(self):
        for escaping in ("local", "staging"):
            with self.subTest(escaping=escaping), tempfile.TemporaryDirectory() as root:
                outside = os.path.join(root, "outside")
                local, staging = os.path.join(root, "local"), os.path.join(root, "staging")
                for path in (outside, local, staging):
                    os.makedirs(path)
                inside = staging if escaping == "local" else local
                os.symlink(outside, os.path.join(root, escaping, "Show"))
                os.makedirs(os.path.join(inside, "Show", "Sub"))
                os.makedirs(os.path.join(outside, "Sub"))

                with self.assertRaises(RuntimeError):
                    DeleteLocalProcess(local, "Show", staging).run_once()

                self.assertEqual(["Sub"], os.listdir(os.path.join(inside, "Show")))
                self.assertEqual(["Sub"], os.listdir(outside))

    def test_second_delete_of_a_deleted_item_does_not_raise(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "Show"))

            DeleteLocalProcess(root, "Show").run_once()
            DeleteLocalProcess(root, "Show").run_once()

            self.assertEqual([], os.listdir(root))

    @patch("controller.delete.delete_process.os.path.exists", return_value=False)
    @patch("controller.delete.delete_process.os.path.realpath")
    def test_nonexistent_file_logs_error(self, mock_realpath, mock_exists):
        """Non-existing file logs error, no crash."""
        mock_realpath.side_effect = lambda p: p
        proc = DeleteLocalProcess("/base", "gone.txt")

        with self.assertLogs(level="ERROR") as log_ctx:
            proc.run_once()

        self.assertTrue(any("non-existing" in msg for msg in log_ctx.output))


class TestCleanupLocalProcess(unittest.TestCase):
    """Tests for CleanupLocalProcess.run_once().

    These run against a real temp directory rather than mocking os.path, so that
    symlink and containment behaviour is exercised as the filesystem actually
    resolves it (#663 review).
    """

    def setUp(self):
        logger = logging.getLogger()
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        logger.setLevel(logging.DEBUG)

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # base/ holds the folder being cleaned; outside/ is a sibling that must
        # never be touched, standing in for anything beyond the local path.
        self.base = os.path.join(tmp.name, "base")
        self.outside = os.path.join(tmp.name, "outside")
        self.folder = os.path.join(self.base, "myfolder")
        self.staging = os.path.join(tmp.name, "staging")
        self.staged_folder = os.path.join(self.staging, "myfolder")
        os.makedirs(self.folder)
        os.makedirs(self.outside)

    def _write(self, path: str, content: str = "x") -> str:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return path

    def _run(self, relative_paths: list[str]) -> None:
        CleanupLocalProcess(self.base, "myfolder", relative_paths).run_once()

    def test_deletes_local_only_file_and_directory(self):
        stray_file = self._write(os.path.join(self.folder, "stray.txt"))
        stray_dir = os.path.join(self.folder, "stray_dir")
        self._write(os.path.join(stray_dir, "nested.txt"))
        mirrored = self._write(os.path.join(self.folder, "keep.mkv"))

        self._run(["stray.txt", "stray_dir"])

        self.assertFalse(os.path.exists(stray_file))
        self.assertFalse(os.path.exists(stray_dir))
        self.assertTrue(os.path.exists(mirrored))

    def test_nested_relative_path_deleted_without_removing_parent(self):
        nested = self._write(os.path.join(self.folder, "mirrored", "stray.txt"))

        self._run([os.path.join("mirrored", "stray.txt")])

        self.assertFalse(os.path.exists(nested))
        self.assertTrue(os.path.isdir(os.path.join(self.folder, "mirrored")))

    def test_symlink_to_directory_is_unlinked_not_followed(self):
        target_dir = os.path.join(self.folder, "realdir")
        target_file = self._write(os.path.join(target_dir, "keep.txt"))
        link = os.path.join(self.folder, "link_to_dir")
        os.symlink(target_dir, link)

        self._run(["link_to_dir"])

        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.isdir(target_dir), "symlink target must survive")
        self.assertTrue(os.path.exists(target_file))

    def test_symlink_pointing_outside_base_is_unlinked(self):
        """A local-only symlink out of the folder must be removed, not flagged as traversal.

        Resolving the final component made realpath land outside the base, so the
        link was reported as a path-traversal failure and never deleted (#663 review).
        """
        external_file = self._write(os.path.join(self.outside, "extdir", "payload.txt"))
        link = os.path.join(self.folder, "link_out")
        os.symlink(os.path.join(self.outside, "extdir"), link)

        self._run(["link_out"])

        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.exists(external_file), "symlink target must survive")

    def test_dangling_symlink_is_removed(self):
        link = os.path.join(self.folder, "dangling")
        os.symlink(os.path.join(self.folder, "missing_target"), link)

        self._run(["dangling"])

        self.assertFalse(os.path.lexists(link))

    def test_traversal_relative_path_blocked_and_target_untouched(self):
        victim = self._write(os.path.join(self.outside, "outside.txt"))

        with self.assertLogs(level="ERROR") as log_ctx, self.assertRaises(RuntimeError):
            self._run([os.path.join("..", "..", "outside", "outside.txt")])

        self.assertTrue(any("Path traversal blocked" in msg for msg in log_ctx.output))
        self.assertTrue(os.path.exists(victim))

    def test_symlinked_ancestor_cannot_be_used_to_escape(self):
        victim = self._write(os.path.join(self.outside, "extdir", "victim.txt"))
        os.symlink(os.path.join(self.outside, "extdir"), os.path.join(self.folder, "link_dir"))

        with self.assertRaises(RuntimeError):
            self._run([os.path.join("link_dir", "victim.txt")])

        self.assertTrue(os.path.exists(victim))

    def test_dotdot_basename_blocked(self):
        with self.assertRaises(RuntimeError):
            self._run([".."])

        self.assertTrue(os.path.isdir(self.base))
        self.assertTrue(os.path.isdir(self.folder))

    def test_nonexistent_relative_path_logs_error_and_raises(self):
        with self.assertLogs(level="ERROR") as log_ctx, self.assertRaises(RuntimeError):
            self._run(["gone.txt"])

        self.assertTrue(any("non-existing" in msg for msg in log_ctx.output))

    def test_one_failure_does_not_abort_remaining_paths(self):
        """A permission error on one path must not skip the rest of the batch (#663 review).

        os.unlink is faulted for a single path rather than relying on chmod, which
        does not deny root in the CI container.
        """
        locked = self._write(os.path.join(self.folder, "locked.txt"))
        stray_dir = os.path.join(self.folder, "stray_dir")
        self._write(os.path.join(stray_dir, "nested.txt"))
        real_unlink = os.unlink

        def fake_unlink(path, **kwargs):
            # rmtree unlinks its own entries through this same patch, so only the
            # one target path is faulted and everything else passes through.
            if isinstance(path, str) and os.path.basename(path) == "locked.txt":
                raise PermissionError("denied")
            return real_unlink(path, **kwargs)

        with (
            patch("controller.delete.delete_process.os.unlink", side_effect=fake_unlink),
            self.assertRaises(RuntimeError) as ctx,
        ):
            self._run(["locked.txt", "stray_dir"])

        self.assertTrue(os.path.exists(locked))
        self.assertFalse(os.path.exists(stray_dir), "later paths must still be processed")
        self.assertIn("locked.txt", str(ctx.exception))

    def _run_split(self, relative_paths: list[str]) -> None:
        CleanupLocalProcess(self.base, "myfolder", relative_paths, self.staging).run_once()

    def test_second_base_paths_are_deleted_wherever_they_are(self):
        """A folder split between the final dir and staging (#878)."""
        self._write(os.path.join(self.staged_folder, "Sub", "staged.txt"))
        self._write(os.path.join(self.staged_folder, "Sub", "keep.mkv"))
        self._write(os.path.join(self.folder, "both.txt"))
        self._write(os.path.join(self.staged_folder, "both.txt"))

        self._run_split([os.path.join("Sub", "staged.txt"), "both.txt"])

        self.assertEqual([], os.listdir(self.folder))
        self.assertEqual(["Sub"], os.listdir(self.staged_folder))
        self.assertEqual(["keep.mkv"], os.listdir(os.path.join(self.staged_folder, "Sub")))

    def test_path_in_neither_base_fails_once_and_the_rest_are_deleted(self):
        staged = self._write(os.path.join(self.staged_folder, "staged.txt"))

        with self.assertRaises(RuntimeError) as ctx:
            self._run_split(["gone.txt", "staged.txt"])

        self.assertEqual("Failed to clean up 1 path(s): gone.txt: does not exist", str(ctx.exception))
        self.assertFalse(os.path.exists(staged))

    def test_failure_in_one_base_still_deletes_from_the_other_and_raises(self):
        local = self._write(os.path.join(self.folder, "both.txt"))
        staged = self._write(os.path.join(self.staged_folder, "both.txt"))
        real_unlink = os.unlink

        def fake_unlink(path):
            if path == os.path.realpath(local):
                raise PermissionError("denied")
            real_unlink(path)

        with (
            patch("controller.delete.delete_process.os.unlink", side_effect=fake_unlink),
            self.assertRaises(RuntimeError) as ctx,
        ):
            self._run_split(["both.txt"])

        self.assertIn("both.txt: denied", str(ctx.exception))
        self.assertTrue(os.path.exists(local))
        self.assertFalse(os.path.exists(staged))

    def test_second_base_is_containment_checked(self):
        """The path is fine under the first base but escapes through a symlink in the second."""
        victim = self._write(os.path.join(self.outside, "victim.txt"))
        local = self._write(os.path.join(self.folder, "Sub", "victim.txt"))
        os.makedirs(self.staged_folder)
        os.symlink(self.outside, os.path.join(self.staged_folder, "Sub"))

        with self.assertRaises(RuntimeError) as ctx:
            self._run_split([os.path.join("Sub", "victim.txt")])

        self.assertIn("escapes base path", str(ctx.exception))
        self.assertTrue(os.path.exists(victim))
        self.assertFalse(os.path.exists(local))

    def _assert_folder_blocked(self, file_name: str, second_local_path: str | None = None) -> None:
        """Cleaning victim.txt out of file_name, which is outside/, is refused."""
        victim = self._write(os.path.join(self.outside, "victim.txt"))

        with self.assertLogs(level="ERROR") as log_ctx, self.assertRaises(RuntimeError):
            CleanupLocalProcess(self.base, file_name, ["victim.txt"], second_local_path).run_once()

        self.assertTrue(any("Path traversal blocked" in msg for msg in log_ctx.output))
        self.assertTrue(os.path.exists(victim))

    def test_symlinked_folder_outside_root_is_blocked(self):
        """The folder being cleaned must be inside the root itself (#895)."""
        os.symlink(self.outside, os.path.join(self.base, "linked"))

        self._assert_folder_blocked("linked")

    def test_nested_symlinked_folder_outside_root_is_blocked(self):
        os.makedirs(os.path.join(self.base, "Top"))
        os.symlink(self.outside, os.path.join(self.base, "Top", "Extras"))

        self._assert_folder_blocked(os.path.join("Top", "Extras"))

    def test_folder_below_symlink_outside_root_is_blocked(self):
        os.symlink(os.path.dirname(self.outside), os.path.join(self.base, "linked"))

        self._assert_folder_blocked(os.path.join("linked", "outside"))

    def test_dotdot_file_name_is_blocked(self):
        self._assert_folder_blocked(os.path.join("..", "outside"))

    def test_absolute_file_name_is_blocked(self):
        self._assert_folder_blocked(self.outside)

    def test_escaping_second_base_removes_nothing_from_either(self):
        local = self._write(os.path.join(self.folder, "victim.txt"))
        os.makedirs(self.staging)
        os.symlink(self.outside, self.staged_folder)

        self._assert_folder_blocked("myfolder", self.staging)

        self.assertTrue(os.path.exists(local))

    def test_folder_missing_from_one_base_still_cleans(self):
        for present, missing in ((self.base, self.staging), (self.staging, self.base)):
            with self.subTest(present=os.path.basename(present)):
                shutil.rmtree(os.path.join(missing, "myfolder"), ignore_errors=True)
                stray = self._write(os.path.join(present, "myfolder", "stray.txt"))

                self._run_split(["stray.txt"])

                self.assertFalse(os.path.exists(stray))

    def test_symlinked_root_still_cleans(self):
        stray = self._write(os.path.join(self.folder, "stray.txt"))
        root_link = os.path.join(self.outside, "root_link")
        os.symlink(self.base, root_link)

        CleanupLocalProcess(root_link, "myfolder", ["stray.txt"]).run_once()

        self.assertFalse(os.path.exists(stray))

    def test_folder_symlinked_inside_root_still_cleans(self):
        stray = self._write(os.path.join(self.folder, "stray.txt"))
        os.symlink(self.folder, os.path.join(self.base, "linked"))

        CleanupLocalProcess(self.base, "linked", ["stray.txt"]).run_once()

        self.assertFalse(os.path.exists(stray))

    def test_stopped_download_that_is_only_a_temp_file_is_deleted(self):
        """The scanner lists f.bin.lftp as f.bin, so that is the path given."""
        for name in ("f.bin.lftp", "f.bin.lftp.lftp-pget-status", "f.bin2"):
            self._write(os.path.join(self.folder, name))

        self._run(["f.bin"])

        self.assertEqual(["f.bin2"], os.listdir(self.folder))


class TestDeleteRemoteProcess(unittest.TestCase):
    """Tests for DeleteRemoteProcess.run_once()."""

    def setUp(self):
        logger = logging.getLogger()
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        logger.setLevel(logging.DEBUG)

    @patch("controller.delete.delete_process.Sshcp")
    def test_constructs_correct_ssh_command(self, mock_sshcp_cls):
        """Remote delete constructs correct SSH rm -rf command."""
        mock_ssh = mock_sshcp_cls.return_value
        mock_ssh.shell.return_value = b""

        proc = DeleteRemoteProcess(
            remote_address="host",
            remote_username="user",
            remote_password="pass",
            remote_port=22,
            remote_path="/remote",
            file_name="myfile.txt",
        )
        proc.run_once()

        mock_ssh.shell.assert_called_once()
        cmd = mock_ssh.shell.call_args[0][0]
        self.assertIn("rm -rf", cmd)
        self.assertIn("myfile.txt", cmd)

    @patch("controller.delete.delete_process.Sshcp")
    def test_remote_path_starting_with_dotdot_blocked(self, mock_sshcp_cls):
        """Remote paths starting with .. are blocked."""
        mock_ssh = mock_sshcp_cls.return_value

        proc = DeleteRemoteProcess(
            remote_address="host",
            remote_username="user",
            remote_password="pass",
            remote_port=22,
            remote_path="/remote",
            file_name="../etc/passwd",
        )

        with self.assertLogs(level="ERROR") as log_ctx, self.assertRaises(RuntimeError):
            proc.run_once()

        self.assertTrue(any("Path traversal blocked" in msg for msg in log_ctx.output))
        mock_ssh.shell.assert_not_called()

    @patch("controller.delete.delete_process.Sshcp")
    def test_remote_absolute_path_blocked(self, mock_sshcp_cls):
        """Remote file names with absolute paths are blocked."""
        mock_ssh = mock_sshcp_cls.return_value

        proc = DeleteRemoteProcess(
            remote_address="host",
            remote_username="user",
            remote_password="pass",
            remote_port=22,
            remote_path="/remote",
            file_name="/etc/passwd",
        )

        with self.assertLogs(level="ERROR") as log_ctx, self.assertRaises(RuntimeError):
            proc.run_once()

        self.assertTrue(any("Path traversal blocked" in msg for msg in log_ctx.output))
        mock_ssh.shell.assert_not_called()

    @patch("controller.delete.delete_process.Sshcp")
    def test_tilde_path_uses_double_escape(self, mock_sshcp_cls):
        """Paths starting with ~ use double-quote escaping."""
        mock_ssh = mock_sshcp_cls.return_value
        mock_ssh.shell.return_value = b""

        proc = DeleteRemoteProcess(
            remote_address="host",
            remote_username="user",
            remote_password="pass",
            remote_port=22,
            remote_path="~/downloads",
            file_name="myfile.txt",
        )
        proc.run_once()

        cmd = mock_ssh.shell.call_args[0][0]
        # Tilde paths use double-quote escaping (escape_remote_path_double)
        self.assertIn('"', cmd)
