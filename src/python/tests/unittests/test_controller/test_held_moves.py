# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import os
import shutil
import tempfile
import unittest
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from common import Status
from controller.command_pipeline import CommandPipeline
from controller.commands import Command
from controller.controller_persist import ControllerPersist
from controller.delete import CleanupLocalProcess, DeleteLocalProcess
from controller.extract import ExtractFailedResult, ExtractStatus, ExtractStatusResult
from controller.model_builder import ModelBuilder
from controller.model_registry import ModelRegistry
from controller.model_updater import ModelUpdater
from controller.move import MoveProcess
from controller.pair_context import PairContext
from controller.persist_keys import persist_key
from controller.scan.scanner_process import ScannerResult
from controller.validate import (
    ValidateCompletedResult,
    ValidateFailedResult,
    ValidateStatus,
    ValidateStatusResult,
)
from controller.validation_retries import ValidationRetries
from lftp import LftpJobStatus
from model import Model, ModelFile
from system import SystemFile, SystemScanner


class _InlineProcess:
    """Does the work in start(), then reads as still running until `done`."""

    def start(self):
        self.done = False
        self.run_once()

    def is_alive(self):
        return not self.done

    def join(self, timeout=None):
        pass


class _InlineMove(_InlineProcess, MoveProcess):
    pass


class _InlineDelete(_InlineProcess, DeleteLocalProcess):
    pass


class _InlineCleanup(_InlineProcess, CleanupLocalProcess):
    pass


