# Copyright 2017, Inderpreet Singh, All rights reserved.

import os
import shutil
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from common import Config, Status
from controller.command_pipeline import CommandPipeline
from controller.commands import Command
from controller.controller_persist import ControllerPersist
from controller.model_builder import ModelBuilder
from controller.model_registry import ModelRegistry
from controller.model_updater import ModelUpdater
from controller.persist_keys import KEY_SEP, persist_key
from controller.scan.scanner_process import ScannerResult
from controller.validate.validate_process import (
    ValidateCompletedResult,
    ValidateFailedResult,
    ValidateStatus,
    ValidateStatusResult,
)
from lftp import LftpJobStatus
from lftp.lftp import MAX_CONSECUTIVE_STATUS_ERRORS
from model import Model, ModelDiff, ModelError, ModelFile
from system import SystemFile
from tests.unittests.test_lftp.test_lftp_spawn import make_lftp


class TestSyncPersistToAllBuilders(unittest.TestCase):
    def _make_pair_context(self, pair_id):
        """Create a mock PairContext with a model_builder that records calls."""
        pc = MagicMock()
        pc.pair_id = pair_id
        return pc

    def _make_updater(self, pair_contexts, persist):
        """Create a ModelUpdater with mocked collaborators."""
        pipeline = MagicMock()
        registry = MagicMock()
        extract_process = MagicMock()
        validate_process = MagicMock()
        context = MagicMock()
        logger = MagicMock()

        updater = ModelUpdater(
            pair_contexts=pair_contexts,
            persist=persist,
            pipeline=pipeline,
            registry=registry,
            extract_process=extract_process,
            validate_process=validate_process,
            context=context,
            password=None,
            logger=logger,
        )
        return updater

    def _make_persist(
        self, downloaded=None, extracted=None, extract_failed=None, validated=None, corrupt=None, move_failed=None
    ):
        """Create a mock persist object with the given file name sets."""
        persist = MagicMock()
        persist.downloaded_file_names = downloaded or set()
        persist.extracted_file_names = extracted or set()
        persist.extract_failed_file_names = extract_failed or set()
        persist.validated_file_names = validated or set()
        persist.corrupt_file_names = corrupt or set()
        persist.move_failed_file_names = move_failed or set()
        return persist

    def test_filters_downloaded_keys_by_pair_id_prefix(self):
        pc_abc = self._make_pair_context("abc")
        pc_xyz = self._make_pair_context("xyz")

        persist = self._make_persist(
            downloaded={f"abc{KEY_SEP}movie.mkv", f"xyz{KEY_SEP}show.avi"},
            extracted={f"abc{KEY_SEP}movie.mkv"},
        )

        updater = self._make_updater([pc_abc, pc_xyz], persist)
        updater.sync_persist_to_all_builders()

        # pc_abc should get only movie.mkv
        pc_abc.model_builder.set_downloaded_files.assert_called_once_with({"movie.mkv"})
        pc_abc.model_builder.set_extracted_files.assert_called_once_with({"movie.mkv"})

        # pc_xyz should get only show.avi
        pc_xyz.model_builder.set_downloaded_files.assert_called_once_with({"show.avi"})
        pc_xyz.model_builder.set_extracted_files.assert_called_once_with(set())

    def test_none_pair_id_gets_unprefixed_keys(self):
        pc_default = self._make_pair_context(None)
        pc_abc = self._make_pair_context("abc")

        persist = self._make_persist(
            downloaded={"plain_file.txt", f"abc{KEY_SEP}namespaced.mkv"},
        )

        updater = self._make_updater([pc_default, pc_abc], persist)
        updater.sync_persist_to_all_builders()

        # Default pair (None pair_id) should get plain_file.txt (no prefix)
        pc_default.model_builder.set_downloaded_files.assert_called_once_with({"plain_file.txt"})

        # abc pair should get namespaced.mkv
        pc_abc.model_builder.set_downloaded_files.assert_called_once_with({"namespaced.mkv"})

    def test_handles_legacy_colon_separator_keys(self):
        pc_abc = self._make_pair_context("abc")

        persist = self._make_persist(
            downloaded={"abc:legacy_file.mkv"},
            extracted={"abc:legacy_file.mkv"},
        )

        updater = self._make_updater([pc_abc], persist)
        updater.sync_persist_to_all_builders()

        # Should strip the legacy colon prefix and deliver the bare name
        pc_abc.model_builder.set_downloaded_files.assert_called_once_with({"legacy_file.mkv"})
        pc_abc.model_builder.set_extracted_files.assert_called_once_with({"legacy_file.mkv"})

    def test_default_pair_excludes_legacy_colon_keys(self):
        pc_default = self._make_pair_context(None)
        pc_abc = self._make_pair_context("abc")

        persist = self._make_persist(
            downloaded={"abc:legacy.mkv", "plain.txt"},
        )

        updater = self._make_updater([pc_default, pc_abc], persist)
        updater.sync_persist_to_all_builders()

        # Default pair should NOT get the legacy-colon-prefixed key
        pc_default.model_builder.set_downloaded_files.assert_called_once_with({"plain.txt"})
        # abc pair should get it stripped
        pc_abc.model_builder.set_downloaded_files.assert_called_once_with({"legacy.mkv"})

    def test_all_persist_categories_are_distributed(self):
        pc_abc = self._make_pair_context("abc")

        persist = self._make_persist(
            downloaded={f"abc{KEY_SEP}file.mkv"},
            extracted={f"abc{KEY_SEP}file.mkv"},
            extract_failed={f"abc{KEY_SEP}bad.zip"},
            validated={f"abc{KEY_SEP}good.mkv"},
            corrupt={f"abc{KEY_SEP}corrupt.mkv"},
            move_failed={f"abc{KEY_SEP}stuck.mkv"},
        )

        updater = self._make_updater([pc_abc], persist)
        updater.sync_persist_to_all_builders()

        pc_abc.model_builder.set_downloaded_files.assert_called_once_with({"file.mkv"})
        pc_abc.model_builder.set_extracted_files.assert_called_once_with({"file.mkv"})
        pc_abc.model_builder.set_extract_failed_files.assert_called_once_with({"bad.zip"})
        pc_abc.model_builder.set_validated_files.assert_called_once_with({"good.mkv"})
        pc_abc.model_builder.set_corrupt_files.assert_called_once_with({"corrupt.mkv"})
        pc_abc.model_builder.set_move_failed_files.assert_called_once_with({"stuck.mkv"})


