# Copyright 2017, Inderpreet Singh, All rights reserved.

import errno
import itertools
import logging
import multiprocessing
import os
import tempfile
import unittest
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from common import Config, PathPairsConfig, Status
from controller import AutoQueue, AutoQueuePersist, Controller
from controller.command_pipeline import CommandPipeline
from controller.commands import MAX_CONCURRENT_COMMAND_PROCESSES
from controller.controller_persist import ControllerPersist
from controller.extract import ExtractCompletedResult
from controller.model_builder import ModelBuilder
from controller.model_registry import ModelRegistry
from controller.model_updater import ModelUpdater
from controller.pair_context import PairContext
from controller.persist_keys import persist_key
from controller.persist_sync import PersistSync
from controller.scan.scanner_process import ScannerResult
from controller.validate.validate_process import (
    ValidateCompletedResult,
    ValidateFailedResult,
    ValidateProcess,
    ValidateStatus,
    ValidateStatusResult,
)
from controller.validation_retries import ValidationRetries
from lftp import LftpError, LftpJobStatus
from model import Model, ModelError, ModelFile
from system import SystemFile
from web.handler.stream_log import CachedQueueLogHandler

S = ModelFile.State
Action = Controller.Command.Action


def _folder(**sizes: int) -> SystemFile:
    folder = SystemFile("Show", sum(sizes.values()), True)
    for name, size in sizes.items():
        folder.add_child(SystemFile(name, size))
    return folder


