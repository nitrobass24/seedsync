"""A download in one pair replaces a file that another pair with the same local folder has
checked (#966), through the real controller, pipeline, model and auto queue. Only the
processes, lftp and the scan results are faked."""

import os
import tempfile
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from controller import AutoQueue, AutoQueuePersist
from controller.controller import Controller
from controller.controller_persist import ControllerPersist
from controller.extract import ExtractCompletedResult
from controller.persist_keys import persist_key
from controller.scan.scanner_process import ScannerResult
from controller.validate import ValidateCompletedResult
from lftp import LftpJobStatus
from model import ModelFile
from system import SystemFile
from tests.unittests.test_controller.test_disabled_pair_records import A, Action, B, ControllerHarness

S = ModelFile.State
RUNNING = LftpJobStatus.State.RUNNING


class TestSharedFolderChecks(ControllerHarness):
    @override
    def setUp(self):
        super().setUp()
        for name in ("DeleteLocalProcess", "DeleteRemoteProcess", "MoveProcess"):
            patcher = patch(f"controller.command_pipeline.{name}")
            process = patcher.start()
            self.addCleanup(patcher.stop)
            process.return_value.is_alive.return_value = False
            process.return_value.pop_failed.return_value = []
            setattr(self, name, process)
        self.context.config.autoqueue.auto_delete_remote = True
        self.context.config.validate.enabled = self.context.config.validate.auto_validate = True
        self.share("/local/shared", "/local/./shared/")
        for pair in self.pairs.pairs:
            pair.auto_queue = False
            self.pairs.update_pair(pair)
        self.persist = ControllerPersist()
        self.name = "file"
        self.staged = None  # size of A's copy in staging
        self.local = 20  # an older version, larger than the 10 on the server, so B's remote delete is held

    def share(self, *paths):
        for pair_id, path in zip((A, B), paths, strict=True):
            pair = self.pairs.get_pair(pair_id)
            pair.local_path, pair.remote_path = path, f"/remote/{pair_id}"
            self.pairs.update_pair(pair)

    def start(self, *records):
        for record in ("downloaded", *records):
            self.persist.all_sets()[record].add(persist_key(B, self.name))
        self.controller = Controller(self.context, self.persist)
        self.pipeline = self.controller._Controller__pipeline
        self.a, self.b = self.controller._Controller__pair_contexts
        for pc in (self.a, self.b):
            pc.lftp = MagicMock()
            pc.lftp.status.return_value = []
        self.validate = self.pipeline._validate_process.worker
        self.extract = self.pipeline._extract_process.worker
        self.auto_queue = AutoQueue(self.context, AutoQueuePersist(), self.controller)
        self.controller.start()
        self.cycle()
        if self.pipeline.pending_validation_keys:
            self.cycle(passed=A)  # A can't queue the file while its own check runs
        self.assertEqual([], self.deleting_pairs())

    def cycle(self, passed=None, extracted=None):
        now = datetime.now()
        local = [] if self.local is None else [SystemFile(self.name, self.local)]
        for pc in (self.a, self.b):
            for process, files in (
                (pc.remote_scan_process, [SystemFile(self.name, 10)]),
                (pc.local_scan_process, local),
                (pc.active_scan_process, [SystemFile(self.name, self.staged)] if pc is self.a and self.staged else []),
            ):
                process.pop_latest_result.return_value = ScannerResult(now, files)
        self.validate.pop_completed.return_value = (
            [ValidateCompletedResult(now, self.name, False, pair_id=passed)] if passed else []
        )
        self.extract.pop_completed.return_value = (
            [ExtractCompletedResult(now, self.name, False, pair_id=extracted)] if extracted else []
        )
        self.controller.process()
        self.auto_queue.process()

    def send(self, action, pair_id=A):
        command, callback = Controller.Command(action, self.name, pair_id=pair_id), MagicMock()
        command.add_callback(callback)
        self.controller.queue_command(command)
        self.cycle()
        callback.on_success.assert_called_once_with()

    def job(self, state=None):
        kind = LftpJobStatus.Type.PGET
        self.a.lftp.status.return_value = [LftpJobStatus(1, kind, state, self.name, "")] if state else []

    def deleting_pairs(self):
        """The pair of each remote delete started"""
        pairs = {pair.remote_path: pair.id for pair in self.pairs.pairs}
        return [pairs[call.kwargs["remote_path"]] for call in self.DeleteRemoteProcess.call_args_list]

    @staticmethod
    def requests(worker_method):
        """How many were sent to the worker for B"""
        return sum(call.args[0].pair_id == B for call in worker_method.call_args_list)

    def state(self):
        return self.controller._Controller__registry.get_file(self.name, pair_id=B).state

    def has_record(self, record):
        return persist_key(B, self.name) in self.persist.all_sets()[record]

    def assert_deleted_only_after_a_new_check(self):
        """A has its new copy; run on until B's turn to be checked, then pass it."""
        self.local = 10
        for passed in (None, None, A, None, None):
            self.cycle(passed=passed)
        self.assertNotIn(B, self.deleting_pairs(), "deleted unchecked")
        self.assertFalse(self.has_record("validated"))
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual(1, self.requests(self.validate.validate))
        self.cycle(passed=B)
        self.cycle()
        self.assertEqual(S.VALIDATED, self.state())
        self.assertIn(B, self.deleting_pairs())

    def test_queued_again_in_the_other_pair(self):
        for seen_running in (True, False):  # a quick job ends between two status calls
            with self.subTest(seen_running=seen_running):
                self.doCleanups()
                self.setUp()
                self.start("validated")
                self.assertEqual(S.VALIDATED, self.state())
                if seen_running:
                    self.job(RUNNING)
                self.send(Action.QUEUE)
                self.job()
                self.assert_deleted_only_after_a_new_check()

    def test_deleted_outside_the_app_then_downloaded_in_the_other_pair(self):
        self.local = None
        self.start("validated")
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.job()
        self.assert_deleted_only_after_a_new_check()

    def test_delete_local_then_downloaded_in_the_other_pair(self):
        self.start("validated")
        self.send(Action.DELETE_LOCAL)
        self.local = None
        self.cycle()
        self.cycle()
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.job()
        self.assert_deleted_only_after_a_new_check()

    def test_extracted_record_is_dropped_and_the_new_copy_is_extracted(self):
        self.name = "file.rar"
        self.context.config.autoqueue.auto_extract = True
        self.context.config.validate.auto_validate = False
        self.start("extracted")
        self.assertEqual(S.EXTRACTED, self.state())
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.assertFalse(self.has_record("extracted"))
        self.cycle(extracted=B)  # one that was running: it read the old copy
        self.cycle()
        self.assertFalse(self.has_record("extracted"))
        self.assertEqual(0, self.requests(self.extract.extract))
        self.job()
        self.local = 10
        for _ in range(3):
            self.cycle()
        self.assertEqual(1, self.requests(self.extract.extract))
        self.assertEqual([], self.deleting_pairs())
        self.cycle(extracted=B)
        self.cycle()
        self.assertEqual([B], self.deleting_pairs())

    def test_nothing_is_checked_or_trusted_while_the_other_pair_downloads(self):
        self.start("validated")
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.local = 10  # the size is reached before the job ends
        for lftp_status in (self.a.lftp.status.return_value, None):
            self.a.lftp.status.return_value = lftp_status
            for _ in range(3):
                self.cycle()
        self.assertEqual(0, self.requests(self.validate.validate))
        self.cycle(passed=B)  # of a check that was already running
        self.cycle()
        self.assertFalse(self.has_record("validated"))
        self.assertEqual([], self.deleting_pairs())

    def check_staging_move(self, seen_running):
        staging = tempfile.TemporaryDirectory()
        self.addCleanup(staging.cleanup)
        config = self.context.config.controller
        config.use_staging, config.staging_path = True, staging.name
        self.start("validated")
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.assertFalse(self.has_record("validated"))
        with open(os.path.join(staging.name, A, self.name), "w") as f:
            f.write("x" * 10)
        self.staged = 10
        self.job()
        self.cycle()
        self.cycle()

        # The old copy is still in the shared folder, and passes for B
        self.send(Action.VALIDATE, B)
        self.cycle(passed=B)
        self.assertEqual(S.VALIDATED, self.state())
        self.MoveProcess.assert_not_called()

        move = self.MoveProcess.return_value
        move.pair_id, move.file_name = A, self.name
        move.is_alive.return_value = seen_running
        self.cycle(passed=A)
        move.start.assert_called_once_with()
        self.cycle(passed=B)  # of another check, that read the old copy
        self.assertFalse(self.has_record("validated"))

        move.is_alive.return_value = False
        self.staged, self.local = None, 10
        for _ in range(3):
            self.cycle()
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertNotIn(B, self.deleting_pairs())

    def test_staging_move_of_the_other_pair_drops_a_check_of_the_copy_it_replaces(self):
        self.check_staging_move(seen_running=True)

    def test_staging_move_that_ends_before_the_next_cycle_drops_it_too(self):
        self.check_staging_move(seen_running=False)

    def test_pair_with_another_local_path_keeps_its_records(self):
        self.share("/local/a", "/local/b")
        self.start("validated", "extracted")
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.cycle()
        self.job()
        self.cycle()
        self.assertTrue(self.has_record("validated"))
        self.assertTrue(self.has_record("extracted"))
        self.assertEqual({}, self.b.deleted_since_scan)
