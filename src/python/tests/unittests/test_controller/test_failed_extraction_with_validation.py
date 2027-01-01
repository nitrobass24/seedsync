# Copyright 2017, Inderpreet Singh, All rights reserved.

"""A failed extraction of a root that is also validated (#949), through the real
pipeline, updater, model, AutoQueue and WebhookNotifier. Only lftp, the remote and
the extract, validate and remote delete workers are faked."""

import itertools
import os
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from common import ArrInstance, IntegrationsConfig, PathPair, PathPairsConfig
from controller import AutoQueue, AutoQueuePersist
from controller.arr_notifier import ArrNotifier
from controller.commands import Command
from controller.controller_persist import ControllerPersist
from controller.extract import ExtractCompletedResult, ExtractFailedResult, ExtractStatus, ExtractStatusResult
from controller.notifier import WebhookNotifier
from controller.persist_keys import persist_key
from model import ModelFile
from tests.unittests.test_controller import test_nested_downloads_in_staging as staging_tests

S = ModelFile.State
Action = Command.Action
PAIR = staging_tests.PAIR
ORDERS = (
    "extraction first",
    "same cycle",
    "check first, extraction running",
    "check first, extraction not shown yet",
)
# That module deletes the name once its own classes have it
_StagingHarness = staging_tests.TestEmptyStagingDirs.__base__


