# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Nested downloads in staging next to the rest of their root, driven through the
real pipeline, updater, model builder, scanners and move process on real dirs.
Only lftp, the remote listing and the validate worker are faked, so these assert
where the files end up."""

import os
import tempfile
import unittest
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from common import Constants, PathPairsConfig
from controller.command_pipeline import CommandPipeline
from controller.commands import Command
from controller.controller import Controller
from controller.controller_persist import ControllerPersist
from controller.model_registry import ModelRegistry
from controller.model_updater import ModelUpdater
from controller.move import MoveProcess
from controller.persist_keys import persist_key
from controller.persist_sync import PersistSync
from controller.scan import ActiveScanner, LocalScanner
from controller.scan.scanner_process import ScannerResult
from controller.validate.validate_process import ValidateCompletedResult, ValidateFailedResult
from lftp import LftpJobStatus
from model import Model, ModelError, ModelFile
from system import SystemFile
from tests.unittests.test_controller.test_controller_lftp_wiring import _make_context

S = ModelFile.State
Action = Command.Action
SIZE = 10
PAIR = "p1"


class _InlineMoveProcess(MoveProcess):
    """Moves the files in start(); the pipeline sees it finished at its next cleanup()."""

    @override
    def start(self):
        self.run_once()

    @override
    def is_alive(self):
        return False

    @override
    def join(self, timeout=None):
        pass


class _FakeValidateWorker:
    """Checks for missing files like ValidateProcess, when told to finish."""

    def __init__(self, remote):
        self.remote = remote
        self.requests = []
        self.completed = []
        self.failed = []
        self.died = False
        self.name = "Validate"
        self.worker = MagicMock()
        self.worker.pop_latest_statuses.return_value = None

    def validate(self, request):
        self.requests.append(request)

    def finish(self, error=None):
        for request in self.requests:
            missing = [f for f in self.remote if not os.path.exists(os.path.join(request.local_path, f))]
            if error or missing:
                self.failed.append(
                    ValidateFailedResult(
                        datetime.now(),
                        request.name,
                        True,
                        request.pair_id,
                        error_message=error or f"Remote-only file: {missing}",
                        is_checksum_mismatch=not error,
                    )
                )
            else:
                self.completed.append(ValidateCompletedResult(datetime.now(), request.name, True, request.pair_id))
        self.requests = []

    def die(self):
        self.requests = []
        self.died = True

    def recreate_if_dead(self):
        died, self.died = self.died, False
        return died

    def pop_completed(self):
        results, self.completed = self.completed, []
        return results

    def pop_failed(self):
        results, self.failed = self.failed, []
        return results

    def propagate_exception(self):
        pass

    def is_alive(self):
        return True


def _tree(paths):
    """SystemFiles of a remote listing with these files, each SIZE bytes."""

    def build(name, children):
        if not children:
            return SystemFile(name, SIZE, False)
        built = [build(*child) for child in children.items()]
        folder = SystemFile(name, sum(child.size for child in built), True)
        for child in built:
            folder.add_child(child)
        return folder

    root = {}
    for path in paths:
        node = root
        for part in path.split("/"):
            node = node.setdefault(part, {})
    return [build(*item) for item in root.items()]


class _StagingHarness(unittest.TestCase):
    F = "Top/Sub/f"
    G = "Top/g"

    def setUp(self):
        self.staging_root = self._tempdir()
        self.staging = os.path.join(self.staging_root, PAIR)
        self.local = self._tempdir()
        patcher = patch("controller.command_pipeline.MoveProcess", _InlineMoveProcess)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.context = _make_context("sftp", 22, 21, False)
        config = self.context.config
        config.general.exclude_patterns = ""
        config.controller.use_staging = True
        config.controller.staging_path = self.staging_root
        config.controller.enable_nested_navigation = True
        config.autoqueue.auto_extract = False
        config.validate.enabled = False
        config.validate.auto_validate = False
        config.validate.algorithm = "sha256"
        self.context.args.umask = None
        self.context.path_pairs_config = PathPairsConfig()

        self.persist = ControllerPersist()
        self.remote = [self.F, self.G]
        self.jobs = []
        self.start()

    def _tempdir(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def start(self):
        """(Re)start: everything in memory is lost, the persist and the dirs are not."""
        self.jobs = []
        controller = Controller.__new__(Controller)
        controller.logger = self.context.logger
        controller._Controller__context = self.context
        controller._Controller__password = None
        controller._Controller__persist = self.persist
        controller._Controller__mp_logger = MagicMock()
        with (
            patch("controller.controller.Lftp"),
            patch("controller.controller.RemoteScanner"),
            patch("controller.controller.ScannerProcess", side_effect=lambda **_: MagicMock()),
            patch("controller.controller.ActiveScanner") as active_scanner,
        ):
            self.pc = controller._create_pair_context(PAIR, "pair", "/remote", self.local)
        self.active_names = active_scanner.call_args.kwargs["initial_files"]
        self.pc.active_scanner.set_active_files.side_effect = lambda names: setattr(self, "active_names", names)
        self.registry = ModelRegistry(Model())
        self.validate = _FakeValidateWorker(self.remote)
        extract = MagicMock()
        extract.worker.pop_latest_statuses.return_value = None
        extract.pop_completed.return_value = []
        extract.pop_failed.return_value = []
        sync = PersistSync([self.pc], self.persist)
        shared = {
            "pair_contexts": [self.pc],
            "registry": self.registry,
            "persist": self.persist,
            "context": self.context,
            "password": None,
            "extract_process": extract,
            "validate_process": self.validate,
            "logger": self.context.logger,
        }
        self.pipeline = CommandPipeline(mp_logger=MagicMock(), sync_persist_callback=sync.sync, **shared)
        self.updater = ModelUpdater(pipeline=self.pipeline, persist_sync=sync, **shared)
        sync.sync()

    def scan_staging(self):
        started = datetime.now()
        scanner = ActiveScanner(self.staging, Constants.LFTP_TEMP_FILE_SUFFIX, list(self.active_names))
        self.addCleanup(scanner.close)
        return ScannerResult(started, scanner.scan())

    def cycle(self, times=1, staging_scan=None):
        """Controller.process() with fresh scans, or with `staging_scan` taken earlier."""
        for _ in range(times):
            now = datetime.now()
            self.pc.remote_scan_process.pop_latest_result.return_value = ScannerResult(now, _tree(self.remote))
            self.pc.local_scan_process.pop_latest_result.return_value = ScannerResult(
                now, LocalScanner(self.local).scan()
            )
            self.pc.active_scan_process.pop_latest_result.return_value = staging_scan or self.scan_staging()
            self.pc.lftp.status.return_value = [
                LftpJobStatus(
                    i,
                    LftpJobStatus.Type.PGET if name in self.remote else LftpJobStatus.Type.MIRROR,
                    LftpJobStatus.State.RUNNING,
                    name,
                    "",
                )
                for i, name in enumerate(self.jobs)
            ]
            self.pipeline.propagate_exceptions()
            self.pipeline.cleanup()
            self.pipeline.step()
            self.updater.update()

    def write(self, path, size=SIZE, root=None):
        full = os.path.join(root or self.staging, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write("x" * size)

    def queue(self, name):
        """Queue through the pipeline; the job is running from this cycle on."""
        command = Command(Action.QUEUE, name, PAIR)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.jobs.append(name)
        self.cycle()
        callback.on_failure.assert_not_called()

    def state(self, name="Top"):
        return self.registry.get_file(name, pair_id=PAIR).state

    @staticmethod
    def files(root):
        return {os.path.relpath(os.path.join(d, f), root) for d, _, names in os.walk(root) for f in names}

    def assert_all_moved(self):
        self.assertEqual(set(self.remote), self.files(self.local))
        self.assertEqual([], os.listdir(self.staging))
        self.assertEqual(set(), self.pc.pending_nested_moves)

    def stopped_root_with_running_nested(self):
        """Top was stopped with g done and f partial; f then runs on its own."""
        self.cycle()
        self.queue("Top")
        self.write(self.G)
        self.write(self.F, 5)
        self.cycle()
        self.jobs = []
        self.cycle(2)
        self.assertEqual(S.DEFAULT, self.state())
        self.queue(self.F)

    def finish_nested(self):
        self.write(self.F)
        self.jobs = []


class TestRootMovesWithItsNestedDownload(_StagingHarness):
    def _auto_validate(self):
        self.context.config.validate.enabled = True
        self.context.config.validate.auto_validate = True

    def test_root_moves_whole(self):
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(4)
        self.assert_all_moved()
        self.assertEqual(S.DOWNLOADED, self.state())

    def test_root_moves_whole_after_a_restart(self):
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.start()
        self.cycle(4)
        self.assert_all_moved()

    def test_root_is_validated_whole(self):
        """However the check ends, the root's move follows it."""
        for error, state in ((None, S.VALIDATED), ("ssh error", S.DOWNLOADED)):
            with self.subTest(error=error):
                self.setUp()
                self._auto_validate()
                self.stopped_root_with_running_nested()
                self.finish_nested()
                self.cycle(3)
                self.assertEqual({self.F, self.G}, self.files(self.staging))
                self.validate.finish(error)
                self.cycle(4)
                self.assertEqual(state, self.state())
                self.assert_all_moved()

    def test_remote_deleted_while_the_root_is_validated(self):
        """Without a remote size the nested row can't be judged complete any more."""
        self._auto_validate()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(2)
        self.remote = []
        self.cycle(2)
        self.validate.finish()
        self.cycle(4)
        self.assertEqual({self.F, self.G}, self.files(self.local))
        self.assertEqual([], os.listdir(self.staging))

    def test_restart_after_the_remote_was_deleted_during_validation(self):
        self._auto_validate()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(2)
        self.remote = []
        self.start()
        self.cycle(4)
        self.assertEqual({self.F, self.G}, self.files(self.local))

    def test_validate_worker_dies(self):
        self._auto_validate()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(2)
        self.validate.die()
        self.cycle(4)
        self.assert_all_moved()

    def test_root_waiting_for_an_extraction_does_not_hold_its_nested_download(self):
        """AutoQueue may never request it: patterns_only with no match."""
        self.remote = [self.F, self.G, "Top/a.rar"]
        self.context.config.autoqueue.auto_extract = True
        self.stopped_root_with_running_nested()
        self.write("Top/a.rar")
        self.finish_nested()
        self.cycle()
        self.assertEqual({self.F}, self.files(self.local))

    def test_nested_download_moves_alone_once_the_roots_move_has_failed_for_good(self):
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self.stopped_root_with_running_nested()
                self.write("Top/stray.lftp")  # defers the root's move every time
                if restart:
                    self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
                    self.persist.move_failed_file_names.add(persist_key(PAIR, "Top"))
                    self.finish_nested()
                    self.start()
                self.finish_nested()
                self.cycle(ModelUpdater.MAX_MOVE_RETRIES)
                self.assertEqual(set(), self.files(self.local))
                self.cycle(4)
                self.assertEqual({self.F}, self.files(self.local))
                self.assertEqual(set(), self.pc.pending_nested_moves)

    def test_requeued_nested_download_is_not_taken_for_complete(self):
        self._auto_validate()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(2)
        self.assertEqual({self.F}, self.pc.nested_moving_with_root)
        self.queue(self.F)
        self.assertEqual(set(), self.pc.nested_moving_with_root)
        self.assertIn(persist_key(PAIR, self.F), self.persist.staged_nested_file_names)

    def test_root_split_with_local_path_is_validated_there(self):
        """The rest of Top is in local_path, so its move out of staging would not be
        a move of the whole root, and a check of staging would miss g."""
        self._auto_validate()
        self.write(self.G, root=self.local)
        self.cycle()
        self.queue(self.F)
        self.finish_nested()
        self.cycle(4)
        self.assertEqual([self.local], [request.local_path for request in self.validate.requests])
        self.validate.finish()
        self.cycle(2)
        self.assertEqual(S.VALIDATED, self.state())
        self.assert_all_moved()


