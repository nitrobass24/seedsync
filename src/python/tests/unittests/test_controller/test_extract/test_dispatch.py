# Copyright 2017, Inderpreet Singh, All rights reserved.

import gzip
import io
import logging
import os
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import zipfile
from typing import override
from unittest.mock import MagicMock, call, patch

import timeout_decorator

from controller.extract import (
    ExtractDispatch,
    ExtractDispatchError,
    ExtractError,
    ExtractListener,
    ExtractRequest,
    ExtractStatus,
)
from model import ModelFile


class DummyExtractListener(ExtractListener):
    @override
    def extract_completed(self, name: str, is_dir: bool, pair_id: str | None = None):
        pass

    @override
    def extract_failed(self, name: str, is_dir: bool, pair_id: str | None = None):
        pass


class TestExtractDispatch(unittest.TestCase):
    def setUp(self):
        extract_patcher = patch("controller.extract.dispatch.Extract")
        self.addCleanup(extract_patcher.stop)
        mock_extract_module = extract_patcher.start()
        self.mock_is_archive = mock_extract_module.is_archive
        self.mock_extract_archive = mock_extract_module.extract_archive

        self.out_dir_path = os.path.join("out", "dir")
        self.local_path = os.path.join("local", "path")
        self.dispatch = ExtractDispatch()

        self.listener = DummyExtractListener()
        self.listener.extract_completed = MagicMock()
        self.listener.extract_failed = MagicMock()

        logger = logging.getLogger()
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        handler.setFormatter(formatter)

        self.dispatch.start()

    def _make_req(self, model_file):
        return ExtractRequest(model_file=model_file, local_path=self.local_path, out_dir_path=self.out_dir_path)

    @timeout_decorator.timeout(2)
    def tearDown(self):
        if self.dispatch:
            self.dispatch.stop()

    def test_extract_single_raises_error_on_remote_only_file(self):
        mf = ModelFile("aaa", False)
        mf.local_size = None
        with self.assertRaises(ExtractDispatchError) as ctx:
            self.dispatch.extract(self._make_req(mf))
        self.assertTrue(str(ctx.exception).startswith("File does not exist locally"))

        mf = ModelFile("aaa", False)
        mf.local_size = 0
        with self.assertRaises(ExtractDispatchError) as ctx:
            self.dispatch.extract(self._make_req(mf))
        self.assertTrue(str(ctx.exception).startswith("File does not exist locally"))

    def test_extract_single_raises_error_on_bad_archive(self):
        self.mock_is_archive.return_value = False

        mf = ModelFile("aaa", False)
        mf.local_size = 100

        with self.assertRaises(ExtractDispatchError) as ctx:
            self.dispatch.extract(self._make_req(mf))
        self.assertTrue(str(ctx.exception).startswith("File is not an archive"))
        self.mock_is_archive.assert_called_once_with(os.path.join(self.local_path, mf.name))

    @timeout_decorator.timeout(2)
    def test_extract_single(self):
        self.mock_is_archive.return_value = True

        mf = ModelFile("aaa", False)
        mf.local_size = 100

        self.dispatch.extract(self._make_req(mf))

        while self.mock_extract_archive.call_count < 1:
            pass
        self.mock_extract_archive.assert_called_once_with(
            archive_path=os.path.join(self.local_path, "aaa"), out_dir_path=self.out_dir_path
        )

    @timeout_decorator.timeout(2)
    def test_extract_maintains_order(self):
        self.mock_is_archive.return_value = True

        mf1 = ModelFile("aaa", False)
        mf1.local_size = 100
        mf2 = ModelFile("bbb", False)
        mf2.local_size = 100
        mf3 = ModelFile("ccc", False)
        mf3.local_size = 100

        self.dispatch.extract(self._make_req(mf1))
        self.dispatch.extract(self._make_req(mf2))
        self.dispatch.extract(self._make_req(mf3))

        while self.mock_extract_archive.call_count < 3:
            pass
        self.assertEqual(3, self.mock_extract_archive.call_count)
        args_list = self.mock_extract_archive.call_args_list
        self.assertEqual(
            args_list,
            [
                call(archive_path=os.path.join(self.local_path, "aaa"), out_dir_path=self.out_dir_path),
                call(archive_path=os.path.join(self.local_path, "bbb"), out_dir_path=self.out_dir_path),
                call(archive_path=os.path.join(self.local_path, "ccc"), out_dir_path=self.out_dir_path),
            ],
        )

    @timeout_decorator.timeout(2)
    def test_extract_calls_listener_on_completed(self):
        self.mock_is_archive.return_value = True

        mf1 = ModelFile("aaa", False)
        mf1.local_size = 100

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(mf1))

        while self.mock_extract_archive.call_count < 1 or self.listener.extract_completed.call_count < 1:
            pass
        self.assertEqual(1, self.mock_extract_archive.call_count)
        self.listener.extract_completed.assert_called_once_with("aaa", False, None)
        self.listener.extract_failed.assert_not_called()

    @timeout_decorator.timeout(2)
    def test_extract_calls_listener_on_failed(self):
        self.mock_is_archive.return_value = True

        # noinspection PyUnusedLocal
        def _extract_archive(**kwargs):
            raise ExtractError()

        self.mock_extract_archive.side_effect = _extract_archive

        mf1 = ModelFile("aaa", False)
        mf1.local_size = 100

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(mf1))

        while self.mock_extract_archive.call_count < 1 or self.listener.extract_failed.call_count < 1:
            pass
        self.assertEqual(1, self.mock_extract_archive.call_count)
        self.listener.extract_completed.assert_not_called()
        self.listener.extract_failed.assert_called_once_with("aaa", False, None)

    @timeout_decorator.timeout(5)
    def test_unexpected_error_fails_the_extraction_and_not_the_worker(self):
        """Such as an out dir that can't be created. With no result, or no worker, a staging
        move would wait forever (#950)"""
        self.mock_is_archive.return_value = True
        self.mock_extract_archive.side_effect = [PermissionError("read-only"), None]
        failed, completed = threading.Event(), threading.Event()
        self.listener.extract_failed.side_effect = lambda *_: failed.set()
        self.listener.extract_completed.side_effect = lambda *_: completed.set()
        self.dispatch.add_listener(self.listener)
        for name in ("aaa", "bbb"):
            mf = ModelFile(name, False)
            mf.local_size = 100
            self.dispatch.extract(self._make_req(mf))
        self.assertTrue(failed.wait(2))
        self.assertTrue(completed.wait(2))
        self.listener.extract_failed.assert_called_once_with("aaa", False, None)
        self.listener.extract_completed.assert_called_once_with("bbb", False, None)

    @timeout_decorator.timeout(5)
    def test_extract_calls_listeners_in_correct_sequence(self):
        self.mock_is_archive.return_value = True
        self.count = 0

        # noinspection PyUnusedLocal
        def _extract_archive(**kwargs):
            # raise error for first and third extractions
            self.count += 1
            if self.count in (1, 3):
                raise ExtractError()

        self.mock_extract_archive.side_effect = _extract_archive

        mf1 = ModelFile("aaa", False)
        mf1.local_size = 100
        mf2 = ModelFile("bbb", False)
        mf2.local_size = 100
        mf3 = ModelFile("ccc", False)
        mf3.local_size = 100

        listener_calls = []

        def _completed(name, is_dir, pair_id=None):
            listener_calls.append((True, name, is_dir))

        def _failed(name, is_dir, pair_id=None):
            listener_calls.append((False, name, is_dir))

        self.listener.extract_completed.side_effect = _completed
        self.listener.extract_failed.side_effect = _failed

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(mf1))
        self.dispatch.extract(self._make_req(mf2))
        self.dispatch.extract(self._make_req(mf3))

        while (
            self.mock_extract_archive.call_count < 3
            or self.listener.extract_failed.call_count < 2
            or self.listener.extract_completed.call_count < 1
        ):
            pass
        self.assertEqual(3, self.mock_extract_archive.call_count)
        self.assertEqual([(False, "aaa", False), (True, "bbb", False), (False, "ccc", False)], listener_calls)

    @timeout_decorator.timeout(2)
    def test_extract_skips_remaining_on_shutdown(self):
        # Send two extract commands
        # Call shutdown after first one runs
        # Check that second command did not run
        self.mock_is_archive.return_value = True

        self.call_stop = False

        def _extract_archive(**kwargs):
            print(kwargs)
            self.call_stop = True
            time.sleep(0.5)  # wait a bit so shutdown is called

        self.mock_extract_archive.side_effect = _extract_archive

        mf1 = ModelFile("aaa", False)
        mf1.local_size = 100
        mf2 = ModelFile("bbb", False)
        mf2.local_size = 100

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(mf1))
        self.dispatch.extract(self._make_req(mf2))

        while not self.call_stop:
            pass
        self.dispatch.stop()

        while self.mock_extract_archive.call_count < 1 or self.listener.extract_completed.call_count < 1:
            pass
        self.assertEqual(1, self.mock_extract_archive.call_count)
        self.listener.extract_completed.assert_called_once_with("aaa", False, None)
        self.listener.extract_failed.assert_not_called()

    def test_extract_dir_raises_error_on_empty_dir(self):
        mf = ModelFile("aaa", True)

        with self.assertRaises(ExtractDispatchError) as ctx:
            self.dispatch.extract(self._make_req(mf))
        self.assertTrue(str(ctx.exception).startswith("Directory does not contain any archives"))

    def test_extract_dir_raises_error_on_no_archives(self):
        self.mock_is_archive.return_value = False

        a = ModelFile("a", True)
        a.local_size = 100
        aa = ModelFile("aa", False)
        aa.local_size = 50
        a.add_child(aa)
        ab = ModelFile("ab", False)
        ab.local_size = 50
        a.add_child(ab)

        with self.assertRaises(ExtractDispatchError) as ctx:
            self.dispatch.extract(self._make_req(a))
        self.assertTrue(str(ctx.exception).startswith("Directory does not contain any archives"))

    def test_extract_dir_raises_error_on_no_local_files(self):
        self.mock_is_archive.return_value = True

        a = ModelFile("a", True)
        a.remote_size = 100
        aa = ModelFile("aa", False)
        aa.remote_size = 50
        a.add_child(aa)
        ab = ModelFile("ab", False)
        ab.remote_size = 50
        a.add_child(ab)

        with self.assertRaises(ExtractDispatchError) as ctx:
            self.dispatch.extract(self._make_req(a))
        self.assertTrue(str(ctx.exception).startswith("Directory does not contain any archives"))

    # noinspection SpellCheckingInspection
    @timeout_decorator.timeout(2)
    def test_extract_dir(self):
        self.mock_is_archive.return_value = True
        self.actual_calls = set()

        def _extract(archive_path: str, out_dir_path: str):
            self.actual_calls.add((archive_path, out_dir_path))

        self.mock_extract_archive.side_effect = _extract

        a = ModelFile("a", True)
        a.local_size = 500
        aa = ModelFile("aa", True)
        aa.local_size = 300
        a.add_child(aa)
        aaa = ModelFile("aaa", False)
        aaa.local_size = 100
        aa.add_child(aaa)
        aab = ModelFile("aab", False)
        aab.local_size = 100
        aa.add_child(aab)
        aac = ModelFile("aac", True)
        aac.local_size = 100
        aa.add_child(aac)
        aaca = ModelFile("aaca", False)
        aaca.local_size = 100
        aac.add_child(aaca)
        ab = ModelFile("ab", True)
        ab.local_size = 100
        a.add_child(ab)
        aba = ModelFile("aba", False)
        aba.local_size = 100
        ab.add_child(aba)
        ac = ModelFile("ac", False)
        ac.local_size = 100
        a.add_child(ac)

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(a))
        while self.listener.extract_completed.call_count < 1:
            pass
        self.listener.extract_completed.assert_called_once_with("a", True, None)

        golden_calls = {
            (os.path.join(self.local_path, "a", "aa", "aaa"), os.path.join(self.out_dir_path, "a", "aa")),
            (os.path.join(self.local_path, "a", "aa", "aab"), os.path.join(self.out_dir_path, "a", "aa")),
            (
                os.path.join(self.local_path, "a", "aa", "aac", "aaca"),
                os.path.join(self.out_dir_path, "a", "aa", "aac"),
            ),
            (os.path.join(self.local_path, "a", "ab", "aba"), os.path.join(self.out_dir_path, "a", "ab")),
            (os.path.join(self.local_path, "a", "ac"), os.path.join(self.out_dir_path, "a")),
        }
        self.assertEqual(5, self.mock_extract_archive.call_count)
        self.assertEqual(golden_calls, self.actual_calls)

    # noinspection SpellCheckingInspection
    @timeout_decorator.timeout(2)
    def test_extract_dir_skips_remote_files(self):
        self.mock_is_archive.return_value = True
        self.actual_calls = set()

        def _extract(archive_path: str, out_dir_path: str):
            self.actual_calls.add((archive_path, out_dir_path))

        self.mock_extract_archive.side_effect = _extract

        a = ModelFile("a", True)
        a.local_size = 500
        aa = ModelFile("aa", True)
        aa.local_size = 300
        a.add_child(aa)
        aaa = ModelFile("aaa", False)
        aaa.local_size = 100
        aa.add_child(aaa)
        aab = ModelFile("aab", False)
        aab.remote_size = 100
        aa.add_child(aab)
        aac = ModelFile("aac", True)
        aac.local_size = 100
        aa.add_child(aac)
        aaca = ModelFile("aaca", False)
        aaca.local_size = 100
        aac.add_child(aaca)
        ab = ModelFile("ab", True)
        ab.local_size = 100
        a.add_child(ab)
        aba = ModelFile("aba", False)
        aba.local_size = 100
        ab.add_child(aba)
        ac = ModelFile("ac", False)
        ac.remote_size = 100
        a.add_child(ac)

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(a))
        while self.listener.extract_completed.call_count < 1:
            pass
        self.listener.extract_completed.assert_called_once_with("a", True, None)

        golden_calls = {
            (os.path.join(self.local_path, "a", "aa", "aaa"), os.path.join(self.out_dir_path, "a", "aa")),
            (
                os.path.join(self.local_path, "a", "aa", "aac", "aaca"),
                os.path.join(self.out_dir_path, "a", "aa", "aac"),
            ),
            (os.path.join(self.local_path, "a", "ab", "aba"), os.path.join(self.out_dir_path, "a", "ab")),
        }
        self.assertEqual(3, self.mock_extract_archive.call_count)
        self.assertEqual(golden_calls, self.actual_calls)

    # noinspection SpellCheckingInspection
    @timeout_decorator.timeout(2)
    def test_extract_dir_skips_non_archive_files(self):
        # noinspection SpellCheckingInspection
        def _is_archive(archive_path: str):
            return archive_path in (
                os.path.join(self.local_path, "a", "aa", "aaa"),
                os.path.join(self.local_path, "a", "aa", "aac", "aaca"),
                os.path.join(self.local_path, "a", "ab", "aba"),
            )

        self.mock_is_archive.side_effect = _is_archive
        self.actual_calls = set()

        def _extract(archive_path: str, out_dir_path: str):
            self.actual_calls.add((archive_path, out_dir_path))

        self.mock_extract_archive.side_effect = _extract

        a = ModelFile("a", True)
        a.local_size = 500
        aa = ModelFile("aa", True)
        aa.local_size = 300
        a.add_child(aa)
        aaa = ModelFile("aaa", False)
        aaa.local_size = 100
        aa.add_child(aaa)
        aab = ModelFile("aab", False)
        aab.local_size = 100
        aa.add_child(aab)
        aac = ModelFile("aac", True)
        aac.local_size = 100
        aa.add_child(aac)
        aaca = ModelFile("aaca", False)
        aaca.local_size = 100
        aac.add_child(aaca)
        ab = ModelFile("ab", True)
        ab.local_size = 100
        a.add_child(ab)
        aba = ModelFile("aba", False)
        aba.local_size = 100
        ab.add_child(aba)
        ac = ModelFile("ac", False)
        ac.local_size = 100
        a.add_child(ac)

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(a))
        while self.listener.extract_completed.call_count < 1:
            pass
        self.listener.extract_completed.assert_called_once_with("a", True, None)

        golden_calls = {
            (os.path.join(self.local_path, "a", "aa", "aaa"), os.path.join(self.out_dir_path, "a", "aa")),
            (
                os.path.join(self.local_path, "a", "aa", "aac", "aaca"),
                os.path.join(self.out_dir_path, "a", "aa", "aac"),
            ),
            (os.path.join(self.local_path, "a", "ab", "aba"), os.path.join(self.out_dir_path, "a", "ab")),
        }
        self.assertEqual(3, self.mock_extract_archive.call_count)
        self.assertEqual(golden_calls, self.actual_calls)

    # noinspection SpellCheckingInspection
    @timeout_decorator.timeout(2)
    def test_extract_dir_does_not_extract_split_rar_files(self):
        self.mock_is_archive.return_value = True
        self.actual_calls = set()

        def _extract(archive_path: str, out_dir_path: str):
            self.actual_calls.add((archive_path, out_dir_path))

        self.mock_extract_archive.side_effect = _extract

        a = ModelFile("a", True)
        a.local_size = 80
        aa = ModelFile("aa.rar", False)
        aa.local_size = 10
        a.add_child(aa)
        aa0 = ModelFile("aa.r00", False)
        aa0.local_size = 10
        a.add_child(aa0)
        aa1 = ModelFile("aa.r01", False)
        aa1.local_size = 10
        a.add_child(aa1)
        aa2 = ModelFile("aa.r02", False)
        aa2.local_size = 10
        a.add_child(aa2)
        aa15 = ModelFile("aa.r15", False)
        aa15.local_size = 10
        a.add_child(aa15)
        ab = ModelFile("ab.rar", False)
        ab.local_size = 10
        a.add_child(ab)
        ab0 = ModelFile("ab.r000", False)
        ab0.local_size = 10
        a.add_child(ab0)
        ab1 = ModelFile("ab.r001", False)
        ab1.local_size = 10
        a.add_child(ab1)
        ac = ModelFile("ac", True)
        ac.local_size = 20
        a.add_child(ac)
        aca = ModelFile("aca", True)
        aca.local_size = 20
        ac.add_child(aca)
        acaa = ModelFile("acaa.rar", False)
        acaa.local_size = 10
        aca.add_child(acaa)
        acaa0 = ModelFile("acaa.r00", False)
        acaa0.local_size = 10
        aca.add_child(acaa0)

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(a))
        while self.listener.extract_completed.call_count < 1:
            pass
        self.listener.extract_completed.assert_called_once_with("a", True, None)

        golden_calls = {
            (os.path.join(self.local_path, "a", "aa.rar"), os.path.join(self.out_dir_path, "a")),
            (os.path.join(self.local_path, "a", "ab.rar"), os.path.join(self.out_dir_path, "a")),
            (
                os.path.join(self.local_path, "a", "ac", "aca", "acaa.rar"),
                os.path.join(self.out_dir_path, "a", "ac", "aca"),
            ),
        }
        self.assertEqual(3, self.mock_extract_archive.call_count)
        self.assertEqual(golden_calls, self.actual_calls)

    @timeout_decorator.timeout(2)
    def test_extract_dir_exits_command_early_on_shutdown(self):
        # Send extract dir command with two archives
        # Call shutdown after first extract but before second
        # Verify second extract is not called
        self.mock_is_archive.return_value = True

        self.call_stop = False

        def _extract_archive(**kwargs):
            print(kwargs)
            self.call_stop = True
            time.sleep(0.5)  # wait a bit so shutdown is called

        self.mock_extract_archive.side_effect = _extract_archive

        a = ModelFile("a", True)
        a.local_size = 200
        aa = ModelFile("aa", False)
        aa.local_size = 100
        a.add_child(aa)
        ab = ModelFile("ab", False)
        ab.local_size = 100
        a.add_child(ab)

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(a))

        while not self.call_stop:
            pass
        self.dispatch.stop()

        while self.mock_extract_archive.call_count < 1 or self.listener.extract_failed.call_count < 1:
            pass
        self.listener.extract_completed.assert_not_called()
        self.listener.extract_failed.assert_called_once_with("a", True, None)
        self.assertEqual(1, self.mock_extract_archive.call_count)

    @timeout_decorator.timeout(2)
    def test_status(self):
        self.mock_is_archive.return_value = True
        self.send_count = 0
        self.rx_count = 0

        # noinspection PyUnusedLocal
        def _extract(**kwargs):
            # barrier implementation
            while self.send_count <= self.rx_count:
                pass
            self.rx_count += 1

        self.mock_extract_archive.side_effect = _extract

        a = ModelFile("a", True)
        a.local_size = 200
        aa = ModelFile("aa", False)
        aa.local_size = 100
        a.add_child(aa)
        ab = ModelFile("ab", False)
        ab.local_size = 100
        a.add_child(ab)
        b = ModelFile("b", True)
        b.local_size = 100
        ba = ModelFile("ba", False)
        ba.local_size = 100
        b.add_child(ba)
        c = ModelFile("c", False)
        c.local_size = 100

        # Initial status should be empty
        status = self.dispatch.status()
        self.assertEqual(0, len(status))

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(a))
        self.dispatch.extract(self._make_req(b))
        self.dispatch.extract(self._make_req(c))

        status = self.dispatch.status()
        self.assertEqual(3, len(status))
        self.assertEqual("a", status[0].name)
        self.assertEqual(True, status[0].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[0].state)
        self.assertEqual("b", status[1].name)
        self.assertEqual(True, status[1].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[1].state)
        self.assertEqual("c", status[2].name)
        self.assertEqual(False, status[2].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[2].state)

        # Wait for first dir to start extracting
        self.send_count = 1
        while self.rx_count < self.send_count:
            pass

        status = self.dispatch.status()
        self.assertEqual(3, len(status))
        self.assertEqual("a", status[0].name)
        self.assertEqual(True, status[0].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[0].state)
        self.assertEqual("b", status[1].name)
        self.assertEqual(True, status[1].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[1].state)
        self.assertEqual("c", status[2].name)
        self.assertEqual(False, status[2].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[2].state)

        # After first directory finishes
        self.send_count = 2
        while self.listener.extract_completed.call_count < 1:
            pass
        self.listener.extract_completed.assert_called_with("a", True, None)

        status = self.dispatch.status()
        self.assertEqual(2, len(status))
        self.assertEqual("b", status[0].name)
        self.assertEqual(True, status[0].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[0].state)
        self.assertEqual("c", status[1].name)
        self.assertEqual(False, status[1].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[1].state)

        # After second directory finishes
        self.send_count = 3
        while self.listener.extract_completed.call_count < 2:
            pass
        self.listener.extract_completed.assert_called_with("b", True, None)

        status = self.dispatch.status()
        self.assertEqual(1, len(status))
        self.assertEqual("c", status[0].name)
        self.assertEqual(False, status[0].is_dir)
        self.assertEqual(ExtractStatus.State.EXTRACTING, status[0].state)

        # After third/last file finishes
        self.send_count = 4
        while self.listener.extract_completed.call_count < 3:
            pass
        self.listener.extract_completed.assert_called_with("c", False, None)

        status = self.dispatch.status()
        self.assertEqual(0, len(status))

    @timeout_decorator.timeout(2)
    def test_extract_ignores_duplicate_calls(self):
        # Send two extract commands to same file
        # Expect that only one extract operation is performed
        self.mock_is_archive.return_value = True

        self.barrier = False

        def _extract_archive(**kwargs):
            print(kwargs)
            while not self.barrier:
                pass

        self.mock_extract_archive.side_effect = _extract_archive

        a = ModelFile("a", False)
        a.local_size = 200

        self.dispatch.add_listener(self.listener)
        self.dispatch.extract(self._make_req(a))
        self.dispatch.extract(self._make_req(a))

        time.sleep(0.1)
        self.barrier = True

        time.sleep(0.1)

        while self.mock_extract_archive.call_count < 1 or self.listener.extract_completed.call_count < 1:
            pass
        time.sleep(0.1)
        self.listener.extract_completed.assert_called_once_with("a", False, None)
        self.listener.extract_failed.assert_not_called()
        self.assertEqual(1, self.mock_extract_archive.call_count)