class TestHeldMoves(unittest.TestCase):
    """What becomes of a held staging move while the model changes around it:
    real pipeline, updater, model and files, driven one controller cycle at a
    time. Child processes do their work in start()."""

    @override
    def setUp(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        self.staging = os.path.join(root, "staging", "pair-1")
        self.local = os.path.join(root, "local")
        os.makedirs(self.local)
        for path in ("Show/a.rar", "Show/Sub/b.bin"):
            self._write(self.staging, path)
        for name, cls in (
            ("MoveProcess", _InlineMove),
            ("DeleteLocalProcess", _InlineDelete),
            ("CleanupLocalProcess", _InlineCleanup),
        ):
            patcher = patch(f"controller.command_pipeline.{name}", cls)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.pc = PairContext(
            pair_id="pair-1",
            name="Pair",
            remote_path="/remote",
            local_path=self.local,
            effective_local_path=self.staging,
            lftp=MagicMock(),
            active_scanner=MagicMock(),
            local_scanner=MagicMock(),
            remote_scanner=MagicMock(),
            active_scan_process=MagicMock(),
            local_scan_process=MagicMock(),
            remote_scan_process=MagicMock(),
            model_builder=ModelBuilder(pair_id="pair-1"),
        )
        self.pc.pending_completion = {"Show"}
        self.pc.lftp.status.return_value = []

        self.context = MagicMock()
        self.context.status = Status()
        self.context.args.umask = None
        config = self.context.config
        config.controller.use_staging = True
        config.controller.staging_path = os.path.join(root, "staging")
        config.controller.enable_nested_navigation = True
        config.validate.enabled = True
        config.validate.auto_validate = True
        config.autoqueue.auto_extract = False
        config.autoqueue.auto_delete_remote = False
        config.general.exclude_patterns = ""

        self.persist = ControllerPersist()
        self.persist.downloaded_file_names.add(persist_key("pair-1", "Show"))
        self.extract_process, self.validate_process = MagicMock(), MagicMock()
        for process in (self.extract_process, self.validate_process):
            process.worker.pop_latest_statuses.return_value = None
            process.pop_completed.return_value = []
            process.pop_failed.return_value = []
        registry = ModelRegistry(Model())
        mp_logger = MagicMock(log_level=logging.INFO)
        self.pipeline = CommandPipeline(
            pair_contexts=[self.pc],
            registry=registry,
            persist=self.persist,
            context=self.context,
            password=None,
            mp_logger=mp_logger,
            extract_process=self.extract_process,
            validate_process=self.validate_process,
            logger=MagicMock(),
            sync_persist_callback=lambda: self.updater.sync_persist_to_all_builders(),
        )
        self.updater = ModelUpdater(
            pair_contexts=[self.pc],
            persist=self.persist,
            pipeline=self.pipeline,
            registry=registry,
            extract_process=self.extract_process,
            validate_process=self.validate_process,
            context=self.context,
            password=None,
            logger=MagicMock(),
        )
        self.updater.sync_persist_to_all_builders()

    # --- driving ---

    @staticmethod
    def _write(base, path):
        full = os.path.join(base, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write("0123456789")

    def _cycle(self, *, scan=True, validating=None, passed=False, error=False):
        """One Controller.process(). `validating` is the validate worker's latest
        status (None: nothing new)."""
        if scan:
            active = [
                SystemScanner(self.staging).scan_single(name)
                for name in sorted(self.pc.pending_completion)
                if os.path.exists(os.path.join(self.staging, name))
            ]
            for process, files in (
                (self.pc.active_scan_process, active),
                (self.pc.local_scan_process, SystemScanner(self.local).scan()),
                (self.pc.remote_scan_process, [self._remote_show()]),
            ):
                process.pop_latest_result.return_value = ScannerResult(timestamp=datetime.now(), files=files)
        else:
            for process in (self.pc.active_scan_process, self.pc.local_scan_process, self.pc.remote_scan_process):
                process.pop_latest_result.return_value = None
        now = datetime.now()
        statuses = [ValidateStatus("Show", True, ValidateStatus.State.VALIDATING, "pair-1")] if validating else []
        self.validate_process.worker.pop_latest_statuses.return_value = (
            None if validating is None else ValidateStatusResult(now, statuses)
        )
        self.validate_process.pop_completed.return_value = (
            [ValidateCompletedResult(now, "Show", True, "pair-1")] if passed else []
        )
        self.validate_process.pop_failed.return_value = (
            [ValidateFailedResult(now, "Show", True, "pair-1", "ssh error")] if error else []
        )
        self.pipeline.cleanup()
        self.pipeline.step()
        self.updater.update()

    @staticmethod
    def _remote_show():
        show = SystemFile("Show", 20, True)
        show.add_child(SystemFile("a.rar", 10, False))
        sub = SystemFile("Sub", 10, True)
        sub.add_child(SystemFile("b.bin", 10, False))
        show.add_child(sub)
        return show

    def _command(self, action, name):
        command = Command(action, name, pair_id="pair-1")
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.addCleanup(callback.on_success.assert_called_once_with)

    def _finish(self):
        """Let the running delete, cleanup and move processes be reaped next cycle."""
        for process in [
            w.process for w in self.pipeline.active_command_processes
        ] + self.pipeline.active_move_processes:
            process.done = True

    def _assert_state(self, state):
        self.assertEqual(state, self.updater._registry.get_file("Show", pair_id="pair-1").state)

    def _assert_moved(self):
        self.assertTrue(os.path.exists(os.path.join(self.local, "Show", "a.rar")))
        self.assertFalse(os.path.exists(os.path.join(self.staging, "Show")))
        self.assertEqual(set(), self.pc.held_moves)
        self.assertEqual(set(), self.pc.pending_completion)
        self.assertEqual(set(), self.persist.move_failed_file_names)

    def _assert_still_staged(self):
        self.assertTrue(os.path.exists(os.path.join(self.staging, "Show", "a.rar")))
        self.assertFalse(os.path.exists(os.path.join(self.local, "Show")))
        self.assertEqual({"Show"}, self.pc.pending_completion)

    # --- tests ---

    def test_moves_a_root_that_a_partial_delete_left_incomplete_during_the_hold(self):
        self._cycle()
        self._cycle(validating=True)
        self._assert_state(ModelFile.State.VALIDATING)
        self._command(Command.Action.DELETE_LOCAL, "Show/Sub")
        self._cycle(validating=True, scan=False)

        # Validation ends, and a scan sees the delete before it is reaped
        self._cycle(validating=False, passed=True)
        self._assert_state(ModelFile.State.DEFAULT)
        self._cycle()
        self._assert_still_staged()

        self._finish()
        self._cycle()

        self._assert_moved()
        self.assertFalse(os.path.exists(os.path.join(self.local, "Show", "Sub")))

    def test_extract_failed_root_held_by_a_nested_move_stays_in_staging(self):
        """The nested-move hold restarts the post-download step, which a root
        whose extraction failed meanwhile is past."""
        self.context.config.validate.enabled = False
        nested_move = MagicMock(pair_id="pair-1", file_name="Show/Sub")
        nested_move.pop_failed.return_value = []
        self.pipeline.active_move_processes.append(nested_move)
        self._cycle()
        self.assertEqual({"Show"}, self.pc.deferred_post_download)
        self.persist.extract_failed_file_names.add(persist_key("pair-1", "Show"))
        self.updater.sync_persist_to_all_builders()

        nested_move.is_alive.return_value = False
        self._cycle()

        self._assert_state(ModelFile.State.EXTRACT_FAILED)
        self.assertEqual([], self.pipeline.active_move_processes)
        self.assertTrue(os.path.exists(os.path.join(self.staging, "Show", "a.rar")))
        self.assertFalse(os.path.exists(os.path.join(self.local, "Show")))

    def _start_cleanup(self):
        """Run a Cleanup Local on Show from the next cycle on; the row stays complete."""
        self._write(self.staging, "Show/stray.txt")
        self._cycle()
        self._command(Command.Action.CLEANUP_LOCAL, "Show")

    def test_moves_a_root_whose_manual_validation_errors_with_auto_extract_on(self):
        self.context.config.validate.auto_validate = False
        self.context.config.autoqueue.auto_extract = True
        self._start_cleanup()
        self._command(Command.Action.VALIDATE, "Show")
        self._cycle()
        self._cycle(error=True)
        self._assert_state(ModelFile.State.DOWNLOADED)
        self._assert_still_staged()

        self._finish()
        self._cycle()

        self._assert_moved()

    def test_resume_waits_for_a_pending_validation(self):
        self._start_cleanup()
        self._cycle(validating=True)
        self._cycle(validating=False, error=True)
        self.assertEqual({"Show"}, self.pc.held_moves)
        self._command(Command.Action.VALIDATE, "Show")
        self._cycle()

        self._finish()
        self._cycle(validating=True)
        self._assert_still_staged()

        self._cycle(validating=False, passed=True)
        self._cycle()
        self._assert_moved()

    def test_held_move_and_a_due_validation_do_not_wait_for_each_other(self):
        """The check waits for the cleanup and then for the move; the move doesn't
        wait for a check that hasn't been requested."""
        now = [0.0]
        self.pipeline.validation_retries = ValidationRetries(clock=lambda: now[0])
        self._start_cleanup()
        self._cycle(validating=True)
        self._cycle(validating=False, error=True)
        now[0] += ValidationRetries.FIRST_DELAY_IN_SECS
        self._cycle()
        self.assertEqual({"Show"}, self.pc.held_moves)
        self.assertEqual(1, self.validate_process.validate.call_count)

        self._finish()
        self._cycle()
        self._assert_moved()
        self.assertEqual(1, self.validate_process.validate.call_count)

        self._finish()
        self._cycle()
        self.assertEqual(2, self.validate_process.validate.call_count)
        self.assertEqual(self.local, self.validate_process.validate.call_args.args[0].local_path)

    def _auto_delete_remote(self):
        """What AutoQueue sends with auto-validate on"""
        validated = ModelFile.State.VALIDATED
        self.pipeline.queue(
            Command(Command.Action.DELETE_REMOTE, "Show", "pair-1", auto=True, recheck=lambda f: f.state == validated)
        )

    @patch("controller.command_pipeline.DeleteRemoteProcess")
    def test_root_held_by_a_local_delete_is_checked_again_after_its_move(self, delete_remote):
        """The delete removes nothing, so the root stays complete. The pass that came
        during it (or before, still unscanned) doesn't count, in staging or after the move."""
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                self.setUp()
                self._cycle()
                with patch.object(_InlineDelete, "run_once"):
                    self._command(Command.Action.DELETE_LOCAL, "Show/Sub")
                    self._cycle(validating=True, scan=False)
                self._cycle(validating=False, passed=True)
                self.assertEqual({"Show"}, self.pc.held_moves)
                if recorded:
                    self.persist.validated_file_names.add(persist_key("pair-1", "Show"))
                    self.updater.sync_persist_to_all_builders()
                self._auto_delete_remote()
                self._cycle(scan=False)
                self._assert_still_staged()

                self._finish()
                self._cycle(scan=False)
                self._assert_moved()
                self._cycle()
                self._finish()
                self._cycle()
                self._assert_state(ModelFile.State.DOWNLOADED)
                self._cycle()
                self.assertEqual(2, self.validate_process.validate.call_count)
                self.assertEqual(self.local, self.validate_process.validate.call_args.args[0].local_path)
                self.assertTrue(self.pipeline.command_queue.empty())
                delete_remote.assert_not_called()

                self._cycle(passed=True)
                self._assert_state(ModelFile.State.VALIDATED)

    @patch("controller.command_pipeline.DeleteRemoteProcess")
    def test_remote_copy_of_a_partly_deleted_root_is_kept_after_its_held_move(self, delete_remote):
        self._cycle()
        self._command(Command.Action.DELETE_LOCAL, "Show/Sub")
        self._cycle(validating=True, scan=False)
        self._cycle(validating=False, passed=True, scan=False)
        self._auto_delete_remote()
        self._finish()
        for _ in range(4):
            self._cycle()
            self._finish()

        self._assert_moved()
        self._assert_state(ModelFile.State.DEFAULT)
        self.assertEqual(1, self.validate_process.validate.call_count)
        self.assertTrue(self.pipeline.command_queue.empty())
        delete_remote.assert_not_called()

    def test_holds_a_root_that_leaves_staging_because_its_validation_was_called_off(self):
        """That move has no diff or result behind it: it comes from pending_completion (#888)."""
        self.pc.lftp.status.return_value = None  # nothing is requested in such a cycle
        self._cycle()
        self.validate_process.validate.assert_not_called()
        self.pc.lftp.status.return_value = []
        self.context.config.validate.auto_validate = False
        self._command(Command.Action.DELETE_LOCAL, "Show/Sub")

        self._cycle(scan=False)
        self.assertEqual({"Show"}, self.pc.held_moves)
        self._cycle()
        self._assert_state(ModelFile.State.DEFAULT)
        self._assert_still_staged()

        self._finish()
        self._cycle()
        self._assert_moved()

    def test_hold_ends_when_another_path_starts_the_move(self):
        """The Validated diff starts the move in the cycle the cleanup is
        reaped, so the active scan stops reading staging right away."""
        self._start_cleanup()
        self._cycle(validating=True)
        self._cycle(scan=False, passed=True)
        self._assert_still_staged()

        self._finish()
        self._cycle(validating=False)

        self._assert_moved()
        self.assertEqual(1, len(self.pipeline.active_move_processes))

    def test_root_deleted_during_the_hold_is_forgotten(self):
        self.context.config.validate.auto_validate = False
        self.context.config.autoqueue.auto_extract = True
        self._cycle()
        with patch.object(_InlineDelete, "run_once"):  # hasn't reached the files yet
            self._command(Command.Action.DELETE_LOCAL, "Show")
            self._command(Command.Action.VALIDATE, "Show")
            self._cycle()
        self._cycle(error=True)
        self.assertEqual({"Show"}, self.pc.held_moves)

        self.pipeline.active_command_processes[0].process.run_once()
        self._finish()
        self._cycle(scan=False)  # the row still reads Downloaded

        self.assertEqual([], self.pipeline.active_move_processes)
        self.assertEqual(set(), self.pc.held_moves)
        self.assertEqual(set(), self.pc.pending_completion)
        self.assertEqual(set(), self.persist.move_failed_file_names)
        self._cycle()
        self.assertIsNone(self.updater._registry.get_file("Show", pair_id="pair-1").local_size)
        self.assertEqual([], self.pipeline.active_move_processes)

    def test_move_waits_for_an_extraction_started_during_the_hold(self):
        self.context.config.validate.auto_validate = False
        self.context.config.autoqueue.auto_extract = True
        self._start_cleanup()
        self._command(Command.Action.VALIDATE, "Show")
        self._cycle()
        self._cycle(error=True)
        self.assertEqual({"Show"}, self.pc.held_moves)

        self._command(Command.Action.EXTRACT, "Show")
        extracting = ExtractStatus("Show", True, ExtractStatus.State.EXTRACTING, "pair-1")
        latest = self.extract_process.worker.pop_latest_statuses
        latest.return_value = ExtractStatusResult(datetime.now(), [extracting])
        self._finish()
        self._cycle()
        self._assert_state(ModelFile.State.EXTRACTING)
        self._assert_still_staged()

        latest.return_value = ExtractStatusResult(datetime.now(), [])
        self.extract_process.pop_failed.return_value = [
            ExtractFailedResult(datetime.now(), "Show", True, "pair-1"),
        ]
        self._cycle()

        self._assert_moved()

    def test_requeue_drops_the_hold(self):
        self.context.config.validate.auto_validate = False
        self.context.config.autoqueue.auto_extract = True
        self._start_cleanup()
        self._command(Command.Action.VALIDATE, "Show")
        self._cycle()
        self._cycle(error=True)
        self.assertEqual({"Show"}, self.pc.held_moves)

        self.pc.lftp.status.return_value = [
            LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.QUEUED, "Show", "")
        ]
        jobs, self.pc.lftp.status.return_value = self.pc.lftp.status.return_value, None
        self._finish()
        self._cycle()
        self.assertEqual({"Show"}, self.pc.held_moves)  # the job may be there, unseen
        self.pc.lftp.status.return_value = jobs
        self._cycle()

        self._assert_state(ModelFile.State.QUEUED)
        self.assertEqual(set(), self.pc.held_moves)
        self._assert_still_staged()

    # --- Queue against a running local delete (#896) ---

    def _queue(self, name):
        queue, callback = Command(Command.Action.QUEUE, name, pair_id="pair-1"), MagicMock()
        queue.add_callback(callback)
        self.pipeline.queue(queue)
        self._cycle()
        return callback

    def _assert_queue_refused(self, name, deleting):
        callback = self._queue(name)
        callback.on_success.assert_not_called()
        callback.on_failure.assert_called_once_with(f"A local delete or cleanup is in progress for '{deleting}'")
        self.pc.lftp.queue.assert_not_called()

    def _stopped_download(self, *, staging=True):
        """Show without its Sub/b.bin, in the folder lftp downloads into."""
        if not staging:
            shutil.move(os.path.join(self.staging, "Show"), self.local)
            self.pc.effective_local_path = self.local
            self.context.config.controller.use_staging = False
        os.remove(os.path.join(self.pc.effective_local_path, "Show/Sub/b.bin"))
        self.persist.downloaded_file_names.clear()
        self.updater.sync_persist_to_all_builders()
        self._cycle()
        self._assert_state(ModelFile.State.DEFAULT)

    def test_queue_is_refused_during_a_local_delete(self):
        class LateDelete(_InlineDelete):
            """Running from start() on; deletes only when told to."""

            @override
            def start(self):
                self.done = False

        self.pc.lftp.queue.side_effect = lambda *_, **__: self._write(self.staging, "Show/Sub/b.bin")
        self._stopped_download()
        with patch("controller.command_pipeline.DeleteLocalProcess", LateDelete):
            self._command(Command.Action.DELETE_LOCAL, "Show")
            self._cycle()

        self._assert_queue_refused("Show", "Show")

        self.pipeline.active_command_processes[0].process.run_once()  # the delete finishes late
        self._finish()
        self._queue("Show").on_success.assert_called_once_with()
        # Queued after the delete, so the delete can't remove what it downloads
        self.assertTrue(os.path.exists(os.path.join(self.staging, "Show/Sub/b.bin")))

    def test_queue_is_refused_for_any_overlap_with_a_local_delete(self):
        for staging in (True, False):
            for queued in ("Show/Sub", "Show/Sub/b.bin", "Show"):
                with self.subTest(staging=staging, queued=queued):
                    self.setUp()
                    self._stopped_download(staging=staging)
                    self._command(Command.Action.DELETE_LOCAL, "Show/Sub")
                    self._cycle()
                    self._assert_queue_refused(queued, "Show/Sub")

    def test_queue_is_refused_during_a_local_cleanup(self):
        self._stopped_download()
        self._start_cleanup()
        self._cycle()
        self._assert_queue_refused("Show", "Show")

    def test_queue_is_accepted_once_the_local_delete_ended(self):
        for error in (None, OSError("Directory not empty")):
            with self.subTest(error=error):
                self.setUp()
                self._stopped_download()
                self._command(Command.Action.DELETE_LOCAL, "Show")
                self._cycle()
                self._assert_queue_refused("Show", "Show")

                self.pipeline.active_command_processes[0].process.propagate_exception = MagicMock(side_effect=error)
                self._finish()
                self._queue("Show").on_success.assert_called_once_with()
                self.pc.lftp.queue.assert_called_once()