class TestNestedDownloadUnderARunningJob(_StagingHarness):
    def setUp(self):
        super().setUp()
        # f is stopped partway, then the whole folder is queued over it
        self.cycle()
        self.queue(self.F)
        self.write(self.F, 5)
        self.jobs = []
        self.cycle(2)

    def test_stays_until_the_roots_job_ends_and_moves_with_it(self):
        self.queue("Top")
        self.write(self.F)
        self.write(self.G, 5)
        self.cycle(3)
        self.assertEqual({self.F, self.G}, self.files(self.staging))
        # The last scan before the job's end doesn't have all of g yet
        lagging = self.scan_staging()
        self.write(self.G)
        self.jobs = []
        self.cycle(staging_scan=lagging)
        self.cycle(4)
        self.assert_all_moved()

    def test_moves_alone_when_the_roots_job_was_stopped(self):
        self.queue("Top")
        self.write(self.F)
        self.write(self.G, 5)
        self.cycle()
        self.jobs = []
        self.cycle(4)
        self.assertEqual({self.F}, self.files(self.local))
        self.assertEqual({self.G}, self.files(self.staging))

    def test_nested_folder_queued_over_it_carries_it_along(self):
        self.remote = [self.F, "Top/Sub/h", self.G]
        self.cycle()
        self.queue("Top/Sub")
        self.write(self.F)
        self.cycle(2)
        self.assertEqual({self.F}, self.files(self.staging))
        self.write("Top/Sub/h")
        self.jobs = []
        self.cycle(4)
        self.assertEqual({self.F, "Top/Sub/h"}, self.files(self.local))
        self.assertEqual([], os.listdir(self.staging))