class TestExtractDispatchUnexpectedError(unittest.TestCase):
    """An error other than ExtractError fails its own extraction only (#992). Only 7z is faked."""

    @override
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.local_path = folder.name
        self.out_dir_path = os.path.join(self.local_path, "out")
        for name in ("bad.zip", "good.zip"):
            with zipfile.ZipFile(os.path.join(self.local_path, name), "w") as archive:
                archive.writestr("x", "x")
        with gzip.open(os.path.join(self.local_path, "bad.gz"), "wb") as archive:
            archive.write(b"x")
        # A file where a folder is needed: OSErrors that root gets as well
        self.not_a_folder = os.path.join(self.local_path, "file")
        with open(self.not_a_folder, "w"):
            pass

        seven_zip_patcher = patch("controller.extract.extract.subprocess.run", side_effect=self._seven_zip)
        self.addCleanup(seven_zip_patcher.stop)
        self.seven_zip = seven_zip_patcher.start()

        self.results: list[tuple[str, str]] = []
        self.good_done = threading.Event()
        listener = DummyExtractListener()
        listener.extract_completed = lambda name, *_: self._record("completed", name)
        listener.extract_failed = lambda name, *_: self._record("failed", name)
        self.dispatch = ExtractDispatch()
        self.dispatch.add_listener(listener)
        self.addCleanup(self.dispatch.stop)

    def _record(self, result: str, name: str):
        self.results.append((result, name))
        if name == "good.zip":
            self.good_done.set()

    @staticmethod
    def _seven_zip(args: list[str], **_):
        out_dir_path = next(arg[2:] for arg in args if arg.startswith("-o"))
        with open(os.path.join(out_dir_path, "x"), "w"):
            pass
        return subprocess.CompletedProcess(args, 0, "", "")

    def _extract(self, name: str, out_dir_path: str):
        file = ModelFile(name, False)
        file.local_size = 100
        self.dispatch.extract(ExtractRequest(file, self.local_path, out_dir_path))

    def _assert_only_bad_fails(self, bad: str, error: str, out_dir_path: str | None = None):
        self._extract(bad, out_dir_path or self.out_dir_path)
        self._extract("good.zip", self.out_dir_path)
        with self.assertLogs(self.dispatch.logger, logging.DEBUG) as logs:
            self.dispatch.start()
            self.good_done.wait(3)
        self.assertEqual([("failed", bad), ("completed", "good.zip")], self.results)
        self.assertEqual([], self.dispatch.status())
        self.assertIn(error, "\n".join(logs.output))

    @timeout_decorator.timeout(10)
    def test_output_folder_cannot_be_created(self):
        self._assert_only_bad_fails("bad.zip", "NotADirectoryError", os.path.join(self.not_a_folder, "out"))

    @timeout_decorator.timeout(10)
    def test_temporary_folder_cannot_be_created(self):
        self._assert_only_bad_fails("bad.gz", "NotADirectoryError", self.not_a_folder)

    @timeout_decorator.timeout(10)
    def test_7z_cannot_be_run(self):
        def _run(args: list[str], **kwargs):
            if args[-1].endswith("bad.zip"):
                raise PermissionError("7z not executable")
            return self._seven_zip(args, **kwargs)

        self.seven_zip.side_effect = _run
        self._assert_only_bad_fails("bad.zip", "7z not executable")

    @timeout_decorator.timeout(10)
    def test_disk_full_while_moving_into_place(self):
        with patch("shutil.move", side_effect=OSError("No space left on device")):
            self._assert_only_bad_fails("bad.gz", "No space left on device")

    @timeout_decorator.timeout(10)
    def test_extracted_symlink_cannot_be_removed(self):
        bad_out = os.path.join(self.local_path, "bad_out")
        os.mkdir(bad_out)
        os.symlink("nowhere", os.path.join(bad_out, "link"))
        with patch("controller.extract.extract.os.remove", side_effect=PermissionError("read-only")):
            self._assert_only_bad_fails("bad.zip", "read-only", bad_out)

    @timeout_decorator.timeout(10)
    def test_damaged_tar_in_a_folder_is_skipped_like_any_unreadable_tar(self):
        folder = ModelFile("Show", True)
        os.mkdir(os.path.join(self.local_path, "Show"))
        # tarfile raises a plain ValueError for this one, and a TarError for the other
        odd = tarfile.TarInfo("x")
        odd.pax_headers = {"GNU.sparse.map": "not,numbers"}
        with tarfile.open(os.path.join(self.local_path, "Show", "odd.tar"), "w", format=tarfile.PAX_FORMAT) as archive:
            archive.addfile(odd, io.BytesIO())
        with open(os.path.join(self.local_path, "Show", "junk.tar"), "wb") as junk:
            junk.write(b"junk" * 300)
        os.rename(os.path.join(self.local_path, "good.zip"), os.path.join(self.local_path, "Show", "good.zip"))
        for name in ("odd.tar", "junk.tar", "good.zip"):
            child = ModelFile(name, False)
            child.local_size = 100
            folder.add_child(child)

        done = threading.Event()
        with patch.object(self, "_record", side_effect=lambda *result: (self.results.append(result), done.set())):
            self.dispatch.extract(ExtractRequest(folder, self.local_path, self.out_dir_path))
            self.dispatch.start()
            self.assertTrue(done.wait(3))
        self.assertEqual([("completed", "Show")], self.results)
        self.assertTrue(os.path.isfile(os.path.join(self.out_dir_path, "Show", "x")))
        self.assertEqual(1, self.seven_zip.call_count)
