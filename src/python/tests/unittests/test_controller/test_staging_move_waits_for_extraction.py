# Copyright 2017, Inderpreet Singh, All rights reserved.

"""The move of a root out of staging and the extraction of its archives never overlap
(#950), through the real pipeline, updater, model, AutoQueue and move process. Only
lftp, the remote and the extract, validate and remote delete workers are faked."""

import os
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from controller import AutoQueue, AutoQueuePersist
from controller.commands import Command
from controller.controller_persist import ControllerPersist
from controller.extract import ExtractCompletedResult, ExtractFailedResult, ExtractStatus, ExtractStatusResult
from controller.persist_keys import persist_key
from controller.validate import ValidateFailedResult, ValidateStatus, ValidateStatusResult
from model import ModelFile
from tests.unittests.test_controller import test_nested_downloads_in_staging as staging_tests

S = ModelFile.State
Action = Command.Action
PAIR = staging_tests.PAIR
ARCHIVE, MOVIE = "Top/a.rar", "Top/movie.mkv"
FULL = 100
# That module deletes the name once its own classes have it
_StagingHarness = staging_tests.TestEmptyStagingDirs.__base__


class TestStagingMoveWaitsForExtraction(_StagingHarness):
    @override
    def setUp(self):
        super().setUp()
        patcher = patch("controller.command_pipeline.DeleteRemoteProcess")
        self.delete_remote = patcher.start()
        self.delete_remote.return_value.is_alive.return_value = False
        self.addCleanup(patcher.stop)
        self.auto_validate()
        autoqueue = self.context.config.autoqueue
        autoqueue.enabled = autoqueue.patterns_only = autoqueue.auto_delete_remote = False
        autoqueue.auto_extract = True
        self.remote[:] = [ARCHIVE]
        self.start()

    @override
    def start(self):
        # Through the file format, as a real restart
        self.persist = ControllerPersist.from_str(self.persist.to_str())
        super().start()
        self.extract.recreate_if_dead.return_value = False
        controller = MagicMock()
        controller.get_model_files.side_effect = self.registry.get_files
        controller.get_model_files_and_add_listener.side_effect = self.registry.get_files_and_add_listener
        controller.pending_validation_keys = self.pipeline.pending_validation_keys
        controller.queue_command = self.pipeline.queue
        self.auto_queue = AutoQueue(self.context, AutoQueuePersist(), controller)

    @override
    def cycle(self, times=1, staging_scan=None, local_scan=True):
        for _ in range(times):
            super().cycle(staging_scan=staging_scan, local_scan=local_scan)
            self.auto_queue.process()
            self.extract.worker.pop_latest_statuses.return_value = None
            self.extract.pop_completed.return_value = []
            self.extract.pop_failed.return_value = []

    def download(self):
        """Top is downloaded to staging, and its validation requested. AutoQueue's Extract is
        sent in the next cycle."""
        self.cycle()
        self.queue("Top")
        for name in self.remote:
            self.write(name)
        self.jobs = []
        self.cycle()
        self.assertEqual(["Top"], [request.name for request in self.validate.requests])

    def extraction_runs(self, shown=True):
        """The worker has taken the request and written part of the movie."""
        self.cycle()
        self.extract.extract.assert_called_once()
        self.write(MOVIE, FULL // 10)
        if shown:
            self.show_extracting()
            self.cycle()

    def show_extracting(self, *names):
        statuses = [ExtractStatus(name, True, ExtractStatus.State.EXTRACTING, PAIR) for name in names or ("Top",)]
        self.extract.worker.pop_latest_statuses.return_value = ExtractStatusResult(datetime.now(), statuses)

    def extraction_ends(self, failed=False):
        self.extract.worker.pop_latest_statuses.return_value = ExtractStatusResult(datetime.now(), [])
        if failed:
            self.extract.pop_failed.return_value = [ExtractFailedResult(datetime.now(), "Top", True, PAIR)]
        else:
            self.write(MOVIE, FULL)
            self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Top", True, PAIR)]

    def mismatch(self):
        self.validate.requests = []
        result = ValidateFailedResult(datetime.now(), "Top", True, PAIR, "mismatch", is_checksum_mismatch=True)
        self.validate.failed.append(result)

    def sizes(self, root):
        return {name: os.path.getsize(os.path.join(root, name)) for name in self.files(root)}

    def assert_moved_whole(self):
        self.assertEqual({ARCHIVE: staging_tests.SIZE, MOVIE: FULL}, self.sizes(self.local))
        self.assertEqual(set(), self.files(self.staging))

    def send(self, action, name="Top", **kwargs):
        command, callback = Command(action, name, PAIR, **kwargs), MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()
        return callback

    def test_check_that_passes_first_does_not_move_the_root(self):
        for shown in (True, False):  # the worker's status can trail the request
            with self.subTest(shown=shown):
                self.setUp()
                self.download()
                self.extraction_runs(shown)
                self.validate.finish()
                self.cycle(3)
                self.assertEqual({}, self.sizes(self.local))
                self.extraction_ends()
                self.cycle(2)
                self.assert_moved_whole()
                self.assertEqual(S.VALIDATED, self.state())

    def test_move_waits_for_the_extraction_and_the_local_folder(self):
        """Whichever ends first. Until the extraction does, a restart must not see it Validated"""
        for folder_back_first in (True, False):
            with self.subTest(folder_back_first=folder_back_first):
                self.setUp()
                self.download()
                self.extraction_runs()
                os.rename(self.local, self.local + ".off")
                self.cycle()
                self.validate.finish()
                self.cycle(2)
                self.assertNotIn("Top", self.persist.to_str().split('"validated"')[1])
                if folder_back_first:
                    os.rename(self.local + ".off", self.local)
                else:
                    self.extraction_ends()
                self.cycle(2)
                self.assertEqual({ARCHIVE, MOVIE}, self.files(self.staging))
                if folder_back_first:
                    self.extraction_ends()
                else:
                    self.assertFalse(os.path.exists(self.local))
                    os.rename(self.local + ".off", self.local)
                self.cycle(2)
                self.assert_moved_whole()
                self.assertEqual(S.VALIDATED, self.state())

    def test_move_does_not_wait_forever(self):
        """Whatever becomes of the extraction. Delete Local is accepted until the row reads Extracting"""

        def fails():
            self.extraction_ends(failed=True)

        def worker_dies():
            self.extract.recreate_if_dead.side_effect = [True, False, False, False]

        def copy_is_deleted():
            self.send(Action.DELETE_LOCAL).on_success.assert_called_once_with()
            self.cycle()
            self.extraction_ends(failed=True)

        for ends in (fails, worker_dies, copy_is_deleted):
            with self.subTest(ends=ends.__name__):
                self.setUp()
                self.download()
                self.extraction_runs(shown=False)
                self.validate.finish()
                self.cycle()
                self.assertEqual({"Top"}, self.pc.held_moves)
                ends()
                self.cycle(3)
                self.assertEqual(set(), self.pc.held_moves)
                self.assertEqual(set(), self.files(self.staging))
                expected = set() if ends is copy_is_deleted else {ARCHIVE, MOVIE}
                self.assertEqual(expected, self.files(self.local))

    def test_extract_during_a_move(self):
        """Refused by hand. An automatic one waits for the end of the move: it is sent only once"""
        for moving in ("Top", "Top/Sub"):
            with self.subTest(moving=moving):
                self.setUp()
                self.context.config.autoqueue.auto_extract = False
                self.write(ARCHIVE, root=self.local)
                self.start()
                self.cycle(2)
                move = MagicMock(pair_id=PAIR, file_name=moving)
                move.is_alive.return_value = True
                move.pop_failed.return_value = []
                self.pipeline.active_move_processes.append(move)

                error = f"A staging move is in progress for '{moving}'"
                self.send(Action.EXTRACT).on_failure.assert_called_once_with(error)
                automatic = self.send(Action.EXTRACT, auto=True)
                self.cycle(3)
                automatic.on_failure.assert_not_called()
                self.extract.extract.assert_not_called()

                move.is_alive.return_value = False
                self.cycle(2)
                automatic.on_success.assert_called_once_with()
                self.extract.extract.assert_called_once()

    def test_automatic_extract_that_waits_for_a_move_outlasts_a_check(self):
        """AutoQueue sends it only when the row turns Downloaded, not when it turns Validated"""
        self.context.config.autoqueue.auto_extract = False
        self.context.config.validate.auto_validate = False
        self.write(ARCHIVE, root=self.local)
        self.start()
        self.cycle(2)
        move = MagicMock(pair_id=PAIR, file_name="Top/Sub")
        move.is_alive.return_value = True
        move.pop_failed.return_value = []
        self.pipeline.active_move_processes.append(move)
        automatic = self.send(Action.EXTRACT, auto=True)
        self.send(Action.VALIDATE).on_success.assert_called_once_with()
        statuses = [ValidateStatus("Top", True, ValidateStatus.State.VALIDATING, PAIR)]
        self.validate.worker.pop_latest_statuses.return_value = ValidateStatusResult(datetime.now(), statuses)
        self.cycle(2)
        self.assertEqual(S.VALIDATING, self.state())
        move.is_alive.return_value = False
        self.cycle(2)
        self.extract.extract.assert_not_called()

        self.validate.worker.pop_latest_statuses.return_value = ValidateStatusResult(datetime.now(), [])
        self.validate.finish()
        self.cycle()
        self.assertEqual(S.VALIDATED, self.state())
        self.cycle(2)
        automatic.on_failure.assert_not_called()
        automatic.on_success.assert_called_once_with()
        self.extract.extract.assert_called_once()

    def test_extract_again_before_the_result_is_refused(self):
        """As once the row reads Extracting. The first result would end the wait while the second runs"""
        self.download()
        self.extraction_runs(shown=False)
        self.assertEqual(S.DOWNLOADED, self.state())
        again = self.send(Action.EXTRACT)
        again.on_failure.assert_called_once_with("File 'Top' in state State.EXTRACTING cannot be extracted")
        again.on_success.assert_not_called()
        self.extract.extract.assert_called_once()

    def test_nested_move_waits_for_the_extraction_of_its_root(self):
        """Also the retry of one that failed, which must stay recorded as failed meanwhile"""
        nested = "Top/Sub/f"
        for failed_before in (False, True):
            with self.subTest(failed_before=failed_before):
                self.setUp()
                self.context.config.validate.auto_validate = False
                self.context.config.autoqueue.auto_extract = False
                self.write(ARCHIVE, root=self.local)
                self.remote.append(nested)
                self.start()
                self.cycle()
                self.queue(nested)
                before = self.scan_staging()
                self.write(nested)
                self.jobs = []
                if failed_before:
                    with self.failing_moves():
                        self.cycle(2)
                    self.pipeline.cleanup()
                    self.assertEqual({persist_key(PAIR, nested)}, self.persist.move_failed_file_names)
                else:
                    self.cycle(staging_scan=before)  # the job ended; no scan shows its file yet
                self.send(Action.EXTRACT).on_success.assert_called_once_with()
                self.cycle(3)
                self.assertEqual({nested}, self.files(self.staging))
                self.assertNotIn(nested, self.pc.held_moves)  # it stays in its own record
                self.assertEqual(failed_before, bool(self.persist.move_failed_file_names))
                self.extraction_ends(failed=True)
                self.cycle(3)
                self.assertEqual({ARCHIVE, nested}, self.files(self.local))
                self.assertEqual(set(), self.files(self.staging))
                self.assertEqual(set(), self.persist.move_failed_file_names)

    def test_auto_remote_delete_waits_while_the_move_is_held(self):
        """The check's pass used to start the move before that delete ran"""
        self.context.config.autoqueue.auto_delete_remote = True
        self.start()
        self.download()
        self.extraction_runs(shown=False)
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.delete_remote.assert_not_called()
        self.show_extracting()
        self.cycle(2)
        self.delete_remote.assert_not_called()
        self.extraction_ends()
        self.cycle(3)
        self.assert_moved_whole()
        self.delete_remote.assert_called()

    def test_restart_during_the_extraction_extracts_again_before_the_move(self):
        """The restart kills the extraction, which leaves part of the movie in staging"""
        for passed in (False, True):
            with self.subTest(passed=passed):
                self.setUp()
                self.download()
                self.extraction_runs()
                if passed:
                    self.validate.finish()
                    self.cycle()
                self.start()
                self.cycle(2)
                self.extract.extract.assert_called_once()
                self.validate.finish()
                self.cycle(2)
                self.assertEqual({}, self.sizes(self.local))
                self.extraction_ends()
                self.cycle(2)
                self.assert_moved_whole()
                self.assertEqual(S.VALIDATED, self.state())
                self.start()
                self.cycle()
                self.assertEqual(S.VALIDATED, self.state())  # saved once it has moved

    def test_move_does_not_wait_when_nothing_is_extracted(self):
        """Auto-extract is off, no pattern matches, or another root is being extracted"""
        for case in ("auto-extract off", "no pattern matches", "another root"):
            with self.subTest(case=case):
                self.setUp()
                self.context.config.autoqueue.auto_extract = case == "no pattern matches"
                self.context.config.autoqueue.patterns_only = True
                if case == "another root":
                    self.remote.append("Other/b.rar")
                    self.write("Other/b.rar", root=self.local)
                    self.persist.validated_file_names.add(persist_key(PAIR, "Other"))
                self.start()
                self.cycle()
                if case == "another root":
                    self.send(Action.EXTRACT, "Other").on_success.assert_called_once_with()
                self.download()
                self.validate.finish()
                self.cycle(2)
                self.assertIn(ARCHIVE, self.files(self.local))

    def test_restart_during_the_hold_keeps_a_mismatch_and_the_remote_copy(self):
        """Forgotten, it may never be found again: the root would read Extracted, which allows
        the automatic remote delete of the only good copy"""
        for case in ("auto-validate on", "off during the hold", "off at startup", "remote copy gone"):
            with self.subTest(case=case):
                self.setUp()
                self.delete_remote.reset_mock()
                self.context.config.autoqueue.auto_delete_remote = True
                self.start()
                self.download()
                self.extraction_runs()
                self.mismatch()
                self.cycle()
                self.assertEqual({"Top"}, self.pc.held_moves)
                if case == "off during the hold":
                    self.context.config.validate.auto_validate = False
                elif case == "remote copy gone":
                    self.remote.clear()
                self.cycle()
                self.persist = ControllerPersist.from_str(self.persist.to_str())  # the last save
                if case == "off at startup":
                    self.context.config.validate.auto_validate = False
                self.start()
                self.cycle(3)
                if self.extract.extract.called:
                    self.extraction_ends()
                self.cycle(4)
                self.delete_remote.assert_not_called()
                self.assertEqual(S.CORRUPT, self.state())

    def test_queue_during_the_extraction(self):
        """Refused by hand, for the root and for something in it. An automatic one waits for the
        extraction and the move after it, which would otherwise take files lftp is writing"""
        for name in ("Top", ARCHIVE):
            with self.subTest(name=name):
                self.setUp()
                self.download()
                self.extraction_runs(shown=False)
                self.validate.finish()
                self.cycle()
                self.pc.lftp.queue.reset_mock()
                error = "An extraction is in progress for 'Top'"
                self.send(Action.QUEUE, name).on_failure.assert_called_once_with(error)
                automatic = self.send(Action.QUEUE, name, auto=True)
                self.cycle(2)
                automatic.on_failure.assert_not_called()
                self.pc.lftp.queue.assert_not_called()
                self.extraction_ends()
                self.cycle(3)
                self.assert_moved_whole()
                self.pc.lftp.queue.assert_called_once()

    def test_result_of_a_dead_worker_does_not_end_the_wait_for_a_new_extraction(self):
        """It was delivered just before the worker died, and is applied after the new worker
        could have been asked. Another root's request in that cycle is not lost with the old one"""
        self.write("Other/b.rar", root=self.local)
        self.remote.append("Other/b.rar")
        self.persist.validated_file_names.add(persist_key(PAIR, "Other"))
        self.start()
        self.download()
        self.extraction_runs(shown=False)
        self.extract.recreate_if_dead.side_effect = [True] + [False] * 9
        self.extraction_ends(failed=True)
        again, other = (Command(Action.EXTRACT, name, PAIR) for name in ("Top", "Other"))
        self.pipeline.queue(again)
        self.pipeline.queue(other)
        self.cycle()
        requested = [call.args[0].model_file.name for call in self.extract.extract.call_args_list]
        self.assertEqual(["Top", "Other"], requested)
        self.assertEqual({persist_key(PAIR, "Other")}, self.pipeline.pending_extraction_keys)
        self.send(Action.EXTRACT).on_success.assert_called_once_with()


# The harness itself has no tests to run
del _StagingHarness
