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

    def test_extract_again_before_the_result_is_not_sent(self):
        """The result of the first would end the wait while the second runs"""
        self.download()
        self.extraction_runs(shown=False)
        self.send(Action.EXTRACT).on_success.assert_called_once_with()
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
                if not failed_before:
                    self.send(Action.EXTRACT).on_success.assert_called_once_with()
                self.queue(nested)
                self.write(nested)
                self.jobs = []
                if failed_before:
                    with self.failing_moves():
                        self.cycle(2)
                    self.pipeline.cleanup()
                    self.assertEqual({persist_key(PAIR, nested)}, self.persist.move_failed_file_names)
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


# The harness itself has no tests to run
del _StagingHarness
