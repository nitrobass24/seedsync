# Copyright 2017, Inderpreet Singh, All rights reserved.

import errno
import logging
import os
import sys
import tempfile
import time
import unittest
from typing import override
from unittest.mock import patch

from controller.scan import ScannerError, ScannerProcess
from controller.scan.active_scanner import ActiveScanner
from system import SystemFile, SystemScannerError
from tests.unittests.test_controller.test_scan.test_scanner_process import pop_result


class TestActiveScanner(unittest.TestCase):
    """Tests for ActiveScanner."""

    def setUp(self):
        logger = logging.getLogger("test_active_scanner")
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        logger.setLevel(logging.DEBUG)

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_empty_active_files_returns_empty(self, mock_scanner_cls):
        """With no active files set, scan returns empty."""
        scanner = ActiveScanner("/local")
        self.addCleanup(scanner.close)
        result = scanner.scan()
        self.assertEqual(result, [])

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_initial_files_are_scanned_by_the_first_scan(self, mock_scanner_cls):
        """No queue delivery to wait on: they're set before the scan process starts."""
        mock_scanner_cls.return_value.scan_single.side_effect = lambda name: SystemFile(name, 1, False)

        scanner = ActiveScanner("/local", initial_files=["Show"])
        self.addCleanup(scanner.close)

        self.assertEqual(["Show"], [f.name for f in scanner.scan()])

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_scan_returns_files_after_set_active(self, mock_scanner_cls):
        """After set_active_files, scan returns SystemFile objects for those files."""
        mock_scanner = mock_scanner_cls.return_value
        file_a = SystemFile("fileA", 100, False)
        file_b = SystemFile("fileB", 200, True)
        mock_scanner.scan_single.side_effect = [file_a, file_b]

        scanner = ActiveScanner("/local")
        self.addCleanup(scanner.close)
        scanner.set_active_files(["fileA", "fileB"])
        # multiprocessing.Queue.put() uses a background thread; brief pause
        # ensures the data is available for the non-blocking get() in scan()
        time.sleep(0.05)
        result = scanner.scan()

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].name, "fileA")
        self.assertEqual(result[1].name, "fileB")

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_latest_list_wins_when_multiple_set_before_scan(self, mock_scanner_cls):
        """Multiple set_active_files before scan: latest list wins (queue draining)."""
        mock_scanner = mock_scanner_cls.return_value
        file_c = SystemFile("fileC", 300, False)
        mock_scanner.scan_single.return_value = file_c

        scanner = ActiveScanner("/local")
        self.addCleanup(scanner.close)
        scanner.set_active_files(["fileA", "fileB"])
        scanner.set_active_files(["fileC"])
        time.sleep(0.05)
        result = scanner.scan()

        # Only the latest list should be used
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].name, "fileC")

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_missing_file_logged_at_debug(self, mock_scanner_cls):
        """Missing file during download logged at DEBUG, not ERROR."""
        mock_scanner = mock_scanner_cls.return_value
        mock_scanner.scan_single.side_effect = SystemScannerError("file does not exist: /local/missing")

        scanner = ActiveScanner("/local")
        self.addCleanup(scanner.close)
        scanner.set_active_files(["missing"])
        time.sleep(0.05)

        with self.assertLogs("ActiveScanner", level="DEBUG") as log_ctx:
            result = scanner.scan()

        self.assertEqual(result, [])
        # Enforce the DEBUG level explicitly — assertLogs(level="DEBUG") only
        # captures records >= DEBUG, so a higher-level log would also satisfy
        # a plain message-text check. log_ctx.output entries are formatted
        # "LEVEL:logger:message", so the DEBUG: prefix pins the level.
        self.assertTrue(any(o.startswith("DEBUG:ActiveScanner:") and "does not exist" in o for o in log_ctx.output))

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_unexpected_error_logged_at_warning(self, mock_scanner_cls):
        """Unexpected SystemScannerError logged at WARNING."""
        mock_scanner = mock_scanner_cls.return_value
        mock_scanner.scan_single.side_effect = SystemScannerError("permission denied")

        scanner = ActiveScanner("/local")
        self.addCleanup(scanner.close)
        scanner.set_active_files(["restricted"])
        time.sleep(0.05)

        with self.assertLogs("ActiveScanner", level="WARNING") as log_ctx:
            result = scanner.scan()

        self.assertEqual(result, [])
        # Pin the level explicitly via the "WARNING:ActiveScanner:" prefix —
        # mirrors the DEBUG-level check in test_missing_file_logged_at_debug.
        self.assertTrue(
            any(o.startswith("WARNING:ActiveScanner:") and "Unexpected scan error" in o for o in log_ctx.output)
        )

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_set_base_logger(self, mock_scanner_cls):
        """set_base_logger creates a child logger."""
        scanner = ActiveScanner("/local")
        self.addCleanup(scanner.close)
        parent_logger = logging.getLogger("parent")
        scanner.set_base_logger(parent_logger)
        self.assertEqual(scanner.logger.name, "parent.ActiveScanner")

    @patch("controller.scan.active_scanner.SystemScanner")
    def test_lftp_temp_suffix_forwarded(self, mock_scanner_cls):
        """lftp_temp_suffix is forwarded to SystemScanner."""
        mock_scanner = mock_scanner_cls.return_value
        scanner = ActiveScanner("/local", lftp_temp_suffix=".partial")
        self.addCleanup(scanner.close)
        mock_scanner.set_lftp_temp_suffix.assert_called_once_with(".partial")


