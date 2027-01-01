"""A download in one pair replaces a file that another pair with the same local folder has
checked (#966), through the real controller, pipeline, model and auto queue. Only the
processes, lftp and the scan results are faked."""

import json
import os
import tempfile
from concurrent.futures import Future
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from common import ArrInstance, IntegrationsConfig
from controller import AutoQueue, AutoQueuePersist
from controller.arr_notifier import ArrNotifier
from controller.controller import Controller
from controller.controller_persist import ControllerPersist
from controller.extract import ExtractCompletedResult
from controller.notifier import WebhookNotifier
from controller.persist_keys import persist_key
from controller.scan.scanner_process import ScannerResult
from controller.validate import ValidateCompletedResult, ValidateFailedResult
from lftp import LftpJobStatus
from model import ModelFile
from system import SystemFile
from tests.unittests.test_controller.test_disabled_pair_records import A, Action, B, ControllerHarness

S = ModelFile.State
RUNNING = LftpJobStatus.State.RUNNING


class _InlineExecutor:
    def submit(self, function, *args):
        function(*args)
        future = Future()
        future.set_result(None)
        return future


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
        self.staged = None  # size of the copy in staging, of these pairs
        self.staged_by = set()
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

    def cycle(self, passed=None, extracted=None, failed=None, **failure):
        now = datetime.now()
        local = [] if self.local is None else [SystemFile(self.name, self.local)]
        for pc in (self.a, self.b):
            for process, files in (
                (pc.remote_scan_process, [SystemFile(self.name, 10)]),
                (pc.local_scan_process, local),
                (
                    pc.active_scan_process,
                    [SystemFile(self.name, self.staged)] if pc.pair_id in self.staged_by and self.staged else [],
                ),
            ):
                process.pop_latest_result.return_value = ScannerResult(now, files)
        self.validate.pop_completed.return_value = (
            [ValidateCompletedResult(now, self.name, False, pair_id=passed)] if passed else []
        )
        # B's check, with the files it found missing if it wasn't a wrong checksum
        self.validate.pop_failed.return_value = (
            []
            if failed is None
            else [
                ValidateFailedResult(
                    now,
                    self.name,
                    False,
                    pair_id=B,
                    missing_files=list(failed),
                    **{"is_checksum_mismatch": True, **failure},
                )
            ]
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

    def job(self, state=None, pair_id=A):
        kind = LftpJobStatus.Type.PGET
        lftp = (self.a if pair_id == A else self.b).lftp
        lftp.status.return_value = [LftpJobStatus(1, kind, state, self.name, "")] if state else []

    def deleting_pairs(self):
        """The pair of each remote delete started"""
        pairs = {pair.remote_path: pair.id for pair in self.pairs.pairs}
        return [pairs[call.kwargs["remote_path"]] for call in self.DeleteRemoteProcess.call_args_list]

    @staticmethod
    def requests(worker_method, pair_id=B):
        """How many were sent to the worker for the pair"""
        return sum(call.args[0].pair_id == pair_id for call in worker_method.call_args_list)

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
        self.cycle(extracted=A)  # no extraction of A's own in the way of its job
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

    def check_unknown_status(self, *last_seen):
        """A's lftp status fails from `last_seen` until the job is over"""
        self.start("validated")
        self.job(*last_seen)
        if not last_seen:
            self.a.lftp.status.return_value = None
        self.send(Action.QUEUE)
        self.a.lftp.status.return_value = None
        for _ in range(3):
            self.cycle()
        self.assertEqual(0, self.requests(self.validate.validate), "checked the copy being replaced")
        self.job()
        self.assert_deleted_only_after_a_new_check()

    def test_lftp_status_fails_from_the_moment_the_job_is_queued(self):
        self.check_unknown_status()

    def test_lftp_status_fails_after_the_job_was_only_seen_queued(self):
        self.check_unknown_status(LftpJobStatus.State.QUEUED)

    def start_check_then_replace(self):
        """B's check is running when A starts to replace the file"""
        self.start("validated")
        self.send(Action.VALIDATE, B)
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.validate.validate.reset_mock()

    def test_failed_check_of_a_copy_that_was_being_replaced_is_done_again(self):
        for missing in ((), ("file",)):
            with self.subTest(missing=missing):
                self.doCleanups()
                self.setUp()
                self.start_check_then_replace()
                self.cycle(failed=missing)
                self.assertFalse(self.has_record("corrupt"))
                self.job()
                self.assert_deleted_only_after_a_new_check()

    def test_check_that_could_not_compare_files_being_replaced_is_done_again_at_once(self):
        """Files vanish while they are replaced (#973). No wait, as after other errors"""
        for failure in ({"is_checksum_mismatch": False}, {"has_errors": True}):
            with self.subTest(failure=failure):
                self.doCleanups()
                self.setUp()
                self.start_check_then_replace()
                self.cycle(failed=(), **failure)
                self.assertFalse(self.has_record("corrupt"))
                self.job()
                self.assert_deleted_only_after_a_new_check()

    def test_failed_check_that_arrives_as_the_other_pair_queues_the_name_is_ignored_too(self):
        self.start()
        self.send(Action.VALIDATE, B)
        self.job(RUNNING)
        self.controller.queue_command(Controller.Command(Action.QUEUE, self.name, pair_id=A))
        self.cycle(failed=())
        self.assertFalse(self.has_record("corrupt"))

    def test_failed_check_counts_when_nothing_would_check_again(self):
        """Downloaded, B's remote copy would be deleted"""
        for missing in ((), ("file",)):
            with self.subTest(missing=missing):
                self.doCleanups()
                self.setUp()
                self.context.config.validate.auto_validate = False
                self.start_check_then_replace()
                self.cycle(failed=missing)
                self.assertTrue(self.has_record("corrupt"))
                self.job()
                self.local = 10
                for _ in range(3):
                    self.cycle()
                self.assertEqual(S.CORRUPT, self.state())
                self.assertNotIn(B, self.deleting_pairs())

    def listen_for_notifications(self):
        """Add both notifiers, as Seedsync does. Returns what they have sent for B"""
        notifications = self.context.config.notifications
        notifications.webhook_url = "http://hook"
        notifications.notify_on_download_complete = True
        notifications.notify_on_extraction_complete = False
        integrations = IntegrationsConfig()
        integrations.add_instance(ArrInstance("arr", "arr", ArrInstance.KIND_SONARR, "http://arr", "key", True))
        pair = self.pairs.get_pair(B)
        pair.arr_target_ids = ["arr"]
        self.pairs.update_pair(pair)
        logger = self.context.logger
        is_replaced = self.controller.is_replaced_by_other_pair
        for notifier in (
            WebhookNotifier(self.context.config, logger, is_replaced),
            ArrNotifier(integrations, self.pairs, logger, is_replaced),
        ):
            notifier._executor = _InlineExecutor()
            self.controller.add_model_listener(notifier)
        patcher = patch("urllib.request.urlopen")
        urlopen = patcher.start()
        self.addCleanup(patcher.stop)

        def sent():
            bodies = [json.loads(call.args[0].data) for call in urlopen.call_args_list]
            return [body.get("event_type") or body["name"] for body in bodies if body.get("pair_id") != A]

        return sent

    def test_the_other_pair_is_not_notified_of_a_download_it_did_not_make(self):
        for record in ("validated", "extracted"):
            with self.subTest(record=record):
                self.doCleanups()
                self.setUp()
                self.start(record)
                sent = self.listen_for_notifications()
                self.job(RUNNING)
                self.send(Action.QUEUE)
                self.local = 5  # B's row turns Default, and Downloaded again at the end
                self.cycle()
                self.assertEqual(S.DEFAULT, self.state())
                self.job()
                self.assert_deleted_only_after_a_new_check()
                self.assertEqual([], sent())

                self.job(RUNNING, B)
                self.send(Action.QUEUE, B)
                self.job()
                self.job(pair_id=B)
                self.cycle()
                self.assertEqual(S.DOWNLOADED, self.state())
                self.assertEqual(["download_complete", "DownloadedEpisodesScan"], sent())

    def test_a_pairs_own_download_is_notified_when_another_pair_queues_the_name_right_after(self):
        """Auto queue sends both when both servers get a new version"""
        self.start("extracted")
        sent = self.listen_for_notifications()
        self.controller.queue_command(Controller.Command(Action.QUEUE, self.name, pair_id=B))
        self.job(RUNNING)
        self.job(RUNNING, B)
        self.send(Action.QUEUE)
        self.job()
        self.job(pair_id=B)
        self.local = 10
        self.cycle()
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual(["download_complete", "DownloadedEpisodesScan"], sent())

    def start_with_staging(self, *records):
        staging = tempfile.TemporaryDirectory()
        self.addCleanup(staging.cleanup)
        config = self.context.config.controller
        config.use_staging, config.staging_path = True, staging.name
        self.start(*records)

    def finish_staged_job(self, pair_id=A):
        """The pair's job ends, its copy complete in staging"""
        with open(os.path.join(self.context.config.controller.staging_path, pair_id, self.name), "w") as f:
            f.write("x" * 10)
        self.staged = 10
        self.staged_by.add(pair_id)
        self.job(pair_id=pair_id)
        self.cycle()
        self.cycle()

    def test_staged_job_of_one_pair_does_not_hold_the_others_finished_download(self):
        """It writes to its own staging dir, not to the shared folder"""
        self.local = None
        self.start_with_staging()
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.job(LftpJobStatus.State.QUEUED, B)
        self.finish_staged_job()
        self.assertEqual(1, self.requests(self.validate.validate, A))
        self.cycle(passed=A)
        self.MoveProcess.return_value.start.assert_called_once_with()

    def test_check_of_a_staged_copy_counts_when_the_other_pair_only_queues_the_name(self):
        """A's job writes to A's own staging dir, so it replaces nothing of B's"""
        self.local = None
        self.context.config.validate.auto_validate = False
        self.start_with_staging("corrupt")
        self.finish_staged_job(B)
        self.assertEqual(S.CORRUPT, self.state())
        self.send(Action.VALIDATE, B)
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.cycle(passed=B)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertFalse(self.has_record("corrupt"))

    def test_scan_after_the_check_of_a_pairs_own_staged_download_is_still_sent(self):
        """The one sent on Downloaded came before the file left staging"""
        self.name = "file.rar"
        self.local = None
        self.context.config.autoqueue.auto_extract = True
        self.start_with_staging()
        sent = self.listen_for_notifications()
        self.job(RUNNING, B)
        self.send(Action.QUEUE, B)
        self.finish_staged_job(B)
        self.cycle(extracted=B)
        self.assertTrue(self.has_record("extracted"))
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.finish_staged_job()
        self.cycle(extracted=A)
        self.cycle(passed=A)  # A's copy moves while B's is still in staging
        self.assertFalse(self.has_record("extracted"))
        self.assertEqual(["download_complete", "DownloadedEpisodesScan"], sent())
        self.staged_by.remove(A)
        self.local = 10
        self.cycle(passed=B)  # the check that was running, ignored
        self.assertFalse(self.has_record("validated"))
        self.staged = None  # B's moved too
        self.cycle()
        self.cycle(passed=B)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertEqual(["download_complete", "DownloadedEpisodesScan", "DownloadedEpisodesScan"], sent())

    def check_staging_move(self, seen_running):
        self.start_with_staging("validated")
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.finish_staged_job()
        self.assertEqual(S.VALIDATED, self.state())  # the old copy is still in the shared folder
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

    def test_staging_move_that_waits_for_an_extraction_drops_the_check_when_it_starts(self):
        self.name = "file.rar"
        self.context.config.autoqueue.auto_extract = True
        self.start_with_staging("validated")
        self.cycle(extracted=A)
        self.job(RUNNING)
        self.send(Action.QUEUE)
        self.finish_staged_job()
        self.cycle(passed=A)
        self.cycle()
        self.MoveProcess.assert_not_called()  # held (#950)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertEqual({}, self.b.deleted_since_scan)

        self.cycle(extracted=A)
        self.MoveProcess.return_value.start.assert_called_once_with()
        self.assertFalse(self.has_record("validated"))
        self.cycle(passed=B)  # of a check that read the old copy
        self.assertFalse(self.has_record("validated"))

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