class TestDetectLftpCompletionsNestedFiltering(unittest.TestCase):
    """Nested (path-containing) lftp job names must never reach the active-scan
    fast path: ActiveScanner/ModelBuilder.set_active_files would otherwise treat
    a nested full_path as its own top-level SystemFile, injecting a fake
    top-level entry into the model. This is unconditional (not toggle-gated) -
    it's a correctness fix in the active-file pipeline, not an opt-in feature."""

    def _make_pair_context(self, pair_id=None):
        pc = MagicMock()
        pc.pair_id = pair_id
        pc.prev_downloading_file_names = set()
        pc.pending_completion = set()
        return pc

    def _make_updater(self, pair_contexts, persist=None):
        pipeline = MagicMock()
        registry = MagicMock()
        extract_process = MagicMock()
        validate_process = MagicMock()
        context = MagicMock()
        logger = MagicMock()

        return ModelUpdater(
            pair_contexts=pair_contexts,
            persist=persist or MagicMock(),
            pipeline=pipeline,
            registry=registry,
            extract_process=extract_process,
            validate_process=validate_process,
            context=context,
            password=None,
            logger=logger,
        )

    @staticmethod
    def _status(name, state=LftpJobStatus.State.RUNNING):
        return LftpJobStatus(job_id=1, job_type=LftpJobStatus.Type.PGET, state=state, name=name, flags="")

    def test_nested_names_excluded_from_active_downloading(self):
        pc = self._make_pair_context("pair-1")
        updater = self._make_updater([pc])
        statuses = [self._status("TopLevel"), self._status("TopDir/nested_file.rar")]

        updater._detect_lftp_completions(pc, statuses)

        self.assertEqual(["TopLevel"], pc.active_downloading_file_names)

    def test_top_level_only_names_all_included(self):
        pc = self._make_pair_context("pair-1")
        updater = self._make_updater([pc])
        statuses = [self._status("A"), self._status("B")]

        updater._detect_lftp_completions(pc, statuses)

        self.assertEqual({"A", "B"}, set(pc.active_downloading_file_names))

    def test_prev_downloading_file_names_still_tracks_nested_names(self):
        """The completion-detection bookkeeping (separate from the active-scan
        fast path) must still see nested names, so a nested job's completion is
        still detected and persisted."""
        pc = self._make_pair_context("pair-1")
        updater = self._make_updater([pc])
        statuses = [self._status("TopDir/nested_file.rar")]

        updater._detect_lftp_completions(pc, statuses)

        self.assertEqual({"TopDir/nested_file.rar"}, pc.prev_downloading_file_names)
        self.assertEqual([], pc.active_downloading_file_names)

    def test_pending_completion_excludes_nested_names_on_job_completion(self):
        """pending_completion feeds active_files -> active_scanner the same way
        active_downloading_file_names does (see _update_pair_state). A nested
        name slipping through here got stat'd as a literal top-level path and
        injected a phantom top-level entry distinct from the correctly nested
        row - the exact bug this class of test guards against, just at the
        completion edge instead of the still-running edge."""
        pc = self._make_pair_context("pair-1")
        pc.prev_downloading_file_names = {"TopDir/nested_file.rar", "TopLevel"}
        persist = MagicMock()
        persist.downloaded_file_names = set()
        updater = self._make_updater([pc], persist)
        statuses = []  # neither job is still running -> both just completed

        updater._detect_lftp_completions(pc, statuses)

        self.assertEqual({"TopLevel"}, pc.pending_completion)

    def test_staged_nested_names_fed_to_active_scanner(self):
        """The active scanner is rooted at staging when staging is on, so a
        nested download still there (e.g. a stopped partial) is stat'd like a
        top-level one in pending_completion, and its row shows its size."""
        pc = self._make_pair_context("pair-1")
        pc.staged_nested = {"TopDir/nested_file.rar"}
        pc.active_extracting_file_names = []
        for proc in (pc.remote_scan_process, pc.local_scan_process, pc.active_scan_process):
            proc.pop_latest_result.return_value = None
        pc.lftp.status.return_value = []
        updater = self._make_updater([pc])

        updater._update_pair_model_state(pc, None, None)

        pc.active_scanner.set_active_files.assert_called_once_with(["TopDir/nested_file.rar"])

    def test_nested_completion_not_added_to_downloaded_file_names(self):
        """Nothing reads a nested persist key (model_builder's persist-authority
        check matches top-level names only) and nothing ever removes one, so
        persisting it would just grow the persist file forever. Nested
        completions are picked up by the regular recursive local scan instead."""
        pc = self._make_pair_context("pair-1")
        pc.prev_downloading_file_names = {"TopDir/nested_file.rar"}
        persist = MagicMock()
        persist.downloaded_file_names = set()
        updater = self._make_updater([pc], persist)
        statuses = []

        updater._detect_lftp_completions(pc, statuses)

        self.assertNotIn(persist_key("pair-1", "TopDir/nested_file.rar"), persist.downloaded_file_names)
        self.assertEqual(set(), pc.pending_completion)

    def test_top_level_job_end_is_pending_not_recorded_as_downloaded(self):
        """A Stop or an error ends a job too (#852)"""
        pc = self._make_pair_context("pair-1")
        pc.prev_downloading_file_names = {"TopLevel"}
        persist = MagicMock()
        persist.downloaded_file_names = set()
        updater = self._make_updater([pc], persist)
        statuses = []

        updater._detect_lftp_completions(pc, statuses)

        self.assertEqual(set(), persist.downloaded_file_names)
        self.assertEqual({"TopLevel"}, pc.pending_completion)


class TestSpawnNestedMoves(unittest.TestCase):
    """A nested job's lftp job ending (completion or Stop) triggers its
    staging->final move directly, since it has no DOWNLOADED diff to drive it."""

    def _make_pair_context(self, pair_id=None):
        pc = MagicMock()
        pc.pair_id = pair_id
        pc.prev_downloading_file_names = set()
        pc.pending_completion = set()
        pc.pending_nested_moves = set()
        pc.remote_scan_in_model = True
        return pc

    def _make_updater(self, pair_contexts, persist=None, *, use_staging=True, staging_path="/tmp/staging"):
        pipeline = MagicMock()
        registry = MagicMock()
        extract_process = MagicMock()
        validate_process = MagicMock()
        context = MagicMock()
        context.config.controller.use_staging = use_staging
        context.config.controller.staging_path = staging_path
        logger = MagicMock()

        updater = ModelUpdater(
            pair_contexts=pair_contexts,
            persist=persist or MagicMock(),
            pipeline=pipeline,
            registry=registry,
            extract_process=extract_process,
            validate_process=validate_process,
            context=context,
            password=None,
            logger=logger,
        )
        return updater, pipeline, registry

    def _make_persist(self):
        persist = MagicMock()
        persist.downloaded_file_names = set()
        return persist

    def _running(self, name):
        return LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, name, "")

    def _pending(self, *, in_staging=True, overlapping_move=None, complete=True):
        """A pair with 'Top/leaf.rar' pending, and the pipeline's view of it."""
        pc = self._make_pair_context("pair-1")
        pc.pending_nested_moves = {"Top/leaf.rar"}
        updater, pipeline, _registry = self._make_updater([pc], self._make_persist())
        pipeline.in_staging.return_value = in_staging
        pipeline.find_overlapping_move.return_value = overlapping_move
        pipeline.local_delete_overlaps.return_value = False
        pipeline.would_overwrite_with_partial.return_value = False
        pipeline.staged_nested_complete.return_value = complete
        return updater, pipeline, pc

    def test_pending_nested_move_spawned_once_lftp_no_longer_lists_it(self):
        """Also covers a job that finishes between two status polls (a small
        file, or one already complete in staging) and never shows as running:
        the pending set is driven by the queue."""
        updater, pipeline, pc = self._pending()

        updater._detect_lftp_completions(pc, [])
        updater._spawn_nested_moves(pc)

        pipeline.staged_nested_complete.assert_called_once_with("Top/leaf.rar", pc)
        pipeline.spawn_move_process.assert_called_once_with("Top/leaf.rar", pc)
        self.assertEqual(set(), pc.pending_nested_moves)

    def test_pending_nested_move_waits_while_lftp_lists_it(self):
        pc = self._make_pair_context("pair-1")
        pc.pending_nested_moves = {"Top/leaf.rar"}
        updater, pipeline, registry = self._make_updater([pc], self._make_persist())

        updater._detect_lftp_completions(pc, [self._running("Top/leaf.rar")])
        updater._spawn_nested_moves(pc)

        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Top/leaf.rar"}, pc.pending_nested_moves)

    def test_unfinished_download_stays_pending_until_the_model_has_it_complete(self):
        """A Stop ends the job too, and the scan showing a finished job's last
        bytes can trail it. Either way the name is checked again next cycle,
        not dropped: dropping it left a finished download in staging for good."""
        updater, pipeline, pc = self._pending(complete=False)

        updater._detect_lftp_completions(pc, [])
        updater._spawn_nested_moves(pc)

        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Top/leaf.rar"}, pc.pending_nested_moves)

        pipeline.staged_nested_complete.return_value = True
        updater._detect_lftp_completions(pc, [])
        updater._spawn_nested_moves(pc)

        pipeline.spawn_move_process.assert_called_once_with("Top/leaf.rar", pc)
        self.assertEqual(set(), pc.pending_nested_moves)

    def test_pending_name_no_longer_in_staging_is_forgotten(self):
        """Deleted, or carried to local_path by an ancestor's move."""
        updater, pipeline, pc = self._pending(in_staging=False)

        updater._detect_lftp_completions(pc, [])
        updater._spawn_nested_moves(pc)

        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual(set(), pc.pending_nested_moves)

    def test_pending_nested_move_waits_for_an_overlapping_move(self):
        """With staging on another device a root's copy and a nested copy
        would otherwise run over the same tree."""
        updater, pipeline, pc = self._pending(overlapping_move="Top")

        updater._detect_lftp_completions(pc, [])
        updater._spawn_nested_moves(pc)

        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Top/leaf.rar"}, pc.pending_nested_moves)

    def test_completion_without_pending_entry_spawns_nothing(self):
        """Only names queued under staging are moved: a nested job ending with
        staging off, or any top-level job, never enters the pending set."""
        pc = self._make_pair_context("pair-1")
        pc.prev_downloading_file_names = {"Top/leaf.rar", "TopLevel"}
        updater, pipeline, registry = self._make_updater([pc], self._make_persist())

        updater._detect_lftp_completions(pc, [])
        updater._spawn_nested_moves(pc)

        pipeline.spawn_move_process.assert_not_called()
        registry.resolve_full_path.assert_not_called()

    def test_pending_nested_move_waits_until_the_remote_scan_is_in_the_model(self):
        """After a restart, pending moves come back before the first remote
        scan. Until a model built from it is in the registry the row can't be
        resolved, and the move would be dropped for an unknown size."""
        pc = self._make_pair_context("pair-1")
        pc.remote_scan_in_model = False
        pc.pending_nested_moves = {"Top/leaf.rar"}
        updater, pipeline, registry = self._make_updater([pc], self._make_persist())

        updater._detect_lftp_completions(pc, [])
        updater._spawn_nested_moves(pc)

        registry.resolve_full_path.assert_not_called()
        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Top/leaf.rar"}, pc.pending_nested_moves)

    def test_remote_scan_marked_in_model_once_a_model_is_built_with_it(self):
        received = self._make_pair_context("pair-1")
        received.remote_scan_received = True
        received.remote_scan_in_model = False
        waiting = self._make_pair_context("pair-2")
        waiting.remote_scan_received = False
        waiting.remote_scan_in_model = False
        updater, _pipeline, _registry = self._make_updater([received, waiting], self._make_persist())

        updater._note_remote_scans_in_model()

        self.assertTrue(received.remote_scan_in_model)
        self.assertFalse(waiting.remote_scan_in_model)

    def test_nothing_is_moved_when_the_lftp_status_call_failed(self):
        updater, pipeline, pc = self._pending()

        updater._detect_lftp_completions(pc, None)
        updater._spawn_nested_moves(pc)

        pipeline.spawn_move_process.assert_not_called()

    def test_completion_is_judged_after_this_cycles_scans_reach_the_registry(self):
        """The row from the cycle before can look complete against a remote
        size that has since grown: a stopped partial would leave staging."""
        updater, pipeline, pc = self._pending()
        pc.lftp.status.return_value = []
        pc.latest_remote_scan = pc.latest_local_scan = None
        for scan_process in (pc.remote_scan_process, pc.local_scan_process, pc.active_scan_process):
            scan_process.pop_latest_result.return_value = None
        calls = MagicMock()
        calls.attach_mock(updater._registry.apply_diff, "apply_diff")
        calls.attach_mock(pipeline.staged_nested_complete, "staged_nested_complete")

        with (
            patch.object(updater, "_build_aggregate_model", return_value=MagicMock()),
            patch.object(updater, "_process_model_diffs") as process_diffs,
        ):
            calls.attach_mock(process_diffs, "process_diffs")
            updater.update()

        # ...and before the diffs are handled: a root turning Downloaded is held
        # while a nested move overlaps it, so that move has to be running first.
        order = ("apply_diff", "staged_nested_complete", "process_diffs")
        self.assertEqual(list(order), [c[0] for c in calls.mock_calls if c[0] in order])