class TestFailedExtractionWithValidation(_StagingHarness):
    @override
    def setUp(self):
        super().setUp()
        patcher = patch("controller.command_pipeline.DeleteRemoteProcess")
        self.delete_remote = patcher.start()
        self.delete_remote.return_value.is_alive.return_value = False
        self.addCleanup(patcher.stop)
        self.auto_validate()
        self.context.config.autoqueue.enabled = False
        self.context.config.autoqueue.patterns_only = False
        self.context.config.autoqueue.auto_extract = True
        self.context.config.autoqueue.auto_delete_remote = True
        notifications = self.context.config.notifications
        notifications.webhook_url = "http://hook"
        notifications.discord_webhook_url = notifications.telegram_bot_token = ""
        notifications.notify_on_download_start = notifications.notify_on_download_complete = True
        notifications.notify_on_extraction_complete = notifications.notify_on_extraction_failed = True
        self.remote[:] = ["Top/a.rar"]

    @override
    def start(self):
        super().start()
        self.extract.recreate_if_dead.return_value = False
        self.events = []
        notifier = WebhookNotifier(self.context.config, self.context.logger)
        self.addCleanup(notifier.shutdown)
        notifier._fire_webhook = lambda event, name, _timestamp, **_: self.events.append((event, name))
        self.registry.add_listener(notifier)
        self._add_arr_notifier()
        controller = MagicMock()
        controller.get_model_files.side_effect = self.registry.get_files
        controller.get_model_files_and_add_listener.side_effect = self.registry.get_files_and_add_listener
        controller.pending_validation_keys = self.pipeline.pending_validation_keys
        controller.queue_command = self.pipeline.queue
        self.auto_queue = AutoQueue(self.context, AutoQueuePersist(), controller)

    def _add_arr_notifier(self):
        """Records for each scan if it finds the file in the final folder."""
        self.scans = []
        sonarr = ArrInstance(name="S", kind="sonarr", url="http://s", api_key="k")
        integrations, pairs = IntegrationsConfig(), PathPairsConfig()
        integrations.add_instance(sonarr)
        pairs.add_pair(
            PathPair(pair_id=PAIR, name="p", remote_path="/r", local_path=self.local, arr_target_ids=[sonarr.id])
        )
        notifier = ArrNotifier(integrations, pairs, self.context.logger)
        self.addCleanup(notifier.shutdown)
        notifier._fire_scan = lambda path, **_: self.scans.append(os.path.exists(os.path.join(path, "a.rar")))
        self.registry.add_listener(notifier)

    @override
    def cycle(self, times=1, staging_scan=None):
        for _ in range(times):
            super().cycle(staging_scan=staging_scan)
            self.auto_queue.process()
            self.extract.worker.pop_latest_statuses.return_value = None
            self.extract.pop_completed.return_value = []
            self.extract.pop_failed.return_value = []

    def _show_extracting(self, running=True):
        statuses = [ExtractStatus("Top", True, ExtractStatus.State.EXTRACTING, PAIR)] if running else []
        self.extract.worker.pop_latest_statuses.return_value = ExtractStatusResult(datetime.now(), statuses)

    def _end_extraction(self, failed=True):
        self._show_extracting(False)
        if failed:
            self.extract.pop_failed.return_value = [ExtractFailedResult(datetime.now(), "Top", True, PAIR)]
        else:
            self.extract.pop_completed.return_value = [ExtractCompletedResult(datetime.now(), "Top", True, PAIR)]

    def _download(self, staging=False):
        """Top is downloaded; its extraction and its validation are requested."""
        self.context.config.controller.use_staging = staging
        self.start()
        self.delete_remote.reset_mock()
        self.cycle()
        self.queue("Top")
        self.write("Top/a.rar", root=self.staging if staging else self.local)
        self.jobs = []
        self.cycle(2)
        self.assertEqual(S.DOWNLOADED, self.state())
        self.extract.extract.assert_called_once()
        self.assertEqual(["Top"], [request.name for request in self.validate.requests])

    def _run_order(self, order, failed):
        if order == "extraction first":
            self._show_extracting()
            self.cycle()
            self._end_extraction(failed)
            self.cycle(2)
            self.validate.finish()
        elif order == "same cycle":
            self._end_extraction(failed)
            self.validate.finish()
        else:
            if order == "check first, extraction running":
                self._show_extracting()
                self.cycle()
            self.validate.finish()
            self.cycle(3)
            self.delete_remote.assert_not_called()
            self._end_extraction(failed)
        self.cycle(4)

    def _count(self, event):
        return self.events.count((event, "Top"))

    def _failed_and_validated(self):
        self._download()
        self._run_order("extraction first", failed=True)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.events.clear()

    def test_failure_is_shown_and_reported_once_and_keeps_the_remote_copy(self):
        for staging, order in itertools.product((False, True), ORDERS):
            with self.subTest(staging=staging, order=order):
                self.setUp()
                self._download(staging)
                self._run_order(order, failed=True)
                self.assertEqual(S.EXTRACT_FAILED, self.state())
                self.assertEqual(1, self._count("extraction_failed"))
                self.assertEqual(1, self._count("download_complete"))
                self.delete_remote.assert_not_called()
                self.assertEqual([], self.validate.requests)  # not checked again
                self.assertEqual({"Top/a.rar"}, self.files(self.local))

    def test_success_ends_validated_and_deletes_the_remote_copy(self):
        for staging, order in itertools.product((False, True), ORDERS):
            with self.subTest(staging=staging, order=order):
                self.setUp()
                self._download(staging)
                self._run_order(order, failed=False)
                self.assertEqual(S.VALIDATED, self.state())
                self.assertEqual(0, self._count("extraction_failed"))
                self.assertEqual(1, self.delete_remote.call_count)

    def test_corrupt_wins_and_the_failure_is_still_reported(self):
        self._download()
        self.remote.append("Top/missing")
        self.validate.finish()
        self.remote.remove("Top/missing")
        self._end_extraction()
        self.cycle(3)
        self.assertEqual(S.CORRUPT, self.state())
        self.assertEqual(1, self._count("extraction_failed"))

    def test_extracting_again_reports_a_new_failure_and_a_success_clears_it(self):
        self._failed_and_validated()
        self.command(Action.EXTRACT, "Top")
        self.cycle(2)
        self.assertEqual(S.EXTRACT_FAILED, self.state())  # until there is a result
        self._end_extraction()  # too fast for Extracting to show
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assertEqual([("extraction_failed", "Top")], self.events)
        self.delete_remote.assert_not_called()

        self.command(Action.EXTRACT, "Top")
        self._show_extracting()
        self.cycle()
        self.assertEqual(S.EXTRACTING, self.state())
        self._end_extraction(failed=False)
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertEqual(1, self._count("extraction_failed"))
        self.assertEqual(1, self.delete_remote.call_count)

    def test_failure_of_a_later_extraction_shows_on_an_extracted_root(self):
        self.context.config.autoqueue.auto_delete_remote = False
        self._download()
        self._run_order("extraction first", failed=False)
        self.command(Action.EXTRACT, "Top")
        self._end_extraction()
        self.cycle(2)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assertEqual(1, self._count("extraction_failed"))

    def test_restart_keeps_the_state_and_reports_nothing(self):
        for remote_scan_first in (False, True):
            with self.subTest(remote_scan_first=remote_scan_first):
                self.setUp()
                self._failed_and_validated()
                self.start()
                if remote_scan_first:
                    with patch.object(staging_tests, "LocalScanner") as scan:
                        scan.return_value.scan.return_value = []
                        self.cycle()
                self.cycle(3)
                self.assertEqual(S.EXTRACT_FAILED, self.state())
                self.assertEqual(0, self._count("extraction_failed"))
                self.assertEqual([], self.validate.requests)
                self.delete_remote.assert_not_called()

    def test_restart_finishes_the_move_out_of_staging(self):
        self.write("Top/a.rar")
        key = persist_key(PAIR, "Top")
        for names in ("downloaded", "validated", "extract_failed"):
            self.persist.all_sets()[names].add(key)
        self.start()
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assert_all_moved()

    def test_manual_remote_delete_is_allowed(self):
        self._failed_and_validated()
        self.command(Action.DELETE_REMOTE, "Top")
        self.delete_remote.return_value.start.assert_called_once_with()

    def test_manual_remote_delete_is_allowed_during_an_extraction(self):
        self._download()
        self.command(Action.DELETE_REMOTE, "Top")
        self.delete_remote.return_value.start.assert_called_once_with()

    def test_remote_delete_is_not_held_by_an_extraction_lost_with_its_worker(self):
        self._download()
        self.validate.finish()
        self.cycle(2)
        self.delete_remote.assert_not_called()
        self.extract.recreate_if_dead.return_value = True
        self.cycle()
        self.extract.recreate_if_dead.return_value = False
        self.cycle(2)
        self.assertEqual(1, self.delete_remote.call_count)

    def test_failure_reported_by_a_worker_that_then_dies_keeps_the_remote_copy(self):
        self._download()
        self.validate.finish()
        self.cycle(2)
        self._end_extraction()
        self.extract.recreate_if_dead.return_value = True
        self.cycle()
        self.extract.recreate_if_dead.return_value = False
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.delete_remote.assert_not_called()

    def test_remote_delete_waits_for_an_automatic_extract_that_waits_for_a_move(self):
        self.write("Top/a.rar", root=self.local)
        self.context.config.validate.auto_validate = False
        self.start()
        move = MagicMock(pair_id=PAIR, file_name="Top/Sub")
        move.is_alive.return_value = True
        move.pop_failed.return_value = []
        self.pipeline.active_move_processes.append(move)
        self.cycle(2)  # AutoQueue has sent the Extract
        self.command(Action.VALIDATE, "Top")
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.extract.extract.assert_not_called()
        self.delete_remote.assert_not_called()
        move.is_alive.return_value = False
        self.cycle(2)
        self.extract.extract.assert_called_once()
        self._end_extraction()
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assertEqual(1, self._count("extraction_failed"))
        self.delete_remote.assert_not_called()

    def test_restart_while_the_move_waits_for_a_second_extraction_still_moves_the_root(self):
        """The pass isn't saved as the move waits, so the root is extracted and checked again"""
        self._download(staging=True)
        self._end_extraction()
        self.cycle(2)
        self.command(Action.EXTRACT, "Top")
        self.validate.finish()
        self.cycle(2)
        self.assertEqual({"Top"}, self.pc.held_moves)
        self.persist = ControllerPersist.from_str(self.persist.to_str())
        self.start()
        self.cycle(3)
        self.validate.finish()
        self.cycle(3)
        self.assertEqual({"Top"}, self.pc.held_moves)
        self._end_extraction()
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assert_all_moved()
        self.delete_remote.assert_not_called()

    def test_check_that_ends_in_an_error_is_repeated_after_a_failed_extraction(self):
        for order in ("extraction first", "same cycle"):
            with self.subTest(order=order):
                self.setUp()
                self._download(staging=True)
                self._end_extraction()
                if order == "extraction first":
                    self.cycle(2)
                self.validate.finish(error="No remote files to compare")
                self.cycle(2)
                self.assertEqual(S.EXTRACT_FAILED, self.state())
                self.assert_all_moved()  # an error doesn't keep it in staging
                self.assertEqual([False], self.scans)
                with patch.object(self.pipeline.validation_retries, "_clock", return_value=float("inf")):
                    self.cycle()
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(S.EXTRACT_FAILED, self.state())
                self.assertEqual(1, self._count("extraction_failed"))
                self.assertEqual([False, True], self.scans)
                self.delete_remote.assert_not_called()

    def test_check_by_hand_waits_for_the_staging_scan_after_a_failed_extraction(self):
        self.context.config.validate.auto_validate = False
        self.context.config.controller.use_staging = True
        self.write("Top/a.rar")
        self.write("Top/a.rar", root=self.local)  # an older copy, shown until staging is scanned
        for names in ("downloaded", "extract_failed"):
            self.persist.all_sets()[names].add(persist_key(PAIR, "Top"))
        self.start()
        with patch.object(self, "scan_staging", return_value=None):
            self.cycle()
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        command = Command(Action.VALIDATE, "Top", PAIR)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.cycle(2)
        callback.on_failure.assert_called_once_with(
            "The staging copy of 'Top' has not been scanned yet, try again in a moment"
        )
        self.command(Action.VALIDATE, "Top")
        self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assert_all_moved()
        self.delete_remote.assert_not_called()

    def test_restart_before_the_check_passed_checks_and_moves_the_root(self):
        self._download(staging=True)
        self._end_extraction()
        self.cycle(2)
        self._restart_from_file()
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assertEqual(["Top"], [request.name for request in self.validate.requests])
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.assert_all_moved()
        self.assertEqual([True], self.scans)
        self.assertEqual(0, self._count("extraction_failed"))
        self.extract.extract.assert_not_called()
        self.delete_remote.assert_not_called()

    def _restart_from_file(self):
        self.persist = ControllerPersist.from_str(self.persist.to_str())
        self.start()

    def test_restart_during_a_second_extraction_repeats_it_before_the_move(self):
        """It leaves a part of what it was writing"""
        for auto_validate, failed in itertools.product((True, False), (True, False)):
            with self.subTest(auto_validate=auto_validate, failed=failed):
                self.setUp()
                self._download(staging=True)
                self._end_extraction()
                self.cycle(2)
                self.command(Action.EXTRACT, "Top")
                self._show_extracting()
                self.cycle()
                self.write("Top/movie.mkv", 1)
                self.context.config.validate.auto_validate = auto_validate
                for _ in range(2):  # the repeated one can be interrupted too
                    self._restart_from_file()
                    self.cycle(3)
                    self.extract.extract.assert_called_once()
                self.validate.finish()
                self.cycle(3)
                self.assertEqual(set(), self.files(self.local))
                self.assertEqual([], self.scans)
                self.assertEqual([], self.events)
                self.delete_remote.assert_not_called()

                self._end_extraction(failed)
                self.cycle(3)
                self.extract.extract.assert_called_once()
                self.assertEqual(int(failed), self._count("extraction_failed"))
                if failed:
                    self.assertEqual(S.EXTRACT_FAILED, self.state())
                    self.delete_remote.assert_not_called()
                else:
                    self.assertEqual(S.VALIDATED if auto_validate else S.EXTRACTED, self.state())
                    self.assertEqual({"Top/a.rar", "Top/movie.mkv"}, self.files(self.local))
                self._restart_from_file()
                self.cycle(3)
                self.extract.extract.assert_not_called()  # it has ended

    def test_only_the_interrupted_extraction_is_repeated_after_a_restart(self):
        self.remote.append("Other/b.rar")
        for name in self.remote:
            self.write(name)
        for name in ("Top", "Other"):
            self.persist.downloaded_file_names.add(persist_key(PAIR, name))
            self.persist.extract_failed_file_names.add(persist_key(PAIR, name))
        self.start()
        self.cycle(2)
        self.command(Action.EXTRACT, "Top")
        self._restart_from_file()
        self.cycle(3)
        self.assertEqual(S.EXTRACT_FAILED, self.state("Other"))
        self.assertEqual(["Top"], [call.args[0].model_file.name for call in self.extract.extract.call_args_list])

    def test_repeated_extraction_waits_for_the_staging_scan_and_a_running_move(self):
        """It is requested once, and no attempt fails meanwhile"""
        self._download(staging=True)
        self._end_extraction()
        self.cycle(2)
        self.command(Action.EXTRACT, "Top")
        self._restart_from_file()
        move = MagicMock(pair_id=PAIR, file_name="Top/Sub")
        move.is_alive.return_value = True
        move.pop_failed.return_value = []
        self.pipeline.active_move_processes.append(move)
        with self.assertNoLogs(self.context.logger, "WARNING"):
            with patch.object(self, "scan_staging", return_value=None):
                self.cycle(2)
            self.assertEqual(S.DEFAULT, self.state())
            self.cycle(3)
            self.extract.extract.assert_not_called()
            move.is_alive.return_value = False
            self.cycle(3)
        self.extract.extract.assert_called_once()

    def test_failed_extraction_in_staging_stays_visible_and_can_be_repeated(self):
        """#995"""
        self.context.config.validate.auto_validate = False
        self.context.config.controller.use_staging = True
        self.start()
        self.cycle()
        self.queue("Top")
        self.write("Top/a.rar")
        self.jobs = []
        self.cycle(2)
        self._end_extraction()
        self.cycle(6)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.start()
        self.cycle(6)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.command(Action.EXTRACT, "Top")
        self._end_extraction(failed=False)
        self.cycle(3)
        self.assertEqual(S.EXTRACTED, self.state())
        self.assert_all_moved()
        self.context.config.validate.auto_validate = True
        self.cycle(3)
        self.assertEqual([], self.validate.requests)  # extracted before it was turned on

    def test_passed_root_is_not_checked_again_after_a_retry(self):
        """A success clears the failure, and a later attempt fails again"""
        self.context.config.autoqueue.auto_delete_remote = False
        self._failed_and_validated()
        for failed in (False, True):
            self.command(Action.EXTRACT, "Top")
            self._end_extraction(failed)
            self.cycle(3)
            self.assertEqual(S.EXTRACT_FAILED if failed else S.VALIDATED, self.state())
            self.assertEqual([], self.validate.requests)

    def _extract_an_old_failure(self):
        """Extract by hand, with success, a root whose failure an earlier session recorded."""
        self.context.config.controller.use_staging = False
        self.write("Top/a.rar", root=self.local)
        for names in ("downloaded", "extract_failed"):
            self.persist.all_sets()[names].add(persist_key(PAIR, "Top"))
        self.start()
        self.cycle(2)
        self.assertEqual(S.EXTRACT_FAILED, self.state())
        self.command(Action.EXTRACT, "Top")
        self._show_extracting()
        self.cycle()
        self._end_extraction(failed=False)
        self.cycle(3)

    def test_extracting_an_unchecked_old_failure_leads_to_its_check(self):
        self._extract_an_old_failure()
        self.assertEqual(["Top"], [request.name for request in self.validate.requests])
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(S.VALIDATED, self.state())
        self.assertEqual(1, self.delete_remote.call_count)

    def test_extracting_an_old_failure_with_auto_validate_off_leads_to_no_check(self):
        self.context.config.validate.auto_validate = False
        self._extract_an_old_failure()
        self.context.config.validate.auto_validate = True
        self.cycle(3)
        self.assertEqual(S.EXTRACTED, self.state())
        self.assertEqual([], self.validate.requests)  # extracted before it was turned on

    def test_arr_scan_follows_the_move_of_a_checked_root_whose_extraction_failed(self):
        """Sonarr/Radarr may import the rest of the root"""
        for order in ORDERS:
            with self.subTest(order=order):
                self.setUp()
                self._download(staging=True)
                self._run_order(order, failed=True)
                self.assertEqual(1, self.scans.count(True))
                self.command(Action.EXTRACT, "Top")
                self._end_extraction()
                self.cycle(3)
                self.assertEqual(1, self.scans.count(True))  # nothing new to import
                self.start()
                self.cycle(3)
                self.assertEqual([], self.scans)

    def test_arr_scan_waits_for_a_running_move(self):
        with patch.object(staging_tests._InlineMoveProcess, "is_alive", return_value=True):
            self._download(staging=True)
            self._run_order("same cycle", failed=True)
            self.assertEqual(S.EXTRACT_FAILED, self.state())
            self.assertEqual([False], self.scans)  # the one on Downloaded
        self.cycle()
        self.assertEqual([False, True], self.scans)

    def test_no_arr_scan_follows_a_failed_check(self):
        self._download(staging=True)
        self.remote.append("Top/missing")
        self.validate.finish()
        self.remote.remove("Top/missing")
        self._end_extraction()
        self.cycle(4)
        self.assertEqual(S.CORRUPT, self.state())
        self.assertEqual({"Top/a.rar"}, self.files(self.local))
        self.assertEqual([False], self.scans)


# The harness itself has no tests to run
del _StagingHarness
