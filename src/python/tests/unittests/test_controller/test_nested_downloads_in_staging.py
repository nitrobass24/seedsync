# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Nested downloads in staging next to the rest of their root, driven through the
real pipeline, updater, model builder, scanners and move process on real dirs.
Only lftp, the remote listing and the validate worker are faked, so these assert
where the files end up."""

import itertools
import os
import tempfile
import unittest
from datetime import datetime
from typing import ClassVar, override
from unittest.mock import MagicMock, patch

from common import Constants, PathPair, PathPairsConfig
from controller import extract
from controller.auto_queue import AutoQueue, AutoQueuePersist
from controller.command_pipeline import CleanupLocalProcess, CommandPipeline, dir_to_validate
from controller.commands import Command
from controller.controller import Controller
from controller.controller_persist import ControllerPersist
from controller.delete import DeleteLocalProcess
from controller.extract import ExtractCompletedResult, ExtractFailedResult, ExtractStatus, ExtractStatusResult
from controller.model_registry import ModelRegistry
from controller.model_updater import ModelUpdater
from controller.move import MoveProcess
from controller.persist_keys import persist_key
from controller.persist_sync import PersistSync
from controller.scan import ActiveScanner, LocalScanner
from controller.scan.scanner_process import ScannerResult
from controller.validate.validate_process import ValidateCompletedResult, ValidateFailedResult
from lftp import LftpError, LftpJobStatus
from model import Model, ModelError, ModelFile
from system import SystemFile, SystemScanner
from tests.unittests.test_controller.test_controller_lftp_wiring import _make_context

S = ModelFile.State
Action = Command.Action
SIZE = 10
PAIR = "p1"


class _Inline:
    """Does its work in start(); the pipeline sees it finished at its next cleanup()."""

    def start(self):
        self.run_once()

    def is_alive(self):
        return False

    def join(self, timeout=None):
        pass


class _InlineMoveProcess(_Inline, MoveProcess):
    pass


class _InlineDeleteLocalProcess(_Inline, DeleteLocalProcess):
    pass


class _InlineCleanupLocalProcess(_Inline, CleanupLocalProcess):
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
            missing = [
                f
                for f in self.remote
                if f.split("/", 1)[0] == request.name and not os.path.exists(os.path.join(request.local_path, f))
            ]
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
    """SystemFiles of a remote listing with these files, each SIZE bytes; a path
    ending in "/" is an empty dir."""

    def build(name, children):
        if not children:
            return SystemFile(name, SIZE, False)
        built = [build(*child) for child in children.items() if child[0]]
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
        for inline in (_InlineMoveProcess, _InlineDeleteLocalProcess, _InlineCleanupLocalProcess):
            patcher = patch(f"controller.command_pipeline.{inline.__name__.removeprefix('_Inline')}", inline)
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
        self.extract = extract_process = MagicMock()
        extract_process.worker.pop_latest_statuses.return_value = None
        extract_process.pop_completed.return_value = []
        extract_process.pop_failed.return_value = []
        sync = PersistSync([self.pc], self.persist)
        shared = {
            "pair_contexts": [self.pc],
            "registry": self.registry,
            "persist": self.persist,
            "context": self.context,
            "password": None,
            "extract_process": extract_process,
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

    def cycle(self, times=1, staging_scan=None, local_scan=True):
        """Controller.process() with fresh scans, or with `staging_scan` taken earlier.
        Without `local_scan`, none has come in since the last cycle."""
        for _ in range(times):
            now = datetime.now()
            self.pc.remote_scan_process.pop_latest_result.return_value = ScannerResult(now, _tree(self.remote))
            self.pc.local_scan_process.pop_latest_result.return_value = (
                ScannerResult(now, LocalScanner(self.local).scan()) if local_scan else None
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
                for i, name in enumerate(self.jobs or ())
            ]
            if self.jobs is None:
                self.pc.lftp.status.return_value = None
            self.pipeline.propagate_exceptions()
            self.pipeline.cleanup()
            self.pipeline.step()
            self.updater.update()

    def write(self, path, size=SIZE, root=None):
        full = os.path.join(root or self.staging, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write("x" * size)

    def chmod(self, path, mode):
        if os.geteuid() == 0:
            self.skipTest("root can read it anyway")
        os.chmod(path, mode)
        self.addCleanup(os.chmod, path, 0o755)

    def command(self, action, name):
        command = Command(action, name, PAIR)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.cycle()
        callback.on_success.assert_called_once_with()

    def queue(self, name):
        """Queue through the pipeline; the job is running from this cycle on."""
        self.jobs.append(name)
        self.command(Action.QUEUE, name)

    def queue_during_check(self, name):
        """A queue is refused while its root is being validated (#881), so this gets
        one past that check: the staging bookkeeping must hold up without it too."""
        refused = Command(Action.QUEUE, name, PAIR)
        callback = MagicMock()
        refused.add_callback(callback)
        self.pipeline.queue(refused)
        self.pipeline.step()
        callback.on_failure.assert_called_once_with("A validation is in progress for 'Top'")
        key = persist_key(PAIR, name.split("/", 1)[0])
        self.pipeline.pending_validation_keys.remove(key)
        self.pipeline.queue(Command(Action.QUEUE, name, PAIR))
        self.pipeline.step()
        self.pipeline.pending_validation_keys.add(key)
        self.jobs.append(name)
        self.cycle()

    def stop(self, *partial):
        """The jobs end with these files at half size."""
        for name in partial:
            self.write(name, SIZE // 2)
        self.jobs = []
        self.cycle(2)

    def failing_moves(self):
        return patch.object(_InlineMoveProcess, "run_once", lambda process: process._report_failure("disk full"))

    def auto_validate(self):
        self.context.config.validate.enabled = True
        self.context.config.validate.auto_validate = True

    def state(self, name="Top"):
        return self.registry.get_file(name, pair_id=PAIR).state

    @staticmethod
    def files(root):
        return {os.path.relpath(os.path.join(d, f), root) for d, _, names in os.walk(root) for f in names}

    def assert_all_moved(self):
        self.assertEqual(set(self.remote), self.files(self.local))
        self.assertEqual([], os.listdir(self.staging))
        self.assertEqual(set(), self.pc.pending_nested_moves)
        self.assertEqual(set(), self.pc.staged_nested)
        self.assertEqual(set(), self.pc.nested_moving_with_root)
        self.assertEqual(set(), self.persist.staged_nested_file_names)

    def stopped_root_with_running_nested(self, nested=F):
        """Top was stopped with g done and f partial; f, or its folder, then runs on its own."""
        self.cycle()
        self.queue("Top")
        self.write(self.G)
        self.write(self.F, 5)
        self.cycle()
        self.jobs = []
        self.cycle(2)
        self.assertEqual(S.DEFAULT, self.state())
        self.queue(nested)

    def finish_nested(self):
        self.write(self.F)
        self.jobs = []


class TestRootMovesWithItsNestedDownload(_StagingHarness):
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

    def _restart_with_root_downloaded_again(self):
        """Top is in local_path already; all of it is in staging again, f tracked."""
        for name in self.remote:
            self.write(name, root=self.local)
        self.remote.append("Top/n")
        self.cycle()
        self.queue("Top")
        self.write(self.G)
        self.stop(self.F, "Top/n")
        self.queue(self.F)
        self.write("Top/n")
        self.finish_nested()
        self.start()

    def test_root_downloaded_again_moves_whole_after_a_restart(self):
        self._restart_with_root_downloaded_again()
        self.cycle(4)
        self.assert_all_moved()
        self.assertEqual(S.DOWNLOADED, self.state())

    def test_local_path_files_staging_lacks_are_not_hidden_after_a_restart(self):
        """Missing from staging, smaller there, or not finished there: Top is then
        scanned in local_path, and only the nested download moves."""

        def missing():
            os.remove(os.path.join(self.staging, self.G))

        def smaller():
            self.write(self.G, SIZE // 2)

        def unfinished():
            self.write(self.G + ".lftp-pget-status")

        for spoil in (missing, smaller, unfinished):
            with self.subTest(spoil=spoil.__name__):
                self.setUp()
                for name in self.remote:
                    self.write(name, root=self.local)
                    self.write(name)
                self.write("Top/stray.txt")
                self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))
                spoil()
                self.start()
                self.cycle()
                self.assertEqual(S.DOWNLOADED, self.state())
                sizes = {child.name: child.local_size for child in self.registry.get_file("Top", PAIR).get_children()}
                self.assertEqual({"g": SIZE, "Sub": SIZE}, sizes)

    def _staged_root_with_older_local_copy(self):
        for name in self.remote:
            self.write(name, root=self.local)
            self.write(name)
        self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))

    def test_dangling_link_in_local_path_does_not_stop_the_start(self):
        """Such as a link into a library whose mount is down"""
        self._staged_root_with_older_local_copy()
        link = os.path.join(self.local, self.G)
        os.remove(link)
        os.symlink("/nonexistent/g", link)
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)

    def test_linked_file_in_local_path_leaves_the_root_out_after_a_restart(self):
        self._staged_root_with_older_local_copy()
        elsewhere = self._tempdir()
        self.write("g", root=elsewhere)
        link = os.path.join(self.local, self.G)
        os.remove(link)
        os.symlink(os.path.join(elsewhere, "g"), link)
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)

    def test_linked_dir_in_local_path_is_not_hidden_after_a_restart(self):
        self.remote.append("Top/L/k")
        elsewhere = self._tempdir()
        self.write("k", root=elsewhere)
        for name in (self.F, self.G):
            self.write(name, root=self.local)
            self.write(name)
        os.symlink(elsewhere, os.path.join(self.local, "Top", "L"))
        self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)
        self.cycle()
        self.assertEqual(S.DOWNLOADED, self.state())
        sizes = {child.name: child.local_size for child in self.registry.get_file("Top", PAIR).get_children()}
        self.assertEqual({"g": SIZE, "Sub": SIZE, "L": SIZE}, sizes)

    def test_unreadable_local_path_file_does_not_stop_the_start(self):
        self._staged_root_with_older_local_copy()
        self.chmod(os.path.join(self.local, "Top", "Sub"), 0o444)  # its files are listed, but can't be examined
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)

    def test_unlistable_local_path_dir_leaves_the_root_out_after_a_restart(self):
        self._staged_root_with_older_local_copy()
        self.write(self.F, SIZE * 2, root=self.local)
        self.chmod(os.path.join(self.local, "Top", "Sub"), 0o333)
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)

    def test_extra_file_in_a_complete_local_path_copy_does_not_strand_the_rest(self):
        self._staged_root_with_older_local_copy()
        self.write("Top/extracted.txt", root=self.local)
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)
        self.cycle(6)
        self.assertEqual([], os.listdir(self.staging))
        self.assertEqual(S.DOWNLOADED, self.state())

    def test_root_without_nested_downloads_is_always_scanned_after_a_restart(self):
        """Nothing else would scan it, or start its move"""
        for name in self.remote:
            self.write(name, root=self.local)
        self.write(self.F)
        self.start()
        self.assertEqual({"Top"}, self.pc.pending_completion)

    def test_root_is_validated_whole(self):
        """However the check ends, the root's move follows it."""
        for error, state in ((None, S.VALIDATED), ("ssh error", S.DOWNLOADED)):
            with self.subTest(error=error):
                self.setUp()
                self.auto_validate()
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
        self.auto_validate()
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
        self.auto_validate()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(2)
        self.remote = []
        self.start()
        self.cycle(4)
        self.assertEqual({self.F, self.G}, self.files(self.local))

    def test_validate_worker_dies(self):
        self.auto_validate()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(2)
        self.validate.die()
        self.cycle(4)
        self.assert_all_moved()

    def test_lost_validation_is_requested_once_more_after_the_move(self):
        """Released as after an error, which moves the root, but owed another check."""
        self._validating_root()
        for status_known in (False, True):
            if not status_known:
                self.jobs = None
                self.validate.die()
            else:
                self.jobs = []
            self.cycle(3)
            self.assertEqual([self.local] * status_known, [request.local_path for request in self.validate.requests])
        self.validate.finish()
        self.cycle(2)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertEqual([], self.validate.requests)
        self.assert_all_moved()

    def _root_waiting_behind_another_check(self):
        """Top finishes in staging, with f queued on its own, while Other is being checked"""
        self.auto_validate()
        self.remote.append("Other")
        self.write("Other", root=self.local)
        self.cycle()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(4)
        self.assertEqual(["Other"], [request.name for request in self.validate.requests])
        self.assertEqual(set(self.remote) - {"Other"}, self.files(self.staging))

    def test_root_waiting_behind_another_check_is_validated_and_moved_whole(self):
        self._root_waiting_behind_another_check()
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(
            [("Top", self.staging)], [(request.name, request.local_path) for request in self.validate.requests]
        )
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assert_all_moved()

    def test_root_waiting_behind_another_check_moves_whole_when_auto_validate_is_turned_off(self):
        self._root_waiting_behind_another_check()
        self.context.config.validate.auto_validate = False
        self.cycle(3)
        self.assert_all_moved()

    def test_root_that_gains_a_file_while_waiting_keeps_its_nested_download(self):
        """Moved out alone, f would leave the rest incomplete in staging for good"""
        for auto_validate in (True, False):
            with self.subTest(auto_validate=auto_validate):
                self.setUp()
                self._root_waiting_behind_another_check()
                self.remote.append("Top/n")
                self.cycle(2)
                self.context.config.validate.auto_validate = auto_validate
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(S.DEFAULT, self.state())
                self.assertEqual({self.F, self.G}, self.files(self.staging))

                self.queue("Top/n")
                self.write("Top/n")
                self.jobs = []
                self.cycle(4)
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(S.VALIDATED if auto_validate else S.DOWNLOADED, self.state())
                self.assert_all_moved()

    def test_nested_download_does_not_wait_for_a_root_stopped_partway(self):
        """Queueing the root again ends the wait: it may never be finished"""
        self._root_waiting_behind_another_check()
        self.queue("Top")
        self.stop(self.G)
        self.cycle(2)
        self.assertEqual({self.F, "Other"}, self.files(self.local))
        self.assertEqual({self.G}, self.files(self.staging))

    def test_waiting_root_is_not_moved_while_a_job_inside_it_runs(self):
        """Its files are complete, so it reads Downloaded with the job still listed"""
        for status_known in (True, False):
            with self.subTest(status_known=status_known):
                self.setUp()
                self._root_waiting_behind_another_check()
                self.queue("Top/Sub")
                self.context.config.validate.auto_validate = False
                self.jobs = ["Top/Sub"] if status_known else None
                self.cycle(3)
                self.assertEqual(S.DOWNLOADED, self.state())
                self.assertEqual({self.F, self.G}, self.files(self.staging))
                self.jobs = []
                self.cycle(3)
                self.assert_all_moved()

    def test_root_waiting_behind_another_check_moves_whole_whatever_its_extraction_does(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                self.setUp()
                self.context.config.autoqueue.auto_extract = True
                self.remote.append("Top/a.rar")
                self.write("Top/a.rar")
                self._root_waiting_behind_another_check()
                result = (ExtractFailedResult if failed else ExtractCompletedResult)(datetime.now(), "Top", True, PAIR)
                results = self.extract.pop_failed if failed else self.extract.pop_completed
                results.return_value = [result]
                self.cycle()
                results.return_value = []
                self.cycle(2)
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(["Top"], [request.name for request in self.validate.requests])
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(S.VALIDATED, self.state())
                self.assert_all_moved()

    def _mark_corrupt(self):
        self.persist.corrupt_file_names.add(persist_key(PAIR, "Top"))
        self.updater.sync_persist_to_all_builders()

    def test_corrupt_root_moves_whole_with_auto_validate_off(self):
        """It ends its download as Corrupt, not Downloaded, and isn't extracted"""
        for auto_extract in (False, True):
            with self.subTest(auto_extract=auto_extract):
                self.setUp()
                self.context.config.autoqueue.auto_extract = auto_extract
                self.remote.append("Top/a.rar")
                self.stopped_root_with_running_nested()
                self._mark_corrupt()
                self.write("Top/a.rar")
                self.finish_nested()
                self.cycle(4)
                self.assertEqual(S.CORRUPT, self.state())
                self.assert_all_moved()

    def test_auto_delete_waits_for_the_scan_of_staging_after_a_local_delete(self):
        """The local scan doesn't cover staging, so it can't show that the root is gone"""
        self._root_waiting_behind_another_check()
        before = self.scan_staging()
        self.pipeline.queue(Command(Action.DELETE_LOCAL, "Top", PAIR))
        self.cycle(2, staging_scan=before)
        self.assertEqual(set(), self.files(self.staging))
        self.assertEqual(S.DOWNLOADED, self.state())
        downloaded = Command(Action.DELETE_REMOTE, "Top", PAIR, auto=True, recheck=lambda f: f.state == S.DOWNLOADED)
        self.pipeline.queue(downloaded)
        with patch("controller.command_pipeline.DeleteRemoteProcess") as delete_process:
            self.cycle(staging_scan=before)
            self.cycle(2)
        delete_process.assert_not_called()
        self.assertTrue(self.pipeline.command_queue.empty())

    def test_older_local_copy_is_checked_after_a_local_delete_from_staging(self):
        """The pass was for the copy in staging that is gone; local_path has a Corrupt one"""
        for passed_before_click in (False, True):
            with self.subTest(passed_before_click=passed_before_click):
                self.setUp()
                self.auto_validate()
                for name in self.remote:
                    self.write(name, root=self.local)
                self._mark_corrupt()
                self.cycle()
                self.queue("Top")
                for name in self.remote:
                    self.write(name)
                self.jobs = []
                self.cycle()
                self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])
                if passed_before_click:
                    # Keeps the root's move from taking the copy in staging along
                    self.pipeline.moved_file_keys.add(persist_key(PAIR, "Top"))
                    self.validate.finish()
                    self.cycle()
                    self.assertEqual(S.VALIDATED, self.state())
                self.pipeline.queue(Command(Action.DELETE_LOCAL, "Top", PAIR))
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(set(), self.files(self.staging))
                self.assertEqual(S.DOWNLOADED, self.state())
                self.assertEqual([self.local], [request.local_path for request in self.validate.requests])

    def test_root_move_is_not_due_for_a_corrupt_root_whose_check_errored(self):
        """Nothing requests that check again, so a nested download must not wait for it"""
        self._root_waiting_behind_another_check()
        self.context.config.validate.auto_validate = False
        self.assertTrue(self.updater._root_move_due("Top", self.pc, ()))
        self._mark_corrupt()
        self.assertFalse(self.updater._root_move_due("Top", self.pc, ()))

    def test_waiting_root_that_is_not_extracted_moves_when_auto_validate_is_turned_off(self):
        """AutoQueue asked for no extraction while it waited: patterns_only with no match"""
        self.context.config.autoqueue.auto_extract = True
        self.remote.append("Top/a.rar")
        self.write("Top/a.rar")
        self._root_waiting_behind_another_check()
        self.context.config.validate.auto_validate = False
        self.cycle(3)
        self.assert_all_moved()

    def test_root_finished_after_auto_validate_is_turned_off_waits_for_its_extraction(self):
        """It waited for a check before it gained n, but n makes a new extraction due"""
        self.context.config.autoqueue.auto_extract = True
        self.remote.append("Top/a.rar")
        self.write("Top/a.rar")
        self._root_waiting_behind_another_check()
        self.remote.append("Top/n")
        self.cycle(2)
        self.context.config.validate.auto_validate = False
        self.queue("Top/n")
        self.write("Top/n")
        self.jobs = []
        self.cycle(4)
        # The nested downloads move alone, as for any root left to an extraction
        self.assertEqual({self.G, "Top/a.rar"}, self.files(self.staging))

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
                self.assertEqual(set(), self.pc.nested_moving_with_root)

    def test_download_requeued_while_waiting_is_not_taken_for_complete(self):
        """Queued itself, or by a folder above or below it, and stopped partway: it
        stays when the root moves."""
        for nested, requeued in ((self.F, self.F), (self.F, "Top"), ("Top/Sub", self.F)):
            with self.subTest(nested=nested, requeued=requeued):
                self.setUp()
                self.auto_validate()
                self.stopped_root_with_running_nested(nested)
                self.finish_nested()
                self.cycle(2)
                self.assertEqual({self.F, self.G}, self.files(self.staging))
                self.queue_during_check(requeued)
                self.assertEqual(set(), self.pc.nested_moving_with_root)
                self.stop(self.F)
                self.validate.finish("ssh error")
                self.cycle(4)
                self.assertEqual({self.F}, self.files(self.staging))
                self.assertEqual({self.G}, self.files(self.local))

    def test_nested_download_goes_with_a_root_whose_move_waits_for_a_local_delete(self):
        """Neither moved on its own while the root is held nor left behind by the
        root's move, whether the delete is beside it or inside it, and runs since
        the root turned Downloaded or since its check."""
        for deleted in (self.G, "Top/Sub/h"):
            for validate in (False, True):
                with self.subTest(deleted=deleted, validate=validate):
                    self._delete_while_the_root_leaves_staging(deleted, validate)

    def _delete_while_the_root_leaves_staging(self, deleted, validate):
        self.setUp()
        self.remote.append("Top/Sub/h")
        if validate:
            self.auto_validate()
        self.stopped_root_with_running_nested("Top/Sub")
        self.write("Top/Sub/h")
        before = self.scan_staging()
        self.finish_nested()
        self.cycle(staging_scan=before)
        if validate:
            self.cycle()
            self.assertEqual(1, len(self.validate.requests))

        moves = []

        def start(process):
            moves.append(process.file_name)
            process.run_once()

        delete_running = [True]
        with (
            patch.object(_InlineMoveProcess, "start", start),
            patch.object(_InlineDeleteLocalProcess, "is_alive", lambda _process: bool(delete_running)),
        ):
            self.command(Action.DELETE_LOCAL, deleted)
            self.validate.finish("ssh error")
            self.cycle(4)
            self.assertEqual([], moves)
            self.assertEqual({"Top"}, self.pc.held_moves)
            self.assertEqual({"Top/Sub"}, self.pc.nested_moving_with_root)

            delete_running.clear()
            self.cycle(4)
            self.assertEqual(["Top"], moves)
            self.remote.remove(deleted)
            self.assert_all_moved()
            self.assertEqual(set(), self.pc.held_moves)

    def test_validation_wins_over_extraction(self):
        """With both on, the check's result moves the root if no extraction was requested."""
        self.remote = [self.F, self.G, "Top/a.rar"]
        self.context.config.autoqueue.auto_extract = True
        self.auto_validate()
        self.stopped_root_with_running_nested()
        self.write("Top/a.rar")
        self.finish_nested()
        self.cycle(3)
        self.assertEqual(set(), self.files(self.local))
        self.validate.remote = self.remote
        self.validate.finish()
        self.cycle(3)
        self.assert_all_moved()

    def test_extraction_ending_first_does_not_take_it_out_from_under_the_check(self):
        """The Extracted root is no longer scanned in staging, but its check still is of that copy."""
        self.remote = [self.F, self.G, "Top/a.rar"]
        self.context.config.autoqueue.auto_extract = True
        self.auto_validate()
        self.stopped_root_with_running_nested()
        self.write("Top/a.rar")
        self.finish_nested()
        self.cycle(2)
        self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Top", True, PAIR)]
        self.cycle()
        self.extract.pop_completed.return_value = []
        self.cycle(3)
        self.assertEqual(set(self.remote), self.files(self.staging))
        self.validate.remote = self.remote
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assert_all_moved()

    def test_root_move_is_not_due_when_it_has_moved_or_a_move_overlaps_it(self):
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle()
        self.pipeline.moved_file_keys.clear()
        self.pipeline.active_move_processes.clear()
        turned_downloaded = {"Top"}
        self.assertTrue(self.updater._root_move_due("Top", self.pc, turned_downloaded))
        self.pipeline.active_move_processes.append(MagicMock(pair_id=PAIR, file_name="Top/other"))
        self.assertFalse(self.updater._root_move_due("Top", self.pc, turned_downloaded))
        self.pipeline.active_move_processes.clear()
        self.pipeline.moved_file_keys.add(persist_key(PAIR, "Top"))
        self.assertFalse(self.updater._root_move_due("Top", self.pc, turned_downloaded))

    def _moved_root_gains_a_file(self):
        """Top moved whole with f; then the remote gets n and Top is queued again."""
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(3)
        self.validate.finish()
        self.cycle(3)
        self.assert_all_moved()
        self.remote.append("Top/n")
        self.cycle()
        self.queue("Top")

    def test_deleting_a_later_partial_leaves_the_moved_copy_alone(self):
        self._moved_root_gains_a_file()
        self.stop("Top/n")
        self.command(Action.DELETE_LOCAL, "Top")
        self.cycle()
        self.assertEqual({self.F, self.G}, self.files(self.local))
        self.assertEqual(set(), self.files(self.staging))

    def test_later_download_of_the_root_moves_whole_with_the_remote_gone(self):
        self.auto_validate()
        self._moved_root_gains_a_file()
        for name in self.remote:
            self.write(name)
        self.jobs = []
        self.cycle(3)
        self.remote = []
        self.cycle()
        self.validate.finish()
        self.cycle(3)
        self.assertEqual({self.F, self.G, "Top/n"}, self.files(self.local))
        self.assertEqual([], os.listdir(self.staging))

    def test_nested_download_does_not_wait_for_a_check_of_the_local_path_copy(self):
        """Taken for part of a root in staging, f would hide that copy after a restart."""
        self.auto_validate()
        for name in self.remote:
            self.write(name, root=self.local)
        self.cycle(2)
        self.assertEqual([self.local], [request.local_path for request in self.validate.requests])
        self.queue_during_check(self.F)
        with patch.object(self.pipeline, "spawn_move_process"):  # cut short by the restart
            self.finish_nested()
            self.cycle()
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)
        self.cycle(3)
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual((self.local, None), self.pipeline._local_copy_dirs("Top", self.pc))
        self.assert_all_moved()

    def _validating_root(self):
        self.auto_validate()
        self.stopped_root_with_running_nested()
        self.finish_nested()
        self.cycle(3)
        self.assertEqual(1, len(self.validate.requests))

    def test_root_downloading_again_is_not_moved_when_the_validate_worker_dies(self):
        self._validating_root()
        self.queue_during_check("Top")
        self.write(self.G, 5)
        self.validate.die()
        self.cycle(3)
        self.assertEqual({self.F, self.G}, self.files(self.staging))
        self.write(self.G)
        self.jobs = []
        self.cycle(3)
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assert_all_moved()

    def test_lost_validation_waits_for_an_lftp_status(self):
        for downloading in (True, False):
            with self.subTest(downloading=downloading):
                self.setUp()
                self._validating_root()
                if downloading:
                    self.queue_during_check("Top")
                jobs, self.jobs = self.jobs, None  # lftp's status times out
                self.validate.die()
                self.cycle(2)
                self.assertEqual({self.F, self.G}, self.files(self.staging))
                self.jobs = jobs
                self.cycle(3)
                if downloading:
                    self.assertEqual({self.F, self.G}, self.files(self.staging))
                else:
                    self.assert_all_moved()

    def test_download_finishing_again_during_the_check_waits_for_it(self):
        self._validating_root()
        self.queue_during_check(self.F)
        self.finish_nested()
        self.cycle(3)
        self.assertEqual({self.F, self.G}, self.files(self.staging))
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assert_all_moved()

    def test_validation_requested_from_the_new_worker_is_waited_for(self):
        def by_command():
            self.validate.die()
            self.command(Action.VALIDATE, "Top")

        def by_a_new_file():
            self.remote.append("Top/n")
            self.cycle()
            self.queue_during_check("Top/n")
            self.write("Top/n")
            self.jobs = []
            self.validate.die()

        # A lost check moves the root like a failed one; asked for again first, it isn't lost
        for request, checked_in in ((by_command, "staging"), (by_a_new_file, "local")):
            with self.subTest(request=request.__name__):
                self.setUp()
                self._validating_root()
                request()
                self.cycle(3)
                self.assertEqual(1, len(self.validate.requests))
                directory = getattr(self, checked_in)
                self.assertEqual(directory, self.validate.requests[0].local_path)
                self.assertEqual(set(self.remote), self.files(directory))
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(S.VALIDATED, self.state())
                self.assert_all_moved()

    def test_result_delivered_before_the_worker_died_is_not_lost(self):
        """Its move was spawned with the result; the key is no longer pending."""
        self.write(self.G)
        self.pipeline._lost_validation_keys.add(persist_key(PAIR, "Top"))
        self.pipeline.release_lost_validations()
        self.assertEqual({self.G}, self.files(self.staging))
        self.assertEqual(set(), self.pipeline._lost_validation_keys)

    def test_root_split_with_local_path_is_validated_there(self):
        """The rest of Top is in local_path, so its move out of staging would not be
        a move of the whole root, and a check of staging would miss g."""
        self.auto_validate()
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
    """A dir without files that stays in staging is not a copy of anything."""

    H = "Top/Sub/h"

    def assert_local_copy_is_used(self):
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual(SIZE * len(self.remote), self.registry.get_file("Top", pair_id=PAIR).local_size)
        self.assertEqual((self.local, None), self.pipeline._local_copy_dirs("Top", self.pc))

    def test_left_by_a_deleted_nested_download(self):
        for name in self.remote:
            self.write(name, root=self.local)
        self.cycle()
        self.queue(self.F)
        self.stop(self.F)
        self.command(Action.DELETE_LOCAL, self.F)
        self.cycle(2)
        self.assertEqual(set(), self.pc.staged_nested)
        self.assertEqual(["Top"], os.listdir(self.staging))
        self.assert_local_copy_is_used()

        self.start()
        self.cycle()
        self.assert_local_copy_is_used()
        self.command(Action.DELETE_LOCAL, "Top")
        self.assertEqual(set(), self.files(self.local))

    def test_left_by_a_stopped_folder_whose_files_were_queued_singly(self):
        self.remote.append(self.H)
        self.write(self.G, root=self.local)
        self.cycle()
        self.queue("Top/Sub")
        self.stop(self.F, self.H)
        for name in (self.F, self.H):
            self.queue(name)
            self.write(name)
            self.jobs = []
            self.cycle(3)
        self.assertEqual(set(self.remote), self.files(self.local))
        self.assertEqual(set(), self.pc.pending_nested_moves)
        self.assertEqual(set(), self.persist.staged_nested_file_names)
        self.assert_local_copy_is_used()
        self.start()
        self.cycle(2)
        self.assert_local_copy_is_used()

    def test_older_copy_left_by_a_delete_from_staging_is_checked_after_a_restart(self):
        """The pass was for the deleted copy"""
        for name in self.remote:
            self.write(name, root=self.local)
        self.cycle()
        self.queue("Top")
        self.auto_validate()
        for name in self.remote:
            self.write(name)
        self.stop()
        self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])
        # Keeps the root's move from taking the copy in staging along
        self.pipeline.moved_file_keys.add(persist_key(PAIR, "Top"))
        self.validate.finish()
        self.cycle()
        self.assertEqual(S.VALIDATED, self.state())
        self.pipeline.queue(Command(Action.DELETE_LOCAL, "Top", PAIR))
        self.pipeline.step()
        self.assertEqual((set(), set(self.remote)), (self.files(self.staging), self.files(self.local)))
        self.persist = ControllerPersist.from_str(self.persist.to_str())
        self.start()
        self.cycle()
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual([self.local], [request.local_path for request in self.validate.requests])

    def test_does_not_make_an_intact_root_corrupt(self):
        """Neither the check at startup nor one asked for looks at the empty dir."""
        self.auto_validate()
        for name in self.remote:
            self.write(name, root=self.local)
        os.makedirs(os.path.join(self.staging, "Top", "Sub"))
        self.start()
        self.cycle(2)
        for asked_for in (False, True):
            if asked_for:
                self.command(Action.VALIDATE, "Top")
            self.assertEqual([self.local], [request.local_path for request in self.validate.requests])
            self.validate.finish()
            self.cycle(3)
            self.assertEqual(S.VALIDATED, self.state())
        self.assertEqual(set(self.remote), self.files(self.local))

    def test_unreadable_staging_dir_is_not_taken_for_empty(self):
        for name in self.remote:
            self.write(name, root=self.local)
        self.cycle()
        self.write(self.F, SIZE // 2)  # downloaded again, partway
        self.chmod(os.path.join(self.staging, "Top", "Sub"), 0)
        self.assertEqual(self.staging, dir_to_validate("Top", self.pc))
        command = Command(Action.DELETE_LOCAL, "Top", PAIR)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()  # the inline process deletes in start(): the staged copy
        self.assertIn("Permission denied", callback.on_failure.call_args[0][0])
        self.assertEqual(set(self.remote), self.files(self.local))

    def test_folder_of_empty_dirs_is_validated_in_staging(self):
        """local_path has no copy yet, so the dirs in staging are the download."""
        self.remote = ["Top/Sub/"]
        self.auto_validate()
        self.cycle()
        # Having no files to fetch, Top reads Downloaded before it is queued
        self.validate.finish("no copy yet")
        self.cycle()
        self.queue("Top")
        os.makedirs(os.path.join(self.staging, "Top", "Sub"))
        self.jobs = []
        self.cycle(2)
        self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])
        self.validate.remote = self.remote
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertTrue(os.path.isdir(os.path.join(self.local, "Top", "Sub")))

    def test_dirs_without_a_local_copy_are_deleted_from_staging(self):
        self.cycle()
        self.queue("Top")
        os.makedirs(os.path.join(self.staging, "Top", "Sub"))
        self.stop()
        self.command(Action.DELETE_LOCAL, "Top")
        self.assertEqual([], os.listdir(self.staging))

    def test_leftover_does_not_hide_the_local_copy_after_a_restart(self):
        for name in (self.F, self.G):
            self.write(name, root=self.local)
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        os.makedirs(os.path.join(self.staging, "Top", "Sub"))
        self.start()
        self.assertEqual(set(), self.pc.pending_completion)
        self.cycle(2)
        self.assert_local_copy_is_used()

    def test_leftover_without_a_local_copy_is_not_taken_for_a_download_after_a_restart(self):
        self.remote = []
        os.makedirs(os.path.join(self.staging, "Top", "Sub"))
        self.start()
        self.cycle(2)
        with self.assertRaises(ModelError):
            self.state()