class TestPruneAbsentNestedMoveFailures(unittest.TestCase):
    """Nested move_failed keys never reach downloaded_file_names (the prune
    that drives _prune_absent_persist_entries), so they get their own pass."""

    def _make_pair_context(self, pair_id=None):
        pc = MagicMock()
        pc.pair_id = pair_id
        return pc

    def _make_updater(self, pair_contexts, persist):
        pipeline = MagicMock()
        registry = MagicMock()
        extract_process = MagicMock()
        validate_process = MagicMock()
        context = MagicMock()
        logger = MagicMock()

        updater = ModelUpdater(
            pair_contexts=pair_contexts,
            persist=persist,
            pipeline=pipeline,
            registry=registry,
            extract_process=extract_process,
            validate_process=validate_process,
            context=context,
            password=None,
            logger=logger,
        )
        updater._persist_sync = MagicMock()
        return updater, registry

    def _make_persist(self, move_failed):
        persist = MagicMock()
        persist.move_failed_file_names = move_failed
        return persist

    def test_unresolvable_nested_key_removed(self):
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "Top/leaf.rar")
        persist = self._make_persist({fail_key})
        updater, registry = self._make_updater([pc], persist)
        registry.resolve_full_path.side_effect = ModelError("gone")

        updater._prune_absent_nested_move_failures()

        registry.resolve_full_path.assert_called_once_with("Top/leaf.rar", pair_id="pair-1")
        self.assertNotIn(fail_key, persist.move_failed_file_names)

    def test_resolvable_nested_key_kept(self):
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "Top/leaf.rar")
        persist = self._make_persist({fail_key})
        updater, registry = self._make_updater([pc], persist)
        registry.resolve_full_path.return_value = MagicMock()

        updater._prune_absent_nested_move_failures()

        self.assertIn(fail_key, persist.move_failed_file_names)

    def test_top_level_key_untouched(self):
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "TopLevel")
        persist = self._make_persist({fail_key})
        updater, registry = self._make_updater([pc], persist)

        updater._prune_absent_nested_move_failures()

        registry.resolve_full_path.assert_not_called()
        self.assertIn(fail_key, persist.move_failed_file_names)


class TestRetryFailedMoves(unittest.TestCase):
    """In-session retry of failed staging->final moves (#536)."""

    def _make_pair_context(self, pair_id):
        pc = MagicMock()
        pc.pair_id = pair_id
        return pc

    def _make_updater(self, pair_contexts, persist, *, use_staging=True, staging_path="/tmp/staging"):
        pipeline = MagicMock()
        # moved_file_keys is a real set so the "already moving" check is realistic
        pipeline.moved_file_keys = set()
        pipeline.local_delete_overlaps.return_value = False
        pipeline.would_overwrite_with_partial.return_value = False
        registry = MagicMock()
        extract_process = MagicMock()
        validate_process = MagicMock()
        context = MagicMock()
        context.config.controller.use_staging = use_staging
        context.config.controller.staging_path = staging_path
        logger = MagicMock()

        updater = ModelUpdater(
            pair_contexts=pair_contexts,
            persist=persist,
            pipeline=pipeline,
            registry=registry,
            extract_process=extract_process,
            validate_process=validate_process,
            context=context,
            password=None,
            logger=logger,
        )
        return updater, pipeline

    def _make_persist(self, move_failed=None):
        persist = MagicMock()
        persist.move_failed_file_names = move_failed if move_failed is not None else set()
        return persist

    def test_respawns_move_for_failed_file_on_cycle(self):
        """A file still in move_failed_file_names that is not currently moving must
        be re-spawned on the next update cycle (not only on restart)."""
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "file.txt")
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist)

        updater._retry_failed_moves()

        pipeline.spawn_move_process.assert_called_once_with("file.txt", pc)

    def test_clears_move_failed_when_nothing_to_move(self):
        """A retry whose staging copy is gone (the move already completed in a
        prior session, or the file vanished) spawns no MoveProcess; treat that
        no-op as resolved and clear MOVE_FAILED instead of leaving the file stuck
        forever (no real move will ever complete to clear it) (#536 follow-up)."""
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "file.txt")
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist)
        updater._persist_sync = MagicMock()  # isolate from real PersistSync wiring
        pipeline.spawn_move_process.return_value = False  # nothing in staging -> no-op

        updater._retry_failed_moves()

        pipeline.spawn_move_process.assert_called_once_with("file.txt", pc)
        self.assertNotIn(fail_key, persist.move_failed_file_names)

    def test_does_not_respawn_when_move_already_in_flight(self):
        """If the move's key is already in moved_file_keys (a move is in flight or
        just re-spawned), do not spawn another."""
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "file.txt")
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist)
        pipeline.moved_file_keys.add(fail_key)

        updater._retry_failed_moves()

        pipeline.spawn_move_process.assert_not_called()

    def test_retry_count_dropped_when_key_cleared_without_requeue_diff(self):
        """A nested re-queue clears move_failed_file_names directly
        (CommandPipeline._handle_queue), with no requeue diff to reset the
        retry count, so the count must be dropped here instead - otherwise a
        later failure on the same name would start part-way through the budget."""
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "Top/leaf.rar")
        persist = self._make_persist(move_failed=set())  # cleared by the re-queue
        updater, pipeline = self._make_updater([pc], persist)
        updater._move_retry_counts[fail_key] = ModelUpdater.MAX_MOVE_RETRIES

        updater._retry_failed_moves()

        self.assertNotIn(fail_key, updater._move_retry_counts)

    def test_retry_count_kept_while_key_still_failed(self):
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "file.txt")
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist)
        updater._move_retry_counts[fail_key] = 1

        updater._retry_failed_moves()

        self.assertIn(fail_key, updater._move_retry_counts)

    def test_retry_budget_caps_respawns(self):
        """A permanently-failing move must stop re-spawning after MAX_MOVE_RETRIES
        so it doesn't loop forever."""
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "file.txt")
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist)

        # Each cycle the move "fails" again, so the key never enters moved_file_keys.
        for _ in range(ModelUpdater.MAX_MOVE_RETRIES + 5):
            updater._retry_failed_moves()

        self.assertEqual(ModelUpdater.MAX_MOVE_RETRIES, pipeline.spawn_move_process.call_count)

    def test_no_retry_when_staging_disabled(self):
        """Without staging there are no moves to retry."""
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "file.txt")
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist, use_staging=False, staging_path=None)

        updater._retry_failed_moves()

        pipeline.spawn_move_process.assert_not_called()

    def test_no_retry_when_no_failed_moves(self):
        pc = self._make_pair_context("pair-1")
        persist = self._make_persist(move_failed=set())
        updater, pipeline = self._make_updater([pc], persist)

        updater._retry_failed_moves()

        pipeline.spawn_move_process.assert_not_called()

    def test_default_pair_failed_move_retries(self):
        """A failed move on the default (pair_id=None) pair is also retried."""
        pc = self._make_pair_context(None)
        fail_key = persist_key(None, "file.txt")  # bare name for default pair
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist)

        updater._retry_failed_moves()

        pipeline.spawn_move_process.assert_called_once_with("file.txt", pc)

    def test_respawn_resumes_when_move_clears_in_flight_key(self):
        """When a re-spawned move starts (key enters moved_file_keys) the budget
        is not consumed on subsequent cycles; once it succeeds and clears the
        failed set, no further spawns occur (clears state on success)."""
        pc = self._make_pair_context("pair-1")
        fail_key = persist_key("pair-1", "file.txt")
        persist = self._make_persist(move_failed={fail_key})
        updater, pipeline = self._make_updater([pc], persist)

        # Cycle 1: re-spawn, simulate the move starting (key added).
        updater._retry_failed_moves()
        self.assertEqual(1, pipeline.spawn_move_process.call_count)
        pipeline.moved_file_keys.add(fail_key)

        # Cycle 2: move in flight -> no new spawn.
        updater._retry_failed_moves()
        self.assertEqual(1, pipeline.spawn_move_process.call_count)

        # Move succeeds: finalize clears the failed set (simulated here).
        persist.move_failed_file_names.discard(fail_key)

        # Cycle 3: nothing left to retry.
        updater._retry_failed_moves()
        self.assertEqual(1, pipeline.spawn_move_process.call_count)


