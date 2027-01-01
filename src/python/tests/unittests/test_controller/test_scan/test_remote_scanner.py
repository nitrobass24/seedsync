# Copyright 2017, Inderpreet Singh, All rights reserved.

import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import call, patch

from common import Localization
from controller.scan import RemoteScanner, ScannerError
from ssh import SshcpError


class TestRemoteScanner(unittest.TestCase):
    temp_dir = None
    temp_scan_script = None

    def setUp(self):
        ssh_patcher = patch("controller.scan.remote_scanner.Sshcp")
        self.addCleanup(ssh_patcher.stop)
        self.mock_ssh_cls = ssh_patcher.start()
        self.mock_ssh = self.mock_ssh_cls.return_value

        # Patch time.sleep so retry delays don't slow tests
        sleep_patcher = patch("controller.scan.remote_scanner.time.sleep")
        self.addCleanup(sleep_patcher.stop)
        self.mock_sleep = sleep_patcher.start()

        logger = logging.getLogger()
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        handler.setFormatter(formatter)

        # Ssh to return mangled data by default
        self.mock_ssh.shell.return_value = b"error"

    @classmethod
    def setUpClass(cls):
        TestRemoteScanner.temp_dir = tempfile.mkdtemp(prefix="test_remote_scanner")
        TestRemoteScanner.temp_scan_script = os.path.join(TestRemoteScanner.temp_dir, "script")
        with open(TestRemoteScanner.temp_scan_script, "w") as f:
            f.write("")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TestRemoteScanner.temp_dir)

    def _make_scanner(self, remote_path="/remote/path/to/scan", remote_script_path="/remote/path/to/scan/script"):
        return RemoteScanner(
            remote_address="my remote address",
            remote_username="my remote user",
            remote_password="my password",
            remote_port=1234,
            remote_path_to_scan=remote_path,
            local_path_to_scan_script=TestRemoteScanner.temp_scan_script,
            remote_path_to_scan_script=remote_script_path,
        )

    def _make_shell_side_effect(self, responses):
        """
        Create a shell side_effect from a list of responses.
        Each entry is either a bytes value to return, or an Exception to raise.
        The shell call sequence on first scan is:
          1. md5sum check
          2. directory check (if md5sum doesn't match)
          3. scanfs (possibly retried)
        """
        self._shell_call_index = 0

        def ssh_shell(*args):
            idx = self._shell_call_index
            self._shell_call_index += 1
            if idx < len(responses):
                resp = responses[idx]
            else:
                resp = json.dumps([]).encode()
            if isinstance(resp, Exception):
                raise resp
            return resp

        return ssh_shell

    def test_correctly_initializes_ssh(self):
        self.ssh_args = {}

        def mock_ssh_ctor(**kwargs):
            self.ssh_args = kwargs

        self.mock_ssh_cls.side_effect = mock_ssh_ctor

        scanner = RemoteScanner(
            remote_address="my remote address",
            remote_username="my remote user",
            remote_password="my password",
            remote_port=1234,
            remote_path_to_scan="/remote/path/to/scan",
            local_path_to_scan_script=TestRemoteScanner.temp_scan_script,
            remote_path_to_scan_script="/remote/path/to/scan/script",
        )

        self.assertIsNotNone(scanner)
        self.assertEqual("my remote address", self.ssh_args["host"])
        self.assertEqual(1234, self.ssh_args["port"])
        self.assertEqual("my remote user", self.ssh_args["user"])
        self.assertEqual("my password", self.ssh_args["password"])

    def test_installs_scan_script_on_first_scan(self):
        scanner = self._make_scanner()

        # Call sequence: md5sum (non-matching), directory check, scanfs
        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum - doesn't match, triggers install
                b"OK",  # directory check
                json.dumps([]).encode(),  # scanfs
                json.dumps([]).encode(),  # second scan: scanfs (no install)
            ]
        )

        scanner.scan()
        self.mock_ssh.copy.assert_called_once_with(
            local_path=TestRemoteScanner.temp_scan_script, remote_path="/remote/path/to/scan/script"
        )
        self.mock_ssh.copy.reset_mock()

        # should not be called the second time
        scanner.scan()
        self.mock_ssh.copy.assert_not_called()

    def test_copy_appends_scanfs_name_to_remote_path(self):
        scanner = self._make_scanner(remote_script_path="/remote/path/to/scan")

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum - doesn't match
                b"OK",  # directory check
                json.dumps([]).encode(),  # scanfs
            ]
        )

        scanner.scan()
        # check for appended path ('script')
        self.mock_ssh.copy.assert_called_once_with(
            local_path=TestRemoteScanner.temp_scan_script, remote_path="/remote/path/to/scan/script"
        )

    def test_calls_correct_ssh_md5sum_command(self):
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                json.dumps([]).encode(),  # scanfs
            ]
        )

        scanner.scan()
        # 3 calls: md5sum, directory check, scanfs
        self.assertEqual(3, self.mock_ssh.shell.call_count)
        # First call should be the md5sum command
        md5sum_call = self.mock_ssh.shell.call_args_list[0]
        self.assertEqual(call("md5sum '/remote/path/to/scan/script' | awk '{print $1}' || echo"), md5sum_call)

    def test_skips_install_on_md5sum_match(self):
        scanner = self._make_scanner()

        # md5sum of empty file
        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"d41d8cd98f00b204e9800998ecf8427e",  # md5sum - matches
                json.dumps([]).encode(),  # scanfs
                json.dumps([]).encode(),  # second scan: scanfs
            ]
        )

        scanner.scan()
        self.mock_ssh.copy.assert_not_called()
        self.mock_ssh.copy.reset_mock()

        # should not be called the second time either
        scanner.scan()
        self.mock_ssh.copy.assert_not_called()

    def test_installs_scan_script_on_any_md5sum_output(self):
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"some output from md5sum",  # md5sum - doesn't match
                b"OK",  # directory check
                json.dumps([]).encode(),  # scanfs
            ]
        )

        scanner.scan()
        self.mock_ssh.copy.assert_called_once_with(
            local_path=TestRemoteScanner.temp_scan_script, remote_path="/remote/path/to/scan/script"
        )

    def test_raises_recoverable_error_on_md5sum_error(self):
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                SshcpError("an ssh error"),  # md5sum fails
            ]
        )

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertEqual(Localization.Error.REMOTE_SERVER_INSTALL.format("an ssh error"), str(ctx.exception))
        self.assertTrue(ctx.exception.recoverable)

    def test_raises_nonrecoverable_error_on_bad_credentials_during_install(self):
        """Retrying a bad password on every scan risks a fail2ban ban."""
        scanner = self._make_scanner()
        for message in ("Incorrect password", "user@host: Permission denied (publickey,password)."):
            self.mock_ssh.shell.side_effect = self._make_shell_side_effect([SshcpError(message)])
            with self.subTest(message=message), self.assertRaises(ScannerError) as ctx:
                scanner.scan()
            self.assertFalse(ctx.exception.recoverable)

    def test_calls_correct_ssh_scan_command(self):
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                json.dumps([]).encode(),  # scanfs
            ]
        )

        scanner.scan()
        # 3 calls: md5sum, directory check, scanfs
        self.assertEqual(3, self.mock_ssh.shell.call_count)
        self.mock_ssh.shell.assert_called_with("'python3' '/remote/path/to/scan/script' '/remote/path/to/scan'")

    def test_handles_tilde_path_for_shell_expansion(self):
        """Test that paths starting with ~ are converted to $HOME for shell expansion"""
        scanner = self._make_scanner(remote_path="~/data/torrents")

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                json.dumps([]).encode(),  # scanfs
            ]
        )

        scanner.scan()
        self.assertEqual(3, self.mock_ssh.shell.call_count)
        # When scan path has tilde, both paths use double quotes for consistent quoting
        # Tilde is converted to $HOME for shell expansion
        self.mock_ssh.shell.assert_called_with('python3 /remote/path/to/scan/script "$HOME"/data/torrents')

    def test_unknown_error_on_first_scan_is_retried_then_recoverable(self):
        """#770: there is no first-run special case any more. An unrecognised
        error (host down, DNS, connection reset) is retried and, if it keeps
        failing, reported as recoverable so the next scan interval tries again
        instead of the process exiting."""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                SshcpError("kex_exchange_identification: read: Connection reset by peer"),
                SshcpError("kex_exchange_identification: read: Connection reset by peer"),
                SshcpError("kex_exchange_identification: read: Connection reset by peer"),
            ]
        )

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertIn("Connection reset by peer", str(ctx.exception))
        self.assertTrue(ctx.exception.recoverable)
        self.assertEqual(2, self.mock_sleep.call_count)

    def test_raises_recoverable_error_on_subsequent_failed_ssh(self):
        """After first successful scan, errors are recoverable (after retries exhausted)"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                json.dumps([]).encode(),  # first scanfs - success
                # second scan: 3 retry attempts all fail
                SshcpError("an ssh error"),
                SshcpError("an ssh error"),
                SshcpError("an ssh error"),
            ]
        )

        scanner.scan()  # no error first time
        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertEqual(Localization.Error.REMOTE_SERVER_SCAN.format("an ssh error"), str(ctx.exception))
        self.assertTrue(ctx.exception.recoverable)

    def test_recovers_from_failed_ssh(self):
        """After retries exhausted and recoverable error, next scan can succeed"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                json.dumps([]).encode(),  # first scanfs - success
                # second scan: 3 retry attempts all fail
                SshcpError("an ssh error"),
                SshcpError("an ssh error"),
                SshcpError("an ssh error"),
                # third scan: success
                json.dumps([]).encode(),
            ]
        )

        scanner.scan()  # no error first time
        with self.assertRaises(ScannerError):
            scanner.scan()
        scanner.scan()  # recovers

    def test_raises_recoverable_error_on_failed_copy(self):
        scanner = self._make_scanner()

        # noinspection PyUnusedLocal
        def ssh_copy(*args, **kwargs):
            raise SshcpError("an scp error")

        self.mock_ssh.copy.side_effect = ssh_copy

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertEqual(Localization.Error.REMOTE_SERVER_INSTALL.format("an scp error"), str(ctx.exception))
        self.assertTrue(ctx.exception.recoverable)

    def test_raises_recoverable_error_on_mangled_output(self):
        """Usually a truncated transfer; the next scan gets a full one."""
        scanner = self._make_scanner()

        def ssh_shell(*args):
            return b"mangled data"

        self.mock_ssh.shell.side_effect = ssh_shell

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertEqual(
            Localization.Error.REMOTE_SERVER_SCAN.format("Invalid JSON data from scanner"), str(ctx.exception)
        )
        self.assertTrue(ctx.exception.recoverable)

    def test_raises_nonrecoverable_error_on_shell_detection_failure(self):
        scanner = self._make_scanner()

        self.mock_ssh.detect_shell.side_effect = SshcpError(
            "Remote user's login shell not found. "
            "Available shells on the remote server: /usr/bin/bash. "
            "Fix by running on the remote server: sudo chsh -s /usr/bin/bash testuser"
        )

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertIn("login shell not found", str(ctx.exception))
        self.assertFalse(ctx.exception.recoverable)

    def test_calls_detect_shell_on_first_scan(self):
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                json.dumps([]).encode(),  # scanfs
                json.dumps([]).encode(),  # second scan: scanfs
            ]
        )

        scanner.scan()
        self.mock_ssh.detect_shell.assert_called_once()

        # Second scan should not call detect_shell again
        self.mock_ssh.detect_shell.reset_mock()
        scanner.scan()
        self.mock_ssh.detect_shell.assert_not_called()

    def test_missing_remote_path_is_recoverable_without_in_scan_retry(self):
        """SystemScannerError (scan path missing / not a directory) is
        recoverable so a remote mount that went away self-heals on a later
        scan, but is not retried within the same scan."""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                SshcpError("SystemScannerError: something failed"),  # scanfs - no retry
            ]
        )

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertEqual(
            Localization.Error.REMOTE_SERVER_SCAN.format("SystemScannerError: something failed"), str(ctx.exception)
        )
        self.assertTrue(ctx.exception.recoverable)
        self.mock_sleep.assert_not_called()

    def test_retries_transient_errors_on_first_run(self):
        """Transient errors (timeouts) are retried even on first run"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                SshcpError("Timed out after 180s"),  # scanfs attempt 1 - transient
                json.dumps([]).encode(),  # scanfs attempt 2 - success
            ]
        )

        scanner.scan()  # should succeed after retry
        self.mock_sleep.assert_called_once()

    def test_retries_up_to_max_attempts(self):
        """After max retries exhausted, raises recoverable error"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                SshcpError("Timed out after 180s"),  # attempt 1
                SshcpError("Timed out after 180s"),  # attempt 2
                SshcpError("Timed out after 180s"),  # attempt 3
            ]
        )

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertTrue(ctx.exception.recoverable)
        # Should have slept between attempts (max_retries - 1 times)
        self.assertEqual(2, self.mock_sleep.call_count)

    def test_no_retry_on_bad_credentials(self):
        """Bad credentials fail immediately without retry"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum
                b"OK",  # directory check
                SshcpError("Incorrect password"),  # scanfs - fatal
            ]
        )

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertFalse(ctx.exception.recoverable)
        self.mock_sleep.assert_not_called()

    def test_raises_recoverable_error_on_connection_failure_during_shell_detection(self):
        """Host down, DNS failure, timeout: all recoverable (#770)."""
        scanner = self._make_scanner()
        for message in (
            "ssh: connect to host example.com port 22: Connection timed out",
            "kex_exchange_identification: read: Connection reset by peer",
            "Bad hostname: example.com",
            "Connection refused by server",
        ):
            self.mock_ssh.detect_shell.side_effect = SshcpError(message)
            with self.subTest(message=message), self.assertRaises(ScannerError) as ctx:
                scanner.scan()
            self.assertIn(message, str(ctx.exception))
            self.assertTrue(ctx.exception.recoverable)

    def test_raises_recoverable_error_on_transient_md5sum_failure(self):
        """Transient SSH errors during md5sum check are recoverable"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                SshcpError("Timed out after 30s"),  # md5sum - transient
            ]
        )

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertTrue(ctx.exception.recoverable)

    def test_home_fallback_copy_failure_is_classified(self):
        """After a Permission denied on the configured script path, a failed
        fallback copy is fatal only if it is itself a permission/credential
        problem; a connection drop mid-copy is retried like any other."""
        for message, expected_recoverable in (
            ("Connection refused by server", True),
            ("scp: /home/u/script: Permission denied", False),
        ):
            scanner = self._make_scanner()
            self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
                [b"", b"OK", b"/home/u", b"OK"]  # md5sum, dir check, echo ~, fallback dir check
            )
            self.mock_ssh.copy.side_effect = [SshcpError("scp: /tmp/script: Permission denied"), SshcpError(message)]

            with self.subTest(message=message), self.assertRaises(ScannerError) as ctx:
                scanner.scan()
            self.assertIn(message, str(ctx.exception))
            self.assertEqual(expected_recoverable, ctx.exception.recoverable)

    def test_key_rejected_during_copy_is_not_retried_in_the_home_folder(self):
        message = "user@host: Permission denied (publickey)."
        scanner = self._make_scanner()
        self.mock_ssh.shell.side_effect = self._make_shell_side_effect([b"", b"OK", b"/home/u", b"OK"])
        self.mock_ssh.copy.side_effect = SshcpError(message)

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertEqual(Localization.Error.REMOTE_SERVER_INSTALL.format(message), str(ctx.exception))
        self.assertFalse(ctx.exception.recoverable)
        self.mock_ssh.copy.assert_called_once()
        self.assertEqual(2, self.mock_ssh.shell.call_count)  # md5sum and directory check, before the copy

    def test_unwritable_script_path_installs_to_the_home_folder(self):
        scanner = self._make_scanner()
        self.mock_ssh.shell.side_effect = self._make_shell_side_effect([b"", b"OK", b"/home/u", b"OK", b"[]"])
        self.mock_ssh.copy.side_effect = [
            SshcpError('scp: dest open "/remote/path/to/scan/script": Permission denied'),
            None,
        ]

        scanner.scan()
        self.assertEqual("/home/u/script", self.mock_ssh.copy.call_args.kwargs["remote_path"])

    def test_uses_custom_python_path(self):
        """When remote_python_path is set, uses it instead of 'python3'"""
        scanner = RemoteScanner(
            remote_address="my remote address",
            remote_username="my remote user",
            remote_password="my password",
            remote_port=1234,
            remote_path_to_scan="/remote/path/to/scan",
            local_path_to_scan_script=TestRemoteScanner.temp_scan_script,
            remote_path_to_scan_script="/remote/path/to/scan/script",
            remote_python_path="~/python3/bin/python3",
        )

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"d41d8cd98f00b204e9800998ecf8427e",  # md5sum - matches, skip install
                json.dumps([]).encode(),  # scanfs
            ]
        )

        scanner.scan()
        self.mock_ssh.shell.assert_called_with(
            "'~/python3/bin/python3' '/remote/path/to/scan/script' '/remote/path/to/scan'"
        )

    def test_defaults_to_python3(self):
        """When remote_python_path is empty, defaults to 'python3'"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"d41d8cd98f00b204e9800998ecf8427e",  # md5sum - matches, skip install
                json.dumps([]).encode(),  # scanfs
            ]
        )

        scanner.scan()
        self.mock_ssh.shell.assert_called_with("'python3' '/remote/path/to/scan/script' '/remote/path/to/scan'")

    def test_raises_recoverable_error_on_transient_copy_failure(self):
        """Transient SSH errors during scanfs copy are recoverable"""
        scanner = self._make_scanner()

        self.mock_ssh.shell.side_effect = self._make_shell_side_effect(
            [
                b"",  # md5sum - doesn't match, triggers install
                b"OK",  # directory check
            ]
        )
        self.mock_ssh.copy.side_effect = SshcpError("lost connection")

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertTrue(ctx.exception.recoverable)
