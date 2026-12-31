# Copyright 2017, Inderpreet Singh, All rights reserved.

import errno
import itertools
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from typing import override
from unittest.mock import patch

import timeout_decorator

from controller.scan import ScannerError, ScannerProcess
from controller.scan.active_scanner import ActiveScanner
from system import SystemFile, SystemScannerError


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
    """What can't be read fails the scan, never the scanner process and so the app (#981)"""

    @override
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.sub = os.path.join(self.root, "Show", "sub")
        os.makedirs(self.sub)
        os.mkdir(os.path.join(self.root, "Good"))
        self.scanner = ActiveScanner(self.root, initial_files=["Good", "Show"])
        self.addCleanup(self.scanner.close)

    def make_unreadable(self):
        if os.geteuid() == 0:
            self.skipTest("root can read it anyway")
        os.chmod(self.sub, 0)
        self.addCleanup(os.chmod, self.sub, 0o755)

    def assert_scan_fails(self, *reasons):
        with self.assertRaises(ScannerError) as ctx:
            self.scanner.scan()
        self.assertTrue(ctx.exception.recoverable)
        for reason in ("'Show'", *reasons):
            self.assertIn(reason, str(ctx.exception))

    def test_scan_fails_until_the_folder_can_be_read(self):
        self.make_unreadable()
        self.assert_scan_fails("Permission denied", self.sub)
        os.chmod(self.sub, 0o755)
        self.assertEqual(["Good", "Show"], [file.name for file in self.scanner.scan()])

    def test_other_os_error_fails_the_scan(self):
        real = os.scandir

        def stale(path):
            if path == self.sub:
                raise OSError(errno.ESTALE, "Stale file handle")
            return real(path)

        with patch("system.scanner.os.scandir", stale):
            self.assert_scan_fails("Stale file handle")

    def test_missing_root_fails_the_scan_only_if_it_may_be_there(self):
        real = os.stat
        cases = {
            True: (errno.EACCES, errno.EPERM, errno.EIO, errno.ESTALE),
            False: (errno.EINVAL, errno.EILSEQ, errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.ENAMETOOLONG),
        }
        scanner = ActiveScanner(self.root, ".lftp", ["Good", "Movie"])
        self.addCleanup(scanner.close)
        for fails, codes in cases.items():
            for code, name in itertools.product(codes, ("Movie", "Movie.lftp")):
                with self.subTest(code=errno.errorcode[code], name=name):

                    def stat(path, *args, code=code, name=name, **kwargs):
                        if path == os.path.join(self.root, name):
                            raise OSError(code, os.strerror(code), path)
                        return real(path, *args, **kwargs)

                    with patch("os.stat", stat), patch("os.path.exists", lambda path: not path.endswith("Movie")):
                        if fails:
                            with self.assertRaisesRegex(ScannerError, "'Movie'") as ctx:
                                scanner.scan()
                            self.assertTrue(ctx.exception.recoverable)
                        else:
                            self.assertEqual(["Good"], [file.name for file in scanner.scan()])

    def test_name_no_file_can_have_is_missing(self):
        scanner = ActiveScanner(self.root, ".lftp", ["a\0b", "Good"])
        self.addCleanup(scanner.close)
        self.assertEqual(["Good"], [file.name for file in scanner.scan()])

    @timeout_decorator.timeout(10)
    def test_links_back_to_their_own_folder_fail_the_scan_at_once(self):
        for name in ("loop1", "loop2"):
            os.symlink(".", os.path.join(self.root, "Show", name))
        self.assert_scan_fails()

    @timeout_decorator.timeout(30)
    def test_real_scanner_process_survives(self):
        self.make_unreadable()
        process = ScannerProcess(self.scanner, interval_in_ms=1)
        self.addCleanup(process.close_queues)
        process.start()
        self.addCleanup(process.join, 5)
        self.addCleanup(process.terminate)
        self.assertTrue(self._next_result(process).failed)
        os.chmod(self.sub, 0o755)
        while (result := self._next_result(process)).failed:
            pass
        self.assertEqual(["Good", "Show"], [file.name for file in result.files])

    @staticmethod
    def _next_result(process):
        while True:
            process.propagate_exception()
            result = process.pop_latest_result()
            if result is not None:
                return result
            threading.Event().wait(0.01)