class TestUpdatePairContextScanResults(unittest.TestCase):
    """A failed scan carries no files. Applying it would make every download
    look deleted (local) or prune persist records and later re-queue every
    download (remote); and it must not count as "received", which opens the
    absent-persist prune gate."""

    def _make_pc(self, local_scan=None, remote_scan=None):
        pc = MagicMock()
        pc.pair_id = "pair-1"
        pc.remote_scan_received = False
        pc.local_scan_received = False
        pc.remote_scan_process.pop_latest_result.return_value = remote_scan
        pc.local_scan_process.pop_latest_result.return_value = local_scan
        pc.active_scan_process.pop_latest_result.return_value = None
        pc.lftp.status.return_value = []
        pc.active_downloading_file_names = []
        pc.active_extracting_file_names = []
        pc.pending_completion = set()
        return pc

    def _make_updater(self, pc):
        return ModelUpdater(
            pair_contexts=[pc],
            persist=MagicMock(),
            pipeline=MagicMock(),
            registry=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            context=MagicMock(),
            password=None,
            logger=MagicMock(),
        )

    def test_failed_local_scan_is_not_applied_to_the_model(self):
        scan = ScannerResult(timestamp=datetime.now(), files=[], failed=True, error_message="unreadable")
        pc = self._make_pc(scan)

        self._make_updater(pc)._update_pair_model_state(pc, None, None)

        pc.model_builder.set_local_files.assert_not_called()
        self.assertFalse(pc.local_scan_received)
        self.assertIs(scan, pc.latest_local_scan)

    def test_successful_local_scan_is_applied_to_the_model(self):
        scan = ScannerResult(timestamp=datetime.now(), files=[])
        pc = self._make_pc(scan)

        self._make_updater(pc)._update_pair_model_state(pc, None, None)

        pc.model_builder.set_local_files.assert_called_once_with([])
        self.assertTrue(pc.local_scan_received)

    def test_failed_remote_scan_keeps_the_last_listing_and_the_prune_gate(self):
        scan = ScannerResult(timestamp=datetime.now(), files=[], failed=True, error_message="path missing")
        pc = self._make_pc(remote_scan=scan)

        self._make_updater(pc)._update_pair_model_state(pc, None, None)

        pc.model_builder.set_remote_files.assert_not_called()
        self.assertFalse(pc.remote_scan_received)
        self.assertIs(scan, pc.latest_remote_scan)  # still surfaced in status

    def test_last_failed_remote_scan_is_kept_on_a_cycle_with_no_new_result(self):
        """The cleanup guard checks pc.latest_remote_scan.failed; a quiet cycle
        must not reset it to None while the listing is still untrusted."""
        failed = ScannerResult(timestamp=datetime.now(), files=[], failed=True, error_message="path missing")
        pc = self._make_pc(remote_scan=None)
        pc.latest_remote_scan = failed

        self._make_updater(pc)._update_pair_model_state(pc, None, None)

        self.assertIs(failed, pc.latest_remote_scan)

    def test_successful_remote_scan_is_applied_to_the_model(self):
        scan = ScannerResult(timestamp=datetime.now(), files=[])
        pc = self._make_pc(remote_scan=scan)
        updater = self._make_updater(pc)
        updater._context.config.general.exclude_patterns = []

        updater._update_pair_model_state(pc, None, None)

        pc.model_builder.set_remote_files.assert_called_once_with([])
        self.assertTrue(pc.remote_scan_received)

    def test_unreadable_lftp_status_is_unknown_not_fatal(self):
        """The real Lftp, printing junk for longer than it is ignored (#909)"""
        pc = self._make_pc()
        pc.lftp, fake = make_lftp(address="h", port=22, user="u", password=None)
        updater = self._make_updater(pc)

        def expect(*_args, **_kwargs):
            fake.before = b"junk"

        with patch.object(fake, "expect", side_effect=expect):
            for _ in range(MAX_CONSECUTIVE_STATUS_ERRORS + 1):
                updater._update_pair_model_state(pc, None, None)

        self.assertIsNone(pc.lftp_job_names)
        pc.model_builder.set_lftp_statuses.assert_not_called()


class TestHandleDownloadedFileUmask(unittest.TestCase):
    """#811: lftp creates 0664/0775 whatever the umask, so a completed download
    is chmod'ed to 0666/0777 & ~UMASK before any staging move."""

    def _run(self, umask, use_staging=False):
        pc = MagicMock()
        pc.pair_id = "pair-1"
        pc.local_path = "/downloads"
        context = MagicMock()
        context.args.umask = umask
        context.config.validate.enabled = False
        context.config.controller.use_staging = use_staging
        context.config.controller.staging_path = "/staging" if use_staging else None
        context.config.autoqueue.auto_extract = False
        updater = ModelUpdater(
            pair_contexts=[pc],
            persist=MagicMock(),
            pipeline=MagicMock(),
            registry=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            context=context,
            password=None,
            logger=MagicMock(),
        )
        new_file = ModelFile("Show.S01", True)
        new_file.state = ModelFile.State.DOWNLOADED
        new_file.pair_id = "pair-1"
        diff = ModelDiff(ModelDiff.Change.ADDED, old_file=None, new_file=new_file)
        threads = []

        def run_inline(**kwargs):
            # A fake thread that runs the worker when start() is called, so the
            # test fails if the thread is built but never started.
            threads.append(kwargs)
            fake = MagicMock()
            fake.start.side_effect = lambda: kwargs["target"](*kwargs.get("args", ()))
            return fake

        with (
            patch("controller.model_updater.apply_umask_modes") as apply,
            patch("controller.model_updater.threading.Thread", side_effect=run_inline),
        ):
            updater._handle_downloaded_file(diff, pc)
        return apply, threads

    def test_applies_modes_off_the_controller_thread_when_umask_is_set(self):
        apply, threads = self._run(0o000)
        self.assertEqual(1, len(threads))
        self.assertTrue(threads[0]["daemon"])
        apply.assert_called_once()
        self.assertEqual(("/downloads/Show.S01", 0o000), apply.call_args[0][:2])

    def test_leaves_modes_to_the_move_process_when_staging_is_on(self):
        apply, threads = self._run(0o000, use_staging=True)
        apply.assert_not_called()
        self.assertEqual([], threads)

    def test_skips_when_umask_is_unset(self):
        apply, threads = self._run(None)
        apply.assert_not_called()
        self.assertEqual([], threads)


class TestHandleDownloadedFileOverlappingMove(unittest.TestCase):
    """A root can turn Downloaded while a nested download inside it is still
    in staging, its own move in flight. The root's move would race that one,
    so it is left to the nested move."""

    def _run(self, overlapping_move):
        pc = MagicMock()
        context = MagicMock()
        context.args.umask = None
        context.config.validate.enabled = False
        context.config.controller.use_staging = True
        context.config.controller.staging_path = "/staging"
        context.config.autoqueue.auto_extract = False
        pipeline = MagicMock()
        pipeline.find_overlapping_move.return_value = overlapping_move
        updater = ModelUpdater(
            pair_contexts=[pc],
            persist=MagicMock(),
            pipeline=pipeline,
            registry=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            context=context,
            password=None,
            logger=MagicMock(),
        )
        new_file = ModelFile("Show", True)
        new_file.state = ModelFile.State.DOWNLOADED
        updater._handle_downloaded_file(ModelDiff(ModelDiff.Change.ADDED, old_file=None, new_file=new_file), pc)
        return pipeline, pc

    def test_root_move_skipped_while_a_nested_move_inside_it_is_in_flight(self):
        pipeline, pc = self._run("Show/Season 1")
        pipeline.find_overlapping_move.assert_called_once_with("Show", pc)
        pipeline.spawn_move_process.assert_not_called()

    def test_root_move_spawned_without_an_overlapping_move(self):
        pipeline, pc = self._run(None)
        pipeline.spawn_move_process.assert_called_once_with("Show", pc)