class TestUnreadableFolder(unittest.TestCase):
    """What can't be read is listed as last seen, and stops neither the scan nor the app (#981)"""

    @override
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.sub = os.path.join(self.root, "Show", "sub")
        self.write("Show/top", 1)
        self.write("Show/sub/ep", 2)
        self.write("Good/f", 3)
        self.scanner = ActiveScanner(self.root, initial_files=["Show", "Good"])
        self.addCleanup(self.scanner.close)

    def write(self, path, size):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write("x" * size)

    def chmod(self, path, mode):
        if os.geteuid() == 0:
            self.skipTest("root can read it anyway")
        os.chmod(path, mode)
        self.addCleanup(os.chmod, path, 0o755)

    @staticmethod
    def sizes(files):
        """Path -> size of every file listed, and of every folder listed as empty"""
        found = {}
        for file in files:
            children = TestUnreadableFolder.sizes(file.children)
            found.update({f"{file.name}/{path}": size for path, size in children.items()} or {file.name: file.size})
        return found

    def test_never_read_folder_is_empty_and_the_other_root_is_returned(self):
        self.chmod(self.sub, 0)
        self.assertEqual({"Show/top": 1, "Show/sub": 0, "Good/f": 3}, self.sizes(self.scanner.scan()))

    def test_folder_keeps_its_last_listing_until_it_can_be_read(self):
        for mode in (0o000, 0o444):  # can't be listed; its files can't be examined
            with self.subTest(mode=oct(mode)):
                self.write("Show/top", 1)
                self.write("Show/sub/ep", 2)
                self.scanner.scan()
                self.write("Show/top", 5)
                self.write("Show/sub/ep", 6)
                self.chmod(self.sub, mode)
                for _ in range(2):
                    self.assertEqual({"Show/top": 5, "Show/sub/ep": 2, "Good/f": 3}, self.sizes(self.scanner.scan()))
                os.chmod(self.sub, 0o755)
                self.assertEqual({"Show/top": 5, "Show/sub/ep": 6, "Good/f": 3}, self.sizes(self.scanner.scan()))

    def test_unreadable_folder_that_was_deleted_is_forgotten(self):
        self.scanner.scan()
        os.remove(os.path.join(self.sub, "ep"))
        os.rmdir(self.sub)
        self.scanner.scan()
        os.mkdir(self.sub)
        self.chmod(self.sub, 0)
        self.assertEqual({"Show/top": 1, "Show/sub": 0, "Good/f": 3}, self.sizes(self.scanner.scan()))

    def test_warns_once_each_time_it_becomes_unreadable(self):
        for _ in range(2):
            self.chmod(self.sub, 0)
            with self.assertLogs("ActiveScanner", level="WARNING") as logs:
                for _ in range(3):
                    self.scanner.scan()
            self.assertEqual(1, len(logs.records))
            self.assertIn(self.sub, logs.output[0])
            os.chmod(self.sub, 0o755)
            with self.assertNoLogs("ActiveScanner", level="WARNING"):
                self.scanner.scan()

    def test_other_os_error_does_not_leave_the_scan(self):
        before = self.scanner.scan()
        with patch("system.scanner.os.scandir", side_effect=OSError(errno.ESTALE, "Stale file handle")):
            self.assertEqual(self.sizes(before), self.sizes(self.scanner.scan()))

    def test_root_that_cannot_be_examined_keeps_its_last_listing(self):
        """The folder they are all in lost its x bit; that is not the same as them being gone"""
        before = self.sizes(self.scanner.scan())
        self.chmod(self.root, 0o600)
        self.assertEqual(before, self.sizes(self.scanner.scan()))

    def test_never_seen_root_that_cannot_be_examined_fails_the_scan(self):
        self.chmod(self.root, 0o600)
        with self.assertRaises(ScannerError) as ctx:
            self.scanner.scan()
        self.assertTrue(ctx.exception.recoverable)

    def test_never_seen_nested_name_that_cannot_be_examined_is_left_out(self):
        scanner = ActiveScanner(self.root, initial_files=["Show/sub/ep", "Good"])
        self.addCleanup(scanner.close)
        self.chmod(self.sub, 0)
        self.assertEqual({"Good/f": 3}, self.sizes(scanner.scan()))

    def test_name_too_long_to_exist_does_not_exist(self):
        scanner = ActiveScanner(self.root, initial_files=["x" * 300, "Good"])
        self.addCleanup(scanner.close)
        self.assertEqual({"Good/f": 3}, self.sizes(scanner.scan()))

    def test_real_scanner_process_survives(self):
        self.chmod(self.sub, 0)
        process = ScannerProcess(self.scanner, interval_in_ms=1)
        self.addCleanup(process.close_queues)
        process.start()
        self.addCleanup(process.join, 5)
        self.addCleanup(process.terminate)
        for _ in range(2):
            result = pop_result(process)
            process.propagate_exception()
            self.assertIsNotNone(result)
            self.assertEqual({"Show/top": 1, "Show/sub": 0, "Good/f": 3}, self.sizes(result.files))
        self.assertTrue(process.is_alive())