class TestValidateBeforeRemoteDelete(unittest.TestCase):
    """Auto-validate with auto-delete-remote (#881), through the real pipeline,
    updater, model and AutoQueue; only the worker processes are faked."""

    @override
    def setUp(self):
        self._build()

    def _build(self, *, auto_validate=True, auto_queue=False, auto_extract=False, staging=False, persist=None):
        self.config = Config()
        self.config.general.exclude_patterns = ""
        self.config.controller.use_staging = staging
        self.config.controller.staging_path = "/staging"
        self.config.controller.enable_nested_navigation = True
        self.config.autoqueue.enabled = auto_queue
        self.config.autoqueue.patterns_only = False
        self.config.autoqueue.auto_extract = auto_extract
        self.config.autoqueue.auto_delete_remote = True
        self.config.validate.enabled = True
        self.config.validate.auto_validate = auto_validate
        context = MagicMock()
        context.config = self.config
        context.status = Status()
        context.args.umask = None
        context.path_pairs_config = PathPairsConfig()
        context.logger = logging.getLogger(self.__class__.__name__)

        self.pc = self._make_pair(None, staging)
        # Has the same local_path. Scans nothing unless a test makes it
        self.other_pc = self._make_pair("other", staging)
        pairs = [self.pc, self.other_pc]
        self.persist = persist or ControllerPersist()
        self.registry = ModelRegistry(Model())
        extract = self.extract = MagicMock()
        extract.worker.pop_latest_statuses.return_value = None
        extract.pop_completed.return_value = []
        extract.pop_failed.return_value = []
        self.validate = MagicMock()
        self.logger = MagicMock()
        sync = PersistSync(pairs, self.persist)
        self.pipeline = CommandPipeline(
            pair_contexts=pairs,
            registry=self.registry,
            persist=self.persist,
            context=context,
            password=None,
            mp_logger=MagicMock(),
            extract_process=extract,
            validate_process=self.validate,
            logger=self.logger,
            sync_persist_callback=sync.sync,
        )
        self.now = 1000.0
        self.pipeline.validation_retries = ValidationRetries(clock=lambda: self.now)
        self.updater = ModelUpdater(
            pair_contexts=pairs,
            persist=self.persist,
            pipeline=self.pipeline,
            registry=self.registry,
            extract_process=extract,
            validate_process=self.validate,
            context=context,
            password=None,
            logger=self.logger,
            persist_sync=sync,
        )
        controller = MagicMock()
        controller.get_model_files.side_effect = self.registry.get_files
        controller.get_model_files_and_add_listener.side_effect = self.registry.get_files_and_add_listener
        controller.pending_validation_keys = self.pipeline.pending_validation_keys
        self.queue_command = controller.queue_command
        self.auto_queue = AutoQueue(context, AutoQueuePersist(), controller)

    @staticmethod
    def _make_pair(pair_id: str | None, staging: bool) -> PairContext:
        pc = PairContext(
            pair_id=pair_id,
            name="Default",
            remote_path="/remote",
            local_path="/local",
            effective_local_path="/staging" if staging else "/local",
            lftp=MagicMock(),
            active_scanner=MagicMock(),
            local_scanner=MagicMock(),
            remote_scanner=MagicMock(),
            active_scan_process=MagicMock(),
            local_scan_process=MagicMock(),
            remote_scan_process=MagicMock(),
            model_builder=ModelBuilder(pair_id),
        )
        pc.lftp.status.return_value = []
        for process in (pc.active_scan_process, pc.local_scan_process, pc.remote_scan_process):
            process.pop_latest_result.return_value = None
        return pc

    def _cycle(self, *, remote=None, local=None, job=None, validating=False, passed=False, failed=None):
        """One update + auto-queue cycle. Returns (root state, validation queued, remote delete sent)."""
        now = datetime.now()
        for process, files in ((self.pc.remote_scan_process, remote), (self.pc.local_scan_process, local)):
            process.pop_latest_result.return_value = files and ScannerResult(timestamp=now, files=files)
        jobs = [LftpJobStatus(1, LftpJobStatus.Type.MIRROR, job, "Show", "")] if job else []
        self.pc.lftp.status.return_value = jobs
        statuses = [ValidateStatus("Show", True, ValidateStatus.State.VALIDATING)] if validating else []
        self.validate.worker.pop_latest_statuses.return_value = (
            None if validating is None else ValidateStatusResult(now, statuses)
        )
        self.validate.pop_completed.return_value = (
            [ValidateCompletedResult(now, passed if isinstance(passed, str) else "Show", True)] if passed else []
        )
        self.validate.pop_failed.return_value = [failed] if failed else []
        self.validate.validate.reset_mock()
        self.queue_command.reset_mock()
        self.updater.update()
        self.auto_queue.process()
        deletes = [c for c in self.queue_command.call_args_list if c[0][0].action == Action.DELETE_REMOTE]
        return self.registry.get_file("Show").state, self.validate.validate.called, bool(deletes)

    def _command(self, action, filename, pair_id=None):
        command = Controller.Command(action, filename, pair_id=pair_id)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()
        return callback

    def _run_auto_commands(self):
        """Run what AutoQueue sent in the last cycle, and whatever is still deferred.
        Returns whether a remote delete was started."""
        for call in self.queue_command.call_args_list:
            self.pipeline.queue(call[0][0])
        self.queue_command.reset_mock()
        with patch("controller.command_pipeline.DeleteRemoteProcess") as delete_process:
            self.pipeline.step()
        return delete_process.return_value.start.called

    def _validated_then_auto_validate_off(self, **result):
        """Finish a check with `result`, then turn auto-validate off"""
        self._build()
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        self._cycle(**result)
        self.config.validate.auto_validate = False

    @staticmethod
    def _error(mismatch=False):
        return ValidateFailedResult(datetime.now(), "Show", True, error_message="x", is_checksum_mismatch=mismatch)

    def test_queueing_drops_the_roots_previous_result(self):
        """A validated folder gains a remote file; once that is downloaded the folder
        must be validated again, not have its remote copy deleted on the old pass."""
        for queued in ("Show/ep2", "Show"):
            with self.subTest(queued=queued):
                self._build()
                both = _folder(ep1=10, ep2=20)
                self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10)])
                self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))

                self.assertEqual((S.DEFAULT, False, False), self._cycle(remote=[both]))
                self._command(Action.QUEUE, queued)
                self.pc.lftp.queue.assert_called_once()
                # The job finishes between two status polls, so it is never seen running
                self.assertEqual((S.DOWNLOADED, True, False), self._cycle(local=[both]))
                self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))

    def test_queueing_drops_the_roots_corrupt_record(self):
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        self.assertEqual((S.CORRUPT, False, False), self._cycle(failed=self._error(mismatch=True)))
        self._command(Action.QUEUE, "Show/ep1")
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def test_queueing_keeps_a_corrupt_record_nothing_will_recheck(self):
        """With auto-validate off the folder would read Downloaded, and its remote copy be deleted"""
        self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10)])
        self.assertEqual((S.CORRUPT, False, False), self._cycle(failed=self._error(mismatch=True)))
        self.config.validate.auto_validate = False

        grown = _folder(ep1=10, ep3=30)
        self.assertEqual((S.DEFAULT, False, False), self._cycle(remote=[grown]))
        self._command(Action.QUEUE, "Show/ep3").on_success.assert_called_once_with()
        self.assertEqual((S.CORRUPT, False, False), self._cycle(local=[grown]))

    def test_queue_is_refused_while_the_root_is_being_validated(self):
        """A check that started before a new file arrived must not vouch for it"""
        both = _folder(ep1=10, ep2=20)
        for queued in ("Show/ep2", "Show"):
            for validating in (True, False):  # running, or requested and not reported yet
                with self.subTest(queued=queued, validating=validating):
                    self._build()
                    self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10)])
                    self._cycle(remote=[both], validating=validating)
                    callback = self._command(Action.QUEUE, queued)
                    callback.on_failure.assert_called_once_with("A validation is in progress for 'Show'")
                    self.pc.lftp.queue.assert_not_called()

                    self.assertEqual((S.DEFAULT, False, False), self._cycle(passed=True))
                    self.assertEqual({"Show"}, self.persist.validated_file_names)

                    self._command(Action.QUEUE, queued).on_success.assert_called_once_with()
                    self.assertEqual((S.DOWNLOADED, True, False), self._cycle(local=[both]))

    def _job_cycle(self, *names, state=LftpJobStatus.State.RUNNING, **kwargs):
        """A cycle in which lftp lists jobs for `names`"""
        jobs = [LftpJobStatus(i, LftpJobStatus.Type.MIRROR, state, name, "") for i, name in enumerate(names)]
        with patch.object(self.pc.lftp, "status", side_effect=lambda: jobs):
            return self._cycle(**kwargs)

    def test_queue_is_refused_while_the_item_has_a_job(self):
        """#934"""
        # As of the last scans. In an incomplete folder, the files in it already refused it
        for name, local in (("Show", _folder(ep1=10, ep2=20)), ("Show/ep2", _folder(ep1=10))):
            # After a failed status call only the row still shows the job
            for state, status_failed in itertools.product(LftpJobStatus.State, (False, True)):
                with self.subTest(name=name, state=state, status_failed=status_failed):
                    self._build(auto_validate=False)
                    self._cycle(remote=[_folder(ep1=10, ep2=20)], local=[local])
                    self._command(Action.QUEUE, name).on_success.assert_called_once_with()
                    self._job_cycle(name, state=state)
                    if status_failed:
                        self.pipeline.step()
                        self._status_fails()
                    self._command(Action.QUEUE, name).on_failure.assert_called_once_with(
                        f"'{name}' is already queued/downloading"
                    )
                    self.pc.lftp.queue.assert_called_once()

                    self._cycle()
                    self._command(Action.QUEUE, name).on_success.assert_called_once_with()

    @staticmethod
    def _show_with_sub(**files):
        sub = SystemFile("Sub", 10, True)
        sub.add_child(SystemFile("ep1", 10))
        show = SystemFile("Show", 10 + sum(files.values()), True)
        show.add_child(sub)
        for name, size in files.items():
            show.add_child(SystemFile(name, size))
        return show

    def _nested_folder_job_with_all_files_complete(self, auto_queue=False):
        """lftp still lists Show/Sub, which reads Downloaded by the size of its files"""
        self._build(auto_validate=False, auto_queue=auto_queue)
        self._cycle(remote=[self._show_with_sub()])
        self._command(Action.QUEUE, "Show/Sub").on_success.assert_called_once_with()
        self._job_cycle("Show/Sub")
        complete = self._job_cycle("Show/Sub", local=[self._show_with_sub()])
        self.assertEqual((S.DOWNLOADED, False, True), complete)

    def test_commands_are_refused_until_lftp_has_ended_a_nested_folders_job(self):
        """#934, #935"""
        refused = "'Show/Sub' is already queued/downloading"
        for action, name in ((Action.VALIDATE, "Show"), (Action.QUEUE, "Show"), (Action.QUEUE, "Show/Sub")):
            with self.subTest(action=action, name=name):
                self._nested_folder_job_with_all_files_complete()
                self._command(action, name).on_failure.assert_called_once_with(refused)
                self._cycle()
                self._command(action, name).on_success.assert_called_once_with()

    def test_auto_queue_is_accepted_while_lftp_lists_a_complete_nested_folder(self):
        """AutoQueue sends one when the remote grows, and not again"""
        self._nested_folder_job_with_all_files_complete(auto_queue=True)
        self._run_auto_commands()
        self.pc.lftp.queue.reset_mock()
        self._job_cycle("Show/Sub", remote=[self._show_with_sub(ep9=90)])
        self._run_auto_commands()
        self.pc.lftp.queue.assert_called_once_with("Show", True, exclude_patterns=[])

    def test_other_commands_are_accepted_while_lftp_lists_a_complete_nested_folder(self):
        for action in (Action.DELETE_LOCAL, Action.DELETE_REMOTE, Action.EXTRACT):
            with self.subTest(action=action):
                self._nested_folder_job_with_all_files_complete()
                with (
                    patch("controller.command_pipeline.DeleteLocalProcess"),
                    patch("controller.command_pipeline.DeleteRemoteProcess"),
                ):
                    self._command(action, "Show").on_success.assert_called_once_with()

    def test_auto_delete_waits_until_lftp_has_ended_a_nested_folders_job(self):
        """AutoQueue sends it when the row turns Downloaded, which is before that, and not again"""
        self._nested_folder_job_with_all_files_complete()
        self.assertFalse(self._run_auto_commands())
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle())
        self.assertTrue(self._run_auto_commands())

    def test_auto_queue_during_a_job_starts_no_second_one_after_it(self):
        """The scan that shows all of it downloaded comes in after the job is gone"""
        for running in ("Show", "Show/ep1"):
            with self.subTest(running=running):
                self._build(auto_validate=False, auto_queue=True)
                both = [_folder(ep1=10, ep2=20)]
                self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=5)])
                self._command(Action.QUEUE, running).on_success.assert_called_once_with()
                # The folder grows before lftp has shown the job, so AutoQueue sends a Queue
                with patch.object(self.pc.lftp, "status", side_effect=LftpError("timed out")):
                    self._cycle(remote=both)
                self.queue_command.assert_called_once()
                self._run_auto_commands()
                self._job_cycle(running)
                self._run_auto_commands()
                self._cycle()
                self._run_auto_commands()
                self._cycle(local=both)
                self._run_auto_commands()
                self.pc.lftp.queue.assert_called_once()
                self.assertTrue(self.pipeline.command_queue.empty())

    def test_auto_queue_during_a_job_does_not_fetch_a_file_deleted_meanwhile(self):
        self._build(auto_validate=False, auto_queue=True)
        self._cycle(remote=[_folder(ep1=10, ep2=20)], local=[_folder(ep1=5, ep2=20)])
        self._command(Action.QUEUE, "Show/ep1").on_success.assert_called_once_with()
        self._job_cycle("Show/ep1")
        self._job_cycle("Show/ep1", remote=[_folder(ep1=10, ep2=20, ep3=30)])
        self._run_auto_commands()
        process = self._start_local_delete("Show/ep2")
        self._job_cycle("Show/ep1")
        process.is_alive.return_value = False
        self.pipeline.cleanup()
        for _ in range(3):
            self._cycle(local=[_folder(ep1=10)])
            self._run_auto_commands()
        self.pc.lftp.queue.assert_called_once()

    def test_partly_failed_stop_does_not_restart_what_it_stopped(self):
        self._build(auto_validate=False, auto_queue=True)
        self._cycle(remote=[_folder(ep1=10, ep2=20)], local=[_folder(ep1=5)])
        for name in ("Show/ep1", "Show/ep2"):
            self._command(Action.QUEUE, name).on_success.assert_called_once_with()
        self._job_cycle("Show/ep1", "Show/ep2")
        self._job_cycle("Show/ep1", "Show/ep2", remote=[_folder(ep1=10, ep2=20, ep3=30)])
        self._run_auto_commands()
        with patch.object(self.pc.lftp, "kill", side_effect=[True, LftpError("timed out")]):
            self._command(Action.STOP, "Show").on_failure.assert_called_once()
        self._job_cycle("Show/ep2")
        self._run_auto_commands()
        self._cycle()
        self._run_auto_commands()
        self.assertEqual(2, self.pc.lftp.queue.call_count)

    def test_only_one_validation_is_requested_at_a_time(self):
        """A second request would still be running once the first result ends the wait"""
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        self._command(Action.VALIDATE, "Show")
        self.validate.validate.assert_called_once()

        # Validating by hand turns a Validated file Downloaded, which auto-validates
        self._cycle(passed=True)
        self._command(Action.VALIDATE, "Show")
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle())

    def test_queue_is_accepted_after_the_validate_worker_died(self):
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        self.config.validate.auto_validate = False  # or the lost check is requested again
        self.validate.recreate_if_dead.return_value = True
        self.pipeline.propagate_exceptions()
        # A result it did deliver is applied in the next update, so not before that
        self._command(Action.QUEUE, "Show").on_failure.assert_called_once()
        self._cycle()
        self._command(Action.QUEUE, "Show").on_success.assert_called_once_with()

    def test_validate_is_sent_to_the_worker_that_replaced_a_dead_one(self):
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        self.validate.validate.reset_mock()
        self.validate.recreate_if_dead.return_value = True
        self.pipeline.propagate_exceptions()
        self._command(Action.VALIDATE, "Show").on_success.assert_called_once_with()
        self.validate.validate.assert_called_once()
        self._cycle()
        # That request is still waited for
        self._command(Action.QUEUE, "Show").on_failure.assert_called_once()

    def test_turning_auto_validate_on_applies_without_a_restart(self):
        self._build(auto_validate=False)
        self.config.validate.auto_validate = True
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle(remote=folder, local=folder))

    def test_turning_auto_validate_off_applies_without_a_restart(self):
        self.config.validate.auto_validate = False
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, False, True), self._cycle(remote=folder, local=folder))

    def test_validation_errors_are_retried_until_a_pass(self):
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        for _ in range(5):
            self.assertEqual((S.VALIDATING, False, False), self._cycle(validating=True))
            self.assertEqual((S.DOWNLOADED, False, False), self._cycle(failed=self._error()))
            self.now += 1800
            self.assertEqual((S.DOWNLOADED, True, False), self._cycle())
        self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))

    def test_deferred_move_sees_this_cycles_scan(self):
        """The move leaves incomplete nested downloads in staging, judged by the model:
        it must not run on last cycle's rows, where a since-grown file looks complete."""
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        for result in ({"passed": True}, {"failed": self._error()}):
            with self.subTest(result=result):
                sizes: list[int | None] = []
                grown = 20 if "passed" in result else 30

                def record(_pair_id: str | None, name: str, sizes: list[int | None] = sizes):
                    sizes.append(self.registry.get_file(name).remote_size)

                with patch.object(self.pipeline, "spawn_deferred_move", side_effect=record):
                    self._cycle(remote=[_folder(ep1=grown)], **result)
                self.assertEqual([grown], sizes)

    def test_manual_validate_holds_the_delete_until_it_passes(self):
        """With auto-validate off too: clearing the old result must not release the remote copy"""
        for result, while_waiting in (
            ({"failed": self._error(mismatch=True)}, S.CORRUPT),
            ({"passed": True}, S.DOWNLOADED),
        ):
            with self.subTest(result=result):
                self._validated_then_auto_validate_off(**result)
                self._command(Action.VALIDATE, "Show").on_success.assert_called_once_with()
                self.assertEqual((while_waiting, False, False), self._cycle())
                self.assertEqual((S.VALIDATING, False, False), self._cycle(validating=True))
                self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))
                self.assertTrue(self._run_auto_commands())

    def _status_fails(self):
        """A cycle in which lftp doesn't answer"""
        with patch.object(self.pc.lftp, "status", side_effect=LftpError("timed out")):
            return self._cycle()

    def test_validate_is_refused_while_a_queued_job_is_not_shown_yet(self):
        """#935"""
        folder = [_folder(ep1=10)]
        for queued in ("Show", "Show/ep1"):
            for status_failed in (True, False):  # False: in the same step
                with self.subTest(queued=queued, status_failed=status_failed):
                    self._build(auto_validate=False)
                    self._cycle(remote=folder, local=folder)
                    if status_failed:
                        self._command(Action.QUEUE, queued).on_success.assert_called_once_with()
                        self.assertEqual(S.DOWNLOADED, self._status_fails()[0])
                    else:
                        self.pipeline.queue(Controller.Command(Action.QUEUE, queued))
                    self._command(Action.VALIDATE, "Show").on_failure.assert_called_once_with(
                        f"'{queued}' was just queued, which overlaps 'Show'"
                    )
                    self._cycle()
                    self.validate.validate.assert_not_called()
                    self._command(Action.VALIDATE, "Show").on_success.assert_called_once_with()

    def test_refused_validate_does_not_drop_a_waiting_auto_extract(self):
        """#935: as Validated, AutoQueue would not send the Extract again"""
        self._build(auto_validate=False, auto_extract=True)
        folder = [_folder(ep1=10)]
        self._cycle(remote=folder, local=folder)
        self._command(Action.QUEUE, "Show").on_success.assert_called_once_with()
        self._status_fails()
        self.pipeline.queue(Controller.Command(Action.EXTRACT, "Show", auto=True))
        self._command(Action.VALIDATE, "Show").on_failure.assert_called_once()
        self._cycle()
        self.pipeline.step()
        self.extract.extract.assert_called_once()

    def test_manual_validate_of_a_corrupt_folder_that_errors_keeps_it_corrupt(self):
        self._validated_then_auto_validate_off(failed=self._error(mismatch=True))
        self._command(Action.VALIDATE, "Show")
        self._cycle(validating=True)
        self.assertEqual((S.CORRUPT, False, False), self._cycle(failed=self._error()))

    def test_requeued_corrupt_folder_stays_corrupt_with_auto_validate_off(self):
        """lftp may skip the bad file, so the job ending doesn't make the folder good"""
        self._validated_then_auto_validate_off(failed=self._error(mismatch=True))
        self._command(Action.QUEUE, "Show").on_success.assert_called_once_with()
        # The job shows as usual while it runs
        self.assertEqual((S.QUEUED, False, False), self._cycle(job=LftpJobStatus.State.QUEUED))
        self.assertEqual((S.DOWNLOADING, False, False), self._cycle(job=LftpJobStatus.State.RUNNING))
        with patch.object(self.updater, "_apply_umask_modes_async") as apply_umask:
            self.assertEqual((S.CORRUPT, False, False), self._cycle())
        apply_umask.assert_called_once_with("Show", self.pc)  # still handled as a finished download

        self._command(Action.VALIDATE, "Show")
        self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))

    def test_check_that_passes_after_auto_validate_is_turned_off_releases_the_delete(self):
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle(remote=folder, local=folder))
        self.config.validate.auto_validate = False
        self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))
        self.assertTrue(self._run_auto_commands())

    def _defer_auto_delete(self, *, auto_validate: bool):
        """An auto-delete is sent for the complete folder, and held by the process cap"""
        self._build(auto_validate=auto_validate)
        folder = [_folder(ep1=10)]
        sent = self._cycle(remote=folder, local=folder)[2]
        if auto_validate:
            sent = self._cycle(passed=True)[2]
        self.assertTrue(sent)
        self.pipeline.active_command_processes.extend([MagicMock()] * Controller.MAX_CONCURRENT_COMMAND_PROCESSES)
        self.assertFalse(self._run_auto_commands())
        self.pipeline.active_command_processes.clear()

    def test_deferred_auto_delete_is_dropped_when_the_folder_gained_a_file(self):
        for auto_validate in (True, False):
            with self.subTest(auto_validate=auto_validate):
                self._defer_auto_delete(auto_validate=auto_validate)
                self.assertEqual((S.DEFAULT, False, False), self._cycle(remote=[_folder(ep1=10, ep2=20)]))
                self.assertFalse(self._run_auto_commands())
                self.assertTrue(self.pipeline.command_queue.empty())

    def test_smaller_new_remote_version_is_not_auto_deleted_after_a_restart(self):
        """The row still reads Downloaded, or Validated on the old version's pass (#911)"""
        nested = [SystemFile("Show", size, True) for size in (20, 15)]
        for show in nested:
            show.add_child(SystemFile("S1", show.size, True))
            show.children[0].add_child(SystemFile("ep1", show.size))
        versions = {
            "folder": (_folder(ep1=20), _folder(ep1=15)),
            "larger in total": (_folder(ep1=20), _folder(ep1=15, ep2=30)),
            "nested": tuple(nested),
            "file": (SystemFile("Show", 20), SystemFile("Show", 15)),
        }
        for auto_validate in (False, True):
            for case, (old, new) in versions.items():
                with self.subTest(auto_validate=auto_validate, case=case):
                    # An ep2 of the new version is already here
                    local = [_folder(ep1=20, ep2=30)] if case == "larger in total" else [old]
                    self._build(auto_validate=auto_validate)
                    self._cycle(remote=[old], local=local)
                    if auto_validate:
                        self._cycle(passed=True)
                    self._build(auto_validate=auto_validate, persist=self.persist)
                    self.updater.sync_persist_to_all_builders()
                    state = S.VALIDATED if auto_validate else S.DOWNLOADED
                    self.assertEqual((state, False, False), self._cycle(remote=[new], local=local))
                    self.assertFalse(self._run_auto_commands())

    def test_deferred_auto_delete_is_dropped_when_the_remote_shrank(self):
        for auto_validate in (True, False):
            with self.subTest(auto_validate=auto_validate):
                self._defer_auto_delete(auto_validate=auto_validate)
                self._cycle(remote=[_folder(ep1=5)])
                self.assertFalse(self._run_auto_commands())
                self.assertTrue(self.pipeline.command_queue.empty())

    def test_auto_delete_follows_once_the_local_scan_shows_the_downloaded_smaller_version(self):
        """The job can end while the model still has the old version's local size"""
        for auto_validate in (False, True):
            with self.subTest(auto_validate=auto_validate):
                old, new = [_folder(ep1=20)], [_folder(ep1=15)]
                self._build(auto_validate=auto_validate, auto_queue=True)
                self.persist.downloaded_file_names.add("Show")
                self.updater.sync_persist_to_all_builders()
                # The first remote scan lands before the local one, so the new version is queued
                self.assertEqual((S.DEFAULT, False, False), self._cycle(remote=new))
                self.assertEqual(Action.QUEUE, self.queue_command.call_args[0][0].action)
                self._cycle(local=old, job=LftpJobStatus.State.RUNNING)
                self.assertEqual((S.DOWNLOADED, auto_validate, False), self._cycle())
                if auto_validate:
                    self.assertEqual((S.VALIDATED, False, False), self._cycle(passed=True))
                self.assertTrue(self._cycle(local=new)[2])
                self.assertTrue(self._run_auto_commands())

    def test_size_change_that_ends_no_hold_does_not_send_an_auto_delete(self):
        """The remote copy may have been replaced by a same-size version meanwhile"""
        self._build(auto_validate=False)
        self._cycle(local=[_folder(ep1=20)])
        self.persist.downloaded_file_names.add("Show")
        self.updater.sync_persist_to_all_builders()
        self._cycle()
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=[_folder(ep1=20)]))
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(local=[_folder(ep1=20, subs=1)]))
        # Held, then the remote reaches the local size
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=[_folder(ep1=15)]))
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=[_folder(ep1=20)]))

    def test_remote_change_that_keeps_the_total_does_not_send_a_held_auto_delete(self):
        """The new 'a' was never downloaded"""
        self._build(auto_validate=False)
        self._cycle(remote=[_folder(a=15, b=5)], local=[_folder(a=20, b=5)])
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=[_folder(a=20)]))

    def test_size_refusal_is_logged_once(self):
        self._build(auto_validate=False)
        with self.assertLogs(self.auto_queue.logger, "INFO") as logs:
            self._cycle(remote=[_folder(ep1=15)], local=[_folder(ep1=20)])
            self._cycle()
            for size in (21, 22, 23):  # still changing locally
                self._cycle(local=[_folder(ep1=size)])
        self.assertEqual(
            ["Not auto deleting remote 'Show': a local file is larger than its remote copy"],
            [record.getMessage() for record in logs.records],
        )

    def test_extra_local_files_do_not_hold_the_auto_delete(self):
        """Such as extracted ones: they make the folder larger, not a file the remote has"""
        self._build(auto_validate=False)
        local = [_folder(ep1=20, extracted=50)]
        self.assertEqual((S.DOWNLOADED, False, True), self._cycle(remote=[_folder(ep1=20)], local=local))
        self.assertTrue(self._run_auto_commands())

    def test_deferred_auto_delete_waits_when_a_check_was_requested(self):
        self._defer_auto_delete(auto_validate=False)
        with patch("controller.command_pipeline.DeleteRemoteProcess") as delete_process:
            # The deferred delete is still ahead of it in the queue
            self.pipeline.active_command_processes.extend([MagicMock()] * Controller.MAX_CONCURRENT_COMMAND_PROCESSES)
            self._command(Action.VALIDATE, "Show").on_success.assert_called_once_with()
            self.pipeline.active_command_processes.clear()
            self.pipeline.step()
        delete_process.assert_not_called()
        # Too quick to show as Validating, so no change of state has AutoQueue send another
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(failed=self._error()))
        self.assertTrue(self._run_auto_commands())

    def test_auto_delete_that_waited_for_a_check_runs_once(self):
        """AutoQueue sends another when the check ends. Run after the first, it would delete
        what was uploaded again under that name"""
        for shown in (True, False):  # as Validating
            for result in ({"passed": True}, {"failed": self._error()}):
                with self.subTest(shown=shown, result=result):
                    self._build(auto_validate=False)
                    folder = [_folder(ep1=10)]
                    self.assertTrue(self._cycle(remote=folder, local=folder)[2])
                    self.pipeline.queue(Controller.Command(Action.VALIDATE, "Show"))  # ahead of the delete
                    self.assertFalse(self._run_auto_commands())
                    self._cycle(validating=shown)
                    self._cycle(**result)
                    started = 0
                    for _ in range(4):  # the remote scan that shows it deleted isn't back yet
                        started += self._run_auto_commands()
                        for wrapper in self.pipeline.active_command_processes:
                            wrapper.process.is_alive.return_value = False
                        self.pipeline.cleanup()
                        self._cycle()
                    self.assertEqual(1, started)
                    self.assertTrue(self.pipeline.command_queue.empty())

    def test_auto_delete_waits_for_an_lftp_status(self):
        """The model can't show a job that is downloading the folder again until lftp answers"""
        for running in (True, False):
            with self.subTest(running=running):
                self._defer_auto_delete(auto_validate=False)
                self.pc.lftp.status.side_effect = LftpError("timed out")
                self.assertEqual((S.DOWNLOADED, False, False), self._cycle())
                self.assertFalse(self._run_auto_commands())
                self.pc.lftp.status.side_effect = None
                self._cycle(job=LftpJobStatus.State.RUNNING if running else None)
                self.assertEqual(not running, self._run_auto_commands())

    def _start_local_delete(self, name: str, pair_id: str | None = None) -> MagicMock:
        with patch("controller.command_pipeline.DeleteLocalProcess") as delete_process:
            self._command(Action.DELETE_LOCAL, name, pair_id).on_success.assert_called_once_with()
        return delete_process.return_value

    def _assert_no_delete_until_scanned(self, process: MagicMock):
        """No remote delete while the local one runs, nor before a scan shows its effect"""
        self.assertFalse(self._run_auto_commands())
        process.is_alive.return_value = False
        self.pipeline.cleanup()
        self.assertFalse(self._run_auto_commands())
        earlier = MagicMock(**{"now.return_value": datetime(2000, 1, 1)})
        with patch(f"{__name__}.datetime", earlier):  # a scan that began before the delete ended
            self._cycle(local=[_folder(ep1=10)])
        self.assertFalse(self._run_auto_commands())
        self.assertEqual(S.DEFAULT, self._cycle(local=[SystemFile("Other", 1)])[0])
        self.assertFalse(self._run_auto_commands())
        self.assertTrue(self.pipeline.command_queue.empty())

    def test_check_that_passes_during_a_local_delete_does_not_release_the_remote_copy(self):
        for deleted in ("Show", "Show/ep1"):
            with self.subTest(deleted=deleted):
                self._build()
                self._start()
                process = self._start_local_delete(deleted)
                # AutoQueue sends the delete for a pass from before the click just the same
                self.persist.validated_file_names.add("Show")
                self.updater.sync_persist_to_all_builders()
                self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))
                self._assert_no_delete_until_scanned(process)
                self.assertEqual(set(), self.persist.validated_file_names)

    def test_held_auto_delete_does_not_follow_a_local_delete(self):
        self._defer_auto_delete(auto_validate=False)
        self.pc.lftp.status.side_effect = LftpError("timed out")
        self._cycle()
        process = self._start_local_delete("Show")
        self.pc.lftp.status.side_effect = None
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle())
        self._assert_no_delete_until_scanned(process)

    def test_auto_delete_after_a_failed_local_delete_waits_for_a_new_check(self):
        for check_ends_late in (False, True):
            with self.subTest(check_ends_late=check_ends_late):
                self._build()
                self._start()
                process = self._start_local_delete("Show")
                if not check_ends_late:
                    self.assertEqual((S.DOWNLOADED, False, False), self._cycle(passed=True))
                process.is_alive.return_value = False
                self.pipeline.cleanup()
                if check_ends_late:
                    self._cycle(local=[_folder(ep1=10)], validating=True)
                else:
                    self.assertEqual((S.DOWNLOADED, False, False), self._cycle())  # not scanned yet
                self.assertEqual(
                    (S.DOWNLOADED, True, False), self._cycle(local=[_folder(ep1=10)], passed=check_ends_late)
                )
                self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))
                self.assertTrue(self._run_auto_commands())

    def test_check_that_passes_during_a_local_delete_leaves_the_file_corrupt(self):
        """With auto-validate off nothing checks what is left, so as Downloaded it would lose its remote copy"""
        self._validated_then_auto_validate_off(failed=self._error(mismatch=True))
        self._command(Action.VALIDATE, "Show")
        process = self._start_local_delete("Show")
        self.assertEqual((S.CORRUPT, False, False), self._cycle(passed=True))
        process.is_alive.return_value = False
        self.pipeline.cleanup()
        self.assertEqual((S.CORRUPT, False, False), self._cycle(local=[_folder(ep1=10)]))

    def test_local_delete_of_what_no_check_covered_keeps_the_folder_validated(self):
        """Read as Downloaded again, the old folder would be announced as a new download"""
        with_extra = [_folder(ep1=10, extra=5)]
        # The remote copy is gone, or lacks the deleted file
        for remote, deleted, left in (
            ([SystemFile("Other", 1)], "Show/ep1", _folder(extra=5)),
            ([_folder(ep1=10)], "Show/extra", _folder(ep1=10)),
        ):
            with self.subTest(deleted=deleted):
                self._build()
                self._cycle(remote=[_folder(ep1=10)], local=with_extra)
                self._cycle(passed=True)
                self.assertEqual(S.VALIDATED, self._cycle(remote=remote, local=with_extra)[0])
                listener = MagicMock()
                self.registry.add_listener(listener)
                process = self._start_local_delete(deleted)
                self._cycle()
                process.is_alive.return_value = False
                self.pipeline.cleanup()
                self.assertEqual((S.VALIDATED, False), self._cycle(local=[left])[:2])
                states = {call.args[1].state for call in listener.file_updated.call_args_list}
                self.assertLessEqual(states, {S.VALIDATED})  # notifications go by the change of state

    def test_local_delete_before_the_first_remote_scan_drops_an_earlier_pass(self):
        """What it deletes may have a remote copy"""
        self.persist.validated_file_names.add("Show")
        self.updater.sync_persist_to_all_builders()
        self._cycle(local=[_folder(ep1=10)])
        process = self._start_local_delete("Show")
        process.is_alive.return_value = False
        self.pipeline.cleanup()
        self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10)])
        self.assertEqual(set(), self.persist.validated_file_names)

    def test_first_of_two_local_deletes_to_end_does_not_release_the_remote_copy(self):
        """A second click is accepted while the first delete runs"""
        for first_dir in ("/staging", "/local"):
            with self.subTest(first_dir=first_dir):
                self._build(auto_validate=False)
                folder = [_folder(ep1=10)]
                self.assertEqual((S.DOWNLOADED, False, True), self._cycle(remote=folder, local=folder))
                with patch.object(self.pipeline, "_local_copy_dirs", side_effect=[(first_dir, None), ("/local", None)]):
                    processes = [self._start_local_delete("Show") for _ in range(2)]
                for process in processes:
                    self.assertFalse(self._run_auto_commands())
                    self.assertIn("Show", self.pc.deleted_since_scan)
                    process.is_alive.return_value = False
                    self.pipeline.cleanup()
                    self._cycle(local=folder)
                if first_dir == "/staging":  # which the local scan doesn't cover
                    self.assertFalse(self._run_auto_commands())
                    active_scan = ScannerResult(datetime.now(), [])
                    self.pc.active_scan_process.pop_latest_result.return_value = active_scan
                    self._cycle(local=folder)
                self.assertEqual({}, self.pc.deleted_since_scan)

    def test_auto_delete_waits_for_a_local_delete_in_another_pair(self):
        """Pairs can share a local_path, so it may be deleting the same files"""
        self._defer_auto_delete(auto_validate=False)
        self.pipeline.active_command_processes.append(MagicMock(filename="Show"))
        self.assertFalse(self._run_auto_commands())
        self.pipeline.active_command_processes.clear()
        self.assertTrue(self._run_auto_commands())

    def test_local_delete_drops_the_pass_of_another_pair_with_the_same_local_path(self):
        """Also when the pair it was started from has no remote copy"""
        folder = [_folder(ep1=10)]
        for auto_validate in (True, False):
            for other_remote in ([_folder(ep1=10, ep2=20)], [SystemFile("Other", 1)]):
                with self.subTest(auto_validate=auto_validate, other_remote=other_remote[0].name):
                    self._build(auto_validate=auto_validate)
                    self.persist.validated_file_names.add("Show")
                    self.persist.downloaded_file_names.add(persist_key("other", "Show"))
                    self.updater.sync_persist_to_all_builders()
                    self._other(other_remote, folder)
                    self.assertEqual((S.VALIDATED, True), self._cycle(remote=folder, local=folder)[::2])
                    process = self._start_local_delete("Show", "other")
                    self._assert_no_delete_until_scanned(process)
                    self.assertEqual(set(), self.persist.validated_file_names)

    def _other(self, remote, local):
        """What the other pair's scans return, in every cycle from now on"""
        for process, files in (
            (self.other_pc.remote_scan_process, remote),
            (self.other_pc.local_scan_process, local),
        ):
            process.pop_latest_result.return_value = files and ScannerResult(datetime.now(), files)

    def _set_local_paths(self, path: str, other_path: str):
        self.pc.local_path = self.pc.effective_local_path = path
        self.other_pc.local_path = self.other_pc.effective_local_path = other_path

    def _symlinked_folder(self) -> tuple[str, str]:
        """A new directory, and a symlink to it"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        real, link = os.path.join(tmp.name, "real"), os.path.join(tmp.name, "link")
        os.mkdir(real)
        os.symlink(real, link)
        return real, link

    def _assert_other_pairs_local_delete_holds(self, path: str, other_path: str, *, auto_validate: bool):
        """A Delete Local in the pair at `other_path` holds the remote delete of the one at `path`"""
        self._build(auto_validate=auto_validate)
        self._set_local_paths(path, other_path)
        folder = [_folder(ep1=10)]
        self._other([_folder(ep1=10, ep2=20)], folder)  # incomplete: no auto-delete of its own
        result = self._cycle(remote=folder, local=folder)
        if auto_validate:
            result = self._cycle(passed=True)
        self.assertTrue(result[2])
        self._assert_no_delete_until_scanned(self._start_local_delete("Show", "other"))

    def test_local_delete_holds_a_pair_that_reaches_the_folder_through_a_symlink(self):
        real, link = self._symlinked_folder()
        for auto_validate in (True, False):
            with self.subTest(auto_validate=auto_validate):
                self._assert_other_pairs_local_delete_holds(link, real, auto_validate=auto_validate)

    def test_local_delete_through_a_symlink_holds_the_pair_at_the_real_path(self):
        real, link = self._symlinked_folder()
        for auto_validate in (True, False):
            with self.subTest(auto_validate=auto_validate):
                self._assert_other_pairs_local_delete_holds(real, link, auto_validate=auto_validate)

    def test_symlinked_parent_directory_is_matched(self):
        real, link = self._symlinked_folder()
        os.mkdir(os.path.join(real, "tv"))
        self._assert_other_pairs_local_delete_holds(
            os.path.join(real, "tv"), os.path.join(link, "tv"), auto_validate=False
        )

    def test_local_delete_drops_the_pass_of_a_symlinked_pair(self):
        real, link = self._symlinked_folder()
        self._set_local_paths(real, link)
        folder = [_folder(ep1=10)]
        self._other(folder, folder)
        self._cycle(remote=folder, local=folder)
        self._cycle(passed=True)
        self.assertEqual({"Show"}, self.persist.validated_file_names)
        self._assert_no_delete_until_scanned(self._start_local_delete("Show", "other"))
        self.assertEqual(set(), self.persist.validated_file_names)

    def _count_stray_rows(self, path: str, other_path: str) -> int:
        """Rows for a file both pairs see locally and neither has remotely"""
        self._build()
        self._set_local_paths(path, other_path)
        local = [SystemFile("Show", 3), SystemFile("stray", 3)]
        self._other([SystemFile("X", 1)], local)
        self._cycle(remote=[SystemFile("Y", 1)], local=local)
        return sum(file.name == "stray" for file in self.registry.get_files())

    def test_local_only_file_appears_once_for_symlinked_pairs(self):
        self.assertEqual(1, self._count_stray_rows(*self._symlinked_folder()))

    def test_missing_local_paths_do_not_raise(self):
        missing = os.path.join(self._symlinked_folder()[0], "missing")
        for other_path, shared in ((missing, True), (missing + "2", False)):
            with self.subTest(shared=shared):
                self.assertEqual(1 if shared else 2, self._count_stray_rows(missing, other_path))
                self._other([_folder(ep1=10)], [_folder(ep1=10)])
                self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10)])
                self._start_local_delete("Show", "other")
                self.assertEqual(shared, "Show" in self.pc.deleted_since_scan)

    def _start_cleanup(self, name: str = "Show") -> tuple[MagicMock, MagicMock]:
        """Cleanup Local in the other pair. Returns its callback and the process class"""
        with patch("controller.command_pipeline.CleanupLocalProcess") as cleanup_process:
            return self._command(Action.CLEANUP_LOCAL, name, "other"), cleanup_process

    def _assert_cleanup_refused(self, reason: str, name: str = "Show"):
        callback, cleanup_process = self._start_cleanup(name)
        callback.on_failure.assert_called_once_with(f"Cannot clean up '{name}': {reason}")
        cleanup_process.assert_not_called()

    def _assert_cleanup_removes(self, *paths: str):
        callback, cleanup_process = self._start_cleanup()
        callback.on_success.assert_called_once_with()
        self.assertEqual(list(paths), cleanup_process.call_args.kwargs["relative_paths"])

    _SHARED = "'Default' uses the same local folder and has, or had, 'Show'"

    def test_cleanup_refused_when_another_pair_has_the_folder_remotely(self):
        """ep2 is missing from the cleaned pair's remote only"""
        both = [_folder(ep1=10, ep2=20)]
        for auto_validate in (True, False):
            with self.subTest(auto_validate=auto_validate):
                self._build(auto_validate=auto_validate)
                self._other([_folder(ep1=10, ep3=5)], both)
                self._cycle(remote=both, local=both)
                self._assert_cleanup_refused(self._SHARED)

    def test_cleanup_refused_while_another_pair_downloads_the_folder(self):
        partial = [_folder(ep1=10, ep2=7)]
        self._other([_folder(ep1=10)], partial)
        self._cycle(remote=[_folder(ep1=10, ep2=20)], local=partial, job=LftpJobStatus.State.RUNNING)
        self._assert_cleanup_refused(self._SHARED)

    def test_cleanup_refused_after_another_pairs_remote_copy_was_auto_deleted(self):
        both = [_folder(ep1=10, ep2=20)]
        self.persist.downloaded_file_names.add("Show")
        self.updater.sync_persist_to_all_builders()
        self._other([_folder(ep1=10, ep3=5)], both)
        self._cycle(remote=both, local=both)
        self.assertEqual(S.DOWNLOADED, self._cycle(remote=[SystemFile("Other", 1)])[0])
        self._assert_cleanup_refused(self._SHARED)

    def test_cleanup_refused_before_the_other_pairs_first_remote_scan(self):
        """Until then the folder is taken for a local stray of it, and gets no row"""
        local = [_folder(ep1=10, ep2=20)]
        self._other([_folder(ep1=10)], local)
        with self.assertRaises(ModelError):
            self._cycle(local=local)
        self._assert_cleanup_refused("remote listing of 'Default' unavailable")

    def test_cleanup_refused_before_the_other_pairs_first_local_scan(self):
        """It downloaded the folder and deleted the remote copy in an earlier session, so
        until that scan it has no row"""
        self.persist.downloaded_file_names.add("Show")
        self.updater.sync_persist_to_all_builders()
        self._other([_folder(ep1=10)], [_folder(ep1=10, ep2=20)])
        with self.assertRaises(ModelError):
            self._cycle(remote=[SystemFile("Other", 1)])
        self._assert_cleanup_refused(self._SHARED)

    def test_nested_cleanup_refused_when_another_pair_has_the_root(self):
        def show(*names: str) -> list[SystemFile]:
            root, extras = SystemFile("Show", len(names), True), SystemFile("Extras", len(names), True)
            for name in names:
                extras.add_child(SystemFile(name, 1))
            root.add_child(extras)
            return [root]

        self._other(show("a"), show("a", "b"))
        self._cycle(remote=[_folder(ep1=10)], local=show("a", "b"))
        self._assert_cleanup_refused(self._SHARED, "Show/Extras")

    def test_cleanup_refused_when_the_shared_folder_is_a_symlink(self):
        real, link = self._symlinked_folder()
        both = [_folder(ep1=10, ep2=20)]
        for path, other_path in ((real, link), (link, real)):
            with self.subTest(other_path=other_path):
                self._build()
                self._set_local_paths(path, other_path)
                self._other([_folder(ep1=10)], both)
                self._cycle(remote=both, local=both)
                self._assert_cleanup_refused(self._SHARED)

    def test_cleanup_allowed_when_the_other_pair_does_not_have_the_folder(self):
        """It sees the folder too, but only as a local stray"""
        real, link = self._symlinked_folder()
        local = [_folder(ep1=10, ep2=20)]
        for path, other_path in (("/local", "/local"), (real, link)):
            with self.subTest(path=path):
                self._build()
                self._set_local_paths(path, other_path)
                self._other([_folder(ep1=10)], local)
                with self.assertRaises(ModelError):  # so it gets no row
                    self._cycle(remote=[SystemFile("Other", 1)], local=local)
                self._assert_cleanup_removes("ep2")

    def test_cleanup_allowed_for_pairs_with_different_local_paths(self):
        both = [_folder(ep1=10, ep2=20)]
        self._set_local_paths("/local", "/local2")
        self._other([_folder(ep1=10)], both)
        self._cycle(remote=both, local=both)
        self._assert_cleanup_removes("ep2")

    def test_restart_after_a_local_delete_does_not_bring_the_pass_back(self):
        """What is left may be another copy, and only the scans would have dropped the pass"""
        folder = [_folder(ep1=10)]
        for ended in (False, True):
            with self.subTest(ended=ended):
                self._build()
                self._start()
                self._cycle(passed=True)
                process = self._start_local_delete("Show")
                if ended:
                    process.is_alive.return_value = False
                    self.pipeline.cleanup()
                self._build(persist=ControllerPersist.from_str(self.persist.to_str()))
                self.updater.sync_persist_to_all_builders()
                self.assertEqual((S.DOWNLOADED, True, False), self._cycle(remote=folder, local=folder))

    def test_pass_after_a_local_delete_survives_a_restart(self):
        self._build()
        self._start()
        self._cycle(passed=True)
        self._start_local_delete("Show").is_alive.return_value = False
        self.pipeline.cleanup()
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle(local=[_folder(ep1=10)]))
        self._cycle(passed=True)
        self.assertEqual({"Show"}, ControllerPersist.from_str(self.persist.to_str()).validated_file_names)

    def test_extracted_folder_is_checked_again_after_a_failed_local_delete(self):
        self.persist.extracted_file_names.add("Show")
        self.persist.validated_file_names.add("Show")
        self.updater.sync_persist_to_all_builders()
        folder = [_folder(ep1=10)]
        self.assertEqual((S.VALIDATED, False, True), self._cycle(remote=folder, local=folder))
        self._start_local_delete("Show").is_alive.return_value = False
        self.pipeline.cleanup()
        self.assertEqual((S.EXTRACTED, True, False), self._cycle(local=folder))
        self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))

    def test_manual_remote_delete_does_not_wait_for_a_local_delete(self):
        self._defer_auto_delete(auto_validate=False)
        self.pipeline.command_queue.get()
        self._start_local_delete("Show")
        self.pc.lftp_job_names = None
        with patch("controller.command_pipeline.DeleteRemoteProcess") as delete_process:
            self._command(Action.DELETE_REMOTE, "Show").on_success.assert_called_once_with()
        delete_process.return_value.start.assert_called_once_with()

    def test_lost_check_holds_the_delete_while_the_lftp_status_is_unknown(self):
        """The validate worker died, but its files aren't released before lftp answers"""
        self._build(auto_validate=False)
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, False, True), self._cycle(remote=folder, local=folder))
        self._command(Action.VALIDATE, "Show")
        self._kill_worker()
        self.pc.lftp.status.side_effect = LftpError("timed out")
        for _ in range(2):
            self.assertEqual((S.DOWNLOADED, False, False), self._cycle())
            self.assertFalse(self._run_auto_commands())
        self.assertEqual({"Show"}, self.pipeline.pending_validation_keys)

        self.pc.lftp.status.side_effect = None
        self._cycle()
        self.assertEqual(set(), self.pipeline.pending_validation_keys)

    def test_deferred_auto_delete_still_runs_when_nothing_changed(self):
        for auto_validate in (True, False):
            with self.subTest(auto_validate=auto_validate):
                self._defer_auto_delete(auto_validate=auto_validate)
                self._cycle()
                self.assertTrue(self._run_auto_commands())

    def test_manual_remote_delete_is_not_rechecked(self):
        self._cycle(remote=[_folder(ep1=10, ep2=20)], local=[_folder(ep1=10)])
        with patch("controller.command_pipeline.DeleteRemoteProcess") as delete_process:
            self._command(Action.DELETE_REMOTE, "Show").on_success.assert_called_once_with()
        delete_process.return_value.start.assert_called_once_with()

    # What the system refuses when it is out of file descriptors, processes or memory: the
    # pipes the process object opens, or the process itself (#975). Not exceptions: a reused
    # one keeps every traceback, and with it the refused processes' pipes open
    _REFUSED = (
        ("common.app_process.PipeFlag", errno.EMFILE, "Too many open files"),
        ("multiprocessing.process.BaseProcess.start", errno.EAGAIN, "try again"),
        ("multiprocessing.process.BaseProcess.start", errno.ENOMEM, "Out of memory"),
    )

    def _build_for_start_failure(self):
        self._build(auto_validate=False)
        self.config.lftp.remote_address = "host"
        self.config.lftp.remote_username = "user"
        self.config.lftp.remote_port = 22
        self.other_pc.local_path = "/elsewhere"  # or Cleanup Local waits for its remote listing
        self.assertTrue(self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10, extra=5)])[2])

    def _fill_command_processes(self):
        self.pipeline.active_command_processes = [MagicMock() for _ in range(MAX_CONCURRENT_COMMAND_PROCESSES)]

    def _assert_nothing_started(self):
        self.assertEqual([], self.pipeline.active_command_processes)
        self.assertEqual({}, self.pc.deleted_since_scan)
        self.assertEqual(set(), self.persist.validated_until_restart)

    def test_process_that_cannot_be_started_fails_the_command(self):
        for action, description in (
            (Action.DELETE_LOCAL, "local delete"),
            (Action.DELETE_REMOTE, "remote delete"),
            (Action.CLEANUP_LOCAL, "local cleanup"),
        ):
            for target, code, text in self._REFUSED:
                for at_cap in (False, True):
                    with self.subTest(action=action, error=text, at_cap=at_cap):
                        self._build_for_start_failure()
                        with patch(target, side_effect=OSError(code, text)):
                            if at_cap:
                                self._fill_command_processes()
                                callback = self._command(action, "Show")
                                self.assertEqual([], callback.mock_calls)
                                self.pipeline.active_command_processes = []
                                self.pipeline.step()
                            else:
                                callback = self._command(action, "Show")
                        callback.on_failure.assert_called_once_with(
                            f"Failed to start {description} for 'Show': [Errno {code}] {text}"
                        )
                        callback.on_success.assert_not_called()
                        self._assert_nothing_started()
                        self.assertTrue(self.pipeline.command_queue.empty())

                        with patch("multiprocessing.process.BaseProcess.start"):
                            self._command(action, "Show").on_success.assert_called_once_with()
                        self.assertEqual(1, len(self.pipeline.active_command_processes))

    def test_process_that_cannot_be_started_leaves_no_pipe_open(self):
        for action in (Action.DELETE_LOCAL, Action.DELETE_REMOTE, Action.CLEANUP_LOCAL):
            with self.subTest(action=action):
                self._build_for_start_failure()
                opened = []

                def open_pipe(duplex, opened=opened, pipe=multiprocessing.Pipe):
                    ends = pipe(duplex)
                    opened.extend(ends)
                    return ends

                with (
                    patch("multiprocessing.Pipe", open_pipe),
                    patch("multiprocessing.process.BaseProcess.start", side_effect=OSError(errno.EAGAIN, "try again")),
                ):
                    self._command(action, "Show").on_failure.assert_called_once()
                self.assertEqual([True] * 4, [end.closed for end in opened])

    def test_log_of_processes_that_cannot_be_started_holds_no_file_descriptors(self):
        """The web UI's log cache keeps records for seconds"""
        self._build_for_start_failure()
        self.pipeline._logger = logging.Logger("cached")
        self.pipeline._logger.addHandler(CachedQueueLogHandler(3000))
        for _ in range(20):
            self.pipeline.queue(Controller.Command(Action.DELETE_LOCAL, "Show"))

        def refuse():
            raise OSError(errno.EMFILE, "Too many open files")

        before = len(os.listdir("/dev/fd"))
        with patch("common.app_process.PipeFlag", refuse):
            self.pipeline.step()
        self.assertEqual(before, len(os.listdir("/dev/fd")))

    def test_auto_delete_that_cannot_be_started_is_retried(self):
        """AutoQueue sends it once. The wait doubles up to a minute"""
        for target, code, text in self._REFUSED:
            for at_cap in (False, True):
                with self.subTest(error=text, at_cap=at_cap):
                    self._build_for_start_failure()
                    self.pipeline.queue(self.queue_command.call_args[0][0])
                    if at_cap:
                        self._fill_command_processes()
                        self.pipeline.step()
                        self.pipeline.active_command_processes = []
                    tries = []
                    with patch("time.monotonic") as clock:
                        clock.side_effect = lambda: self.now

                        def refuse(*_args, tries=tries, code=code, text=text):
                            tries.append(self.now)
                            raise OSError(code, text)

                        with patch(target, side_effect=refuse):
                            for _ in range(500):  # cycles of 0.5 s
                                self.pipeline.step()
                                self._assert_nothing_started()
                                self.now += 0.5
                        waits = [after - before for before, after in itertools.pairwise(tries)]
                        self.assertEqual([2, 4, 8, 16, 32, 60, 60, 60], waits)
                        self.logger.error.assert_called_once()

                        self.assertFalse(self._cycle()[2])
                        self.assertFalse(self._run_auto_commands())
                        self.now += 60
                        self.assertTrue(self._run_auto_commands())
                    self.assertTrue(self.pipeline.command_queue.empty())

    def test_auto_delete_sent_again_while_one_waits_runs_no_more_than_once(self):
        """Downloaded, then checked by the user: AutoQueue sends one for each state"""
        self._build_for_start_failure()
        self.pipeline.queue(self.queue_command.call_args[0][0])
        with (
            patch("time.monotonic", lambda: self.now),
            patch("multiprocessing.process.BaseProcess.start", side_effect=OSError(errno.EAGAIN, "try again")) as start,
        ):
            self.pipeline.step()
            self._command(Action.VALIDATE, "Show")
            self.assertTrue(self._cycle(passed=True)[2])
            self.pipeline.queue(self.queue_command.call_args[0][0])
            self.pipeline.step()
            self.now += 60
            start.side_effect = None
            for _ in range(3):  # the remote scan that shows it deleted isn't back yet
                self.pipeline.step()
                self.pipeline.cleanup()
        self.assertEqual(2, start.call_count)  # the refused one, and one more
        self.assertTrue(self.pipeline.command_queue.empty())

    def test_auto_delete_outlives_a_manual_one_that_cannot_be_started(self):
        """Both wait at the process cap. The manual one isn't retried, so it can't stand in for the other"""
        self._build_for_start_failure()
        self._fill_command_processes()
        callback = self._command(Action.DELETE_REMOTE, "Show")
        self.pipeline.queue(self.queue_command.call_args[0][0])
        self.pipeline.step()
        self.pipeline.active_command_processes = []
        with patch("time.monotonic", lambda: self.now):
            with patch("multiprocessing.process.BaseProcess.start", side_effect=OSError(errno.EAGAIN, "try again")):
                self.pipeline.step()
            callback.on_failure.assert_called_once()
            self.now += 60
            self._cycle()
            self.assertTrue(self._run_auto_commands())

    def test_waiting_auto_delete_is_dropped_when_no_longer_ready(self):
        self._build_for_start_failure()
        self.pipeline.queue(self.queue_command.call_args[0][0])
        with patch("multiprocessing.process.BaseProcess.start", side_effect=OSError(errno.EAGAIN, "try again")):
            self.pipeline.step()
        self._cycle(remote=[_folder(ep1=10, ep2=20)])
        self.assertFalse(self._run_auto_commands())
        self.assertTrue(self.pipeline.command_queue.empty())

    def test_auto_queue_waits_for_the_roots_validation(self):
        self._build(auto_queue=True)
        self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10)])
        # Grows twice while the check waits its turn: AutoQueue sends a Queue each time
        for grown in (_folder(ep1=10, ep2=20), _folder(ep1=10, ep2=20, ep3=30)):
            self.assertEqual((S.DEFAULT, False, False), self._cycle(remote=[grown]))
            self.queue_command.assert_called_once()
            self._run_auto_commands()
        self._command(Action.QUEUE, "Show").on_failure.assert_called_once_with("A validation is in progress for 'Show'")
        self.pc.lftp.queue.assert_not_called()
        holding = [c for c in self.logger.info.call_args_list if c[0][0].startswith("Holding queue")]
        self.assertEqual(1, len(holding))

        # With staging on, the result starts the root's move
        self._cycle(passed=True)
        self.pipeline.active_move_processes.append(MagicMock(pair_id=None, file_name="Show"))
        self._run_auto_commands()
        self.pc.lftp.queue.assert_not_called()

        self.pipeline.active_move_processes.clear()
        self._run_auto_commands()
        self.pc.lftp.queue.assert_called_once_with("Show", True, exclude_patterns=[])
        self.assertTrue(self.pipeline.command_queue.empty())

    def test_corrupt_survives_a_recheck_that_errors_after_validation_is_turned_off(self):
        for setting in ("auto_validate", "enabled"):
            with self.subTest(setting=setting):
                self._build()
                self._start()
                self._cycle(failed=self._error(mismatch=True))
                self._command(Action.VALIDATE, "Show").on_success.assert_called_once_with()
                self._cycle(validating=True)
                self._cycle(failed=self._error())
                self.now += 60
                self.assertEqual((S.CORRUPT, False, False), self._cycle())  # not retried by itself
                self._cycle(validating=True)
                setattr(self.config.validate, setting, False)
                self.assertEqual((S.CORRUPT, False, False), self._cycle(failed=self._error()))

    def test_held_auto_queue_and_a_new_one_start_one_job(self):
        self._build(auto_queue=True)
        self._start()
        self._cycle(remote=[_folder(ep1=10, ep2=20)])
        self._run_auto_commands()
        # The remote grows again in the update that applies the result
        self._cycle(remote=[_folder(ep1=10, ep2=20, ep3=30)], passed=True)
        self.queue_command.assert_called_once()
        self._run_auto_commands()
        self.pc.lftp.queue.assert_called_once()

    def test_held_auto_queue_is_dropped_by_a_local_delete(self):
        for held_first in (True, False):
            with self.subTest(held_first=held_first):
                self._build(auto_queue=True)
                self._start()
                self._cycle(remote=[_folder(ep1=10, ep2=20)])
                if held_first:
                    self._run_auto_commands()
                self.pipeline.queue(Controller.Command(Action.DELETE_LOCAL, "Show"))
                with patch("controller.command_pipeline.DeleteLocalProcess") as delete_process:
                    self._run_auto_commands()
                delete_process.return_value.start.assert_called_once_with()
                self._cycle(failed=self._error())
                self._run_auto_commands()
                self.pc.lftp.queue.assert_not_called()

    def test_held_auto_queue_is_kept_during_another_pairs_local_delete(self):
        """Also with a shared local_path, where that delete is noted for this pair too"""
        self._build(auto_queue=True)
        self._start()
        self._other([_folder(ep1=10)], [_folder(ep1=10)])
        self._cycle(remote=[_folder(ep1=10, ep2=20)])
        self._run_auto_commands()
        self._start_local_delete("Show", "other")
        self.assertIn("Show", self.pc.deleted_since_scan)
        self._cycle(passed=True)
        self._run_auto_commands()
        self.pc.lftp.queue.assert_called_once()

    def test_auto_queue_during_a_local_delete_of_the_root_is_dropped(self):
        # The second has no remote copy when the delete starts
        for remote in (_folder(ep1=10), SystemFile("Other", 1)):
            with self.subTest(remote=remote.name):
                self._build(auto_validate=False, auto_queue=True)
                self._cycle(remote=[remote], local=[_folder(ep1=10)])
                process = self._start_local_delete("Show")
                self._cycle(remote=[_folder(ep1=10, ep2=20)])
                self.assertEqual(Action.QUEUE, self.queue_command.call_args[0][0].action)
                self._run_auto_commands()
                self.assertTrue(self.pipeline.command_queue.empty())
                self.logger.info.assert_called_with("Dropping queue of 'Show': a local delete of it is running")

                process.is_alive.return_value = False
                self.pipeline.cleanup()
                self._cycle(local=[SystemFile("Other", 1)])
                self._run_auto_commands()
                self.pc.lftp.queue.assert_not_called()
                self.logger.warning.assert_not_called()

    def _assert_auto_queue_waits_for(self, process: MagicMock):
        """Held while `process` runs, however often the remote grows, then one job"""
        self.logger.info.reset_mock()
        for grown in (_folder(ep1=10, ep2=20), _folder(ep1=10, ep2=20, ep3=30), None):
            self._cycle(remote=grown and [grown])
            self._run_auto_commands()
        self.pc.lftp.queue.assert_not_called()
        holding = [c for c in self.logger.info.call_args_list if c[0][0].startswith("Holding queue")]
        self.assertEqual(1, len(holding))

        process.is_alive.return_value = False
        self.pipeline.cleanup()
        self._run_auto_commands()
        self.pc.lftp.queue.assert_called_once_with("Show", True, exclude_patterns=[])
        self.assertTrue(self.pipeline.command_queue.empty())
        self.logger.warning.assert_not_called()

    def test_auto_queue_waits_for_a_nested_local_delete(self):
        self._build(auto_validate=False, auto_queue=True)
        self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10)])
        self._assert_auto_queue_waits_for(self._start_local_delete("Show/ep1"))

    def test_auto_queue_waits_for_a_local_cleanup(self):
        self._build(auto_validate=False, auto_queue=True)
        self._set_local_paths("/local", "/local2")
        self._cycle(remote=[_folder(ep1=10)], local=[_folder(ep1=10, stray=5)])
        with patch("controller.command_pipeline.CleanupLocalProcess") as cleanup_process:
            self._command(Action.CLEANUP_LOCAL, "Show").on_success.assert_called_once_with()
        self._assert_auto_queue_waits_for(cleanup_process.return_value)

    def test_queue_is_accepted_beside_an_unrelated_delete(self):
        def delete_remote():
            with patch("controller.command_pipeline.DeleteRemoteProcess"):
                self._command(Action.DELETE_REMOTE, "Show").on_success.assert_called_once_with()

        for name, start_delete, queued in (
            ("sibling", lambda: self._start_local_delete("Show/ep1"), "Show/ep10"),
            ("other pair", lambda: self._start_local_delete("Show", "other"), "Show"),
            ("remote", delete_remote, "Show"),
        ):
            with self.subTest(name):
                self._build(auto_validate=False)
                self._set_local_paths("/local", "/local2")
                self._other([_folder(ep1=10)], [_folder(ep1=10)])
                self._cycle(remote=[_folder(ep1=10, ep10=20)], local=[_folder(ep1=10)])
                start_delete()
                self.assertEqual(1, len(self.pipeline.active_command_processes))
                self._command(Action.QUEUE, queued).on_success.assert_called_once_with()
                self.pc.lftp.queue.assert_called_once()

    def _requeue_corrupt_without_local_copy(self, *, validation_enabled: bool = True):
        self._validated_then_auto_validate_off(failed=self._error(mismatch=True))
        self.config.validate.enabled = validation_enabled
        self.assertEqual((S.DEFAULT, False, False), self._cycle(local=[SystemFile("Other", 1)]))
        self._command(Action.QUEUE, "Show").on_success.assert_called_once_with()
        self._cycle(job=LftpJobStatus.State.RUNNING)
        return self._cycle(local=[_folder(ep1=10)])

    def test_corrupt_ends_when_the_file_is_downloaded_from_scratch(self):
        """Delete Local, then Queue. The only way out with validation turned off."""
        for enabled in (True, False):
            with self.subTest(validation_enabled=enabled):
                self.assertEqual(
                    (S.DOWNLOADED, False, True), self._requeue_corrupt_without_local_copy(validation_enabled=enabled)
                )

    def test_corrupt_stays_when_only_the_local_scan_is_missing(self):
        """After a restart AutoQueue can queue the file before the first local scan: lftp skips the bad copy"""
        for on_disk in ("/local/Show", "/local/Show.lftp"):
            with (
                self.subTest(on_disk=on_disk),
                patch("controller.command_pipeline.os.path.exists", side_effect={on_disk}.__contains__),
            ):
                self.assertEqual((S.CORRUPT, False, False), self._requeue_corrupt_without_local_copy())

    def test_manual_validate_checks_the_copy_that_holds_the_root(self):
        """With staging on, that is local_path once the root has moved"""
        for in_staging, expected in ((set[str](), "/local"), ({"/staging/Show"}, "/staging")):
            with self.subTest(expected=expected):
                self._build(staging=True)
                self._start()
                self._scan_staging(in_staging)
                self._cycle(failed=self._error(mismatch=True))
                self.validate.validate.reset_mock()
                with patch("controller.command_pipeline.os.path.exists", side_effect=in_staging.__contains__):
                    self._command(Action.VALIDATE, "Show")
                self.assertEqual(expected, self.validate.validate.call_args[0][0].local_path)

    def test_requeued_corrupt_root_waits_for_a_nested_move(self):
        for auto_extract in (False, True):
            with self.subTest(auto_extract=auto_extract):
                self._build(staging=True, auto_validate=False)
                self.config.autoqueue.auto_extract = auto_extract
                self.pc.active_scan_received = True
                self.persist.corrupt_file_names.add("Show")
                self.updater.sync_persist_to_all_builders()
                folder = [_folder(**{"ep1.rar": 10})]
                self._cycle(remote=folder, local=folder)
                self._command(Action.QUEUE, "Show").on_success.assert_called_once_with()
                self._cycle(job=LftpJobStatus.State.RUNNING)
                with patch.object(self.pipeline, "spawn_move_process") as move:
                    self.pipeline.active_move_processes = [MagicMock(pair_id=None, file_name="Show/ep0")]
                    self.assertEqual((S.CORRUPT, False, False), self._cycle())
                    move.assert_not_called()
                    self.pipeline.active_move_processes = []
                    self._cycle()
                    move.assert_called_once_with("Show", self.pc)

    def _scan_staging(self, in_staging):
        """The next cycles have a staging scan, which lists the root if it is there"""
        self.pc.active_scan_process.pop_latest_result.return_value = ScannerResult(
            timestamp=datetime.now(), files=[_folder(ep1=10)] if in_staging else []
        )

    def _start(self):
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle(remote=folder, local=folder))

    def _assert_retried_after(self, delay: int):
        """The check that is running now fails; the next one is requested `delay` seconds later"""
        self._cycle(validating=True)
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(failed=self._error()))
        self.now += delay - 1
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle())
        self.now += 1
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def _kill_worker(self):
        self.validate.recreate_if_dead.return_value = True
        self.pipeline.propagate_exceptions()
        self.validate.recreate_if_dead.return_value = False

    def _requested(self) -> list[str]:
        return sorted(call[0][0].name for call in self.validate.validate.call_args_list)

    def test_retry_delay_doubles_up_to_half_an_hour(self):
        self._start()
        for delay in (60, 120, 240, 480, 960, 1800, 1800):
            self._assert_retried_after(delay)

    def test_retry_delay_starts_over_after_a_result(self):
        for result in ({"passed": True}, {"failed": self._error(mismatch=True)}):
            with self.subTest(result=result):
                self._build()
                self._start()
                self._assert_retried_after(60)
                self._assert_retried_after(120)
                self._cycle(**result)
                self.persist.validated_file_names.clear()
                self.persist.corrupt_file_names.clear()
                self.updater.sync_persist_to_all_builders()
                self.assertEqual((S.DOWNLOADED, True, False), self._cycle())
                self._assert_retried_after(60)

    def test_queueing_or_validating_by_hand_ends_the_retry_delay(self):
        for action, filename in ((Action.QUEUE, "Show"), (Action.QUEUE, "Show/ep1"), (Action.VALIDATE, "Show")):
            with self.subTest(action=action, filename=filename):
                self._build()
                self._start()
                self._assert_retried_after(60)
                self._cycle(failed=self._error())
                self.validate.validate.reset_mock()

                self._command(action, filename).on_success.assert_called_once_with()
                if action == Action.VALIDATE:
                    self.validate.validate.assert_called_once()
                    self.assertEqual((S.DOWNLOADED, False, False), self._cycle())
                else:
                    self.assertEqual((S.DOWNLOADED, True, False), self._cycle())
                self._assert_retried_after(60)

    def test_error_before_the_file_was_seen_validating_is_retried(self):
        self._start()
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(failed=self._error()))
        self.now += 60
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def test_error_during_extraction_is_retried_once_extracted(self):
        for root in (SystemFile("Show", 10), _folder(ep1=10)):
            with self.subTest(is_dir=root.is_dir):
                self._build()
                self._cycle(remote=[root], local=[root])
                self._cycle(failed=self._error())
                self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Show", root.is_dir)]
                self.assertEqual((S.EXTRACTED, False, False), self._cycle())
                self.extract.pop_completed.return_value = []
                self.now += 60
                self.assertEqual((S.EXTRACTED, True, False), self._cycle())

    def test_folder_extracted_while_another_file_is_checked_is_validated(self):
        movie, show = SystemFile("Movie", 5), _folder(ep1=10)
        self._cycle(remote=[movie, show], local=[movie])
        self.assertEqual(["Movie"], self._requested())
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(local=[movie, show]))
        self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Show", True)]
        self.assertEqual((S.EXTRACTED, False, False), self._cycle())
        self.extract.pop_completed.return_value = []
        self._cycle(passed="Movie")
        self.assertEqual([Action.DELETE_REMOTE], [c[0][0].action for c in self.queue_command.call_args_list])
        self.assertEqual("Movie", self.queue_command.call_args[0][0].filename)
        self.assertEqual(["Show"], self._requested())
        self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))

    def test_folder_extracted_in_an_earlier_session_is_not_validated(self):
        self.persist.extracted_file_names.add("Show")
        self.updater.sync_persist_to_all_builders()
        folder = [_folder(ep1=10)]
        self.assertEqual((S.EXTRACTED, False, False), self._cycle(remote=folder, local=folder))

    def test_local_scan_landing_before_the_remote_one_is_validated(self):
        self.persist.downloaded_file_names.add("Show")
        self.updater.sync_persist_to_all_builders()
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(local=folder))
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle(remote=folder))

    def test_dead_worker_releases_the_row_and_its_queue(self):
        """Neither the root it was checking nor one waiting behind it is left behind"""
        files = [_folder(ep1=10), SystemFile("Movie", 5)]
        self._start()
        self.assertEqual((S.VALIDATING, False, False), self._cycle(remote=files, local=files, validating=True))
        self._command(Action.VALIDATE, "Movie").on_success.assert_called_once_with()

        self._kill_worker()
        # The new worker has no status to report until it gets a request
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle(validating=None))
        first = self._requested()
        self._cycle(passed=first[0])
        self.assertEqual(["Movie", "Show"], sorted(first + self._requested()))

    def test_dead_worker_does_not_leave_the_row_refusing_validate(self):
        self._start()
        self._cycle(validating=True)
        self.config.validate.auto_validate = False
        self._kill_worker()
        self._cycle(validating=None)
        self._command(Action.VALIDATE, "Show").on_success.assert_called_once_with()

    def test_validation_that_keeps_killing_the_worker_is_delayed(self):
        self._start()
        self._kill_worker()
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())
        self._kill_worker()
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle())
        self.now += 60
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def test_root_extracted_while_held_is_validated(self):
        self._build(staging=True)
        self.pipeline.active_move_processes = [MagicMock(pair_id=None, file_name="Show/ep1")]
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=folder, local=folder))
        self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Show", True)]
        self.assertEqual((S.EXTRACTED, False, False), self._cycle())
        self.extract.pop_completed.return_value = []

        self.pipeline.active_move_processes = []
        self.assertEqual((S.EXTRACTED, True, False), self._cycle())

    def test_staging_move_follows_the_validation(self):
        self._build(staging=True)
        with patch.object(self.pipeline, "spawn_move_process") as move:
            self._start()
            self._cycle(validating=True)
            move.assert_not_called()
            self.assertEqual((S.VALIDATED, False, True), self._cycle(passed=True))
            move.assert_called_once_with("Show", self.pc)

    def test_nothing_is_requested_without_an_lftp_status(self):
        """The row may predate a job that was just queued on it"""
        self.pc.lftp.status.side_effect = LftpError("x")
        folder = [_folder(ep1=10)]
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=folder, local=folder))
        self.pc.lftp.status.side_effect = None
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def test_empty_remote_folder_with_no_local_copy_is_not_validated(self):
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=[_folder()]))

    LIBRARY = tuple(f"Old{i}" for i in range(8))

    def _load_library(self) -> list[SystemFile]:
        files = [_folder(ep1=10), *(SystemFile(name, 5) for name in self.LIBRARY)]
        self._cycle(remote=files, local=files)
        return files

    def test_existing_files_are_validated_one_at_a_time(self):
        self._load_library()
        checked: list[str] = []
        while requested := self._requested():
            self.assertEqual(1, len(requested))
            self.assertEqual(set(requested), self.pipeline.pending_validation_keys)
            self._cycle()
            self.assertEqual([], self._requested())
            checked += requested
            self._cycle(passed=requested[0])
        self.assertEqual(sorted(["Show", *self.LIBRARY]), sorted(checked))

    def test_new_download_is_validated_before_existing_files(self):
        files = self._load_library()
        running = self._requested()[0]
        new = SystemFile("New", 5)
        self._cycle(remote=[*files, new])
        self._command(Action.QUEUE, "New").on_success.assert_called_once_with()
        self._cycle(local=[*files, new])
        self.assertEqual([], self._requested())
        self._cycle(passed=running)
        self.assertEqual(["New"], self._requested())

    def test_root_waiting_in_staging_is_validated_before_existing_files(self):
        self._build(staging=True)
        self.pc.pending_completion = {"Old5"}
        self._load_library()
        self.assertEqual(["Old5"], self._requested())

    def test_turning_auto_validate_off_stops_the_backlog(self):
        self._load_library()
        running = self._requested()[0]
        self.config.validate.auto_validate = False
        self.assertEqual({running}, self.pipeline.pending_validation_keys)
        self._cycle(passed=running)
        self._cycle()
        self.assertEqual([], self._requested())
        self.assertEqual(set(), self.pipeline.pending_validation_keys)

    def test_validation_that_kills_the_worker_does_not_starve_the_others(self):
        self._load_library()
        killer = self._requested()
        self._kill_worker()
        self._cycle(validating=None)
        self.assertEqual(killer, self._requested())
        self._kill_worker()
        self._cycle(validating=None)
        self.assertEqual(1, len(self._requested()))
        self.assertNotEqual(killer, self._requested())

    def test_manual_validate_is_not_delayed_by_an_automatic_one(self):
        self._load_library()
        waiting = next(name for name in self.LIBRARY if name not in self._requested())
        self.validate.validate.reset_mock()
        self._command(Action.VALIDATE, waiting).on_success.assert_called_once_with()
        self.assertEqual([waiting], self._requested())

    def test_queue_refusal_ends_after_the_validate_worker_died(self):
        """With auto-validate on the lost check is requested again, so once that has ended"""
        self._start()
        self._kill_worker()
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle(validating=None))
        self._command(Action.QUEUE, "Show").on_failure.assert_called_once()
        self._cycle(failed=self._error())
        self._command(Action.QUEUE, "Show").on_success.assert_called_once_with()

        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())
        self._cycle(passed=True)
        self._command(Action.QUEUE, "Show").on_success.assert_called_once_with()

    def test_not_requested_while_a_command_changes_the_root(self):
        for filename in ("Show", "Show/ep1"):
            with self.subTest(filename=filename):
                self._build()
                self.pipeline.active_command_processes = [MagicMock(filename=filename)]
                folder = [_folder(ep1=10)]
                self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=folder, local=folder))
                self.pipeline.active_command_processes = []
                self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def test_not_requested_while_a_nested_download_waits_for_its_move(self):
        self._build(staging=True)
        self.pc.staged_nested = {"Show/ep1"}
        folder = [_folder(ep1=10)]
        with patch.object(self.pipeline, "in_staging", return_value=True):
            self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=folder, local=folder))
        self.pc.staged_nested = set()
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def test_not_requested_while_lftp_lists_a_nested_job(self):
        """A nested folder reads Downloaded as soon as its files are complete, its job still listed"""
        season = SystemFile("S1", 10, True)
        season.add_child(SystemFile("ep1", 10))
        show = SystemFile("Show", 10, True)
        show.add_child(season)
        job = LftpJobStatus(1, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "Show/S1", "")
        self.pc.lftp.status.side_effect = lambda: [job]
        self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=[show], local=[show]))
        self.pc.lftp.status.side_effect = None
        self.assertEqual((S.DOWNLOADED, True, False), self._cycle())

    def test_validates_the_copy_that_holds_the_root(self):
        for in_staging, expected in (({"/staging/Show"}, "/staging"), (set[str](), "/local")):
            with self.subTest(expected=expected):
                self._build(staging=True)
                self._scan_staging(in_staging)
                with patch("controller.command_pipeline.os.path.exists", side_effect=in_staging.__contains__):
                    self._start()
                self.assertEqual(expected, self.validate.validate.call_args[0][0].local_path)

    def test_excluded_remote_only_file_does_not_fail_an_automatic_validation(self):
        """The automatic request, run by the real worker code: 'x.nfo' was never downloaded."""
        self.config.general.exclude_patterns = "*.nfo"
        worker = ValidateProcess()
        self.addCleanup(worker.close_queues)
        ssh = MagicMock()
        ssh.shell.side_effect = lambda cmd, **_: (
            b"./ep1\0./x.nfo\0" if "find" in cmd else b"b026324c6904b2a9cb4b88d6d61c81d1  ep1"
        )
        with tempfile.TemporaryDirectory() as local:
            self.pc.local_path = self.pc.effective_local_path = local
            os.mkdir(os.path.join(local, "Show"))
            with open(os.path.join(local, "Show", "ep1"), "w") as f:
                f.write("1\n")
            self.config.validate.algorithm = "md5"
            self._cycle(remote=[_folder(**{"ep1": 2, "x.nfo": 5})], local=[_folder(ep1=2)])
            self.validate.validate.assert_called_once()
            with patch.object(worker, "_create_ssh", return_value=ssh):
                worker._validate_file(self.validate.validate.call_args[0][0])  # raises on a mismatch

    def test_stopped_archive_is_not_auto_extracted_or_announced_when_its_remote_is_gone(self):
        """The arr scan and the "download complete" notification fire on a row turning Downloaded (#852)"""
        self._build(auto_validate=False, auto_extract=True)
        listener = MagicMock()
        self.registry.add_listener(listener)
        self._cycle(remote=[_folder(**{"a.rar": 20})], job=LftpJobStatus.State.RUNNING)
        self._cycle(local=[_folder(**{"a.rar": 5})], job=LftpJobStatus.State.RUNNING)
        self._cycle()
        self._cycle(remote=[SystemFile("Movie", 5)])
        self.assertTrue(self.registry.get_file("Show").is_extractable)
        self.queue_command.assert_not_called()
        states = [c[0][1].state for c in listener.file_updated.call_args_list]
        self.assertEqual({S.DOWNLOADING, S.DEFAULT}, set(states))

    def test_root_that_will_not_be_validated_any_more_leaves_staging(self):
        for reason in ("turned off", "remote copy gone"):
            with self.subTest(reason=reason):
                self._build(staging=True)
                self.pc.pending_completion = {"Show"}

                def spawn(name: str, _pc: PairContext, moved: set[str] = self.pipeline.moved_file_keys):
                    moved.add(name)

                with patch.object(self.pipeline, "spawn_move_process", side_effect=spawn) as move:
                    self.pipeline.active_command_processes = [MagicMock(filename="Show/ep1")]
                    folder = [_folder(ep1=10)]
                    self.assertEqual((S.DOWNLOADED, False, False), self._cycle(remote=folder, local=folder))
                    move.assert_not_called()
                    if reason == "turned off":
                        self.config.validate.auto_validate = False
                        self._cycle()
                    else:
                        self._cycle(remote=[SystemFile("Movie", 5)])
                    move.assert_called_once_with("Show", self.pc)
