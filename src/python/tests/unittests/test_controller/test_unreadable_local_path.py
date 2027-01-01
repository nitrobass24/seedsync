# Copyright 2017, Inderpreet Singh, All rights reserved.

"""A pair whose local_path is missing or unreadable (#916, #922), on real dirs through
the real pipeline, updater, scanners and AutoQueue. A rename stands in for an unmount."""

import os
from typing import override
from unittest.mock import MagicMock, patch

from common import PathPair, PathPairsConfig, Status
from controller import AutoQueue, AutoQueuePattern, AutoQueuePersist
from controller.commands import Command
from controller.persist_keys import persist_key
from model import ModelFile
from tests.unittests.test_controller import test_nested_downloads_in_staging as staging_tests
from tests.unittests.test_controller.test_nested_downloads_in_staging import PAIR, SIZE

_StagingHarness = staging_tests.TestEmptyStagingDirs.__base__
S = ModelFile.State
Action = Command.Action
UNAVAILABLE = "The local folder is missing or can't be read"


class TestUnreadableLocalPath(_StagingHarness):
    KEY = persist_key(PAIR, "Top")

    @override
    def setUp(self):
        super().setUp()
        self.context.status = Status()

    def unmount(self):
        os.rename(self.local, self.local + ".off")

    def remount(self):
        self.assertFalse(os.path.exists(self.local), "the missing folder was created")
        os.rename(self.local + ".off", self.local)

    def write_all(self, root):
        for name in self.remote:
            self.write(name, root=root)

    def record_everything(self):
        """Downloaded, extracted and validated"""
        for names in (
            self.persist.downloaded_file_names,
            self.persist.extracted_file_names,
            self.persist.validated_file_names,
        ):
            names.add(self.KEY)

    def assert_records_kept(self):
        self.assertEqual({self.KEY}, self.persist.downloaded_file_names)
        self.assertEqual({self.KEY}, self.persist.extracted_file_names)
        self.assertEqual({self.KEY}, self.persist.validated_file_names)

    def send(self, action, name):
        command = Command(action, name, PAIR)
        callback = MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()
        return callback

    def start_auto_queue(self, *, queue=True, patterns_only=False, extract=False, delete_remote=False):
        config = self.context.config.autoqueue
        config.enabled = queue
        config.patterns_only = patterns_only
        config.auto_extract = extract
        config.auto_delete_remote = delete_remote
        controller = MagicMock()
        controller.get_model_files.side_effect = self.registry.get_files
        controller.get_model_files_and_add_listener.side_effect = self.registry.get_files_and_add_listener
        controller.pending_validation_keys = self.pipeline.pending_validation_keys
        controller.queue_command.side_effect = self.pipeline.queue
        self.patterns = AutoQueuePersist()
        self.auto_queue = AutoQueue(self.context, self.patterns, controller)

    def auto_cycle(self, *, local_scan=True):
        """cycle(), then AutoQueue, then the commands it sent"""
        scan = self.scan_local
        if not local_scan:
            self.scan_local = lambda: None
        self.cycle()
        self.scan_local = scan
        self.auto_queue.process()
        self.pipeline.step()

    def test_records_survive_while_running(self):
        for remote_gone in (True, False):
            for unreadable in (True, False):
                with self.subTest(remote_gone=remote_gone, unreadable=unreadable):
                    self.remote = [self.F, self.G]
                    self.write_all(self.local)
                    self.record_everything()
                    self.start()
                    self.cycle()
                    if remote_gone:
                        self.remote = []
                    self.cycle()
                    self.assertEqual(S.VALIDATED, self.state())

                    if unreadable:
                        self.chmod(self.local, 0o000)
                    else:
                        self.unmount()
                    self.cycle(2)
                    self.assertEqual(S.VALIDATED, self.state())
                    self.assertTrue(self.context.status.controller.latest_local_scan_failed)
                    if unreadable:
                        os.chmod(self.local, 0o755)
                    else:
                        self.remount()
                    self.cycle()
                    self.assertEqual(S.VALIDATED, self.state())
                    self.assertFalse(self.context.status.controller.latest_local_scan_failed)
                    self.assert_records_kept()

    def test_restart_while_missing_keeps_records_and_queues_nothing(self):
        for remote in ([self.F, self.G], ["Top"]):
            for remote_scan_first in (True, False):
                with self.subTest(remote=remote, remote_scan_first=remote_scan_first):
                    self.local = self._tempdir()
                    self.remote = remote
                    self.write_all(self.local)
                    self.record_everything()
                    self.unmount()
                    self.start()
                    self.start_auto_queue()
                    if remote_scan_first:
                        self.auto_cycle(local_scan=False)
                    self.auto_cycle()
                    self.auto_cycle()
                    self.remount()
                    self.auto_cycle()
                    self.auto_cycle()
                    self.pc.lftp.queue.assert_not_called()
                    self.assertEqual(S.VALIDATED, self.state())
                    self.assert_records_kept()

    def test_auto_queue_resumes_once_the_folder_is_back(self):
        self.persist.downloaded_file_names.add(persist_key(PAIR, "Other"))
        self.unmount()
        self.start()
        self.start_auto_queue()
        self.auto_cycle()
        self.auto_cycle()
        self.pc.lftp.queue.assert_not_called()
        self.remount()
        self.auto_cycle()
        self.auto_cycle()
        self.pc.lftp.queue.assert_called_once()

    def test_manual_queue_is_refused_while_missing(self):
        self.cycle()
        self.unmount()
        self.cycle()
        self.send(Action.QUEUE, "Top").on_failure.assert_called_once_with(UNAVAILABLE)
        self.pc.lftp.queue.assert_not_called()
        self.remount()
        self.cycle()
        self.send(Action.QUEUE, "Top").on_success.assert_called_once_with()

    def test_finished_download_stays_in_staging_while_missing(self):
        for restart in (True, False):
            with self.subTest(restart=restart):
                self.start()
                self.cycle()
                self.queue("Top")
                self.write_all(self.staging)
                self.unmount()
                self.cycle()
                self.jobs = []
                self.cycle(2)
                if restart:
                    self.start()
                self.cycle(2)
                self.assertEqual(set(self.remote), self.files(self.staging))
                self.remount()
                self.cycle(3)
                self.assert_all_moved()
                self.assertEqual(S.DOWNLOADED, self.state())

    def test_nested_and_failed_moves_wait_too(self):
        self.cycle()
        self.queue(self.F)
        self.write(self.F)
        self.unmount()
        self.cycle()
        self.jobs = []
        self.persist.move_failed_file_names.add(self.KEY)
        self.cycle(2)
        self.assertEqual({self.F}, self.files(self.staging))
        self.assertEqual({self.KEY}, self.persist.move_failed_file_names)
        self.assertEqual({}, self.updater._move_retry_counts)
        self.persist.move_failed_file_names.clear()
        self.remount()
        self.cycle(2)
        self.assertEqual({self.F}, self.files(self.local))

    def test_only_a_pair_without_records_gets_its_missing_folder_created(self):
        """One with records may be on an unmounted disk"""
        for record, created in ((None, True), (persist_key("p2", "Top"), True), (self.KEY, False)):
            with self.subTest(record=record):
                self.persist.downloaded_file_names = {record} - {None}
                self.local = os.path.join(self._tempdir(), "tv", "shows")
                self.start()
                self.assertEqual(created, os.path.isdir(self.local))
                self.cycle()
                self.assertEqual(not created, self.context.status.controller.latest_local_scan_failed)

    def test_a_new_pair_whose_folder_cannot_be_created_still_starts(self):
        parent = os.path.join(self._tempdir(), "file")
        self.write("file", SIZE, root=os.path.dirname(parent))
        self.local = os.path.join(parent, "tv")
        self.start()
        self.cycle()
        self.assertTrue(self.context.status.controller.latest_local_scan_failed)

    def patch_delete_remote(self):
        patcher = patch("controller.command_pipeline.DeleteRemoteProcess")
        process = patcher.start().return_value
        self.addCleanup(patcher.stop)
        process.is_alive.return_value = False
        return process.start

    def test_auto_remote_delete_waits_for_the_local_folder(self):
        """The disk may be dead: the remote copy is then the only one"""
        delete_started = self.patch_delete_remote()
        self.write_all(self.local)
        self.start()
        self.start_auto_queue(patterns_only=True, delete_remote=True)
        self.auto_cycle()
        self.unmount()
        self.auto_cycle()
        self.patterns.add_pattern(AutoQueuePattern("Top"))
        self.auto_cycle()
        self.auto_cycle()
        self.assertEqual(S.DOWNLOADED, self.state())
        delete_started.assert_not_called()
        self.remount()
        self.auto_cycle()
        self.auto_cycle()
        delete_started.assert_called_once()

    def test_auto_remote_delete_that_could_not_start_waits_for_the_local_folder(self):
        """The retry is due while the disk is away (#975)"""
        delete_started = self.patch_delete_remote()
        delete_started.side_effect = OSError("try again")
        self.write_all(self.local)
        self.start()
        self.start_auto_queue(queue=False, delete_remote=True)
        with patch("controller.command_pipeline.time") as clock:
            clock.monotonic.return_value = 1000
            self.auto_cycle()
            self.auto_cycle()
            delete_started.assert_called_once()
            delete_started.side_effect = None
            self.unmount()
            self.auto_cycle()  # a local scan has to fail first
            clock.monotonic.return_value = 2000
            self.auto_cycle()
            self.auto_cycle()
            delete_started.assert_called_once()
            self.remount()
            self.auto_cycle()
            self.auto_cycle()
        self.assertEqual(2, delete_started.call_count)

    def test_staged_copy_scanned_for_a_validation_moves_once_the_folder_is_back(self):
        self.auto_validate()
        self.persist.downloaded_file_names.add(self.KEY)
        self.write_all(self.staging)
        self.unmount()
        self.start()
        self.cycle(3)
        self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])
        self.validate.finish()
        self.cycle(3)
        self.assertEqual(set(self.remote), self.files(self.staging))
        self.remount()
        self.cycle(3)
        self.assert_all_moved()
        self.assertEqual(S.VALIDATED, self.state())

    def test_auto_remote_delete_is_dropped_if_the_files_are_gone(self):
        delete_started = self.patch_delete_remote()
        self.write_all(self.local)
        self.start()
        self.start_auto_queue(patterns_only=True, delete_remote=True)
        self.auto_cycle()
        self.unmount()
        self.auto_cycle()
        self.patterns.add_pattern(AutoQueuePattern("Top"))
        self.auto_cycle()
        os.mkdir(self.local)
        self.auto_cycle()
        self.auto_cycle()
        delete_started.assert_not_called()

    def test_auto_remote_delete_waits_for_a_download_held_in_staging(self):
        delete_started = self.patch_delete_remote()
        for restart in (False, True):
            with self.subTest(restart=restart):
                self.start()
                self.start_auto_queue(queue=False, delete_remote=True)
                self.cycle()
                self.queue("Top")
                self.write_all(self.staging)
                self.unmount()
                self.auto_cycle()
                self.jobs = []
                self.auto_cycle()
                if restart:
                    self.start()
                    self.start_auto_queue(queue=False, delete_remote=True)
                    self.auto_cycle(local_scan=False)
                self.auto_cycle()
                self.assertEqual(S.DOWNLOADED, self.state())
                delete_started.assert_not_called()
                self.remount()
                self.auto_cycle()
                self.auto_cycle()
                delete_started.assert_called_once()
                delete_started.reset_mock()

    def test_manual_remote_delete_is_the_users_choice(self):
        delete_started = self.patch_delete_remote()
        self.write_all(self.local)
        self.cycle()
        self.unmount()
        self.cycle()
        self.send(Action.DELETE_REMOTE, "Top").on_success.assert_called_once_with()
        delete_started.assert_called_once()

    def test_commands_on_a_copy_that_is_missing_are_refused(self):
        self.context.config.validate.enabled = True
        leftovers = (None, "an empty dir", "a nested download")
        for action in (Action.VALIDATE, Action.EXTRACT, Action.DELETE_LOCAL, Action.CLEANUP_LOCAL):
            for in_staging in leftovers:
                with self.subTest(action=action, in_staging=in_staging):
                    self.local = self._tempdir()
                    self.staging_root = self.context.config.controller.staging_path = self._tempdir()
                    self.staging = os.path.join(self.staging_root, PAIR)
                    self.write_all(self.local)
                    self.write("Top/local-only", root=self.local)
                    self.record_everything()
                    self.start()
                    self.cycle(2)
                    if in_staging == "an empty dir":
                        os.mkdir(os.path.join(self.staging, "Top"))
                    self.unmount()
                    if in_staging == "a nested download":
                        self.write(self.F)
                        self.pc.staged_nested.add(self.F)
                    self.cycle()
                    self.send(action, "Top").on_failure.assert_called_once_with(UNAVAILABLE)
                    self.cycle()
                    self.assertEqual([], self.validate.requests)
                    self.extract.extract.assert_not_called()
                    self.assertEqual({}, self.pc.deleted_since_scan)
                    self.remount()
                    self.cycle(2)
                    self.assertEqual(S.VALIDATED, self.state())
                    self.assert_records_kept()
                    self.assertEqual(set(), self.persist.extract_failed_file_names)

    def test_commands_on_a_copy_in_staging_are_accepted(self):
        self.context.config.validate.enabled = True
        self.cycle()
        self.queue("Top")
        self.write_all(self.staging)
        self.unmount()
        self.cycle()
        self.jobs = []
        self.cycle(2)
        self.send(Action.EXTRACT, "Top").on_success.assert_called_once_with()
        self.send(Action.VALIDATE, "Top").on_success.assert_called_once_with()
        self.assertEqual([self.staging], [request.local_path for request in self.validate.requests])
        self.validate.finish()
        self.cycle()
        self.send(Action.DELETE_LOCAL, "Top").on_success.assert_called_once_with()
        self.assertEqual(set(), self.files(self.staging))

    def test_auto_extract_and_auto_validate_wait_for_the_local_folder(self):
        self.write_all(self.local)
        self.start()
        self.start_auto_queue(queue=False, extract=True)
        self.cycle()
        self.unmount()
        self.cycle()
        self.auto_validate()
        self.pipeline.queue(Command(Action.EXTRACT, "Top", PAIR, auto=True))
        self.auto_cycle()
        self.auto_cycle()
        self.assertEqual([], self.validate.requests)
        self.extract.extract.assert_not_called()
        self.remount()
        self.auto_cycle()
        self.auto_cycle()
        self.assertEqual([self.local], [request.local_path for request in self.validate.requests])
        self.extract.extract.assert_called_once()

    def test_a_new_pair_does_not_create_the_folder_of_one_with_records(self):
        """Whether the other pair is enabled or not"""
        root = self._tempdir()
        for other, new, created in (
            ("disk", "disk", False),
            ("disk/tv/shows", "disk/tv", False),
            ("disk", "disk/tv", False),
            ("disk2", "disk/tv", True),
            (".", "new/tv", True),  # it is there, so no disk is missing
        ):
            with self.subTest(other=other, new=new):
                other = os.path.join(root, other)
                pairs = self.context.path_pairs_config = PathPairsConfig()
                pairs.add_pair(PathPair("p2", name="Other", remote_path="/r", local_path=other, enabled=False))
                self.persist.downloaded_file_names = {persist_key("p2", "Show")}
                self.local = os.path.join(root, new)
                self.start()
                self.assertEqual(created, os.path.exists(self.local))

    def test_restart_while_missing_keeps_a_nested_download_in_staging(self):
        """It has no downloaded record, only its own"""
        self.cycle()
        self.queue(self.F)
        self.write(self.F)
        self.unmount()
        self.cycle()
        self.jobs = []
        self.cycle(2)
        self.start()
        self.cycle(2)
        self.assertEqual({self.F}, self.files(self.staging))
        self.remount()
        self.cycle(2)
        self.assertEqual({self.F}, self.files(self.local))

    def test_download_that_finishes_while_scans_fail(self):
        """With staging off, only the active scan can still see it"""
        self.context.config.controller.use_staging = False
        self.staging = self.local
        self.remote = ["Top"]
        self.start()
        self.cycle()
        self.queue("Top")
        unreadable = os.path.join(self.local, "lost+found")
        os.mkdir(unreadable)
        self.chmod(unreadable, 0o000)
        self.write("Top")
        self.cycle()
        self.jobs = []
        self.cycle()
        self.persist.extracted_file_names.add(self.KEY)
        self.updater.sync_persist_to_all_builders()
        self.cycle(3)
        self.assertEqual(S.EXTRACTED, self.state())
        self.assertEqual({self.KEY}, self.persist.extracted_file_names)
        os.chmod(unreadable, 0o755)
        self.cycle(2)
        self.assertEqual(S.EXTRACTED, self.state())
        self.assertEqual(set(), self.pc.pending_completion)
        os.remove(os.path.join(self.local, "Top"))
        self.cycle()
        self.assertEqual(S.DELETED, self.state())

    def test_records_survive_an_unmount_before_a_local_scan_lists_the_download(self):
        self.context.config.controller.use_staging = False
        self.staging = self.local
        self.start()
        self.cycle()
        self.queue("Top")
        self.write_all(self.local)
        self.jobs = []
        with patch.object(self, "scan_local", return_value=None):
            self.cycle(2)
        self.assertEqual({self.KEY}, self.persist.downloaded_file_names)
        self.unmount()
        self.remote = []
        self.cycle(3)
        self.assertEqual({self.KEY}, self.persist.downloaded_file_names)
        self.remount()
        self.cycle(2)
        self.assertEqual(S.DOWNLOADED, self.state())

    def test_queue_held_for_a_move_is_not_rechecked(self):
        """The row can read Deleted between the move and the scan that shows its result"""
        self.remote = ["Top"]
        self.start()
        self.start_auto_queue()
        self.write("Top", root=self.local)
        self.cycle()
        self.pipeline.active_move_processes.append(MagicMock(pair_id=PAIR, file_name="Top"))
        recheck = MagicMock(return_value=False)
        self.pipeline.queue(Command(Action.QUEUE, "Top", PAIR, auto=True, recheck=recheck))
        self.pipeline.step()
        self.pc.lftp.queue.assert_not_called()
        self.pipeline.active_move_processes.clear()
        self.pipeline.step()
        self.pc.lftp.queue.assert_called_once()