class TestNestedDownloadWhoseRemoteIsGone(_StagingHarness):
    """It stays in staging, so it stays listed and can be deleted (#828)"""

    def navigation(self, enabled):
        self.context.config.controller.enable_nested_navigation = enabled

    def staged_with_remote_gone(self, size=SIZE // 2, local=(), remote=()):
        """F is in staging; `local` is in local_path and only `remote` is left on the seedbox"""
        for name in local:
            self.write(name, root=self.local)
        self.cycle()
        self.queue(self.F)
        self.write(self.F, size)
        self.cycle()
        # Gone before the scan that would have it complete, which starts its move
        self.remote = list(remote)
        self.jobs = []
        self.cycle(3)

    def row(self, path):
        return self.registry.resolve_full_path(path, pair_id=PAIR)

    def test_staged_nested_download_is_listed_when_its_remote_is_gone(self):
        for size in (SIZE // 2, SIZE):
            with self.subTest(size=size):
                self.setUp()
                self.staged_with_remote_gone(size)
                for restarted in (False, True):
                    if restarted:
                        self.start()
                        self.cycle(3)
                    for path in ("Top", "Top/Sub", self.F):
                        row = self.row(path)
                        self.assertEqual((S.DEFAULT, size, None), (row.state, row.local_size, row.remote_size))
                    self.assertEqual({self.F}, self.files(self.staging))
                    self.assertEqual(set(), self.files(self.local))

    def test_staged_nested_download_is_listed_beside_local_files(self):
        for remote in ((), (self.G,)):
            with self.subTest(remote=remote):
                self.setUp()
                self.staged_with_remote_gone(local=[self.G], remote=remote)
                self.assertEqual(SIZE, self.row(self.G).local_size)
                self.assertEqual((S.DEFAULT, SIZE // 2), (self.row(self.F).state, self.row(self.F).local_size))

    def test_delete_local_removes_it_from_staging(self):
        for navigation, name in ((True, self.F), (True, "Top/Sub"), (True, "Top"), (False, "Top")):
            with self.subTest(navigation=navigation, name=name):
                self.setUp()
                self.staged_with_remote_gone()
                self.navigation(navigation)
                self.command(Action.DELETE_LOCAL, name)
                self.cycle(2)
                self.assertEqual(set(), self.files(self.staging))
                self.assertRaises(ModelError, self.state)
                self.assertEqual(set(), self.pc.staged_nested)
                self.assertEqual(set(), self.persist.staged_nested_file_names)

    def test_delete_local_of_it_leaves_the_files_in_local_path(self):
        self.staged_with_remote_gone(local=[self.G])
        self.command(Action.DELETE_LOCAL, self.F)
        self.cycle(2)
        self.assertEqual((set(), {self.G}), (self.files(self.staging), self.files(self.local)))

    def test_commands_that_need_the_remote_copy_are_refused(self):
        self.staged_with_remote_gone()
        self.context.config.validate.enabled = True
        for action in (Action.QUEUE, Action.DELETE_REMOTE, Action.CLEANUP_LOCAL, Action.VALIDATE):
            for name in ("Top", "Top/Sub", self.F):
                with self.subTest(action=action, name=name):
                    command = Command(action, name, PAIR)
                    callback = MagicMock()
                    command.add_callback(callback)
                    self.pipeline.queue(command)
                    self.cycle()
                    callback.on_failure.assert_called_once()
                    callback.on_success.assert_not_called()
        self.assertEqual({self.F}, self.files(self.staging))

    def test_cleanup_local_of_the_root_removes_it(self):
        self.staged_with_remote_gone(local=[self.G], remote=[self.G])
        self.command(Action.CLEANUP_LOCAL, "Top")
        self.cycle(2)
        self.assertEqual((set(), {self.G}), (self.files(self.staging), self.files(self.local)))

    def test_root_that_only_holds_nested_downloads_does_not_read_downloaded(self):
        self.staged_with_remote_gone()
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        self.start()
        self.pipeline.spawn_move_process = MagicMock()
        self.cycle(3)
        self.assertEqual(S.DEFAULT, self.state())
        self.pipeline.spawn_move_process.assert_not_called()

    def test_restart_does_not_report_the_root_as_downloaded_again(self):
        """Notifiers act on a row that turns Downloaded, not on one added as Downloaded"""
        self.staged_with_remote_gone(local=[self.G])
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        self.start()
        listener = MagicMock()
        self.registry.add_listener(listener)
        now = datetime.now()
        for process in (self.pc.local_scan_process, self.pc.remote_scan_process):
            process.pop_latest_result.return_value = None
        self.pc.lftp.status.return_value = []
        self.pc.active_scan_process.pop_latest_result.return_value = self.scan_staging()
        self.updater.update()
        self.pc.remote_scan_process.pop_latest_result.return_value = ScannerResult(now, [])
        self.updater.update()
        self.cycle(2)
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual({S.DOWNLOADED}, {c[0][0].state for c in listener.file_added.call_args_list})
        self.assertEqual([], [c for c in listener.file_updated.call_args_list if c[0][0].state != c[0][1].state])

    def test_root_that_moved_is_reported_downloaded_once_when_its_remote_goes(self):
        """Its remote copy goes before a local scan shows what moved: it must not read Default"""
        self.staged_with_remote_gone(remote=[self.G])
        listener = MagicMock()
        self.registry.add_listener(listener)
        self.queue("Top")
        self.write(self.G)
        self.jobs = []
        self.cycle(2, local_scan=False)
        self.assertEqual(({self.F}, {self.G}), (self.files(self.staging), self.files(self.local)))
        self.remote = []
        self.cycle(3, local_scan=False)
        self.cycle(2)
        self.assertEqual(S.DOWNLOADED, self.state())
        turned = [c[0][1].state for c in listener.file_updated.call_args_list if c[0][0].state != c[0][1].state]
        self.assertEqual(1, turned.count(S.DOWNLOADED))
        self.assertEqual(SIZE // 2, self.row(self.F).local_size)

    def remove_local_root(self):
        """Such as an import by Sonarr"""
        os.remove(os.path.join(self.local, self.G))
        os.rmdir(os.path.join(self.local, "Top"))

    def test_it_is_hidden_until_a_restart_when_its_downloaded_root_leaves_local_path(self):
        """Known limit: the root may also have just moved, with no local scan showing it yet"""
        self.staged_with_remote_gone(remote=[self.G])
        self.queue("Top")
        self.write(self.G)
        self.jobs = []
        self.cycle(3)
        self.assertEqual({self.G}, self.files(self.local))
        self.remote = []
        self.cycle(2)
        self.remove_local_root()
        self.cycle(3)
        self.assertRaises(ModelError, self.state)
        self.start()
        self.cycle(3)
        self.assertEqual(set(), self.persist.downloaded_file_names)
        self.assertEqual((S.DEFAULT, SIZE // 2), (self.state(), self.row(self.F).local_size))
        self.command(Action.DELETE_LOCAL, self.F)
        self.assertEqual(set(), self.files(self.staging))

    def test_it_does_not_keep_the_record_of_a_root_that_is_gone(self):
        """With the record, a partial of the root left in staging would read Downloaded and be moved"""
        h = "Top/h"
        self.staged_with_remote_gone(local=[self.G], remote=[self.G, h])
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        self.start()
        self.cycle(2)
        self.assertEqual(S.DEFAULT, self.state())
        self.remove_local_root()
        self.cycle(2)
        # Its job ends before lftp's status is read, so the root never shows as Downloading
        self.command(Action.QUEUE, "Top")
        self.write(h, SIZE // 2)
        self.cycle()
        self.remote = []
        self.cycle(3)
        self.assertEqual(set(), self.persist.downloaded_file_names)
        self.start()
        self.cycle(3)
        self.assertEqual(S.DEFAULT, self.state())
        self.assertEqual(({self.F, h}, set()), (self.files(self.staging), self.files(self.local)))

    def test_archive_without_a_remote_copy_is_left_out_of_extraction(self):
        """It can be partial: extracting it would fail the root, and keep its remote copy"""
        self.F = "Top/Sub/bad.rar"
        for other, action in ((self.G, Action.DELETE_REMOTE), ("Top/good.rar", Action.EXTRACT)):
            with self.subTest(other=other):
                self.setUp()
                self.context.config.autoqueue.auto_extract = True
                self.context.config.autoqueue.auto_delete_remote = True
                self.context.config.autoqueue.enabled = False
                self.remote = [self.F, other]
                controller = MagicMock(pending_validation_keys=set())
                controller.get_model_files_and_add_listener.side_effect = self.registry.get_files_and_add_listener
                auto_queue = AutoQueue(self.context, AutoQueuePersist(), controller)
                self.staged_with_remote_gone(local=[other], remote=[other])
                auto_queue.process()
                sent = [c[0][0] for c in controller.queue_command.call_args_list]
                self.assertEqual([(action, "Top")], [(command.action, command.filename) for command in sent])
        self.command(Action.EXTRACT, "Top")
        dispatch = extract.ExtractDispatch()
        with patch("controller.extract.dispatch.Extract.is_archive", side_effect=os.path.exists):
            dispatch.extract(self.extract.extract.call_args[0][0])
        (task,) = dispatch._ExtractDispatch__task_queue.queue
        self.assertEqual([os.path.join(self.local, other)], [path for path, _ in task.archive_paths])

    def test_folder_that_is_only_on_the_remote_cannot_be_deleted_for_it(self):
        """Known limit: a folder still on the remote has no local size for what is staged in it"""
        h = "Top/Sub/h"
        self.remote.append(h)
        self.staged_with_remote_gone(remote=[self.G, h])
        for action in (Action.DELETE_LOCAL, Action.CLEANUP_LOCAL):
            for name in ("Top", "Top/Sub"):
                command = Command(action, name, PAIR)
                callback = MagicMock()
                command.add_callback(callback)
                self.pipeline.queue(command)
                self.cycle()
                callback.on_failure.assert_called_once_with(f"File '{name}' does not exist locally")
        self.assertEqual({self.F}, self.files(self.staging))
        self.command(Action.DELETE_LOCAL, self.F)
        self.assertEqual(set(), self.files(self.staging))

    def test_finished_nested_download_moves_when_its_remote_returns(self):
        self.staged_with_remote_gone(SIZE)
        self.assertEqual({self.F}, self.files(self.staging))
        self.remote = [self.F, self.G]
        self.cycle(3)
        self.assertEqual((set(), {self.F}), (self.files(self.staging), self.files(self.local)))


class TestPartialStagedCopy(_StagingHarness):
    """Top is complete in local_path, and in staging only in part: it was being
    downloaded again. The partial copy must not replace the complete one (#892)."""

    def setUp(self):
        super().setUp()
        self.context.config.autoqueue.auto_delete_remote = True
        for name in self.remote:
            self.write(name, root=self.local)

    def cycle_before_the_staging_scan(self):
        with patch.object(self, "scan_staging", return_value=None):
            self.cycle()

    def sizes(self, root):
        return {name: os.path.getsize(os.path.join(root, name)) for name in self.files(root)}

    def assert_local_copy_is_complete(self):
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
        self.assertEqual([], self.pipeline.active_move_processes)
        self.assertEqual(set(), self.persist.move_failed_file_names)

    def assert_partial_copy_stays(self):
        self.assert_local_copy_is_complete()
        self.assertEqual({self.F: SIZE // 2}, self.sizes(self.staging))

    def restart_with_partial(self):
        self.write(self.F, SIZE // 2)
        self.start()
        self.cycle_before_the_staging_scan()
        self.assertEqual(S.DOWNLOADED, self.state())  # the local_path copy
        self.assert_partial_copy_stays()

    def extraction_ends(self, staging_scan=None):
        self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Top", True, PAIR)]
        self.cycle(staging_scan=staging_scan)
        self.extract.pop_completed.return_value = []

    def download_smaller_version(self):
        """Top's local_path files are larger than the new ones now in staging,
        waiting for a validation; no staging scan was taken since the job ended. Returns the last one before."""
        for name in self.remote:
            self.write(name, SIZE * 2, root=self.local)
        self.cycle()
        self.auto_validate()
        self.queue("Top")
        for name in self.remote:
            self.write(name)
        self.cycle()
        before = self.scan_staging()
        self.jobs = []
        self.cycle(staging_scan=before)
        self.assertEqual({self.F: SIZE * 2, self.G: SIZE * 2}, self.sizes(self.local))
        return before

    def test_restart_before_the_first_staging_scan(self):
        self.restart_with_partial()
        self.cycle(3)
        self.assertEqual(S.DEFAULT, self.state())
        self.assert_partial_copy_stays()

    def test_restart_with_the_remote_copy_deleted(self):
        """The partial copy then reads Downloaded, though a staging scan lists it"""
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        self.remote.clear()
        self.write(self.F, SIZE // 2)
        for _ in range(2):
            self.start()
            self.cycle(3)
            self.assertEqual(S.DOWNLOADED, self.state())
            self.assert_partial_copy_stays()

    def test_remote_listing_that_lacks_the_partial_file(self):
        """Its remote delete is under way, or it was excluded. Top then looks complete"""
        for excluded in (False, True):
            with self.subTest(excluded=excluded):
                self.setUp()
                self.write(self.F)
                self.write(self.G, SIZE // 2)
                self.start()
                if excluded:
                    self.context.config.general.exclude_patterns = "g"
                else:
                    self.remote.remove(self.G)
                self.cycle(3)
                self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
                self.assertEqual({self.F: SIZE, self.G: SIZE // 2}, self.sizes(self.staging))

    def test_restart_with_auto_validate_on(self):
        self.auto_validate()
        self.restart_with_partial()
        self.cycle()
        self.validate.finish()
        self.cycle(3)
        self.assert_partial_copy_stays()

    def test_extraction_of_a_partial_copy(self):
        """Such as one requested while the row showed the local_path copy"""
        self.write(self.F, SIZE // 2)
        self.start()
        self.cycle(2)
        self.assertEqual(S.DEFAULT, self.state())
        self.extraction_ends()
        self.cycle(2)
        self.assert_partial_copy_stays()

    def test_restart_with_a_partial_file_next_to_a_nested_download(self):
        """Top is then left to the local scan, and only the nested download moves"""
        self.write(self.F)
        self.write(self.G, SIZE // 2)
        self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))
        self.start()
        self.cycle(4)
        self.assert_local_copy_is_complete()
        self.assertEqual({self.G: SIZE // 2}, self.sizes(self.staging))

    def test_unfinished_file_at_full_size(self):
        """pget writes at several offsets, so size alone doesn't tell"""
        for staged in ([self.F, self.F + ".lftp-pget-status"], [self.F + ".lftp"]):
            with self.subTest(staged=staged):
                self.setUp()
                for name in staged:
                    self.write(name)
                self.start()
                self.cycle_before_the_staging_scan()
                self.assert_local_copy_is_complete()
                self.assertEqual(set(staged), self.files(self.staging))

    def test_stop_before_a_staging_scan_lists_it(self):
        self.cycle()
        before = self.scan_staging()
        self.queue("Top")
        self.write(self.F, SIZE // 2)
        self.jobs = []
        self.cycle(staging_scan=before)
        self.assertEqual(S.DOWNLOADED, self.state())  # the local_path copy
        self.assert_partial_copy_stays()
        self.cycle(3)
        self.assertEqual(S.DEFAULT, self.state())
        self.assert_partial_copy_stays()

    def test_stop_while_the_staging_scan_still_shows_an_earlier_copy(self):
        self.cycle()
        self.write(self.F)
        self.write(self.G)
        self.active_names = ["Top"]
        before = self.scan_staging()
        os.remove(os.path.join(self.staging, self.G))
        self.queue("Top")
        self.write(self.F, SIZE // 2)
        self.jobs = []
        self.cycle(staging_scan=before)
        self.assert_partial_copy_stays()

    def test_finished_before_a_restart_moves(self):
        for name in self.remote:
            self.write(name)
        self.start()
        self.cycle_before_the_staging_scan()
        self.cycle(2)
        self.assert_all_moved()

    def test_finished_smaller_version_moves_once_a_staging_scan_has_it(self):
        self.write(self.G, SIZE * 2, root=self.local)
        for name in self.remote:
            self.write(name)
        self.persist.move_failed_file_names.add(persist_key(PAIR, "Top"))
        self.start()
        self.cycle_before_the_staging_scan()
        self.assertEqual(SIZE * 2, self.sizes(self.local)[self.G])
        self.assertEqual({persist_key(PAIR, "Top")}, self.persist.move_failed_file_names)
        self.cycle(3)
        self.assert_all_moved()
        self.assert_local_copy_is_complete()

    def test_finished_smaller_version_of_a_corrupt_root_moves_once_a_staging_scan_has_it(self):
        self.write(self.G, SIZE * 2, root=self.local)
        self.persist.corrupt_file_names.add(persist_key(PAIR, "Top"))
        self.start()
        self.cycle()
        before = self.scan_staging()
        self.queue("Top")
        for name in self.remote:
            self.write(name)
        self.jobs = []
        self.cycle(staging_scan=before)
        self.assertEqual(S.CORRUPT, self.state())  # the local_path copy
        self.assertEqual(SIZE * 2, self.sizes(self.local)[self.G])
        self.cycle(3)
        self.assert_all_moved()
        self.assert_local_copy_is_complete()

    def test_smaller_version_validated_before_a_staging_scan_moves_after_it(self):
        before = self.download_smaller_version()
        self.validate.finish()
        self.cycle(staging_scan=before)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertEqual({self.F: SIZE * 2, self.G: SIZE * 2}, self.sizes(self.local))
        self.cycle(3)
        self.assert_all_moved()
        self.assert_local_copy_is_complete()

    def test_smaller_version_extracted_before_a_staging_scan_moves_after_it(self):
        self.auto_validate = lambda: None
        self.context.config.autoqueue.auto_extract = True
        with patch.object(ModelFile, "is_extractable", True):
            before = self.download_smaller_version()
            self.extraction_ends(staging_scan=before)
            self.assertEqual(S.EXTRACTED, self.state())
            self.assertEqual({self.F: SIZE * 2, self.G: SIZE * 2}, self.sizes(self.local))
            self.cycle(3)
        self.assert_all_moved()
        self.assert_local_copy_is_complete()

    def test_staging_is_scanned_as_soon_as_a_job_ends(self):
        self.cycle()
        self.queue("Top")
        self.pc.active_scan_process.force_scan.reset_mock()
        self.jobs = []
        self.cycle()
        self.pc.active_scan_process.force_scan.assert_called_once_with()

    def test_smaller_version_extracted_while_it_is_validated_moves(self):
        self.download_smaller_version()
        self.cycle()
        self.extraction_ends()
        self.cycle(2)
        self.validate.finish()
        self.cycle(3)
        self.assert_all_moved()
        self.assert_local_copy_is_complete()
        self.assertEqual({}, self.pc.complete_in_staging)

    def test_failed_move_of_a_smaller_version_is_retried(self):
        """Also once its remote copy is gone, which staging scans can't confirm it by"""
        self.download_smaller_version()
        self.cycle()
        self.validate.finish()
        with self.failing_moves():
            self.cycle(2)
        self.assertEqual(S.MOVE_FAILED, self.state())
        self.remote.clear()
        self.cycle(3)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
        self.assertEqual([], os.listdir(self.staging))
        self.assertEqual(set(), self.persist.move_failed_file_names)

    def test_held_move_of_a_smaller_version_starts_though_a_staged_file_was_deleted(self):
        self.download_smaller_version()
        self.cycle()
        with patch.object(self.pipeline, "local_delete_overlaps", return_value=True):
            self.validate.finish()
            self.cycle()
            self.assertEqual({"Top"}, self.pc.held_moves)
            os.remove(os.path.join(self.staging, self.G))
        self.cycle(3)
        self.assertEqual({self.F: SIZE, self.G: SIZE * 2}, self.sizes(self.local))
        self.assertEqual([], os.listdir(self.staging))

    def test_partial_copy_larger_than_the_remote_one(self):
        """The remote copy was replaced by a smaller version, or its listing is behind"""
        for name in ("Top", self.F):
            for listed in (SIZE, SIZE // 2):
                with self.subTest(name=name, listed=listed):
                    self.setUp()
                    complete = {self.F: SIZE * 2, self.G: SIZE * 2}
                    for path in self.remote:
                        self.write(path, SIZE * 2, root=self.local)
                    self.cycle()
                    self.queue(name)
                    partial = [path for path in self.remote if path.startswith(name)]
                    for path in partial:
                        self.write(path, SIZE + 5)
                    self.cycle()
                    self.jobs = []
                    with patch(f"{__name__}.SIZE", listed):
                        self.cycle(4)
                    self.assertEqual(complete, self.sizes(self.local))
                    self.assertEqual(dict.fromkeys(partial, 15), self.sizes(self.staging))
                    self.assertEqual({}, self.pc.complete_in_staging)

    def test_job_that_was_never_listed_spoils_a_copy_whose_move_failed(self):
        for name in self.remote:
            self.write(name)
        self.start()
        with self.failing_moves():
            self.cycle(2)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.pc.complete_in_staging)
        self.active_names = ["Top"]
        before = self.scan_staging()
        self.pc.lftp.queue.side_effect = lambda *_, **__: self.write(self.F, SIZE // 2)
        self.pipeline.queue(Command(Action.QUEUE, "Top", PAIR))
        self.cycle(staging_scan=before)
        self.assertEqual({}, self.pc.complete_in_staging)
        self.cycle(4)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
        self.assertEqual(SIZE // 2, self.sizes(self.staging)[self.F])

    def test_rejected_queue_keeps_what_was_complete(self):
        self.download_smaller_version()
        self.cycle()
        self.validate.finish()
        with self.failing_moves():
            self.cycle()
        self.pc.lftp.queue.side_effect = LftpError("no")
        self.pipeline.queue(Command(Action.QUEUE, "Top", PAIR))
        self.pipeline.step()
        self.assertEqual({}, self.pc.jobs_ended_since_scan)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.pc.complete_in_staging)

    def test_copy_that_shrank_since_it_was_complete(self):
        """Nothing was queued: the size on disk no longer is the recorded one"""
        self.download_smaller_version()
        self.cycle()
        self.validate.finish()
        with self.failing_moves():
            self.cycle(2)
        self.write(self.F, SIZE // 2)
        self.cycle(3)
        self.assertEqual({self.F: SIZE * 2, self.G: SIZE * 2}, self.sizes(self.local))

    def test_smaller_version_of_a_nested_download_moves_once_a_staging_scan_has_it(self):
        self.write(self.F, SIZE * 2, root=self.local)
        self.cycle()
        self.queue(self.F)
        self.write(self.F)
        self.cycle()
        before = self.scan_staging()
        self.jobs = []
        self.cycle(staging_scan=before)
        self.assertEqual(SIZE * 2, self.sizes(self.local)[self.F])
        self.cycle(3)
        self.assert_local_copy_is_complete()
        self.assertEqual([], os.listdir(self.staging))

    def test_nothing_is_taken_for_complete_while_the_lftp_status_is_unknown(self):
        """A job may be writing there"""
        for name in self.remote:
            self.write(name)
        self.start()
        self.jobs = None
        self.cycle()
        self.assertEqual({}, self.pc.complete_in_staging)

    def test_queueing_again_forgets_what_was_complete(self):
        self.download_smaller_version()
        self.cycle()
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.pc.complete_in_staging)
        self.queue_during_check("Top/Sub")
        self.assertEqual({self.G: SIZE}, self.pc.complete_in_staging)

    def test_retry_of_a_failed_nested_move(self):
        """The nested download was fetched again since; a restart gives it new retries"""
        self.write(self.F, SIZE // 2)
        for names in (self.persist.move_failed_file_names, self.persist.staged_nested_file_names):
            names.add(persist_key(PAIR, self.F))
        self.start()
        self.cycle_before_the_staging_scan()
        self.cycle(3)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
        self.assertEqual({self.F: SIZE // 2}, self.sizes(self.staging))
        self.write(self.F)
        self.cycle(3)
        self.assert_all_moved()

    def test_nested_download_does_not_wait_for_a_refused_root(self):
        self.write(self.F)
        self.write(self.G, SIZE // 2)
        self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))
        self.persist.move_failed_file_names.add(persist_key(PAIR, "Top"))
        self.start()
        self.cycle(4)
        self.assertEqual({self.G: SIZE // 2}, self.sizes(self.staging))
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))

    def test_unfinished_file_does_not_fill_in_for_a_removed_local_copy(self):
        os.remove(os.path.join(self.local, self.F))
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        self.remote.clear()
        self.write(self.F, SIZE // 2)
        self.write(self.F + ".lftp-pget-status", 1)
        self.start()
        self.cycle(3)
        self.assertEqual({self.G: SIZE}, self.sizes(self.local))

    def test_single_file(self):
        self.remote[:] = ["m"]
        self.write("m", root=self.local)
        for unscanned in ("restart", "stop"):
            with self.subTest(unscanned=unscanned):
                if unscanned == "restart":
                    self.write("m", SIZE // 2)
                    self.start()
                    self.cycle_before_the_staging_scan()
                else:
                    os.remove(os.path.join(self.staging, "m"))
                    self.start()
                    self.cycle()
                    before = self.scan_staging()
                    self.queue("m")
                    self.write("m", SIZE // 2)
                    self.jobs = []
                    self.cycle(staging_scan=before)
                self.assertEqual(S.DOWNLOADED, self.state("m"))  # the local_path copy
                self.cycle(3)
                self.assertEqual(SIZE, self.sizes(self.local)["m"])
                self.assertEqual({"m": SIZE // 2}, self.sizes(self.staging))

    def test_refusal_is_logged_once_and_checked_once_per_scan(self):
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Top"))
        self.remote.clear()
        self.write(self.F, SIZE // 2)
        self.start()
        self.pipeline._logger = MagicMock()
        self.cycle(3)
        self.pipeline._logger.warning.assert_called_once_with(
            "Not moving 'Top' out of staging: 'Top/Sub/f' is not known to be complete there"
        )
        for process in (self.pc.active_scan_process, self.pc.local_scan_process, self.pc.remote_scan_process):
            process.pop_latest_result.return_value = None
        with patch.object(self.pipeline, "_find_partial_file") as find:
            self.updater.update()
        find.assert_not_called()


class TestValidationBeforeTheStagingScan(_StagingHarness):
    """Top is complete in local_path and in staging only in part, which no staging scan
    has shown yet: its row is the local_path copy, so the partial one isn't checked (#908)."""

    KEY = persist_key(PAIR, "Top")
    NOT_SCANNED = "The staging copy of 'Top' has not been scanned yet, try again in a moment"

    @override
    def setUp(self):
        super().setUp()
        self.auto_validate()
        for name in self.remote:
            self.write(name, root=self.local)

    def restart_before_the_staging_scan(self):
        # Through the file format, like a real restart
        self.persist = ControllerPersist.from_str(self.persist.to_str())
        self.start()
        with patch.object(self, "scan_staging", return_value=None):
            self.cycle()
        self.assertEqual(S.DOWNLOADED, self.state())

    def assert_local_copy_is_validated_once_the_partial_is_gone(self):
        """The partial copy was shown, and stays shown, without a check of it"""
        for _ in range(4):
            self.cycle()
            self.assertEqual(S.DEFAULT, self.state())
        self.assertEqual([], self.validate.requests)
        self.assertEqual(set(), self.persist.corrupt_file_names)
        self.command(Action.DELETE_LOCAL, "Top")
        self.cycle(2)
        self.assertEqual([self.local], [request.local_path for request in self.validate.requests])
        self.validate.finish()
        self.cycle(2)
        self.assertEqual(S.VALIDATED, self.state())

    def test_restart_does_not_validate_a_partial_staged_copy(self):
        self.write(self.F, SIZE // 2)
        self.restart_before_the_staging_scan()
        self.assertEqual([], self.validate.requests)
        self.assert_local_copy_is_validated_once_the_partial_is_gone()

    def test_stop_before_a_scan_does_not_mark_the_root_corrupt(self):
        self.persist.validated_file_names.add(self.KEY)
        self.start()
        self.cycle(2)
        before = self.scan_staging()
        self.queue("Top")
        self.write(self.F, SIZE // 2)
        self.jobs = []
        self.cycle(staging_scan=before)
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual([], self.validate.requests)
        self.assert_local_copy_is_validated_once_the_partial_is_gone()

    def test_partial_of_a_root_that_moved_earlier_stays_shown(self):
        """lftp never lists the job, so nothing else notes that Top is in staging again"""
        self.persist.validated_file_names.add(self.KEY)
        self.start()
        self.cycle(2)
        self.pipeline.moved_file_keys.add(self.KEY)
        before = self.scan_staging()
        self.pipeline.queue(Command(Action.QUEUE, "Top", PAIR))
        self.pipeline.step()
        self.write(self.F, SIZE // 2)
        self.cycle(staging_scan=before)
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual([], self.validate.requests)
        self.cycle()  # Top is in the scan after this one
        self.assert_local_copy_is_validated_once_the_partial_is_gone()

    def test_partial_left_beside_a_moved_nested_download_is_not_validated(self):
        """Top was left out of the staging scan for the nested download's sake"""
        for auto in (True, False):
            with self.subTest(auto=auto):
                self.setUp()
                self.context.config.validate.auto_validate = auto
                self.write(self.F)
                self.write(self.G, SIZE // 2)
                self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))
                self.start()
                self.cycle(3)
                self.assertEqual({self.G}, self.files(self.staging))
                if not auto:
                    self.assert_manual_validate_is_rejected()
                self.cycle(3)
                self.assertEqual([], self.validate.requests)
                self.assertEqual(set(), self.persist.corrupt_file_names)
                self.assertEqual(S.DEFAULT, self.state())

    def click_validate(self):
        """The error, or None if it was accepted"""
        command, callback = Command(Action.VALIDATE, "Top", PAIR), MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()
        return callback.on_failure.call_args[0][0] if callback.on_failure.called else None

    def assert_manual_validate_is_rejected(self, error=NOT_SCANNED):
        self.assertEqual(error, self.click_validate())
        self.assertEqual([], self.validate.requests)

    def settle_then_stage(self, record):
        """Full-size files with other bytes turn up in staging, with the scans settled"""
        self.context.config.validate.auto_validate = False
        self.persist = ControllerPersist()
        self.persist.downloaded_file_names.add(self.KEY)
        if record:
            getattr(self.persist, record).add(self.KEY)
        self.start()
        self.cycle(3)
        for name in self.remote:
            self.write(name)
            with open(os.path.join(self.staging, name), "w") as f:
                f.write("B" * SIZE)

    def test_rejected_validate_does_not_move_the_unchecked_copy(self):
        for record in (None, "validated_file_names", "corrupt_file_names"):
            with self.subTest(record=record):
                self.setUp()
                self.settle_then_stage(record)
                self.pipeline.moved_file_keys.add(self.KEY)
                saved = self.persist.to_str()
                self.assert_manual_validate_is_rejected()
                self.assertEqual({self.KEY}, self.pipeline.moved_file_keys)
                self.assertEqual(set(), self.pc.pending_completion)
                self.cycle(5)
                for name in self.remote:
                    with open(os.path.join(self.local, name)) as f:
                        self.assertEqual("x" * SIZE, f.read())
                self.assertEqual(set(self.remote), self.files(self.staging))
                self.assertEqual(saved, self.persist.to_str())

    def test_validate_is_accepted_whenever_it_is_tried_again(self):
        """Extract Failed settles a root, so nothing else keeps it in the staging scan"""
        for cycles in (2, 6, 10, 20):
            with self.subTest(cycles=cycles):
                self.setUp()
                self.settle_then_stage("extract_failed_file_names")
                self.assertEqual(S.EXTRACT_FAILED, self.state())
                self.assert_manual_validate_is_rejected()
                for _ in range(3):
                    self.cycle(cycles)
                    self.assertEqual(S.EXTRACT_FAILED, self.state())
                    self.assertIsNone(self.click_validate())
                self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])

    def test_unreadable_staged_copy_is_not_scanned(self):
        """A scan of it would end the active scanner, and the app with it"""
        self.write(self.F)
        self.chmod(os.path.join(self.staging, "Top/Sub"), 0)
        for _ in range(3):
            self.start()
            self.cycle(3)
            self.assert_manual_validate_is_rejected("The staging copy of 'Top' can't be read")
            self.cycle(3)
            self.assertNotIn("Top", self.active_names)
        self.assertEqual(set(), self.persist.corrupt_file_names)

    def test_unreadable_staged_copy_is_logged_once_and_read_once_per_scan(self):
        self.write(self.F)
        self.chmod(os.path.join(self.staging, "Top/Sub"), 0)
        self.start()
        with (
            patch.object(SystemScanner, "scan_single", side_effect=PermissionError("denied")) as read,
            patch.object(self.pipeline._logger, "warning") as warning,
        ):
            with patch.object(self, "scan_staging", return_value=None):
                self.cycle(5)
            read.assert_called_once_with("Top")
            self.cycle(3)
            self.assertEqual(4, read.call_count)
            warning.assert_called_once_with("Not validating 'Top': its staging copy can't be read: denied")

    def test_row_does_not_show_the_half_moved_copy(self):
        for name in self.remote:
            self.write(name)
        self.restart_before_the_staging_scan()
        self.cycle()
        self.assertEqual({"Top"}, self.pc.staging_scan_requests)
        self.validate.finish()
        with (
            patch.object(_InlineMoveProcess, "start"),
            patch.object(_InlineMoveProcess, "is_alive", return_value=True),
        ):
            self.cycle(2)
            self.assertEqual(1, len(self.pipeline.active_move_processes))
            os.remove(os.path.join(self.staging, self.G))  # as the move deletes its source
            for _ in range(3):
                self.cycle()
                self.assertEqual(S.VALIDATED, self.state())

    def test_nested_partial_left_by_the_move_does_not_hide_the_rest(self):
        self.settle_then_stage("extract_failed_file_names")
        self.pipeline.moved_file_keys.clear()
        self.assert_manual_validate_is_rejected()
        self.cycle(2)
        self.queue(self.F)
        self.stop(self.F)
        self.persist.extract_failed_file_names.clear()
        self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Top", True, PAIR)]
        self.cycle()
        self.extract.pop_completed.return_value = []
        self.cycle(4)
        self.assertEqual({self.F}, self.files(self.staging))
        row = self.registry.resolve_full_path(self.G, pair_id=PAIR)
        self.assertEqual((S.DOWNLOADED, SIZE), (row.state, row.local_size))

    def test_nested_partial_whose_remote_file_is_gone(self):
        self.write(self.F, SIZE // 2)
        self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))
        self.remote.remove(self.F)
        self.start()
        for _ in range(3):
            self.cycle(2)
            self.assertEqual(S.DOWNLOADED, self.state())
            self.assert_manual_validate_is_rejected("Cannot validate 'Top' while 'Top/Sub/f' is in staging")
        self.command(Action.DELETE_LOCAL, self.F)
        self.cycle(2)
        self.assertEqual([self.local], [request.local_path for request in self.validate.requests])

    def test_staging_turned_off_without_a_restart(self):
        self.write(self.F, SIZE // 2)
        self.start()
        self.context.config.controller.use_staging = False
        with patch.object(self, "scan_staging", return_value=None):
            self.cycle()
        self.assertEqual(S.DOWNLOADED, self.state())
        self.assertEqual([], self.validate.requests)
        self.cycle(2)
        self.assertEqual(S.DEFAULT, self.state())
        self.assertEqual([], self.validate.requests)

    def test_manual_validate_is_rejected_until_the_staged_copy_is_scanned(self):
        self.context.config.validate.auto_validate = False
        for record in ("validated_file_names", "corrupt_file_names"):
            with self.subTest(record=record):
                self.persist = ControllerPersist()
                getattr(self.persist, record).add(self.KEY)
                self.write(self.F, SIZE // 2)
                self.start()
                with patch.object(self, "scan_staging", return_value=None):
                    self.cycle()
                self.assert_manual_validate_is_rejected()
                self.assertEqual({self.KEY}, getattr(self.persist, record))

    def test_finished_staged_copy_is_validated_after_its_scan(self):
        for name in self.remote:
            self.write(name)
        self.restart_before_the_staging_scan()
        self.assertEqual([], self.validate.requests)
        self.cycle()
        self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assert_all_moved()

    def test_local_copy_is_validated_when_staging_has_none(self):
        for leftover in (False, True):
            with self.subTest(leftover=leftover):
                if leftover:
                    os.makedirs(os.path.join(self.staging, "Top/Sub"))
                self.restart_before_the_staging_scan()
                self.assertEqual([self.local], [request.local_path for request in self.validate.requests])


class TestJobThatEndedShort(_StagingHarness):
    """Only a download a scan had complete is recorded as downloaded (#852)"""

    CASES = tuple(itertools.product((True, False), (True, False), ("Top", "m")))

    def _download_half(self, staging, auto_delete, root):
        """`root`, a folder or a single file, is downloading. Returns the dir it is
        written to and the file in it that is there at half size."""
        self.setUp()
        self.context.config.controller.use_staging = staging
        self.context.config.autoqueue.auto_delete_remote = auto_delete
        self.remote = [self.F, self.G] if root == "Top" else [root]
        self.start()
        where = self.staging if staging else self.local
        self.cycle()
        self.queue(root)
        self.write(self.remote[-1], SIZE // 2, root=where)
        self.cycle()
        self.assertEqual(S.DOWNLOADING, self.state(root))
        return where, self.remote[-1]

    def test_stopped_partial_stays_default_when_its_remote_is_gone(self):
        for case in self.CASES:
            with self.subTest(case=case):
                where, partial = self._download_half(*case)
                root = case[-1]
                self.pc.lftp.kill.side_effect = lambda _name: self.jobs.clear() or True
                self.command(Action.STOP, root)
                self.pc.lftp.kill.assert_called_once_with(root)
                self.cycle()
                self.remote = []
                self.cycle(3)
                self.assertEqual(S.DEFAULT, self.state(root))
                self.assertEqual({partial}, self.files(where))
                self.assertEqual(set(), self.persist.downloaded_file_names)

    def test_failed_job_is_not_recorded_as_downloaded(self):
        for case in self.CASES:
            with self.subTest(case=case):
                self._download_half(*case)
                self.jobs = []
                self.cycle(2)
                self.assertEqual(S.DEFAULT, self.state(case[-1]))
                self.assertEqual(set(), self.persist.downloaded_file_names)

    def test_finished_download_is_recorded_once_a_scan_has_it_complete(self):
        for case in self.CASES:
            with self.subTest(case=case):
                where, _ = self._download_half(*case)
                root, files = case[-1], set(self.remote)
                # The scans trail the job
                self.jobs = []
                self.cycle()
                self.assertEqual(set(), self.persist.downloaded_file_names)
                for name in files:
                    self.write(name, root=where)
                # The move waits, so that it runs with the remote copy gone
                with patch.object(self.pipeline, "spawn_move_process", return_value=False):
                    self.cycle()
                self.assertEqual({persist_key(PAIR, root)}, self.persist.downloaded_file_names)
                self.remote = []
                self.cycle(3)
                self.assertEqual(S.DOWNLOADED, self.state(root))
                self.assertEqual(files, self.files(self.local))
                self.assertEqual(set(), self.files(self.staging))

    def test_stopped_and_deleted_file_reads_default(self):
        """Not Deleted: it was never downloaded"""
        for case in self.CASES:
            with self.subTest(case=case):
                where, _ = self._download_half(*case)
                self.jobs = []
                self.cycle(2)
                self.command(Action.DELETE_LOCAL, case[-1])
                self.cycle(2)
                self.assertEqual(set(), self.files(where))
                self.assertEqual(S.DEFAULT, self.state(case[-1]))

    def test_download_extracted_before_a_scan_has_it_complete_is_recorded(self):
        """Extract sent between the job's end and the scan: the row never reads Downloaded"""
        for case in self.CASES:
            with self.subTest(case=case):
                where, _ = self._download_half(*case)
                root = case[-1]
                self.jobs = []
                self.cycle()
                self.command(Action.EXTRACT, root)
                for name in self.remote:
                    self.write(name, root=where)
                result = ExtractCompletedResult(datetime.now(), root, root == "Top", PAIR)
                self.extract.pop_completed.return_value = [result]
                self.cycle()
                self.extract.pop_completed.return_value = []
                self.assertEqual(S.EXTRACTED, self.state(root))
                self.remote = []
                self.cycle(3)
                self.assertEqual(S.EXTRACTED, self.state(root))

    def test_download_whose_move_fails_before_it_reads_extracted_is_recorded(self):
        """The extraction's result, and so the move, can come while the row still reads Extracting"""
        for case in self.CASES:
            staging, _, root = case
            if not staging:
                continue
            with self.subTest(case=case):
                self._download_half(*case)
                is_dir = root == "Top"
                self.jobs = []
                self.cycle()
                self.command(Action.EXTRACT, root)
                for name in self.remote:
                    self.write(name)
                status = ExtractStatus(root, is_dir, ExtractStatus.State.EXTRACTING, PAIR)
                statuses = self.extract.worker.pop_latest_statuses
                statuses.return_value = ExtractStatusResult(datetime.now(), [status])
                self.cycle()
                self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), root, is_dir, PAIR)]
                with self.failing_moves():
                    self.cycle()
                    self.assertEqual(S.EXTRACTING, self.state(root))
                    self.extract.pop_completed.return_value = []
                    statuses.return_value = ExtractStatusResult(datetime.now(), [])
                    self.cycle()
                    self.assertEqual(S.MOVE_FAILED, self.state(root))
                    self.remote = []
                    self.cycle(5)
                    self.assertEqual(S.MOVE_FAILED, self.state(root))

    def test_recorded_rows_are_not_synced_one_by_one_at_startup(self):
        self.remote = [f"f{i}" for i in range(6)]
        for name in self.remote:
            self.write(name, root=self.local)
        self.persist.downloaded_file_names.update(persist_key(PAIR, name) for name in self.remote)
        self.persist.extracted_file_names.update(persist_key(PAIR, name) for name in self.remote[:3])
        self.start()
        with patch.object(self.updater, "sync_persist_to_all_builders") as sync:
            self.cycle()
        self.assertEqual([S.EXTRACTED] * 3 + [S.DOWNLOADED] * 3, [self.state(name) for name in self.remote])
        sync.assert_not_called()

    def test_corrupt_download_is_recorded_when_auto_validate_is_turned_on_meanwhile(self):
        """Queued with auto-validate off, it stays Corrupt and never reads Downloaded"""
        for case in self.CASES:
            with self.subTest(case=case):
                self._download_half(*case)
                root = case[-1]
                for name in self.remote:
                    self.write(name, root=self.local)
                self.persist.corrupt_file_names.add(persist_key(PAIR, root))
                self.start()
                self.cycle()
                self.queue(root)
                self.assertEqual(S.DOWNLOADING, self.state(root))
                self.auto_validate()
                for name in self.remote:
                    self.write(name)
                self.jobs = []
                self.cycle()
                self.assertEqual(S.CORRUPT, self.state(root))
                self.remote = []
                self.cycle(3)
                self.assertEqual(S.CORRUPT, self.state(root))

    def test_download_no_scan_had_complete_before_its_remote_went_stays_in_staging(self):
        """Known trade-off (#927): it can't be told from a partial"""
        for case in self.CASES:
            staging, _, root = case
            if not staging:
                continue
            with self.subTest(case=case):
                self._download_half(*case)
                files = set(self.remote)
                listener = MagicMock()
                self.registry.add_listener(listener)
                self.jobs = []
                self.cycle()
                for name in files:
                    self.write(name)
                self.remote = []
                self.cycle(3)
                self.assertEqual(S.DEFAULT, self.state(root))
                self.assertEqual({S.DEFAULT}, {c[0][1].state for c in listener.file_updated.call_args_list})
                self.start()
                self.cycle(3)
                self.assertRaises(ModelError, self.state, root)
                self.assertEqual(files, self.files(self.staging))
                self.assertEqual(set(), self.files(self.local))


class _InlineDeleteRemoteProcess(_Inline):
    """Takes `file_name` out of the fake remote listing."""

    remote: ClassVar[list[str]]

    def __init__(self, file_name, **_):
        self.file_name = file_name
        self.name = "DeleteRemote"

    def set_mp_log_queue(self, queue, level):
        pass

    def propagate_exception(self):
        pass

    def run_once(self):
        self.remote[:] = [f for f in self.remote if f.split("/", 1)[0] != self.file_name]


class TestAutoDeleteWaitsForStaging(_StagingHarness):
    """The remote copy is deleted automatically only once nothing of the root is
    in staging any more (#912). AutoQueue runs after each cycle, as in production."""

    @override
    def setUp(self):
        super().setUp()
        patcher = patch("controller.command_pipeline.DeleteRemoteProcess", _InlineDeleteRemoteProcess)
        patcher.start()
        self.addCleanup(patcher.stop)
        _InlineDeleteRemoteProcess.remote = self.remote
        autoqueue = self.context.config.autoqueue
        autoqueue.enabled = False
        autoqueue.patterns_only = False
        autoqueue.auto_delete_remote = True
        self.start()

    @override
    def start(self):
        # A restart loads what was saved
        self.persist = ControllerPersist.from_str(self.persist.to_str())
        super().start()
        controller = MagicMock(pending_validation_keys=self.pipeline.pending_validation_keys)
        controller.get_model_files.side_effect = self.registry.get_files
        controller.get_model_files_and_add_listener.side_effect = self.registry.get_files_and_add_listener
        controller.queue_command.side_effect = self.pipeline.queue
        self.auto_queue = AutoQueue(self.context, AutoQueuePersist(), controller)

    @override
    def cycle(self, times=1, staging_scan=None, local_scan=True):
        for _ in range(times):
            super().cycle(staging_scan=staging_scan, local_scan=local_scan)
            self.auto_queue.process()

    def write_all(self, size=SIZE, root=None):
        for name in self.remote:
            self.write(name, size, root)

    def sizes(self, root):
        return {name: os.path.getsize(os.path.join(root, name)) for name in self.files(root)}

    def download(self):
        """Top is downloaded to staging and its job has just ended"""
        self.cycle()
        self.queue("Top")
        self.write_all()
        self.cycle()
        self.jobs = []

    def assert_remote_kept(self):
        self.assertEqual([self.F, self.G], self.remote)

    def test_waits_while_the_move_fails_and_goes_after_it_succeeds(self):
        self.fail_to_move()
        self.assert_remote_kept()
        self.start()  # with retries again
        self.cycle(4)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
        self.assertEqual([], self.remote)

    def test_waits_for_a_running_move(self):
        """Also in its last step, when it has emptied staging: it can still fail"""
        self.download()
        running = True
        with patch.object(_InlineMoveProcess, "is_alive", lambda _: running):
            self.cycle(3)
            self.assertEqual(set(), self.files(self.staging))
            self.assert_remote_kept()
            running = False
            self.cycle(3)
        self.assertEqual([], self.remote)

    def test_smaller_version_reaches_local_path_before_its_remote_goes(self):
        """A Corrupt root is downloaded again, as smaller files, and passes before a scan
        of staging confirmed them: the move is refused until one does (cases A and B)"""
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.setUp()
                self.persist.corrupt_file_names.add(persist_key(PAIR, "Top"))
                self.auto_validate()
                self.start()
                self.write_all(SIZE * 2, self.local)
                self.cycle()
                self.queue("Top")
                self.write_all()
                self.cycle()
                before = self.scan_staging()
                self.jobs = []
                if restart:
                    self.start()
                self.cycle(staging_scan=before)
                self.validate.finish()
                self.cycle(3, staging_scan=before)
                if self.files(self.staging):
                    self.assert_remote_kept()
                self.cycle(2)
                self.validate.finish()
                self.cycle(4)
                self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
                self.assertEqual([], self.remote)

    def test_restart_during_a_copy_finishes_the_move_first(self):
        """Case C: local_path has a part of the new version, staging all of it"""
        self.download()
        half = lambda _: self.write(self.F, SIZE // 2, self.local)  # noqa: E731
        with (
            patch.object(_InlineMoveProcess, "run_once", half),
            patch.object(_InlineMoveProcess, "is_alive", lambda _: True),
        ):
            self.cycle(3)
            self.assert_remote_kept()
        self.start()
        self.cycle(4)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
        self.assertEqual([], self.remote)

    def test_waits_for_a_nested_download_in_staging(self):
        """Top is complete in local_path; a file of it was downloaded again and can't move"""
        self.write_all(root=self.local)
        self.write(self.F)
        self.persist.staged_nested_file_names.add(persist_key(PAIR, self.F))
        self.start()
        with self.failing_moves():
            self.cycle(8)
        self.assertEqual({self.F}, self.files(self.staging))
        self.assert_remote_kept()
        self.start()
        self.cycle(4)
        self.assertEqual([], os.listdir(self.staging))
        self.assertEqual([], self.remote)

    def test_waits_for_an_unfinished_single_file(self):
        """Only its temp file is in staging, and no scan of it has come in"""
        self.remote[:] = ["m"]
        self.write("m", root=self.local)
        self.write("m" + Constants.LFTP_TEMP_FILE_SUFFIX, SIZE // 2)
        self.start()
        with patch.object(self, "scan_staging", return_value=None):
            self.cycle(3)
        self.assertEqual(S.DOWNLOADED, self.state("m"))
        self.assertEqual(["m"], self.remote)

    def test_waits_when_staging_is_turned_off_without_a_restart(self):
        """Nothing moves it any more, and lftp writes there until the restart"""
        self.download()
        self.context.config.controller.use_staging = False
        self.cycle(4)
        self.assertEqual({self.F, self.G}, self.files(self.staging))
        self.assert_remote_kept()

    def test_does_not_wait_without_files_in_staging(self):
        """An empty leftover dir there doesn't count; with staging off nothing does"""
        for staging in (True, False):
            with self.subTest(staging=staging):
                self.setUp()
                self.context.config.controller.use_staging = staging
                os.makedirs(os.path.join(self.staging, "Top", "Sub"))
                self.write_all(root=self.local)
                self.start()
                self.cycle(3)
                self.assertEqual([], self.remote)

    def test_manual_delete_does_not_wait(self):
        self.download()
        with patch.object(_InlineMoveProcess, "is_alive", lambda _: True), self.failing_moves():
            self.cycle(2)
            self.assertEqual({self.F, self.G}, self.files(self.staging))
            self.command(Action.DELETE_REMOTE, "Top")
        self.assertEqual([], self.remote)

    def fail_to_move(self, times=8):
        """Top is in staging and its retries are used up, unless `times` is lower"""
        self.download()
        with self.failing_moves():
            self.cycle(times)
        self.assertEqual(S.MOVE_FAILED, self.state())

    def test_delete_local_of_a_failed_move(self):
        """It is the way out once the retries are used up. What the move had copied to
        local_path goes too: it would read Downloaded, and release the remote copy"""
        for copied in ((), (self.F,), (self.F, self.G)):
            for times in (2, 8):
                with self.subTest(copied=copied, times=times):
                    self.setUp()
                    self.fail_to_move(times)
                    for name in copied:
                        self.write(name, root=self.local)
                    with self.failing_moves():
                        self.command(Action.DELETE_LOCAL, "Top")
                        self.cycle(4)
                    self.assertEqual(set(), self.files(self.staging) | self.files(self.local))
                    self.assertEqual(set(), self.persist.move_failed_file_names)
                    self.assertIn(self.state(), (S.DEFAULT, S.DELETED))
                    self.assert_remote_kept()
                    self.assertTrue(self.pipeline.command_queue.empty())
                    self.download()
                    self.cycle(4)
                    self.assertEqual({self.F, self.G}, self.files(self.local))
                    self.assertEqual([], self.remote)

    def test_delete_local_of_a_failed_nested_move(self):
        self.cycle()
        self.queue(self.F)
        self.write(self.F)
        self.cycle()
        self.jobs = []
        with self.failing_moves():
            self.cycle(8)
        self.command(Action.DELETE_LOCAL, self.F)
        self.cycle(3)
        self.assertEqual(set(), self.files(self.staging))
        self.assertEqual(set(), self.persist.move_failed_file_names)
        self.assert_remote_kept()

    def test_delete_local_that_fails_keeps_the_move_failure(self):
        self.fail_to_move()
        with patch.object(_InlineDeleteLocalProcess, "run_once"):
            self.command(Action.DELETE_LOCAL, "Top")
            self.cycle(3)
        self.assertEqual({self.F, self.G}, self.files(self.staging))
        self.assertEqual(S.MOVE_FAILED, self.state())
        self.assert_remote_kept()

    def test_delete_local_of_a_failed_move_stays_inside_both_folders(self):
        """Top is a link out of local_path: what it points at is not deleted"""
        outside = self._tempdir()
        self.fail_to_move()
        self.write(self.F, root=outside)
        os.symlink(os.path.join(outside, "Top"), os.path.join(self.local, "Top"))
        self.command(Action.DELETE_LOCAL, "Top")
        self.cycle(2)
        self.assertEqual(set(), self.files(self.staging))
        self.assertEqual({self.F}, self.files(outside))

    def fail_over_an_older_copy(self):
        """local_path has an older, smaller Top; the new one is stuck in staging"""
        self.write_all(SIZE // 2, self.local)
        self.fail_to_move()

    def assert_delete_local_is_refused(self, error):
        """Nothing is deleted, and a restart lets the move finish"""
        before = self.sizes(self.staging), self.sizes(self.local)
        command = Command(Action.DELETE_LOCAL, "Top", PAIR)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        with self.failing_moves():
            self.cycle(3)
        callback.on_failure.assert_called_once_with(error)
        self.assertEqual(before, (self.sizes(self.staging), self.sizes(self.local)))
        self.assertEqual(S.MOVE_FAILED, self.state())
        self.start()
        self.cycle(4)
        self.assertEqual({self.F: SIZE, self.G: SIZE}, self.sizes(self.local))
        self.assertEqual(set(), self.files(self.staging))
        self.assertEqual(S.DOWNLOADED, self.state())

    def test_delete_local_of_a_failed_move_is_refused_once_the_remote_is_gone(self):
        """local_path has half of what the move copied, or an older version: staging has the
        only complete copy"""
        for copied in ({self.F: SIZE, self.G: SIZE // 2}, {self.F: SIZE // 2, self.G: SIZE // 2}):
            with self.subTest(copied=copied):
                self.setUp()
                self.fail_to_move()
                for name, size in copied.items():
                    self.write(name, size, self.local)
                self.remote.clear()
                self.cycle(2)
                self.assert_delete_local_is_refused("Cannot delete 'Top': its remote copy is gone")

    def test_delete_local_of_a_failed_move_before_the_first_remote_listing(self):
        """Whether the remote copy is gone isn't known yet, so the refusal doesn't say so"""
        self.write(self.F)
        self.write(self.F, SIZE // 2, self.local)
        for names in (self.persist.move_failed_file_names, self.persist.staged_nested_file_names):
            names.add(persist_key(PAIR, self.F))
        self.start()
        self.pc.remote_scan_process.pop_latest_result.side_effect = lambda: None
        command = Command(Action.DELETE_LOCAL, self.F, PAIR)
        callback = MagicMock()
        command.add_callback(callback)
        with self.failing_moves():
            self.cycle(2)
            self.pipeline.queue(command)
            self.cycle()
        callback.on_failure.assert_called_once_with(f"Cannot delete '{self.F}': remote listing unavailable")
        self.assertEqual({self.F: SIZE}, self.sizes(self.staging))
        self.assertEqual({self.F: SIZE // 2}, self.sizes(self.local))

    def test_delete_local_of_a_failed_move_is_refused_when_another_pair_may_own_a_copy(self):
        self.fail_over_an_older_copy()
        other = MagicMock(pair_id="p2", local_path=self.local, remote_scan_in_model=True)
        other.name = "Other"
        self.persist.downloaded_file_names.add(persist_key("p2", "Top"))
        self.pipeline._pair_contexts = [self.pc, other]
        self.assert_delete_local_is_refused(
            "Cannot delete 'Top': 'Other' uses the same local folder and has, or had, 'Top'"
        )

    def test_delete_local_of_a_failed_move_with_the_only_copy_in_staging(self):
        """Nothing is left behind that could be taken for the download, so it is a way out
        with the remote copy gone or a shared folder too"""
        for remote_gone in (True, False):
            with self.subTest(remote_gone=remote_gone):
                self.setUp()
                self.fail_to_move()
                self.context.path_pairs_config.add_pair(PathPair(name="Other", remote_path="/o", local_path=self.local))
                if remote_gone:
                    self.remote.clear()
                    self.cycle(2)
                self.command(Action.DELETE_LOCAL, "Top")
                self.cycle(3)
                self.assertEqual(set(), self.files(self.staging) | self.files(self.local))
                self.assertEqual(set(), self.persist.move_failed_file_names)
                if remote_gone:
                    self.assertRaises(ModelError, self.state)
                else:
                    self.assertIn(self.state(), (S.DEFAULT, S.DELETED))
                    self.assert_remote_kept()

    def test_delete_local_of_a_failed_move_after_staging_is_turned_off(self):
        """Without a restart the row still shows the copy in staging"""
        for older_copy in (False, True):
            with self.subTest(older_copy=older_copy):
                self.setUp()
                if older_copy:
                    self.fail_over_an_older_copy()
                else:
                    self.fail_to_move()
                self.context.config.controller.use_staging = False
                self.cycle(2)
                self.command(Action.DELETE_LOCAL, "Top")
                self.cycle(3)
                self.assertEqual(set(), self.files(self.staging) | self.files(self.local))
                self.assertEqual(set(), self.persist.move_failed_file_names)
                self.assertIn(self.state(), (S.DEFAULT, S.DELETED))
                self.assert_remote_kept()

    def test_failed_move_keeps_showing_until_a_retry_works(self):
        """After each retry and after the last one (#988)"""
        for auto_delete in (False, True):
            for tries in (2, 9):
                with self.subTest(auto_delete=auto_delete, tries=tries):
                    self.setUp()
                    self.context.config.autoqueue.auto_delete_remote = auto_delete
                    self.start()
                    self.download()
                    with self.failing_moves():
                        self.cycle()
                        states = set()
                        for _ in range(tries - 1):
                            self.cycle()
                            states.add(self.state())
                    self.assertEqual({S.MOVE_FAILED}, states)
                    self.cycle(4)
                    moved = tries == 2  # the retries are used up otherwise
                    self.assertEqual(S.DOWNLOADED if moved else S.MOVE_FAILED, self.state())
                    self.assertEqual(moved, self.files(self.local) == {self.F, self.G})
                    self.assertEqual(set(), self.pc.pending_completion)


# The harness itself has no tests to run
del _StagingHarness