class TestDeferredPostDownload(unittest.TestCase):
    """A root that turns Downloaded while a nested move inside it is in flight
    has its files split between staging and local_path. Validating or moving
    it then would be wrong, so its post-download step waits for that move."""

    def _make(self, overlapping_move=None, validate=False):
        pc = MagicMock()
        pc.pair_id = "pair-1"
        pc.local_path = "/local"
        pc.effective_local_path = "/staging"
        pc.deferred_post_download = set()
        pc.pending_completion = set()
        context = MagicMock()
        context.args.umask = None
        context.config.validate.enabled = validate
        context.config.validate.auto_validate = validate
        context.config.controller.use_staging = True
        context.config.controller.staging_path = "/staging"
        context.config.autoqueue.auto_extract = False
        pipeline = MagicMock()
        pipeline.find_overlapping_move.return_value = overlapping_move
        pipeline.local_delete_overlaps.return_value = False
        pipeline.pending_validation_keys = set()
        pipeline.moved_file_keys = set()
        registry = MagicMock()
        registry.get_all_files.return_value = [self._downloaded()]
        validate_process = MagicMock()
        updater = ModelUpdater(
            pair_contexts=[pc],
            persist=MagicMock(),
            pipeline=pipeline,
            registry=registry,
            extract_process=MagicMock(),
            validate_process=validate_process,
            context=context,
            password=None,
            logger=MagicMock(),
        )
        return updater, pc, pipeline, registry, validate_process

    @staticmethod
    def _downloaded(name="Show"):
        f = ModelFile(name, True)
        f.state = ModelFile.State.DOWNLOADED
        f.remote_size = f.local_size = 30
        f.pair_id = "pair-1"
        return f

    def _diff(self, f):
        return ModelDiff(ModelDiff.Change.ADDED, old_file=None, new_file=f)

    def test_validation_and_move_wait_while_a_nested_move_overlaps(self):
        updater, pc, pipeline, _registry, validate_process = self._make("Show/Season 1", validate=True)

        updater._handle_downloaded_file(self._diff(self._downloaded()), pc)
        updater._auto_validator.request_due()

        validate_process.validate.assert_not_called()
        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Show"}, pc.deferred_post_download)

    def test_deferred_root_moves_once_the_overlapping_move_is_done(self):
        updater, pc, pipeline, registry, _validate_process = self._make(None)
        pc.deferred_post_download = {"Show"}
        registry.get_file.return_value = self._downloaded()

        updater._resume_deferred_post_downloads()

        registry.get_file.assert_called_once_with("Show", pair_id="pair-1")
        pipeline.spawn_move_process.assert_called_once_with("Show", pc)
        self.assertEqual(set(), pc.deferred_post_download)

    def test_deferred_root_keeps_waiting_while_a_move_still_overlaps(self):
        updater, pc, pipeline, registry, _validate_process = self._make("Show/Season 1")
        pc.deferred_post_download = {"Show"}

        updater._resume_deferred_post_downloads()

        registry.get_file.assert_not_called()
        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Show"}, pc.deferred_post_download)

    def test_deferred_root_no_longer_downloaded_is_dropped(self):
        """Its state changed meanwhile (e.g. re-queued); a later Downloaded diff starts it afresh."""
        updater, pc, pipeline, registry, _validate_process = self._make(None)
        pc.deferred_post_download = {"Show"}
        queued = self._downloaded()
        queued.state = ModelFile.State.QUEUED
        registry.get_file.return_value = queued

        updater._resume_deferred_post_downloads()

        pipeline.spawn_move_process.assert_not_called()
        self.assertEqual(set(), pc.deferred_post_download)


class TestFinishedValidationIsNotRepeated(unittest.TestCase):
    """The cycle that delivers a validation result also stops listing the file as
    validating. The file must go straight to its result's state: reading Downloaded
    for a cycle queued a second validation, which raced the remote delete (#881)."""

    def _run(self, *, passed: bool) -> tuple[list[ModelFile.State], int]:
        now = datetime.now()
        context = MagicMock()
        context.config = Config()
        context.config.validate.enabled = True
        context.config.validate.auto_validate = True
        context.config.controller.use_staging = False
        context.config.autoqueue.auto_delete_remote = True
        context.args.umask = None
        context.status = Status()
        pc = MagicMock()
        pc.pair_id = None
        pc.local_path = pc.effective_local_path = "/local"
        pc.model_builder = ModelBuilder()
        pc.lftp.status.return_value = []
        pc.active_downloading_file_names = []
        pc.active_extracting_file_names = []
        pc.prev_downloading_file_names = set()
        for name in ("pending_completion", "staged_nested", "pending_nested_moves", "deferred_post_download"):
            setattr(pc, name, set())
        scan = ScannerResult(timestamp=now, files=[SystemFile("a.mkv", 10)])
        pc.local_scan_process.pop_latest_result.return_value = scan
        pc.remote_scan_process.pop_latest_result.return_value = scan
        pc.active_scan_process.pop_latest_result.return_value = None
        pipeline = MagicMock()
        pipeline.pending_validation_keys = set()
        pipeline.moved_file_keys = set()
        pipeline.get_pair_context_for_file.return_value = pc
        pipeline.has_active_command.return_value = False
        pipeline.is_local_copy_unavailable.return_value = False
        pipeline.request_staging_scan.return_value = None
        registry = ModelRegistry(Model())
        extract_process = MagicMock()
        extract_process.worker.pop_latest_statuses.return_value = None
        extract_process.pop_completed.return_value = []
        extract_process.pop_failed.return_value = []
        validate_process = MagicMock()
        updater = ModelUpdater(
            pair_contexts=[pc],
            persist=ControllerPersist(),
            pipeline=pipeline,
            registry=registry,
            extract_process=extract_process,
            validate_process=validate_process,
            context=context,
            password=None,
            logger=MagicMock(),
        )
        validating = ValidateStatus("a.mkv", False, ValidateStatus.State.VALIDATING)
        completed = [ValidateCompletedResult(now, "a.mkv", False)] if passed else []
        failed = [] if passed else [ValidateFailedResult(now, "a.mkv", False, is_checksum_mismatch=True)]

        states: list[ModelFile.State] = []
        for statuses, completed_now, failed_now in (([], [], []), ([validating], [], []), ([], completed, failed)):
            validate_process.worker.pop_latest_statuses.return_value = ValidateStatusResult(now, statuses)
            validate_process.pop_completed.return_value = completed_now
            validate_process.pop_failed.return_value = failed_now
            updater.update()
            states.append(registry.get_file("a.mkv").state)
        return states, validate_process.validate.call_count

    def test_pass(self):
        S = ModelFile.State
        self.assertEqual(([S.DOWNLOADED, S.VALIDATING, S.VALIDATED], 1), self._run(passed=True))

    def test_mismatch(self):
        S = ModelFile.State
        self.assertEqual(([S.DOWNLOADED, S.VALIDATING, S.CORRUPT], 1), self._run(passed=False))


