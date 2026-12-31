# Copyright 2017, Inderpreet Singh, All rights reserved.

"""A pair whose local_path is missing or unreadable (#916, #922), on real dirs through
the real pipeline, updater, scanners and AutoQueue. A rename stands in for an unmount."""

import os
from typing import override
from unittest.mock import MagicMock

from common import Status
from controller import AutoQueue, AutoQueuePersist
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

    def start_auto_queue(self):
        config = self.context.config.autoqueue
        config.enabled = True
        config.patterns_only = False
        config.auto_extract = False
        config.auto_delete_remote = False
        controller = MagicMock()
        controller.get_model_files.side_effect = self.registry.get_files
        controller.get_model_files_and_add_listener.side_effect = self.registry.get_files_and_add_listener
        controller.pending_validation_keys = self.pipeline.pending_validation_keys
        controller.queue_command.side_effect = self.pipeline.queue
        self.auto_queue = AutoQueue(self.context, AutoQueuePersist(), controller)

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
