# Copyright 2017, Inderpreet Singh, All rights reserved.

import errno
import logging
import os
import tempfile
import unittest
from unittest.mock import patch

from common import Constants, Localization
from controller.scan.local_scanner import LocalScanner
from controller.scan.scanner_process import ScannerError
from system import SystemFile, SystemScannerError


class TestLocalScanner(unittest.TestCase):
    """Tests for LocalScanner."""

    def _assert_recoverable(self, path: str):
        """The scan fails as one ScannerProcess retries, and logs which path it was."""
        scanner = LocalScanner(path)
        with self.assertLogs("LocalScanner", level="WARNING") as log_ctx, self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertTrue(ctx.exception.recoverable)
        self.assertEqual(Localization.Error.LOCAL_SERVER_SCAN, str(ctx.exception))
        self.assertTrue(any(path in msg for msg in log_ctx.output))

    def test_missing_folder_is_a_failed_scan(self):
        """Not an empty one: the folder may be an unmounted disk (#916)"""
        with tempfile.TemporaryDirectory() as root:
            self._assert_recoverable(os.path.join(root, "unmounted"))

    def test_unreadable_folder_is_a_failed_scan(self):
        """At any depth; a raw PermissionError would end the scanner process (#922)"""
        if os.geteuid() == 0:
            self.skipTest("root can read it anyway")
        with tempfile.TemporaryDirectory() as root:
            unreadable = os.path.join(root, "sub")
            os.mkdir(unreadable, 0o000)
            self.addCleanup(lambda: os.path.exists(unreadable) and os.chmod(unreadable, 0o755))
            for path in (unreadable, root):
                with self.subTest(path=path):
                    self._assert_recoverable(path)
            os.chmod(unreadable, 0o755)

    def test_io_error_is_a_failed_scan(self):
        """Such as from a network mount that went stale (#922)"""
        with (
            tempfile.TemporaryDirectory() as root,
            patch("system.scanner.os.scandir", side_effect=OSError(errno.ESTALE, "Stale file handle", root)),
        ):
            self._assert_recoverable(root)

    @patch("controller.scan.local_scanner.SystemScanner")
    def test_successful_scan_returns_results(self, mock_scanner_cls):
        """Successful scan returns SystemScanner results."""
        mock_scanner = mock_scanner_cls.return_value
        files = [SystemFile("a", 10, False), SystemFile("b", 20, True)]
        mock_scanner.scan.return_value = files

        scanner = LocalScanner("/exists")
        result = scanner.scan()

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].name, "a")
        self.assertEqual(result[1].name, "b")

    @patch("controller.scan.local_scanner.SystemScanner")
    def test_scanner_error_raises_localized_recoverable(self, mock_scanner_cls):
        """SystemScannerError raises a recoverable ScannerError: an unreadable
        local path (e.g. a mount that went away) should not stop the controller."""
        mock_scanner = mock_scanner_cls.return_value
        mock_scanner.scan.side_effect = SystemScannerError("disk failure")

        scanner = LocalScanner("/exists")

        with self.assertRaises(ScannerError) as ctx:
            scanner.scan()
        self.assertTrue(ctx.exception.recoverable)

    @patch("controller.scan.local_scanner.SystemScanner")
    def test_set_base_logger(self, mock_scanner_cls):
        """set_base_logger creates a child logger."""
        scanner = LocalScanner("/local")
        parent_logger = logging.getLogger("parent")
        scanner.set_base_logger(parent_logger)
        self.assertEqual(scanner.logger.name, "parent.LocalScanner")

    @patch("controller.scan.local_scanner.SystemScanner")
    def test_temp_file_suffix_always_set(self, mock_scanner_cls):
        """The lftp temp suffix is always set: use_temp_file can be switched on
        live after the scanner is built, and old temp files can outlive it."""
        mock_scanner = mock_scanner_cls.return_value
        LocalScanner("/local")
        mock_scanner.set_lftp_temp_suffix.assert_called_once_with(Constants.LFTP_TEMP_FILE_SUFFIX)