class TestHandlePendingCompletion(unittest.TestCase):
    """pending_completion keeps the active scanner on a download in staging,
    including one a previous session left there (#826)."""

    def _make(self, state, local_size=None, *, active_scan_received=True, remote_scan_received=False):
        pc = MagicMock()
        pc.pair_id = "pair-1"
        pc.pending_completion = {"Show"}
        pc.active_scan_received = active_scan_received
        pc.remote_scan_received = remote_scan_received
        pipeline = MagicMock()
        pipeline.moved_file_keys = set()
        pipeline.pending_validation_keys = set()
        context = MagicMock()
        context.config.controller.use_staging = True
        context.config.controller.staging_path = "/staging"
        updater = ModelUpdater(
            pair_contexts=[pc],
            persist=MagicMock(),
            pipeline=pipeline,
            registry=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            context=context,
            password=None,
            logger=MagicMock(),
        )
        file = ModelFile("Show", True, pair_id="pair-1")
        file.state = state
        file.local_size = local_size
        diff = ModelDiff(ModelDiff.Change.ADDED, None, file)
        return updater, pc, pipeline, diff

    def test_keeps_a_name_with_no_local_size_until_the_first_active_scan(self):
        for state in (ModelFile.State.DEFAULT, ModelFile.State.DELETED):
            with self.subTest(state=state):
                updater, pc, _, diff = self._make(state, active_scan_received=False)

                updater._handle_pending_completion(diff.new_file, pc)

                self.assertEqual({"Show"}, pc.pending_completion)

    def test_drops_a_name_with_no_local_size_once_the_active_scan_has_run(self):
        updater, pc, _, diff = self._make(ModelFile.State.DEFAULT)

        updater._handle_pending_completion(diff.new_file, pc)

        self.assertEqual(set(), pc.pending_completion)

    def test_moves_a_finished_download_whose_move_a_restart_cut_short(self):
        for state in (ModelFile.State.EXTRACTED, ModelFile.State.VALIDATED, ModelFile.State.CORRUPT):
            with self.subTest(state=state):
                updater, pc, pipeline, diff = self._make(state, local_size=10)

                updater._handle_pending_completion(diff.new_file, pc)

                pipeline.spawn_move_process.assert_called_once_with("Show", pc)
                self.assertEqual(set(), pc.pending_completion)

    def test_no_second_move_once_one_was_spawned(self):
        updater, pc, pipeline, diff = self._make(ModelFile.State.VALIDATED, local_size=10)
        pipeline.moved_file_keys.add(persist_key("pair-1", "Show"))

        updater._handle_pending_completion(diff.new_file, pc)

        pipeline.spawn_move_process.assert_not_called()

    def test_no_move_while_validation_is_pending(self):
        """With auto-validate on, an extracted download waits for validation to
        finish, which spawns its move."""
        updater, pc, pipeline, diff = self._make(ModelFile.State.EXTRACTED, local_size=10)
        pipeline.pending_validation_keys.add(persist_key("pair-1", "Show"))

        updater._handle_pending_completion(diff.new_file, pc)

        pipeline.spawn_move_process.assert_not_called()

    def test_active_scan_received_is_set_by_a_successful_active_scan(self):
        pc = MagicMock()
        pc.active_scan_received = False
        pc.remote_scan_process.pop_latest_result.return_value = None
        pc.local_scan_process.pop_latest_result.return_value = None
        pc.lftp.status.return_value = []
        pc.active_downloading_file_names = []
        pc.active_extracting_file_names = []
        pc.pending_completion = set()
        updater, _, _, _ = self._make(ModelFile.State.DEFAULT)

        pc.active_scan_process.pop_latest_result.return_value = ScannerResult(
            timestamp=datetime.now(), files=[], failed=True, error_message="x"
        )
        updater._update_pair_model_state(pc, None, None)
        self.assertFalse(pc.active_scan_received)

        pc.active_scan_process.pop_latest_result.return_value = ScannerResult(timestamp=datetime.now(), files=[])
        updater._update_pair_model_state(pc, None, None)
        self.assertTrue(pc.active_scan_received)

    def test_recheck_on_first_active_scan_settles_names_with_no_new_diff(self):
        """Diffs before the first active scan were skipped; a name it found gone
        may get no new diff, so it's re-checked from the registry."""
        updater, pc, pipeline, _ = self._make(ModelFile.State.DEFAULT)
        pc.pending_completion = {"Gone", "Remote", "Staged", "Validated"}
        rows = {}
        for name, state, local_size in (
            ("Remote", ModelFile.State.DEFAULT, None),
            ("Staged", ModelFile.State.DEFAULT, 10),
            ("Validated", ModelFile.State.VALIDATED, 10),
        ):
            rows[name] = ModelFile(name, True, pair_id="pair-1")
            rows[name].state = state
            rows[name].local_size = local_size

        def get_file(name, pair_id):
            if name not in rows:
                raise ModelError("missing")
            return rows[name]

        pc.model_builder.build_model.return_value.get_file.side_effect = get_file

        updater._recheck_pending_completion(pc)

        self.assertEqual({"Staged"}, pc.pending_completion)
        pipeline.spawn_move_process.assert_called_once_with("Validated", pc)

    def test_recheck_drops_what_the_first_remote_listing_shows_is_not_a_download(self):
        """Everything in the staging dir is seeded at startup. A stray file
        there has no remote copy and was never persisted, so its row is still
        DEFAULT with no remote size once the listing is in."""
        for remote_scan_received, expected in ((False, {"Partial", ".stray"}), (True, {"Partial"})):
            with self.subTest(remote_scan_received=remote_scan_received):
                updater, pc, pipeline, _ = self._make(
                    ModelFile.State.DEFAULT, remote_scan_received=remote_scan_received
                )
                pc.pending_completion = {"Partial", ".stray"}
                rows = {}
                for name, remote_size in (("Partial", 20), (".stray", None)):
                    rows[name] = ModelFile(name, False, pair_id="pair-1")
                    rows[name].local_size = 10
                    rows[name].remote_size = remote_size
                pc.model_builder.build_model.return_value.get_file.side_effect = lambda name, pair_id, r=rows: r[name]

                updater._recheck_pending_completion(pc)

                self.assertEqual(expected, pc.pending_completion)
                pipeline.spawn_move_process.assert_not_called()

    def test_update_rechecks_again_on_the_cycle_the_first_remote_listing_lands(self):
        updater, pc, _, _ = self._make(ModelFile.State.DEFAULT)
        landed = iter((False, True, True))

        def scans_land(_pc, *_args):
            _pc.remote_scan_received = next(landed)

        with (
            patch.object(updater, "_update_pair_model_state", side_effect=scans_land),
            patch.object(updater, "_build_aggregate_model", return_value=None),
            patch.object(updater, "_process_extraction_completions"),
            patch.object(updater, "_prune_stale_persist"),
            patch.object(updater, "_process_extraction_failures"),
            patch.object(updater, "_process_validation_results"),
            patch.object(updater, "_retry_failed_moves"),
            patch.object(updater, "_update_controller_status"),
            patch.object(updater, "_recheck_pending_completion") as mock_recheck,
        ):
            updater.update()
            mock_recheck.assert_not_called()
            updater.update()
            updater.update()

        mock_recheck.assert_called_once_with(pc)

    def test_update_rechecks_only_on_the_cycle_the_first_active_scan_lands(self):
        updater, pc, _, _ = self._make(ModelFile.State.DEFAULT, active_scan_received=False)

        def first_scan_lands(_pc, *_args):
            _pc.active_scan_received = True

        with (
            patch.object(updater, "_update_pair_model_state", side_effect=first_scan_lands),
            patch.object(updater, "_build_aggregate_model", return_value=None),
            patch.object(updater, "_process_extraction_completions"),
            patch.object(updater, "_prune_stale_persist"),
            patch.object(updater, "_process_extraction_failures"),
            patch.object(updater, "_process_validation_results"),
            patch.object(updater, "_retry_failed_moves"),
            patch.object(updater, "_update_controller_status"),
            patch.object(updater, "_recheck_pending_completion") as mock_recheck,
        ):
            updater.update()
            updater.update()

        mock_recheck.assert_called_once_with(pc)

    def test_recheck_keeps_a_staged_row_the_aggregate_model_left_out(self):
        """Two pairs share a local_path and both have "Show". Before pair B's
        remote listing, B's staged row is local-only, and the aggregate model
        keeps pair A's row instead. The re-check must still see B's row."""
        builder_a = ModelBuilder(pair_id="a")
        builder_a.set_remote_files([SystemFile("Show", 10, True)])
        builder_b = ModelBuilder(pair_id="b")
        builder_b.set_active_files([SystemFile("Show", 4, True)])
        pc_a, pc_b = MagicMock(), MagicMock()
        for pc, pair_id, builder in ((pc_a, "a", builder_a), (pc_b, "b", builder_b)):
            pc.pair_id = pair_id
            pc.local_path = "/shared"
            pc.model_builder = builder
            pc.active_scan_received = True
        pc_b.remote_scan_received = False
        pc_b.pending_completion = {"Show"}
        context = MagicMock()
        context.config.controller.use_staging = True
        context.config.controller.staging_path = "/staging"
        updater = ModelUpdater(
            pair_contexts=[pc_a, pc_b],
            persist=MagicMock(),
            pipeline=MagicMock(),
            registry=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            context=context,
            password=None,
            logger=MagicMock(),
        )
        aggregate = updater._build_aggregate_model()
        self.assertRaises(ModelError, aggregate.get_file, "Show", "b")
        updater._registry = ModelRegistry(aggregate)

        updater._recheck_pending_completion(pc_b)

        self.assertEqual({"Show"}, pc_b.pending_completion)


