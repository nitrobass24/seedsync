# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Saved records of a path pair that is disabled, enabled again or deleted (#954),
through the real controller, model builder, updater and auto queue. Only the
processes, lftp and the scan results are faked."""

import unittest
from datetime import datetime
from typing import override
from unittest.mock import MagicMock, patch

from common import PathPair, PathPairsConfig
from controller import AutoQueue, AutoQueuePersist
from controller.controller import Controller
from controller.controller_persist import ControllerPersist
from controller.persist_keys import persist_key
from controller.scan.scanner_process import ScannerResult
from model import ModelFile
from system import SystemFile
from tests.unittests.test_controller.test_controller_lftp_wiring import _make_context

S = ModelFile.State
Action = Controller.Command.Action
A = "aaaaaaaa-0000-0000-0000-000000000000"
B = "bbbbbbbb-0000-0000-0000-000000000000"


class ControllerHarness(unittest.TestCase):
    """The faked workers, and two pairs with nothing downloaded yet"""

    @override
    def setUp(self):
        for name in (
            "Lftp",
            "ExtractProcess",
            "ValidateProcess",
            "MultiprocessingLogger",
            "RemoteScanner",
            "ActiveScanner",
        ):
            patcher = patch(f"controller.controller.{name}")
            worker = patcher.start().return_value
            self.addCleanup(patcher.stop)
            worker.status.return_value = []
            worker.pop_completed.return_value = worker.pop_failed.return_value = []
            worker.pop_latest_statuses.return_value = None
        patcher = patch("controller.controller.ScannerProcess", side_effect=lambda **_: MagicMock())
        patcher.start()
        self.addCleanup(patcher.stop)

        self.context = _make_context("sftp", 22, 21, False)
        config = self.context.config
        config.general.exclude_patterns = ""
        config.autoqueue.enabled = True
        config.autoqueue.patterns_only = False
        config.autoqueue.auto_extract = False
        config.validate.enabled = config.validate.auto_validate = False
        self.context.args.umask = None
        self.pairs = self.context.path_pairs_config = PathPairsConfig()
        for pair_id in (A, B):
            self.pairs.add_pair(
                PathPair(pair_id=pair_id, name=pair_id, remote_path="/remote", local_path=f"/local/{pair_id}")
            )


class TestDisabledPairRecords(ControllerHarness):
    @override
    def setUp(self):
        super().setUp()
        # Every file is on the server; "deleted" has no local copy, "new" was never downloaded
        self.remote = ("deleted", "downloaded", "extracted.rar", "validated", "corrupt", "new")
        self.local = self.remote[1:-1]
        self.persist = ControllerPersist()
        for name in (*self.local, "deleted"):
            self.persist.downloaded_file_names.add(persist_key(B, name))
        self.persist.extracted_file_names.add(persist_key(B, "extracted.rar"))
        self.persist.validated_file_names.add(persist_key(B, "validated"))
        self.persist.corrupt_file_names.add(persist_key(B, "corrupt"))
        self.saved = self.records()

    def run_session(self):
        """Restart from the saved records, then run a few cycles with every scan in."""
        self.persist = ControllerPersist.from_str(self.persist.to_str())
        self.controller = Controller(self.context, self.persist)
        auto_queue = AutoQueue(self.context, AutoQueuePersist(), self.controller)
        self.controller.start()
        with patch.object(self.controller, "queue_command") as queue_command:
            for _ in range(3):
                for pc in self.controller._Controller__pair_contexts:
                    for process, names in (
                        (pc.remote_scan_process, self.remote),
                        (pc.local_scan_process, self.local),
                        (pc.active_scan_process, ()),
                    ):
                        process.pop_latest_result.return_value = ScannerResult(
                            datetime.now(), [SystemFile(name, 10, False) for name in names]
                        )
                self.controller.process()
                auto_queue.process()
        commands = [call.args[0] for call in queue_command.call_args_list]
        return {(command.action, command.pair_id, command.filename) for command in commands}

    def enable(self, pair_id, enabled):
        pair = self.pairs.get_pair(pair_id)
        pair.enabled = enabled
        self.pairs.update_pair(pair)

    def rows(self):
        return {f.name: f.state for f in self.controller.get_model_files() if f.pair_id == B}

    def records(self):
        return {key: {name for name in names if name.startswith(B)} for key, names in self.persist.all_sets().items()}

    def test_rows_read_the_same_after_disabling_and_enabling(self):
        self.assertEqual(
            {(Action.QUEUE, A, "deleted"), (Action.QUEUE, A, "new"), (Action.QUEUE, B, "new")}, self.run_session()
        )
        before = self.rows()
        self.assertEqual(
            {
                "deleted": S.DELETED,
                "downloaded": S.DOWNLOADED,
                "extracted.rar": S.EXTRACTED,
                "validated": S.VALIDATED,
                "corrupt": S.CORRUPT,
                "new": S.DEFAULT,
            },
            before,
        )

        self.enable(B, False)
        self.run_session()
        self.assertEqual({}, self.rows())
        self.assertEqual(self.saved, self.records())

        self.enable(B, True)
        queued = self.run_session()
        self.assertEqual(before, self.rows())
        self.assertEqual({(Action.QUEUE, B, "new")}, {command for command in queued if command[1] == B})

    def test_records_survive_when_every_pair_is_disabled(self):
        self.enable(A, False)
        self.enable(B, False)
        self.run_session()
        self.assertEqual(self.saved, self.records())

    def test_records_survive_enabling_the_pair_before_the_restart(self):
        self.enable(B, False)
        self.run_session()
        self.enable(B, True)  # still without a context
        self.controller.process()
        self.assertEqual(self.saved, self.records())

    def test_deleting_a_disabled_pair_prunes_its_records(self):
        self.enable(B, False)
        self.run_session()
        self.assertEqual(self.saved, self.records())
        self.pairs.remove_pair(B)
        self.controller.process()
        self.assertEqual(set(), set().union(*self.records().values()))

    def test_deleting_an_enabled_pair_prunes_its_records_after_the_restart(self):
        self.run_session()
        self.pairs.remove_pair(B)
        self.run_session()
        self.assertEqual(set(), set().union(*self.records().values()))

    def share_folder_while_disabled(self):
        """A session in which A, using B's folder, can replace every file; then B is back."""
        pair = self.pairs.get_pair(B)
        pair.local_path = f"/local/./{A}/"
        pair.enabled = False
        self.pairs.update_pair(pair)
        self.context.config.autoqueue.auto_delete_remote = True
        self.run_session()
        self.enable(B, True)
        return self.run_session()

    def test_validated_is_not_trusted_after_another_pair_used_the_folder(self):
        self.context.config.validate.enabled = self.context.config.validate.auto_validate = True
        commands = self.share_folder_while_disabled()
        self.assertEqual(S.DOWNLOADED, self.rows()["validated"])
        self.assertEqual(S.DOWNLOADED, self.rows()["extracted.rar"])  # Extracted is never validated again
        self.assertEqual(set(), {c for c in commands if c[:2] == (Action.DELETE_REMOTE, B)})

    def test_extracted_is_not_trusted_after_another_pair_used_the_folder(self):
        self.context.config.autoqueue.auto_extract = True
        commands = self.share_folder_while_disabled()
        self.assertIn((Action.EXTRACT, B, "extracted.rar"), commands)
        self.assertNotIn((Action.DELETE_REMOTE, B, "extracted.rar"), commands)

    def test_other_records_are_kept_after_another_pair_used_the_folder(self):
        self.share_folder_while_disabled()
        self.assertEqual({**self.saved, "validated": set(), "extracted": set()}, self.records())