class TestEmptyStagingDirs(_StagingHarness):
    def _stop_and_delete(self, name):
        """A stopped download stays pending, and does so until after the delete's sweep."""
        self.cycle()
        self.queue(name)
        partial = name if name == self.F else name + "/partial"
        self.write(partial, 5)
        self.jobs = []
        self.cycle(2)
        self.assertEqual({name}, self.pc.pending_nested_moves)
        os.remove(os.path.join(self.staging, partial))
        if partial != name:
            os.rmdir(os.path.join(self.staging, name))
        self.pipeline._sweep_staged_nested(self.pc)
        self.assertEqual({name}, self.pc.pending_nested_moves)

    def test_removed_once_the_deleted_download_is_forgotten(self):
        self._stop_and_delete(self.F)
        self.cycle()
        self.assertEqual([], os.listdir(self.staging))

    def test_kept_while_a_top_level_mirror_is_using_them(self):
        self._stop_and_delete(self.F)
        self.jobs = ["Top"]
        self.cycle(2)
        self.assertTrue(os.path.isdir(os.path.join(self.staging, "Top/Sub")))

    def test_kept_for_a_mirror_queued_in_this_step(self):
        """lftp's job list is from before it was queued"""
        self._stop_and_delete(self.F)
        self.pc.lftp_job_names = set()
        self.pipeline._queued_this_step.append((PAIR, "Top"))
        self.pipeline.prune_staging_parents(self.F, self.pc)
        self.assertTrue(os.path.isdir(os.path.join(self.staging, "Top/Sub")))

    def test_kept_for_a_pending_folder_job(self):
        self._stop_and_delete(self.F)
        self.pc.pending_nested_moves.add("Top/Sub")
        self.cycle(2)
        self.assertTrue(os.path.isdir(os.path.join(self.staging, "Top/Sub")))

    def test_kept_while_lftps_jobs_are_unknown(self):
        self._stop_and_delete(self.F)
        self.pc.lftp_job_names = None
        self.pipeline.prune_staging_parents(self.F, self.pc)
        self.assertTrue(os.path.isdir(os.path.join(self.staging, "Top/Sub")))

    def test_kept_while_a_delete_is_running_on_them(self):
        self._stop_and_delete(self.F)
        self.pipeline.active_command_processes.append(MagicMock(filename="Top"))
        self.pipeline.prune_staging_parents(self.F, self.pc)
        self.assertTrue(os.path.isdir(os.path.join(self.staging, "Top/Sub")))

    def test_leftover_does_not_hide_the_local_copy_after_a_restart(self):
        for name in (self.F, self.G):
            self.write(name, root=self.local)
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        os.makedirs(os.path.join(self.staging, "Top", "Sub"))
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)
        self.cycle(2)
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual(2 * SIZE, self.registry.get_file("Top", pair_id=PAIR).local_size)
        # Delete and Cleanup go to the real copy
        self.assertEqual((self.local, None), self.pipeline._local_copy_dirs("Top", self.pc))

    def test_leftover_without_a_local_copy_is_not_taken_for_a_download_after_a_restart(self):
        self.remote = []
        os.makedirs(os.path.join(self.staging, "Top", "Sub"))
        self.start()
        self.cycle(2)
        with self.assertRaises(ModelError):
            self.state()

    def test_symlink_in_staging_is_not_followed_at_startup(self):
        """Its target's empty dirs are not ours to remove."""
        elsewhere = self._tempdir()
        os.makedirs(os.path.join(elsewhere, "empty"))
        os.symlink(elsewhere, os.path.join(self.staging, "Top"))
        os.makedirs(os.path.join(self.local, "Top"))
        self.start()
        self.assertTrue(os.path.isdir(os.path.join(elsewhere, "empty")))


# The harness itself has no tests to run
del _StagingHarness