class TestRestoredDownloadIsMoved(unittest.TestCase):
    """A download a previous session left in staging, from the name seeded at
    startup to its move: real ModelBuilder, ModelRegistry and persist, with
    update() driven one cycle per scan result (#826)."""

    def setUp(self):
        self.pc = MagicMock()
        self.pc.pair_id = "pair-1"
        self.pc.local_path = "/downloads"
        self.pc.model_builder = ModelBuilder(pair_id="pair-1")
        self.pc.pending_completion = {"Show"}  # seeded from the staging dir
        self.pc.active_scan_received = False
        self.pc.remote_scan_received = False
        self.pc.local_scan_received = False
        self.pc.latest_remote_scan = None
        self.pc.latest_local_scan = None
        self.pc.active_downloading_file_names = []
        self.pc.active_extracting_file_names = []
        self.pc.prev_downloading_file_names = set()
        self.pc.lftp.status.return_value = []
        for process in (self.pc.active_scan_process, self.pc.remote_scan_process, self.pc.local_scan_process):
            process.pop_latest_result.return_value = None

        persist = ControllerPersist()
        # Every top-level job is persisted when it ends, finished or stopped
        persist.downloaded_file_names.add(persist_key("pair-1", "Show"))

        self.pipeline = MagicMock()
        self.pipeline.moved_file_keys = set()
        self.pipeline.pending_validation_keys = set()
        self.pipeline.find_overlapping_move.return_value = None
        self.pipeline.local_delete_overlaps.return_value = False
        self.pipeline.would_overwrite_with_partial.return_value = False
        self.pipeline.get_pair_context_for_file.return_value = self.pc

        context = MagicMock()
        context.status = Status()
        context.args.umask = None
        context.config.controller.use_staging = True
        context.config.controller.staging_path = "/staging"
        context.config.validate.enabled = False
        context.config.autoqueue.auto_extract = False
        context.config.autoqueue.auto_delete_remote = False
        context.config.general.exclude_patterns = ""

        extract_process, validate_process = MagicMock(), MagicMock()
        for process in (extract_process, validate_process):
            process.worker.pop_latest_statuses.return_value = None
            process.pop_completed.return_value = []
            process.pop_failed.return_value = []

        self.updater = ModelUpdater(
            pair_contexts=[self.pc],
            persist=persist,
            pipeline=self.pipeline,
            registry=ModelRegistry(Model()),
            extract_process=extract_process,
            validate_process=validate_process,
            context=context,
            password=None,
            logger=MagicMock(),
        )
        self.updater.sync_persist_to_all_builders()

    def _cycle(self, scan_process, files):
        scan_process.pop_latest_result.return_value = ScannerResult(timestamp=datetime.now(), files=files)
        self.updater.update()
        scan_process.pop_latest_result.return_value = None

    def _state(self):
        return self.updater._registry.get_file("Show", pair_id="pair-1").state

    def test_finished_download_is_moved_once_the_remote_listing_is_in(self):
        self._cycle(self.pc.active_scan_process, [SystemFile("Show", 30, False)])
        self.assertEqual(ModelFile.State.DEFAULT, self._state())
        self.pipeline.spawn_move_process.assert_not_called()

        self._cycle(self.pc.remote_scan_process, [SystemFile("Show", 30, False)])
        self.assertEqual(ModelFile.State.DOWNLOADED, self._state())
        self.pipeline.spawn_move_process.assert_called_once_with("Show", self.pc)

        self.updater.update()
        self.pipeline.spawn_move_process.assert_called_once()

    def test_finished_download_is_moved_when_the_remote_listing_comes_first(self):
        self._cycle(self.pc.remote_scan_process, [SystemFile("Show", 30, False)])
        self.pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Show"}, self.pc.pending_completion)

        self._cycle(self.pc.active_scan_process, [SystemFile("Show", 30, False)])
        self.assertEqual(ModelFile.State.DOWNLOADED, self._state())
        self.pipeline.spawn_move_process.assert_called_once_with("Show", self.pc)

    def test_stopped_partial_stays_in_staging(self):
        self._cycle(self.pc.active_scan_process, [SystemFile("Show", 10, False)])
        self._cycle(self.pc.remote_scan_process, [SystemFile("Show", 30, False)])

        self.assertEqual(ModelFile.State.DEFAULT, self._state())
        self.pipeline.spawn_move_process.assert_not_called()
        self.assertEqual({"Show"}, self.pc.pending_completion)

    def test_stray_file_in_staging_is_dropped_once_the_remote_listing_is_in(self):
        self.updater._persist.downloaded_file_names.clear()
        self.updater.sync_persist_to_all_builders()
        self._cycle(self.pc.active_scan_process, [SystemFile("Show", 10, False)])
        self.assertEqual({"Show"}, self.pc.pending_completion)

        self._cycle(self.pc.remote_scan_process, [])

        self.assertEqual(set(), self.pc.pending_completion)
        self.pipeline.spawn_move_process.assert_not_called()

    def test_stopped_partial_holding_a_nested_download_shows_its_sizes_and_only_the_nested_one_moves(self):
        def show(g_size):
            show = SystemFile("Show", 10 + g_size, True)
            show.add_child(SystemFile("f.bin", 10, False))
            show.add_child(SystemFile("g.bin", g_size, False))
            return show

        self.pc.staged_nested = {"Show/f.bin"}
        self.pc.pending_nested_moves = {"Show/f.bin"}
        self.pc.remote_scan_in_model = False
        self._cycle(self.pc.active_scan_process, [show(5), SystemFile("Show/f.bin", 10, False)])
        self._cycle(self.pc.remote_scan_process, [show(20)])
        self.pipeline.spawn_move_process.assert_not_called()
        self._cycle(self.pc.local_scan_process, [])  # shows that local_path is there (#916)

        row = self.updater._registry.get_file("Show", pair_id="pair-1")
        self.assertEqual(ModelFile.State.DEFAULT, row.state)
        self.assertEqual({"f.bin": 10, "g.bin": 5}, {c.name: c.local_size for c in row.get_children()})
        self.pipeline.spawn_move_process.assert_called_once_with("Show/f.bin", self.pc)
        self.assertEqual({"Show"}, self.pc.pending_completion)


