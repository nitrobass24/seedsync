# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

from common import Config, Status
from controller import AutoQueue, AutoQueuePersist, Controller
from controller.command_pipeline import CommandPipeline
from controller.controller_persist import ControllerPersist
from controller.model_builder import ModelBuilder
from controller.model_registry import ModelRegistry
from controller.model_updater import ModelUpdater
from controller.pair_context import PairContext
from controller.persist_sync import PersistSync
from controller.scan.scanner_process import ScannerResult
from controller.validate.validate_process import (
    ValidateCompletedResult,
    ValidateFailedResult,
    ValidateStatus,
    ValidateStatusResult,
)
from model import Model, ModelFile
from system import SystemFile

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

    def setUp(self):
        self._build()

    def _build(self, *, auto_validate: bool = True):
        self.config = Config()
        self.config.general.exclude_patterns = ""
        self.config.controller.use_staging = False
        self.config.controller.enable_nested_navigation = True
        self.config.autoqueue.enabled = False
        self.config.autoqueue.patterns_only = False
        self.config.autoqueue.auto_extract = False
        self.config.autoqueue.auto_delete_remote = True
        self.config.validate.enabled = True
        self.config.validate.auto_validate = auto_validate
        context = MagicMock()
        context.config = self.config
        context.status = Status()
        context.args.umask = None
        context.path_pairs_config = None
        context.logger = logging.getLogger(self.__class__.__name__)

        self.pc = PairContext(
            pair_id=None,
            name="Default",
            remote_path="/remote",
            local_path="/local",
            effective_local_path="/local",
            lftp=MagicMock(),
            active_scanner=MagicMock(),
            local_scanner=MagicMock(),
            remote_scanner=MagicMock(),
            active_scan_process=MagicMock(),
            local_scan_process=MagicMock(),
            remote_scan_process=MagicMock(),
            model_builder=ModelBuilder(),
        )
        self.pc.active_scan_process.pop_latest_result.return_value = None
        self.persist = ControllerPersist()
        self.registry = ModelRegistry(Model())
        extract = MagicMock()
        extract.worker.pop_latest_statuses.return_value = None
        extract.pop_completed.return_value = []
        extract.pop_failed.return_value = []
        self.validate = MagicMock()
        self.logger = MagicMock()
        sync = PersistSync([self.pc], self.persist)
        self.pipeline = CommandPipeline(
            pair_contexts=[self.pc],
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
        self.updater = ModelUpdater(
            pair_contexts=[self.pc],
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
        self.queue_command = controller.queue_command
        self.auto_queue = AutoQueue(context, AutoQueuePersist(), controller)

    def _cycle(self, *, remote=None, local=None, validating=False, passed=False, failed=None):
        """One update + auto-queue cycle. Returns (root state, validation queued, remote delete sent)."""
        now = datetime.now()
        for process, files in ((self.pc.remote_scan_process, remote), (self.pc.local_scan_process, local)):
            process.pop_latest_result.return_value = files and ScannerResult(timestamp=now, files=files)
        self.pc.lftp.status.return_value = []
        statuses = [ValidateStatus("Show", True, ValidateStatus.State.VALIDATING)] if validating else []
        self.validate.worker.pop_latest_statuses.return_value = ValidateStatusResult(now, statuses)
        self.validate.pop_completed.return_value = [ValidateCompletedResult(now, "Show", True)] if passed else []
        self.validate.pop_failed.return_value = [failed] if failed else []
        self.validate.validate.reset_mock()
        self.queue_command.reset_mock()
        self.updater.update()
        self.auto_queue.process()
        deletes = [c for c in self.queue_command.call_args_list if c[0][0].action == Action.DELETE_REMOTE]
        return self.registry.get_file("Show").state, self.validate.validate.called, bool(deletes)

    def _command(self, action, filename):
        command = Controller.Command(action, filename)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()
        return callback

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
            self.assertEqual((S.DOWNLOADED, True, False), self._cycle(failed=self._error()))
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