class TestMovesWaitForLocalDeletes(unittest.TestCase):
    """A staging move must not start while a Delete Local or Cleanup Local runs
    on an overlapping name, and must start once that is done. Real pipeline,
    updater, persist and staging dir; only the child processes are fakes."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        for name in ("MoveProcess", "DeleteLocalProcess", "CleanupLocalProcess", "DeleteRemoteProcess"):
            patcher = patch(f"controller.command_pipeline.{name}")
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.pc = self._pair("pair-1")
        self.other_pc = self._pair("pair-2")
        for pc in (self.pc, self.other_pc):
            os.makedirs(os.path.join(pc.effective_local_path, "Show", "Sub"))

        context = MagicMock()
        context.args.umask = None
        context.config.validate.enabled = False
        context.config.controller.use_staging = True
        context.config.controller.staging_path = os.path.join(self.root, "staging")
        context.config.autoqueue.auto_extract = False
        self.persist = ControllerPersist()
        self.registry = MagicMock()
        self.pipeline = CommandPipeline(
            pair_contexts=[self.pc, self.other_pc],
            registry=self.registry,
            persist=self.persist,
            context=context,
            password=None,
            mp_logger=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            logger=MagicMock(),
            sync_persist_callback=MagicMock(),
        )
        self.updater = ModelUpdater(
            pair_contexts=[self.pc, self.other_pc],
            persist=self.persist,
            pipeline=self.pipeline,
            registry=self.registry,
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            context=context,
            password=None,
            logger=MagicMock(),
            persist_sync=MagicMock(),
        )

    def _pair(self, pair_id):
        pc = MagicMock()
        pc.pair_id = pair_id
        pc.local_path = os.path.join(self.root, "local", pair_id)
        pc.effective_local_path = os.path.join(self.root, "staging", pair_id)
        pc.pending_completion = {"Show"}
        pc.held_moves = set()
        pc.pending_nested_moves = set()
        pc.staged_nested = set()
        pc.lftp_job_names = set()
        pc.remote_scan_in_model = True
        pc.latest_remote_scan = None
        return pc

    def _show(self, state=ModelFile.State.DOWNLOADED):
        """The model's row for Show, with a local-only child for cleanup to act on."""
        file = ModelFile("Show", True, pair_id="pair-1")
        file.state = state
        file.local_size = file.remote_size = 30
        stray = ModelFile("stray.txt", False)
        stray.local_size = 5
        file.add_child(stray)
        self.registry.get_file.return_value = file
        return file

    def _run_command(self, action, name="Show", pc=None):
        """Dispatch a command whose process then stays running until _finish_commands."""
        command = Command(action, name, pair_id=(pc or self.pc).pair_id)
        failures = []
        started = self.pipeline._dispatch_command(
            command, self._show(), pc or self.pc, [], lambda _command, message: failures.append(message)
        )
        self.assertEqual((True, []), (started, failures))

    def _finish_commands(self):
        for wrapper in self.pipeline.active_command_processes:
            wrapper.process.is_alive.return_value = False
        self.pipeline.cleanup()

    def _root_spawn_sites(self):
        """(name, state the row has by the next cycle, call) of every site that moves a root."""
        S = ModelFile.State
        result = SimpleNamespace(name="Show", pair_id="pair-1")
        u = self.updater

        def validation_ends():
            self.pipeline.spawn_deferred_move("pair-1", "Show")

        return [
            ("downloaded", S.DOWNLOADED, lambda: u._start_post_download(self._show(), self.pc)),
            ("extracted", S.EXTRACTED, lambda: u._process_extraction_completions([result])),
            ("validated", S.VALIDATED, validation_ends),
            ("corrupt", S.CORRUPT, validation_ends),
            ("validation error", S.DOWNLOADED, validation_ends),
            ("validation error, not extracted", S.EXTRACT_FAILED, validation_ends),
            ("restored", S.VALIDATED, lambda: u._handle_pending_completion(self._show(S.VALIDATED), self.pc)),
        ]

    def _reset(self):
        self.MoveProcess.reset_mock()
        self.pipeline.moved_file_keys.clear()
        self.pipeline.active_move_processes.clear()
        self.pc.pending_completion = {"Show"}

    def test_root_move_waits_for_a_local_delete_or_cleanup_then_starts(self):
        for action, target in (
            (Command.Action.DELETE_LOCAL, "Show"),
            (Command.Action.DELETE_LOCAL, "Show/Sub"),
            (Command.Action.CLEANUP_LOCAL, "Show"),
        ):
            for site, state, spawn in self._root_spawn_sites():
                with self.subTest(action=action, target=target, site=site):
                    self._reset()
                    self._run_command(action, target)

                    spawn()
                    self.updater._resume_held_moves()
                    self.MoveProcess.assert_not_called()

                    self._finish_commands()
                    self._show(state)
                    self.updater._resume_held_moves()
                    self.MoveProcess.assert_called_once()
                    self.assertEqual("Show", self.MoveProcess.call_args.kwargs["file_name"])
                    self.assertEqual(set(), self.pc.held_moves)
                    self.assertEqual(set(), self.pc.pending_completion)

    def test_held_root_stays_in_the_active_scan(self):
        """Dropped from pending_completion it would vanish from the model while in staging."""
        self._run_command(Command.Action.CLEANUP_LOCAL)

        self.updater._handle_pending_completion(self._show(ModelFile.State.EXTRACTED), self.pc)

        self.MoveProcess.assert_not_called()
        self.assertEqual({"Show"}, self.pc.pending_completion)

    def test_nested_move_waits_for_a_local_delete_or_cleanup_then_starts(self):
        for action, target in (
            (Command.Action.DELETE_LOCAL, "Show/Sub"),
            (Command.Action.DELETE_LOCAL, "Show/Sub/other.bin"),
            (Command.Action.CLEANUP_LOCAL, "Show"),
        ):
            with (
                self.subTest(action=action, target=target),
                patch.object(self.pipeline, "staged_nested_complete", return_value=True),
            ):
                self._reset()
                self.pc.pending_nested_moves = {"Show/Sub"}
                self._run_command(action, target)

                self.updater._spawn_nested_moves(self.pc)
                self.MoveProcess.assert_not_called()
                self.assertEqual({"Show/Sub"}, self.pc.pending_nested_moves)

                self._finish_commands()
                self.updater._spawn_nested_moves(self.pc)
                self.MoveProcess.assert_called_once()
                self.assertEqual(set(), self.pc.pending_nested_moves)

    def test_failed_move_retry_waits_for_a_local_delete_without_using_its_budget(self):
        for name in ("Show", "Show/Sub"):
            with self.subTest(name=name):
                self._reset()
                key = persist_key("pair-1", name)
                self.persist.move_failed_file_names.add(key)
                self._run_command(Command.Action.DELETE_LOCAL, "Show/Sub")

                self.updater._retry_failed_moves()
                self.MoveProcess.assert_not_called()
                self.assertIn(key, self.persist.move_failed_file_names)
                self.assertEqual({}, self.updater._move_retry_counts)

                self._finish_commands()
                self.updater._retry_failed_moves()
                self.MoveProcess.assert_called_once()
                self.persist.move_failed_file_names.discard(key)
                self.updater._move_retry_counts.clear()

    def test_move_not_held_by_a_remote_delete_or_another_pairs_local_delete(self):
        for action, pc in ((Command.Action.DELETE_REMOTE, self.pc), (Command.Action.DELETE_LOCAL, self.other_pc)):
            with (
                self.subTest(action=action),
                patch.object(self.pipeline, "staged_nested_complete", return_value=True),
            ):
                self._reset()
                self._run_command(action, "Show", pc)

                self.updater._start_post_download(self._show(), self.pc)
                self.MoveProcess.assert_called_once()

                self._reset()
                self.pc.pending_nested_moves = {"Show/Sub"}
                self.updater._spawn_nested_moves(self.pc)
                self.MoveProcess.assert_called_once()
                self._finish_commands()

    def test_item_deleted_while_its_move_was_held_is_not_a_failed_move(self):
        """Root, nested and already-failed names: nothing is left to move, so
        each is forgotten rather than moved, failed and retried."""
        self.pc.pending_nested_moves = {"Show/Sub"}
        self._run_command(Command.Action.DELETE_LOCAL)
        self.persist.move_failed_file_names.add(persist_key("pair-1", "Show/Sub"))
        with patch.object(self.pipeline, "staged_nested_complete", return_value=True):
            self.updater._start_post_download(self._show(), self.pc)
            self.updater._spawn_nested_moves(self.pc)
            self.assertEqual({"Show/Sub"}, self.pc.pending_nested_moves)

            shutil.rmtree(os.path.join(self.pc.effective_local_path, "Show"))
            self._finish_commands()
            self._show()  # the model hasn't seen the delete yet
            self.updater._spawn_nested_moves(self.pc)
            self.updater._retry_failed_moves()
            self.updater._resume_held_moves()

        self.MoveProcess.assert_not_called()
        self.assertEqual(set(), self.persist.move_failed_file_names)
        self.assertEqual(set(), self.pc.pending_nested_moves)
        self.assertEqual(set(), self.pc.held_moves)


def _bare_updater(pc, context, persist=None, pipeline=None, registry=None):
    return ModelUpdater(
        pair_contexts=[pc],
        persist=persist or MagicMock(),
        pipeline=pipeline or MagicMock(),
        registry=registry or MagicMock(),
        extract_process=MagicMock(),
        validate_process=MagicMock(),
        context=context,
        password=None,
        logger=MagicMock(),
    )


class TestNestedCompletionUmask(unittest.TestCase):
    """A nested download's completion never shows up as a top-level DOWNLOADED
    diff unless its whole root finishes, so its UMASK modes are applied when
    its lftp job ends."""

    def _run(self, umask, finished, use_staging=False):
        pc = MagicMock()
        pc.pair_id = "pair-1"
        pc.local_path = "/downloads"
        pc.prev_downloading_file_names = set(finished)
        pc.pending_completion = set()
        context = MagicMock()
        context.args.umask = umask
        context.config.controller.use_staging = use_staging
        context.config.controller.staging_path = "/staging" if use_staging else None

        def run_inline(**kwargs):
            fake = MagicMock()
            fake.start.side_effect = lambda: kwargs["target"](*kwargs.get("args", ()))
            return fake

        with (
            patch("controller.model_updater.apply_umask_modes") as apply,
            patch("controller.model_updater.threading.Thread", side_effect=run_inline),
        ):
            _bare_updater(pc, context)._detect_lftp_completions(pc, [])
        return apply

    def test_applies_modes_to_a_finished_nested_download(self):
        apply = self._run(0o000, {"Top/leaf.rar"})
        apply.assert_called_once()
        self.assertEqual(("/downloads/Top/leaf.rar", 0o000), apply.call_args[0][:2])

    def test_top_level_completion_is_left_to_the_downloaded_diff(self):
        self._run(0o000, {"Top"}).assert_not_called()

    def test_skips_when_umask_is_unset_or_staging_is_on(self):
        self._run(None, {"Top/leaf.rar"}).assert_not_called()
        self._run(0o000, {"Top/leaf.rar"}, use_staging=True).assert_not_called()


class TestPruneAbsentPersistWaitsForActiveScan(unittest.TestCase):
    """After a restart the active scan is the only source for a download left
    in staging whose remote copy is gone. Pruning its persist record before
    that scan would leave the download unmoved."""

    def _prune(self, active_scan_received):
        pc = MagicMock()
        pc.pair_id = "pair-1"
        pc.remote_scan_received = True
        pc.local_scan_received = True
        pc.active_scan_received = active_scan_received
        persist = MagicMock()
        persist.downloaded_file_names = {persist_key("pair-1", "Show.S01")}
        persist.all_sets.return_value = {"downloaded": persist.downloaded_file_names}
        pipeline = MagicMock()
        pipeline.moved_file_keys = set()
        registry = MagicMock()
        registry.get_all_files.return_value = []
        _bare_updater(pc, MagicMock(), persist, pipeline, registry)._prune_absent_persist_entries()
        return persist.downloaded_file_names

    def test_keeps_records_until_the_first_active_scan(self):
        self.assertEqual(1, len(self._prune(active_scan_received=False)))

    def test_prunes_absent_records_once_every_scan_is_in(self):
        self.assertEqual(set(), self._prune(active_scan_received=True))
