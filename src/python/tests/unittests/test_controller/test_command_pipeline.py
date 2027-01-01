# Copyright 2017, Inderpreet Singh, All rights reserved.

import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pexpect

from controller.command_pipeline import CommandPipeline, _find_local_only_paths
from controller.commands import MAX_CONCURRENT_COMMAND_PROCESSES, Command
from controller.exclude_patterns import filter_excluded_files
from controller.model_builder import ModelBuilder
from controller.model_registry import ModelRegistry
from controller.persist_keys import persist_key
from lftp import LftpError
from model import Model, ModelError, ModelFile
from system import SystemFile, SystemScanner
from tests.unittests.test_lftp.test_lftp_spawn import make_lftp


class TestCommandPipelineHelpers(unittest.TestCase):
    def _make_pipeline(self, pair_contexts=None):
        """Create a CommandPipeline with mocked collaborators."""
        if pair_contexts is None:
            pair_contexts = []
        registry = MagicMock()
        persist = MagicMock()
        context = MagicMock()
        password = None
        mp_logger = MagicMock()
        extract_process = MagicMock()
        validate_process = MagicMock()
        logger = MagicMock()
        sync_persist_callback = MagicMock()

        pipeline = CommandPipeline(
            pair_contexts=pair_contexts,
            registry=registry,
            persist=persist,
            context=context,
            password=password,
            mp_logger=mp_logger,
            extract_process=extract_process,
            validate_process=validate_process,
            logger=logger,
            sync_persist_callback=sync_persist_callback,
        )
        return pipeline

    def _make_pair_context(self, pair_id):
        """Create a simple mock PairContext with the given pair_id."""
        pc = MagicMock()
        pc.pair_id = pair_id
        return pc

    # --- find_pair_by_id ---

    def test_find_pair_by_id_none_returns_first_pair(self):
        pc1 = self._make_pair_context(None)
        pc2 = self._make_pair_context("second")
        pipeline = self._make_pipeline([pc1, pc2])

        result = pipeline.find_pair_by_id(None)
        self.assertIs(pc1, result)

    def test_find_pair_by_id_matching_id(self):
        pc1 = self._make_pair_context(None)
        pc2 = self._make_pair_context("abc")
        pipeline = self._make_pipeline([pc1, pc2])

        result = pipeline.find_pair_by_id("abc")
        self.assertIs(pc2, result)

    def test_find_pair_by_id_nonexistent_returns_none(self):
        pc1 = self._make_pair_context(None)
        pipeline = self._make_pipeline([pc1])

        result = pipeline.find_pair_by_id("nonexistent")
        self.assertIsNone(result)

    def test_find_pair_by_id_none_empty_list_returns_none(self):
        pipeline = self._make_pipeline([])

        result = pipeline.find_pair_by_id(None)
        self.assertIsNone(result)

    # --- get_pair_context_for_file ---

    def test_get_pair_context_for_file_matching(self):
        pc1 = self._make_pair_context(None)
        pc2 = self._make_pair_context("abc")
        pipeline = self._make_pipeline([pc1, pc2])

        file = ModelFile("test.txt", False, pair_id="abc")
        result = pipeline.get_pair_context_for_file(file)
        self.assertIs(pc2, result)

    def test_get_pair_context_for_file_no_match(self):
        pc1 = self._make_pair_context("xyz")
        pipeline = self._make_pipeline([pc1])

        file = ModelFile("test.txt", False, pair_id="abc")
        result = pipeline.get_pair_context_for_file(file)
        self.assertIsNone(result)

    # --- _pair_staging_dir ---

    def test_pair_staging_dir_staging_disabled(self):
        pc = self._make_pair_context(None)
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = False
        pipeline._context.config.controller.staging_path = None

        result = pipeline._pair_staging_dir(pc)
        self.assertIsNone(result)

    def test_pair_staging_dir_no_pair_id(self):
        pc = self._make_pair_context(None)
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"

        result = pipeline._pair_staging_dir(pc)
        self.assertEqual("/tmp/staging", result)

    def test_pair_staging_dir_with_pair_id(self):
        pc = self._make_pair_context("abc-123")
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"

        result = pipeline._pair_staging_dir(pc)
        self.assertEqual(os.path.join("/tmp/staging", "abc-123"), result)

    # --- queue ---

    def test_queue_puts_command_on_queue(self):
        pipeline = self._make_pipeline([])
        command = MagicMock()

        pipeline.queue(command)

        self.assertFalse(pipeline.command_queue.empty())
        self.assertIs(command, pipeline.command_queue.get())

    # --- cleanup: move process failure handling (#510) ---

    def _make_move_process(self, pair_id, file_name, *, failed_results=None):
        """Create a fake finished MoveProcess for cleanup tests."""
        move_process = MagicMock()
        move_process.is_alive.return_value = False
        move_process.pair_id = pair_id
        move_process.file_name = file_name
        move_process.name = "MoveProcess"
        # No raised exception by default
        move_process.propagate_exception.return_value = None
        move_process.pop_failed.return_value = failed_results or []
        return move_process

    def test_cleanup_discards_key_when_move_reports_failure(self):
        """A move that reports a failure via pop_failed must discard its moved key
        and force a rescan so the move is retried."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])

        move_key = persist_key("pair-1", "file.txt")
        pipeline.moved_file_keys.add(move_key)

        failure = MagicMock()
        failure.name = "file.txt"
        failure.error_message = "source does not exist"
        move_process = self._make_move_process("pair-1", "file.txt", failed_results=[failure])
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        # Key discarded -> next force_scan re-spawns the move (retry)
        self.assertNotIn(move_key, pipeline.moved_file_keys)
        pc.local_scan_process.force_scan.assert_called_once()
        # Finished process removed from the active list
        self.assertEqual([], pipeline.active_move_processes)

    def test_cleanup_keeps_key_when_move_succeeds(self):
        """A move that reports no failure must keep its moved key (no retry)."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])

        move_key = persist_key("pair-1", "file.txt")
        pipeline.moved_file_keys.add(move_key)

        move_process = self._make_move_process("pair-1", "file.txt", failed_results=[])
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        # Successful move keeps the key so it isn't re-spawned
        self.assertIn(move_key, pipeline.moved_file_keys)
        # A rescan still happens to pick up the moved file
        pc.local_scan_process.force_scan.assert_called_once()
        self.assertEqual([], pipeline.active_move_processes)

    def test_cleanup_surfaces_move_failure_as_persist_state(self):
        """A failed move must add its key to move_failed_file_names and sync so the
        file renders as MOVE_FAILED instead of silently DOWNLOADED (#536)."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])
        pipeline._persist.move_failed_file_names = set()

        move_key = persist_key("pair-1", "file.txt")
        pipeline.moved_file_keys.add(move_key)

        failure = MagicMock()
        failure.name = "file.txt"
        failure.error_message = "size verification failed"
        move_process = self._make_move_process("pair-1", "file.txt", failed_results=[failure])
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        # Key discarded (so a retry can re-spawn) AND surfaced as failed state
        self.assertNotIn(move_key, pipeline.moved_file_keys)
        self.assertIn(move_key, pipeline._persist.move_failed_file_names)
        pipeline.sync_persist_callback.assert_called()

    def test_cleanup_clears_move_failed_state_on_success(self):
        """A move that succeeds after a prior failure must clear move_failed_file_names
        for that key so the file proceeds normally (#536)."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])

        move_key = persist_key("pair-1", "file.txt")
        pipeline._persist.move_failed_file_names = {move_key}
        pipeline.moved_file_keys.add(move_key)

        move_process = self._make_move_process("pair-1", "file.txt", failed_results=[])
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        self.assertNotIn(move_key, pipeline._persist.move_failed_file_names)
        pipeline.sync_persist_callback.assert_called()
        # Successful move keeps its moved key (no retry)
        self.assertIn(move_key, pipeline.moved_file_keys)

    def test_cleanup_discards_key_when_move_raises(self):
        """A move that raises (propagate_exception) must also discard its key."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])

        move_key = persist_key("pair-1", "file.txt")
        pipeline.moved_file_keys.add(move_key)

        move_process = self._make_move_process("pair-1", "file.txt")
        move_process.propagate_exception.side_effect = RuntimeError("boom")
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        self.assertNotIn(move_key, pipeline.moved_file_keys)
        pc.local_scan_process.force_scan.assert_called_once()

    def test_cleanup_keeps_alive_move_process(self):
        """A still-running move process must remain in the active list untouched."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])

        move_process = MagicMock()
        move_process.is_alive.return_value = True
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        self.assertIn(move_process, pipeline.active_move_processes)
        move_process.pop_failed.assert_not_called()
        # An alive process must not be joined/closed (#537 review).
        move_process.join.assert_not_called()
        move_process.close_queues.assert_not_called()

    def test_cleanup_reaps_finished_move_process(self):
        """A finished move is joined and its queues closed in cleanup() so its FDs
        are released immediately — it's dropped from the active list, so
        Controller.exit() never sees it to reap later (#537 review)."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])
        move_process = self._make_move_process("pair-1", "file.txt", failed_results=[])
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        move_process.join.assert_called_once()
        move_process.close_queues.assert_called_once()
        self.assertEqual([], pipeline.active_move_processes)

    def test_finalize_rescans_only_owning_pair(self):
        """A move only changes the owning pair's local_path, so only that pair is
        rescanned, not every pair (#537 review)."""
        owner = self._make_pair_context("pair-1")
        other = self._make_pair_context("pair-2")
        pipeline = self._make_pipeline([owner, other])
        move_process = self._make_move_process("pair-1", "file.txt", failed_results=[])
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        owner.local_scan_process.force_scan.assert_called_once()
        other.local_scan_process.force_scan.assert_not_called()

    def test_finalize_sweeps_staged_nested_for_owner_pair(self):
        """Finishing a move must sweep the owner's staged_nested so entries the
        move carried along (or left behind) are reconciled."""
        owner = self._make_pair_context("pair-1")
        other = self._make_pair_context("pair-2")
        pipeline = self._make_pipeline([owner, other])
        move_process = self._make_move_process("pair-1", "Top", failed_results=[])
        pipeline.active_move_processes.append(move_process)

        with patch.object(pipeline, "sweep_staged_nested") as mock_sweep:
            pipeline.cleanup()

        mock_sweep.assert_called_once_with(owner)

    def test_finalize_rescans_all_pairs_when_owner_not_found(self):
        """If the move's pair_id matches no context, fall back to rescanning all."""
        pc1 = self._make_pair_context("pair-1")
        pc2 = self._make_pair_context("pair-2")
        pipeline = self._make_pipeline([pc1, pc2])
        move_process = self._make_move_process("ghost-pair", "file.txt", failed_results=[])
        pipeline.active_move_processes.append(move_process)

        pipeline.cleanup()

        pc1.local_scan_process.force_scan.assert_called_once()
        pc2.local_scan_process.force_scan.assert_called_once()

    @patch("controller.command_pipeline.os.path.exists", return_value=True)
    @patch("controller.command_pipeline.MoveProcess")
    def test_spawn_move_process_start_failure_leaves_no_stale_state(self, mock_move_cls, _mock_exists):
        """If MoveProcess.start() raises, no stale move_key (which would block all
        retries) or never-started process (which cleanup() would join() and raise
        on) is published (#537 review)."""
        pc = self._make_pair_context("pair-1")
        pc.pair_id = "pair-1"
        pc.local_path = "/local/pair-1"
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"
        mock_move_cls.return_value.start.side_effect = OSError("cannot fork")

        with self.assertRaises(OSError):
            pipeline.spawn_move_process("file.txt", pc)

        self.assertNotIn(persist_key("pair-1", "file.txt"), pipeline.moved_file_keys)
        self.assertEqual([], pipeline.active_move_processes)

    @patch("controller.command_pipeline.os.path.exists", return_value=True)
    @patch("controller.command_pipeline.MoveProcess")
    def test_spawn_move_process_leaves_unfinished_staged_nested_in_staging(self, mock_move_cls, _mock_exists):
        """A move carries the complete nested downloads under it and tells
        MoveProcess which unfinished ones to leave behind."""
        pc = self._make_pair_context("pair-1")
        pc.local_path = "/local/pair-1"
        pc.staged_nested = {"Top/Sub/big.bin", "Top/done.bin", "TopX/other.bin"}
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"

        with patch.object(pipeline, "staged_nested_complete", side_effect=lambda name, _pc: name == "Top/done.bin"):
            pipeline.spawn_move_process("Top", pc)

        self.assertEqual(["Sub/big.bin"], mock_move_cls.call_args.kwargs["leave_in_staging"])

    def _finish_nested_move_in_real_staging(self, pending_nested_moves, *, failed_results=None):
        """Finish a 'Top/Sub/a.bin' move whose staging dir it emptied; return that dir."""
        staging_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, staging_root, True)
        sub_dir = os.path.join(staging_root, "pair-1", "Top", "Sub")
        os.makedirs(sub_dir)
        pc = self._make_pair_context("pair-1")
        pc.pending_nested_moves = pending_nested_moves
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = staging_root
        move_process = self._make_move_process("pair-1", "Top/Sub/a.bin", failed_results=failed_results)
        pipeline.active_move_processes.append(move_process)

        with patch.object(pipeline, "sweep_staged_nested"):
            pipeline.cleanup()
        return sub_dir

    def test_finalize_prunes_staging_dirs_a_nested_move_emptied(self):
        sub_dir = self._finish_nested_move_in_real_staging(set())

        self.assertFalse(os.path.exists(os.path.dirname(sub_dir)))

    def test_finalize_keeps_dir_of_a_sibling_queued_during_the_move(self):
        """A sibling queued while the move ran (after it was spawned) still needs
        its staging dir, which pget won't recreate."""
        sub_dir = self._finish_nested_move_in_real_staging({"Top/Sub/b.bin"})

        self.assertTrue(os.path.isdir(sub_dir))

    def test_finalize_does_not_prune_after_a_failed_move(self):
        failure = MagicMock()
        failure.name = "Top/Sub/a.bin"
        failure.error_message = "source does not exist"
        sub_dir = self._finish_nested_move_in_real_staging(set(), failed_results=[failure])

        self.assertTrue(os.path.isdir(sub_dir))

    # --- sweep_staged_nested ---

    def testsweep_staged_nested_drops_entries_no_longer_in_staging(self):
        pc = self._make_pair_context("pair-1")
        pc.pair_id = "pair-1"
        pc.staged_nested = {"Top/kept.bin", "Top/gone.bin"}
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"
        kept_path = os.path.join("/tmp/staging", "pair-1", "Top/kept.bin")

        with patch("controller.command_pipeline.os.path.exists", side_effect=lambda p: p == kept_path):
            pipeline.sweep_staged_nested(pc)

        self.assertEqual({"Top/kept.bin"}, pc.staged_nested)

    def testsweep_staged_nested_keeps_entries_only_in_staging_as_temp_files(self):
        """With lftp temp files on, an unfinished nested file is '<name>.lftp'."""
        pc = self._make_pair_context("pair-1")
        pc.pair_id = "pair-1"
        pc.staged_nested = {"Top/partial.bin"}
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"
        temp_path = os.path.join("/tmp/staging", "pair-1", "Top/partial.bin.lftp")

        with patch("controller.command_pipeline.os.path.exists", side_effect=lambda p: p == temp_path):
            pipeline.sweep_staged_nested(pc)

        self.assertEqual({"Top/partial.bin"}, pc.staged_nested)

    def testsweep_staged_nested_clears_all_when_staging_disabled(self):
        pc = self._make_pair_context("pair-1")
        pc.pair_id = "pair-1"
        pc.staged_nested = {"Top/a.bin", "Top/b.bin"}
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = False
        pipeline._context.config.controller.staging_path = None

        pipeline.sweep_staged_nested(pc)

        self.assertEqual(set(), pc.staged_nested)

    def testsweep_staged_nested_drops_persisted_keys_too(self):
        pc = self._make_pair_context("pair-1")
        pc.staged_nested = {"Top/kept.bin", "Top/gone.bin"}
        pipeline = self._make_pipeline([pc])
        pipeline._persist.staged_nested_file_names = {
            persist_key("pair-1", "Top/kept.bin"),
            persist_key("pair-1", "Top/gone.bin"),
        }
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"
        kept_path = os.path.join("/tmp/staging", "pair-1", "Top/kept.bin")

        with patch("controller.command_pipeline.os.path.exists", side_effect=lambda p: p == kept_path):
            pipeline.sweep_staged_nested(pc)

        self.assertEqual({persist_key("pair-1", "Top/kept.bin")}, pipeline._persist.staged_nested_file_names)

    def testsweep_staged_nested_keeps_a_pending_download_with_nothing_in_staging_yet(self):
        """A queued nested job has no file in staging until lftp starts it."""
        pc = self._make_pair_context("pair-1")
        pc.staged_nested = {"Top/queued.bin"}
        pc.pending_nested_moves = {"Top/queued.bin"}
        pipeline = self._make_pipeline([pc])
        pipeline._persist.staged_nested_file_names = {persist_key("pair-1", "Top/queued.bin")}
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"

        with patch("controller.command_pipeline.os.path.exists", return_value=False):
            pipeline.sweep_staged_nested(pc)

        self.assertEqual({"Top/queued.bin"}, pc.staged_nested)
        self.assertEqual({persist_key("pair-1", "Top/queued.bin")}, pipeline._persist.staged_nested_file_names)


class TestStagedNestedComplete(unittest.TestCase):
    """Whether a nested download in staging is complete is read off the model,
    built here from a real scan of a staging dir."""

    def _complete(self, name, remote_top, staged, *, exclude_patterns="", local_files=(), scanned=True):
        """staged_nested_complete(name) with `staged` ({path: content}) in the
        staging dir and `remote_top` as the remote listing."""
        staging = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, staging, True)
        for rel, content in staged.items():
            os.makedirs(os.path.dirname(os.path.join(staging, rel)), exist_ok=True)
            with open(os.path.join(staging, rel), "w") as f:
                f.write(content)
        builder = ModelBuilder(pair_id="pair-1")
        builder.set_remote_files(filter_excluded_files([remote_top], exclude_patterns))
        builder.set_local_files(list(local_files))
        if scanned:
            builder.set_active_files([SystemScanner(staging).scan_single(name)])
        registry = ModelRegistry(Model())
        registry.apply_diff(builder.build_model())
        pc = MagicMock()
        pc.pair_id = "pair-1"
        pc.model_builder = builder
        pipeline = CommandPipeline(
            pair_contexts=[pc],
            registry=registry,
            persist=MagicMock(),
            context=MagicMock(),
            password=None,
            mp_logger=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            logger=MagicMock(),
            sync_persist_callback=MagicMock(),
        )
        return pipeline.staged_nested_complete(name, pc)

    @staticmethod
    def _tree(name, *children):
        """A remote dir holding `children`, sized as their sum."""
        top = SystemFile(name, sum(c.size for c in children), True)
        for child in children:
            top.add_child(child)
        return top

    def test_full_size_file_is_complete(self):
        remote = self._tree("Top", SystemFile("f.mkv", 10))
        self.assertTrue(self._complete("Top/f.mkv", remote, {"Top/f.mkv": "0123456789"}))

    def test_short_file_is_not_complete(self):
        remote = self._tree("Top", SystemFile("f.mkv", 10))
        self.assertFalse(self._complete("Top/f.mkv", remote, {"Top/f.mkv": "01234"}))

    def test_full_size_file_with_holes_in_its_pget_status_is_not_complete(self):
        """pget writes each segment at its offset: once the last one lands the
        file is full-size on disk while earlier segments still have holes. A
        Stop then must not send it to the final dir as finished."""
        remote = self._tree("Top", SystemFile("f.mkv", 10))
        staged = {
            "Top/f.mkv": "0123456789",
            "Top/f.mkv.lftp-pget-status": "size=10\n0.pos=2\n0.limit=5\n1.pos=10\n1.limit=10\n",
        }
        self.assertFalse(self._complete("Top/f.mkv", remote, staged))

    def test_folder_is_complete_without_the_files_an_exclude_pattern_keeps_out(self):
        """lftp never downloads an excluded file, so a byte total against the
        folder's remote size never caught up and the folder never left staging."""
        remote = self._tree("Top", self._tree("Sub", SystemFile("a.mkv", 5), SystemFile("a.nfo", 3)))
        staged = {"Top/Sub/a.mkv": "01234"}

        self.assertTrue(self._complete("Top/Sub", remote, staged, exclude_patterns="*.nfo"))
        self.assertFalse(self._complete("Top/Sub", remote, staged))

    def test_folder_with_a_short_file_is_not_complete(self):
        remote = self._tree("Top", self._tree("Sub", SystemFile("a.mkv", 5), SystemFile("b.mkv", 5)))
        staged = {"Top/Sub/a.mkv": "01234", "Top/Sub/b.mkv": "01"}
        self.assertFalse(self._complete("Top/Sub", remote, staged))

    def test_not_complete_until_the_active_scan_has_seen_it_in_staging(self):
        """Before that scan the row shows local_path's copy: a re-download of a
        file already there would look finished the moment it was queued."""
        remote = self._tree("Top", SystemFile("f.mkv", 10))
        at_local_path = self._tree("Top", SystemFile("f.mkv", 10))
        self.assertFalse(
            self._complete("Top/f.mkv", remote, {"Top/f.mkv": "01"}, local_files=[at_local_path], scanned=False)
        )

    def test_row_gone_from_the_model_is_not_complete(self):
        remote = self._tree("Top", SystemFile("other.mkv", 10))
        self.assertFalse(self._complete("Top/f.mkv", remote, {"Top/f.mkv": "0123456789"}))


class TestFindLocalOnlyPaths(unittest.TestCase):
    @staticmethod
    def _make_file(name: str, is_dir: bool, remote_size, local_size=1):
        f = ModelFile(name, is_dir)
        f.remote_size = remote_size
        f.local_size = local_size
        return f

    def test_no_children_returns_empty(self):
        folder = self._make_file("folder", True, remote_size=10)
        self.assertEqual([], _find_local_only_paths(folder))

    def test_child_mirrored_remotely_excluded(self):
        folder = self._make_file("folder", True, remote_size=10)
        folder.add_child(self._make_file("child", False, remote_size=5))
        self.assertEqual([], _find_local_only_paths(folder))

    def test_local_only_file_child_included(self):
        folder = self._make_file("folder", True, remote_size=10)
        folder.add_child(self._make_file("stray", False, remote_size=None))
        self.assertEqual(["stray"], _find_local_only_paths(folder))

    def test_local_only_dir_child_included_without_recursing(self):
        folder = self._make_file("folder", True, remote_size=10)
        stray_dir = self._make_file("stray_dir", True, remote_size=None)
        stray_dir.add_child(self._make_file("nested", False, remote_size=None))
        folder.add_child(stray_dir)
        # The stray directory itself is reported; its children are not examined
        # since deleting it removes them too.
        self.assertEqual(["stray_dir"], _find_local_only_paths(folder))

    def test_nested_local_only_descendant_uses_relative_path(self):
        folder = self._make_file("folder", True, remote_size=10)
        mirrored_subdir = self._make_file("mirrored", True, remote_size=10)
        mirrored_subdir.add_child(self._make_file("stray", False, remote_size=None))
        folder.add_child(mirrored_subdir)
        self.assertEqual([os.path.join("mirrored", "stray")], _find_local_only_paths(folder))


class TestHandleCleanupLocal(unittest.TestCase):
    """Unit tests for CommandPipeline._handle_cleanup_local's own branches (#663 review).

    Integration coverage (happy path + three failure strings) lives in
    tests/integration/test_controller/test_controller.py; these tests cover the
    branches that only run through the handler itself: the state gate, the
    remote-scan guard, start failure, the staging path, and the concurrency cap.
    """

    def _make_pipeline(self, pair_contexts):
        registry = MagicMock()
        pipeline = CommandPipeline(
            pair_contexts=pair_contexts,
            registry=registry,
            persist=MagicMock(),
            context=MagicMock(),
            password=None,
            mp_logger=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            logger=MagicMock(),
            sync_persist_callback=MagicMock(),
        )
        pipeline._context.config.controller.use_staging = False
        return pipeline

    def _make_pair_context(self, pair_id, local_path="/local"):
        pc = MagicMock()
        pc.pair_id = pair_id
        pc.local_path = local_path
        pc.remote_scan_received = True
        pc.latest_remote_scan = None
        return pc

    def _make_cleanable_folder(self):
        folder = ModelFile("dir", True)
        folder.state = ModelFile.State.DOWNLOADED
        folder.local_size = 10
        folder.remote_size = 10
        stray = ModelFile("stray", False)
        stray.local_size = 5
        stray.remote_size = None
        folder.add_child(stray)
        return folder

    def test_rejects_folder_in_downloading_state(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])
        folder = self._make_cleanable_folder()
        folder.state = ModelFile.State.DOWNLOADING
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()

        result = pipeline._handle_cleanup_local(command, folder, pc, [], notify_failure)

        self.assertFalse(result)
        notify_failure.assert_called_once()
        self.assertIn("cannot be cleaned up in state", notify_failure.call_args[0][1])
        self.assertEqual([], pipeline.active_command_processes)

    def test_rejects_when_remote_scan_not_yet_received(self):
        pc = self._make_pair_context("pair-1")
        pc.remote_scan_received = False
        pipeline = self._make_pipeline([pc])
        folder = self._make_cleanable_folder()
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()

        result = pipeline._handle_cleanup_local(command, folder, pc, [], notify_failure)

        self.assertFalse(result)
        notify_failure.assert_called_once()
        self.assertIn("remote listing unavailable", notify_failure.call_args[0][1])
        self.assertEqual([], pipeline.active_command_processes)

    def test_rejects_when_latest_remote_scan_failed(self):
        pc = self._make_pair_context("pair-1")
        pc.latest_remote_scan = MagicMock(failed=True)
        pipeline = self._make_pipeline([pc])
        folder = self._make_cleanable_folder()
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()

        result = pipeline._handle_cleanup_local(command, folder, pc, [], notify_failure)

        self.assertFalse(result)
        notify_failure.assert_called_once()
        self.assertIn("remote listing unavailable", notify_failure.call_args[0][1])

    def test_rejects_when_folder_no_longer_exists_remotely(self):
        pc = self._make_pair_context("pair-1")
        pc.latest_remote_scan = MagicMock(failed=False)
        pipeline = self._make_pipeline([pc])
        folder = self._make_cleanable_folder()
        folder.remote_size = None
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()

        result = pipeline._handle_cleanup_local(command, folder, pc, [], notify_failure)

        self.assertFalse(result)
        notify_failure.assert_called_once()
        self.assertIn("no longer exists remotely", notify_failure.call_args[0][1])

    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_start_failure_notifies_and_leaves_no_stale_state(self, mock_cleanup_cls):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])
        folder = self._make_cleanable_folder()
        mock_cleanup_cls.return_value.start.side_effect = OSError("cannot fork")
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()

        result = pipeline._handle_cleanup_local(command, folder, pc, [], notify_failure)

        self.assertFalse(result)
        notify_failure.assert_called_once()
        self.assertIn("Failed to start local cleanup", notify_failure.call_args[0][1])
        self.assertEqual([], pipeline.active_command_processes)
        mock_cleanup_cls.return_value.close_queues.assert_called_once()

    @patch("controller.command_pipeline.os.path.exists", return_value=True)
    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_staging_file_present_uses_staging_path_and_forces_both_scans(self, mock_cleanup_cls, _mock_exists):
        pc = self._make_pair_context("pair-1", local_path="/local/pair-1")
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"
        folder = self._make_cleanable_folder()
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()

        result = pipeline._handle_cleanup_local(command, folder, pc, [], notify_failure)

        self.assertTrue(result)
        staging_dir = os.path.join("/tmp/staging", "pair-1")
        self.assertEqual(staging_dir, mock_cleanup_cls.call_args.kwargs["local_path"])

        pipeline.active_command_processes[0].post_callback()
        pc.local_scan_process.force_scan.assert_called_once()
        pc.active_scan_process.force_scan.assert_called_once()

    @patch("controller.command_pipeline.os.path.exists", return_value=False)
    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_staging_file_absent_uses_local_path_and_forces_only_local_scan(self, mock_cleanup_cls, _mock_exists):
        pc = self._make_pair_context("pair-1", local_path="/local/pair-1")
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"
        folder = self._make_cleanable_folder()
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()

        result = pipeline._handle_cleanup_local(command, folder, pc, [], notify_failure)

        self.assertTrue(result)
        self.assertEqual("/local/pair-1", mock_cleanup_cls.call_args.kwargs["local_path"])

        pipeline.active_command_processes[0].post_callback()
        pc.local_scan_process.force_scan.assert_called_once()
        pc.active_scan_process.force_scan.assert_not_called()

    def test_defers_when_at_concurrency_cap(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])
        pipeline.active_command_processes = [MagicMock() for _ in range(MAX_CONCURRENT_COMMAND_PROCESSES)]
        folder = self._make_cleanable_folder()
        command = Command(Command.Action.CLEANUP_LOCAL, "dir")
        notify_failure = MagicMock()
        deferred = []

        result = pipeline._handle_cleanup_local(command, folder, pc, deferred, notify_failure)

        self.assertFalse(result)
        notify_failure.assert_not_called()
        self.assertEqual([command], deferred)
        self.assertEqual(MAX_CONCURRENT_COMMAND_PROCESSES, len(pipeline.active_command_processes))


class TestCommandPipelineNestedNavigation(unittest.TestCase):
    """Nested folder navigation: resolution, race guards, and scope cuts."""

    def _make_pipeline(self, pair_contexts=None, nested_enabled=True):
        if pair_contexts is None:
            pair_contexts = []
        registry = MagicMock()
        persist = MagicMock()
        context = MagicMock()
        context.config.controller.enable_nested_navigation = nested_enabled
        mp_logger = MagicMock()
        extract_process = MagicMock()
        validate_process = MagicMock()
        logger = MagicMock()
        sync_persist_callback = MagicMock()

        pipeline = CommandPipeline(
            pair_contexts=pair_contexts,
            registry=registry,
            persist=persist,
            context=context,
            password=None,
            mp_logger=mp_logger,
            extract_process=extract_process,
            validate_process=validate_process,
            logger=logger,
            sync_persist_callback=sync_persist_callback,
        )
        return pipeline

    def _make_pair_context(self, pair_id=None, effective_local_path="/local"):
        pc = MagicMock()
        pc.pair_id = pair_id
        pc.local_path = "/local"
        pc.effective_local_path = effective_local_path
        pc.pending_nested_moves = set()
        pc.staged_nested = set()
        return pc

    @staticmethod
    def _make_notify():
        calls = []
        return calls, (lambda command, msg: calls.append(msg))

    # --- _resolve_command_file ---

    def test_resolve_command_file_top_level_uses_get_file(self):
        pipeline = self._make_pipeline(nested_enabled=True)
        expected = ModelFile("top.txt", False)
        pipeline._registry.get_file.return_value = expected

        result = pipeline._resolve_command_file("top.txt", pair_id="pair-1")

        pipeline._registry.get_file.assert_called_once_with("top.txt", pair_id="pair-1")
        pipeline._registry.resolve_full_path.assert_not_called()
        self.assertIs(expected, result)

    def test_resolve_command_file_nested_uses_resolve_full_path_when_enabled(self):
        pipeline = self._make_pipeline(nested_enabled=True)
        expected = ModelFile("leaf.txt", False)
        pipeline._registry.resolve_full_path.return_value = expected

        result = pipeline._resolve_command_file("TopDir/leaf.txt", pair_id="pair-1")

        pipeline._registry.resolve_full_path.assert_called_once_with("TopDir/leaf.txt", pair_id="pair-1")
        pipeline._registry.get_file.assert_not_called()
        self.assertIs(expected, result)

    def test_resolve_command_file_nested_falls_back_to_get_file_when_disabled(self):
        """When the toggle is off, a '/'-containing name goes through the plain
        top-level lookup (which raises ModelError, exactly like before this
        feature existed), never resolve_full_path."""
        pipeline = self._make_pipeline(nested_enabled=False)
        pipeline._registry.get_file.side_effect = ModelError("not found")

        with self.assertRaises(ModelError):
            pipeline._resolve_command_file("TopDir/leaf.txt", pair_id="pair-1")

        pipeline._registry.get_file.assert_called_once_with("TopDir/leaf.txt", pair_id="pair-1")
        pipeline._registry.resolve_full_path.assert_not_called()

    # --- _find_active_job_conflict ---

    def test_find_active_job_conflict_none_when_idle(self):
        root = ModelFile("Top", True)
        child = ModelFile("child.txt", False)
        root.add_child(child)

        self.assertIsNone(CommandPipeline._find_active_job_conflict(child))

    def test_find_active_job_conflict_ancestor_active_blocks_nested_queue(self):
        root = ModelFile("Top", True)
        root.state = ModelFile.State.DOWNLOADING
        child = ModelFile("child.txt", False)
        root.add_child(child)

        conflict = CommandPipeline._find_active_job_conflict(child)
        self.assertIsNotNone(conflict)
        self.assertIn("Top", conflict)
        self.assertIn("child.txt", conflict)

    def test_find_active_job_conflict_descendant_active_blocks_folder_queue(self):
        root = ModelFile("Top", True)
        sub = ModelFile("Sub", True)
        leaf = ModelFile("leaf.txt", False)
        leaf.state = ModelFile.State.QUEUED
        sub.add_child(leaf)
        root.add_child(sub)

        conflict = CommandPipeline._find_active_job_conflict(root)
        self.assertIsNotNone(conflict)
        self.assertIn("leaf.txt", conflict)

    def test_find_active_job_conflict_none_for_file_queue_when_no_relatives_active(self):
        # A plain file (not a dir) never checks descendants; only ancestors.
        leaf = ModelFile("leaf.txt", False)
        self.assertIsNone(CommandPipeline._find_active_job_conflict(leaf))

    # --- _handle_validate ---

    def test_handle_validate_passes_the_exclude_patterns(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc])
        pipeline._context.config.general.exclude_patterns = "*.nfo"
        file = ModelFile("Top", True)
        file.local_size = file.remote_size = 100
        file.state = ModelFile.State.DOWNLOADED
        _calls, notify = self._make_notify()

        self.assertTrue(pipeline._handle_validate(Command(Command.Action.VALIDATE, "Top"), file, pc, notify))

        self.assertEqual("*.nfo", pipeline._validate_process.validate.call_args[0][0].exclude_patterns)

    # --- _handle_queue ---

    def test_handle_queue_nested_uses_full_path_and_succeeds(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""

        root = ModelFile("Top", True)
        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        root.add_child(leaf)
        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_queue(command, leaf, pc, [], notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        pc.lftp.queue.assert_called_once_with("Top/leaf.rar", False, exclude_patterns=[])

    def test_handle_queue_rejects_when_ancestor_active(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)

        root = ModelFile("Top", True)
        root.state = ModelFile.State.DOWNLOADING
        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        root.add_child(leaf)
        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_queue(command, leaf, pc, [], notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))
        pc.lftp.queue.assert_not_called()

    # --- _handle_stop ---

    def test_handle_stop_nested_uses_full_path(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.return_value = True

        root = ModelFile("Top", True)
        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        root.add_child(leaf)
        command = Command(Command.Action.STOP, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, leaf, pc, notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        pc.lftp.kill.assert_called_once_with("Top/leaf.rar")

    def test_handle_stop_fails_when_no_independent_job(self):
        """A nested/dir STOP with no independent lftp job (it's downloading only
        as part of its parent's mirror) must fail clearly, not silently no-op."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.return_value = False

        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        command = Command(Command.Action.STOP, "leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, leaf, pc, notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))

    # --- _find_active_nested_descendants ---

    def test_find_active_nested_descendants_none_when_idle(self):
        root = ModelFile("Top", True)
        child = ModelFile("child.txt", False)
        root.add_child(child)

        self.assertEqual([], CommandPipeline._find_active_nested_descendants(root))

    def test_find_active_nested_descendants_finds_nested_file_job(self):
        root = ModelFile("Top", True)
        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        root.add_child(leaf)

        self.assertEqual([leaf], CommandPipeline._find_active_nested_descendants(root))

    def test_find_active_nested_descendants_finds_nested_dir_job_without_descending_further(self):
        root = ModelFile("Top", True)
        sub = ModelFile("Sub", True)
        sub.state = ModelFile.State.DOWNLOADING
        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        sub.add_child(leaf)
        root.add_child(sub)

        # sub's own job covers leaf too - only sub itself is returned.
        self.assertEqual([sub], CommandPipeline._find_active_nested_descendants(root))

    def test_find_active_nested_descendants_finds_multiple_independent_jobs_at_different_branches(self):
        root = ModelFile("Top", True)
        branch_a = ModelFile("A", True)
        branch_b = ModelFile("B", True)
        leaf_a = ModelFile("a.rar", False)
        leaf_a.state = ModelFile.State.QUEUED
        leaf_b = ModelFile("b.rar", False)
        leaf_b.state = ModelFile.State.DOWNLOADING
        branch_a.add_child(leaf_a)
        branch_b.add_child(leaf_b)
        root.add_child(branch_a)
        root.add_child(branch_b)

        result = CommandPipeline._find_active_nested_descendants(root)
        self.assertEqual(2, len(result))
        self.assertIn(leaf_a, result)
        self.assertIn(leaf_b, result)

    # --- _handle_stop: "Stop Nested Downloads" cascade ---

    def test_handle_stop_top_level_cascades_to_nested_active_descendants(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.return_value = True

        root = ModelFile("Top", True)
        leaf_a = ModelFile("a.rar", False)
        leaf_a.state = ModelFile.State.DOWNLOADING
        leaf_b = ModelFile("b.rar", False)
        leaf_b.state = ModelFile.State.QUEUED
        root.add_child(leaf_a)
        root.add_child(leaf_b)
        command = Command(Command.Action.STOP, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, root, pc, notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        self.assertEqual(2, pc.lftp.kill.call_count)
        pc.lftp.kill.assert_any_call("Top/a.rar")
        pc.lftp.kill.assert_any_call("Top/b.rar")

    def test_handle_stop_nested_cascade_treats_a_missing_job_as_finished(self):
        """A job lftp no longer has finished on its own since the last scan,
        so it doesn't fail the command as long as another job was stopped."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.side_effect = [True, False]

        root = ModelFile("Top", True)
        leaf_a = ModelFile("a.rar", False)
        leaf_a.state = ModelFile.State.DOWNLOADING
        leaf_b = ModelFile("b.rar", False)
        leaf_b.state = ModelFile.State.QUEUED
        root.add_child(leaf_a)
        root.add_child(leaf_b)
        command = Command(Command.Action.STOP, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, root, pc, notify)

        self.assertTrue(result)
        self.assertEqual([], calls)

    def test_handle_stop_nested_cascade_fails_when_all_kills_fail(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.side_effect = [False, False]

        root = ModelFile("Top", True)
        leaf_a = ModelFile("a.rar", False)
        leaf_a.state = ModelFile.State.DOWNLOADING
        leaf_b = ModelFile("b.rar", False)
        leaf_b.state = ModelFile.State.QUEUED
        root.add_child(leaf_a)
        root.add_child(leaf_b)
        command = Command(Command.Action.STOP, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, root, pc, notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))

    def test_handle_stop_nested_cascade_fails_when_any_kill_raises(self):
        """Partial failure is reported, not hidden behind the jobs that did
        stop, and the remaining jobs are still attempted."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.side_effect = [LftpError("connection lost"), True]

        root = ModelFile("Top", True)
        leaf_a = ModelFile("a.rar", False)
        leaf_a.state = ModelFile.State.DOWNLOADING
        leaf_b = ModelFile("b.rar", False)
        leaf_b.state = ModelFile.State.QUEUED
        root.add_child(leaf_a)
        root.add_child(leaf_b)
        command = Command(Command.Action.STOP, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, root, pc, notify)

        self.assertFalse(result)
        self.assertEqual(2, pc.lftp.kill.call_count)
        self.assertEqual(1, len(calls))
        self.assertIn("1 of 2", calls[0])
        self.assertIn("'Top/a.rar': connection lost", calls[0])

    def test_handle_stop_nested_cascade_fails_when_all_kills_raise(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.side_effect = LftpError("connection lost")

        root = ModelFile("Top", True)
        leaf = ModelFile("a.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        root.add_child(leaf)
        command = Command(Command.Action.STOP, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, root, pc, notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))

    def test_queue_and_stop_fail_cleanly_when_lftp_dies(self):
        """The real Lftp, dying while the command waits for its prompt (#919)"""
        for action, state in (
            (Command.Action.QUEUE, ModelFile.State.DEFAULT),
            (Command.Action.STOP, ModelFile.State.DOWNLOADING),
        ):
            with self.subTest(action=action):
                pc = self._make_pair_context()
                pc.lftp, fake = make_lftp(address="h", port=22, user="u", password=None)
                pipeline = self._make_pipeline([pc])
                pipeline._context.config.general.exclude_patterns = ""
                file = ModelFile("a.mkv", False)
                file.state = state
                file.remote_size = 1
                pipeline._registry.get_file.return_value = file
                command = Command(action, "a.mkv")
                callback = MagicMock()
                command.add_callback(callback)
                pipeline.queue(command)

                with patch.object(fake, "expect", side_effect=pexpect.EOF("End Of File (EOF).")):
                    pipeline.step()

                callback.on_success.assert_not_called()
                callback.on_failure.assert_called_once()
                self.assertIn("Lftp error: ", callback.on_failure.call_args.args[0])

    def test_handle_stop_top_level_no_own_job_and_no_active_descendants_fails_with_original_message(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)

        root = ModelFile("Top", True)
        child = ModelFile("child.txt", False)
        root.add_child(child)
        command = Command(Command.Action.STOP, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, root, pc, notify)

        self.assertFalse(result)
        self.assertEqual(["File 'Top' is not Queued or Downloading"], calls)
        pc.lftp.kill.assert_not_called()

    def test_handle_stop_nested_cascade_skipped_when_nested_navigation_disabled(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=False)

        root = ModelFile("Top", True)
        leaf = ModelFile("a.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        root.add_child(leaf)
        command = Command(Command.Action.STOP, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, root, pc, notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))
        pc.lftp.kill.assert_not_called()

    def test_handle_stop_cascades_for_non_top_level_dir(self):
        """The cascade applies at any depth in the stack, not just top-level -
        stopping an intermediate folder whose own job isn't active should kill
        its own independently active nested descendants."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pc.lftp.kill.return_value = True

        root = ModelFile("Top", True)
        sub = ModelFile("Sub", True)
        leaf = ModelFile("a.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        sub.add_child(leaf)
        root.add_child(sub)
        command = Command(Command.Action.STOP, "Top/Sub", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_stop(command, sub, pc, notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        pc.lftp.kill.assert_called_once_with("Top/Sub/a.rar")

    # --- _handle_delete_local / _handle_delete_remote use full_path ---

    @patch("controller.command_pipeline.DeleteLocalProcess")
    def test_handle_delete_local_nested_uses_full_path(self, mock_delete_cls):
        pc = self._make_pair_context("pair-1")
        pc.local_path = "/local"
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.controller.use_staging = False

        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADED
        leaf.local_size = 100
        command = Command(Command.Action.DELETE_LOCAL, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_delete_local(command, leaf, pc, [], notify)

        self.assertTrue(result)
        mock_delete_cls.assert_called_once_with(local_path="/local", file_name="Top/leaf.rar", second_local_path=None)

    @patch("controller.command_pipeline.os.path.exists", return_value=True)
    @patch("controller.command_pipeline.DeleteLocalProcess")
    def test_handle_delete_local_of_staged_nested_partial_sweeps_staged_nested(self, mock_delete_cls, _mock_exists):
        """A stopped nested partial in staging is deleted there, and the sweep
        afterwards forgets it so it isn't scanned or size-checked any more."""
        pc = self._make_pair_context("pair-1")
        pc.local_path = "/local"
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = "/tmp/staging"

        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DEFAULT
        leaf.local_size = 40
        command = Command(Command.Action.DELETE_LOCAL, "Top/leaf.rar", pair_id="pair-1")
        _calls, notify = self._make_notify()

        result = pipeline._handle_delete_local(command, leaf, pc, [], notify)

        self.assertTrue(result)
        staging = os.path.join("/tmp/staging", "pair-1")
        mock_delete_cls.assert_called_once_with(local_path=staging, file_name="Top/leaf.rar", second_local_path=None)
        with patch.object(pipeline, "sweep_staged_nested") as mock_sweep:
            pipeline.active_command_processes[0].post_callback()
        mock_sweep.assert_called_once_with(pc)

    def _pipeline_with_top_at_local_path_and_a_nested_partial_in_staging(self):
        """Top is complete at local_path; staging/Top exists only to hold the
        stopped nested download Top/Sub/big.bin."""
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        local_path = os.path.join(root, "local")
        staging = os.path.join(root, "staging", "pair-1")
        os.makedirs(os.path.join(local_path, "Top"))
        os.makedirs(os.path.join(staging, "Top", "Sub"))
        pc = self._make_pair_context("pair-1")
        pc.local_path = local_path
        pc.staged_nested = {"Top/Sub/big.bin"}
        pc.latest_remote_scan = None
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.controller.use_staging = True
        pipeline._context.config.controller.staging_path = os.path.join(root, "staging")
        top = ModelFile("Top", True)
        top.state = ModelFile.State.DOWNLOADED
        top.local_size = 100
        top.remote_size = 100
        return pipeline, pc, top, local_path, staging

    @patch("controller.command_pipeline.DeleteLocalProcess")
    def test_handle_delete_local_removes_local_path_copy_and_the_nested_partial_in_staging(self, mock_delete_cls):
        """staging/Top existing used to send the whole delete to staging: the
        partial went, Top stayed at local_path, and the delete reported success."""
        pipeline, pc, top, local_path, staging = self._pipeline_with_top_at_local_path_and_a_nested_partial_in_staging()
        command = Command(Command.Action.DELETE_LOCAL, "Top", pair_id="pair-1")
        _calls, notify = self._make_notify()

        self.assertTrue(pipeline._handle_delete_local(command, top, pc, [], notify))

        mock_delete_cls.assert_called_once_with(local_path=local_path, file_name="Top", second_local_path=staging)
        with patch.object(pipeline, "sweep_staged_nested") as mock_sweep:
            pipeline.active_command_processes[0].post_callback()
        mock_sweep.assert_called_once_with(pc)

    @patch("controller.command_pipeline.DeleteLocalProcess")
    def test_handle_delete_local_finds_a_nested_partial_that_is_only_an_lftp_temp_file(self, mock_delete_cls):
        pipeline, pc, _top, _local_path, staging = (
            self._pipeline_with_top_at_local_path_and_a_nested_partial_in_staging()
        )
        open(os.path.join(staging, "Top", "Sub", "big.bin.lftp"), "w").close()
        big = ModelFile("big.bin", False)
        big.local_size = 40
        command = Command(Command.Action.DELETE_LOCAL, "Top/Sub/big.bin", pair_id="pair-1")
        _calls, notify = self._make_notify()

        self.assertTrue(pipeline._handle_delete_local(command, big, pc, [], notify))

        mock_delete_cls.assert_called_once_with(local_path=staging, file_name="Top/Sub/big.bin", second_local_path=None)

    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_handle_cleanup_local_covers_local_path_and_the_nested_downloads_in_staging(self, mock_cleanup_cls):
        """Only local_path was cleaned, so a local-only file in a staged nested
        download was reported missing and stayed in staging (#878)."""
        pipeline, pc, top, local_path, staging = self._pipeline_with_top_at_local_path_and_a_nested_partial_in_staging()
        stray = ModelFile("stray.txt", False)
        stray.local_size = 5
        top.add_child(stray)
        command = Command(Command.Action.CLEANUP_LOCAL, "Top", pair_id="pair-1")
        _calls, notify = self._make_notify()

        result = pipeline._handle_cleanup_local(command, top, pc, [], notify)

        self.assertEqual((True, []), (result, _calls))
        mock_cleanup_cls.assert_called_once_with(
            local_path=local_path, file_name="Top", relative_paths=["stray.txt"], second_local_path=staging
        )
        with patch.object(pipeline, "sweep_staged_nested") as mock_sweep:
            pipeline.active_command_processes[0].post_callback()
        mock_sweep.assert_called_once_with(pc)
        pc.local_scan_process.force_scan.assert_called_once()
        pc.active_scan_process.force_scan.assert_called_once()

    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_handle_cleanup_local_rejects_folder_symlinked_outside_either_dir(self, mock_cleanup_cls):
        """Refused before the process starts, so the user gets the error (#895)."""
        for linked_in in ("local_path", "staging"):
            with self.subTest(linked_in=linked_in):
                pipeline, pc, top, local_path, staging = (
                    self._pipeline_with_top_at_local_path_and_a_nested_partial_in_staging()
                )
                stray = ModelFile("stray.txt", False)
                stray.local_size = 5
                top.add_child(stray)
                root = local_path if linked_in == "local_path" else staging
                outside = tempfile.mkdtemp()
                self.addCleanup(shutil.rmtree, outside, True)
                shutil.rmtree(os.path.join(root, "Top"))
                os.symlink(outside, os.path.join(root, "Top"))
                command = Command(Command.Action.CLEANUP_LOCAL, "Top", pair_id="pair-1")
                calls, notify = self._make_notify()

                self.assertFalse(pipeline._handle_cleanup_local(command, top, pc, [], notify))

                self.assertEqual(["Cannot clean up 'Top': it is outside the download folder"], calls)
                mock_cleanup_cls.assert_not_called()

    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_handle_cleanup_local_rejects_folder_with_an_overlapping_staging_move(self, mock_cleanup_cls):
        pipeline, pc, top, _local_path, _staging = (
            self._pipeline_with_top_at_local_path_and_a_nested_partial_in_staging()
        )
        stray = ModelFile("stray.txt", False)
        stray.local_size = 5
        top.add_child(stray)
        pipeline.active_move_processes = [MagicMock(pair_id="pair-1", file_name="Top/Sub/big.bin")]
        command = Command(Command.Action.CLEANUP_LOCAL, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        self.assertFalse(pipeline._handle_cleanup_local(command, top, pc, [], notify))

        self.assertEqual(["A staging move is in progress for 'Top/Sub/big.bin'"], calls)
        mock_cleanup_cls.assert_not_called()

    @patch("controller.command_pipeline.DeleteLocalProcess")
    def test_handle_delete_local_rejects_only_an_overlapping_staging_move_of_its_pair(self, mock_delete_cls):
        for moving_pair, moving, refused in (
            ("pair-1", "Top/Sub", True),
            ("pair-1", "Top", True),
            ("pair-1", "Top/Sub/big.bin", True),
            ("pair-1", "Top/Sub2", False),
            ("pair-2", "Top/Sub", False),
        ):
            with self.subTest(moving_pair=moving_pair, moving=moving):
                mock_delete_cls.reset_mock()
                pc = self._make_pair_context("pair-1")
                pipeline = self._make_pipeline([pc])
                pipeline._context.config.controller.use_staging = False
                pipeline.active_move_processes = [self._fake_move_process(moving_pair, moving)]
                sub = ModelFile("Sub", True)
                sub.local_size = 100
                command = Command(Command.Action.DELETE_LOCAL, "Top/Sub", pair_id="pair-1")
                calls, notify = self._make_notify()

                result = pipeline._handle_delete_local(command, sub, pc, [], notify)

                self.assertEqual(not refused, result)
                self.assertEqual([f"A staging move is in progress for '{moving}'"] if refused else [], calls)
                self.assertEqual(0 if refused else 1, mock_delete_cls.call_count)

    @patch("controller.command_pipeline.DeleteRemoteProcess")
    def test_handle_delete_remote_nested_uses_full_path(self, mock_delete_cls):
        pc = self._make_pair_context("pair-1")
        pc.remote_path = "/remote"
        pipeline = self._make_pipeline([pc], nested_enabled=True)

        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADED
        leaf.remote_size = 100
        command = Command(Command.Action.DELETE_REMOTE, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_delete_remote(command, leaf, pc, [], notify)

        self.assertTrue(result)
        _, kwargs = mock_delete_cls.call_args
        self.assertEqual("Top/leaf.rar", kwargs["file_name"])

    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_handle_cleanup_local_nested_uses_full_path(self, mock_cleanup_cls):
        """Cleanup on a nested folder must target that folder, not a top-level
        folder that happens to share its leaf name."""
        pc = self._make_pair_context("pair-1")
        pc.local_path = "/local"
        pc.latest_remote_scan = None
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.controller.use_staging = False

        root = ModelFile("Top", True)
        sub = ModelFile("Extras", True)
        sub.state = ModelFile.State.DOWNLOADED
        sub.local_size = 10
        sub.remote_size = 5
        stray = ModelFile("stray.nfo", False)
        stray.local_size = 5
        root.add_child(sub)
        sub.add_child(stray)
        command = Command(Command.Action.CLEANUP_LOCAL, "Top/Extras", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_cleanup_local(command, sub, pc, [], notify)

        self.assertTrue(result, calls)
        mock_cleanup_cls.assert_called_once_with(
            local_path="/local", file_name="Top/Extras", relative_paths=["stray.nfo"], second_local_path=None
        )

    # --- delete/cleanup guards against in-flight jobs ---

    @staticmethod
    def _make_tree_with_active_parent():
        root = ModelFile("Top", True)
        root.state = ModelFile.State.DOWNLOADING
        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADED
        leaf.local_size = 100
        leaf.remote_size = 100
        root.add_child(leaf)
        return leaf

    @staticmethod
    def _make_folder_with_active_descendant():
        root = ModelFile("Top", True)
        root.state = ModelFile.State.DEFAULT
        root.local_size = 100
        root.remote_size = 100
        sub = ModelFile("Sub", True)
        leaf = ModelFile("leaf.rar", False)
        leaf.state = ModelFile.State.DOWNLOADING
        root.add_child(sub)
        sub.add_child(leaf)
        return root

    @patch("controller.command_pipeline.DeleteLocalProcess")
    def test_handle_delete_local_rejects_file_inside_an_active_folder_job(self, mock_delete_cls):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        leaf = self._make_tree_with_active_parent()
        command = Command(Command.Action.DELETE_LOCAL, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_delete_local(command, leaf, pc, [], notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))
        self.assertIn("'Top' is already queued/downloading", calls[0])
        mock_delete_cls.assert_not_called()

    @patch("controller.command_pipeline.DeleteLocalProcess")
    def test_handle_delete_local_rejects_folder_with_an_active_descendant(self, mock_delete_cls):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        root = self._make_folder_with_active_descendant()
        command = Command(Command.Action.DELETE_LOCAL, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_delete_local(command, root, pc, [], notify)

        self.assertFalse(result)
        self.assertIn("'Top/Sub/leaf.rar' inside this folder", calls[0])
        mock_delete_cls.assert_not_called()

    @patch("controller.command_pipeline.DeleteRemoteProcess")
    def test_handle_delete_remote_rejects_file_inside_an_active_folder_job(self, mock_delete_cls):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        leaf = self._make_tree_with_active_parent()
        command = Command(Command.Action.DELETE_REMOTE, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_delete_remote(command, leaf, pc, [], notify)

        self.assertFalse(result)
        self.assertIn("'Top' is already queued/downloading", calls[0])
        mock_delete_cls.assert_not_called()

    @patch("controller.command_pipeline.DeleteRemoteProcess")
    def test_handle_delete_remote_rejects_folder_with_an_active_descendant(self, mock_delete_cls):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        root = self._make_folder_with_active_descendant()
        command = Command(Command.Action.DELETE_REMOTE, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_delete_remote(command, root, pc, [], notify)

        self.assertFalse(result)
        self.assertIn("'Top/Sub/leaf.rar' inside this folder", calls[0])
        mock_delete_cls.assert_not_called()

    @patch("controller.command_pipeline.CleanupLocalProcess")
    def test_handle_cleanup_local_rejects_folder_with_an_active_descendant(self, mock_cleanup_cls):
        pc = self._make_pair_context("pair-1")
        pc.latest_remote_scan = None
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        root = self._make_folder_with_active_descendant()
        command = Command(Command.Action.CLEANUP_LOCAL, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_cleanup_local(command, root, pc, [], notify)

        self.assertFalse(result)
        self.assertIn("'Top/Sub/leaf.rar' inside this folder", calls[0])
        mock_cleanup_cls.assert_not_called()

    # --- _dispatch_command: nested EXTRACT/VALIDATE scope cut ---

    def test_dispatch_rejects_nested_extract(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)

        root = ModelFile("Top", True)
        leaf = ModelFile("leaf.rar", False)
        root.add_child(leaf)
        command = Command(Command.Action.EXTRACT, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._dispatch_command(command, leaf, pc, [], notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))
        self.assertIn("EXTRACT", calls[0])

    def test_dispatch_rejects_nested_validate(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)

        root = ModelFile("Top", True)
        leaf = ModelFile("leaf.rar", False)
        root.add_child(leaf)
        command = Command(Command.Action.VALIDATE, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._dispatch_command(command, leaf, pc, [], notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))
        self.assertIn("VALIDATE", calls[0])

    def test_dispatch_allows_top_level_extract(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.controller.use_staging = False

        top = ModelFile("Top.rar", False)
        top.state = ModelFile.State.DOWNLOADED
        top.local_size = 100
        command = Command(Command.Action.EXTRACT, "Top.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._dispatch_command(command, top, pc, [], notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        pipeline._extract_process.extract.assert_called_once()

    def test_extract_is_refused_while_a_nested_download_is_active(self):
        """Extraction overwrites files in the folder, so it must not run while
        a nested job is writing there."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)

        top = ModelFile("Top", True)
        top.state = ModelFile.State.DEFAULT
        top.local_size = 100
        leaf = ModelFile("b", False)
        leaf.state = ModelFile.State.DOWNLOADING
        top.add_child(leaf)
        command = Command(Command.Action.EXTRACT, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_extract(command, top, pc, [], notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))
        pipeline._extract_process.extract.assert_not_called()

    def test_step_refuses_a_parent_queue_after_a_nested_queue_in_the_same_step(self):
        """The model doesn't show a job as active until the next update, so a
        parent Queue drained in the same step must still see the child's."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""

        top = ModelFile("Top", True)
        top.remote_size = 200
        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        top.add_child(leaf)
        pipeline._registry.resolve_full_path.return_value = leaf
        pipeline._registry.get_file.return_value = top

        callbacks = []
        for name in ("Top/leaf.rar", "Top"):
            command = Command(Command.Action.QUEUE, name, pair_id="pair-1")
            callbacks.append(MagicMock())
            command.add_callback(callbacks[-1])
            pipeline.queue(command)

        pipeline.step()

        pc.lftp.queue.assert_called_once_with("Top/leaf.rar", False, exclude_patterns=[])
        callbacks[0].on_success.assert_called_once()
        callbacks[1].on_failure.assert_called_once()

        # The claim only lasts for one step; afterwards the model is the authority.
        retry = Command(Command.Action.QUEUE, "Top", pair_id="pair-1")
        pipeline.queue(retry)
        pipeline.step()
        self.assertEqual(2, pc.lftp.queue.call_count)

    # --- step(): end-to-end resolution ---

    def test_step_nested_queue_end_to_end(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""

        root = ModelFile("Top", True)
        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        root.add_child(leaf)
        pipeline._registry.resolve_full_path.return_value = leaf

        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        callback = MagicMock()
        command.add_callback(callback)
        pipeline.queue(command)

        pipeline.step()

        pipeline._registry.resolve_full_path.assert_called_once_with("Top/leaf.rar", pair_id="pair-1")
        pc.lftp.queue.assert_called_once_with("Top/leaf.rar", False, exclude_patterns=[])
        callback.on_success.assert_called_once()
        callback.on_failure.assert_not_called()

    def test_nested_queue_under_staging_clears_move_state(self):
        """Nested queuing under staging is allowed. A successful queue has no
        requeue diff to reset it, so it must directly clear any stale moved/
        move-failed bookkeeping for that nested name, syncing persist if it
        cleared a failure."""
        pc = self._make_pair_context("pair-1", effective_local_path="/staging/pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""
        move_key = persist_key("pair-1", "Top/leaf.rar")
        pipeline.moved_file_keys.add(move_key)
        pipeline._persist.move_failed_file_names = {move_key}

        root = ModelFile("Top", True)
        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        root.add_child(leaf)
        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_queue(command, leaf, pc, [], notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        pc.lftp.queue.assert_called_once_with("Top/leaf.rar", False, exclude_patterns=[])
        self.assertNotIn(move_key, pipeline.moved_file_keys)
        self.assertNotIn(move_key, pipeline._persist.move_failed_file_names)
        pipeline.sync_persist_callback.assert_called_once()
        self.assertEqual({"Top/leaf.rar"}, pc.pending_nested_moves)
        self.assertEqual({"Top/leaf.rar"}, pc.staged_nested)

    def test_nested_queue_under_staging_persists_staged_nested(self):
        """So a restart can find the download in staging again."""
        pc = self._make_pair_context("pair-1", effective_local_path="/staging/pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""
        pipeline._persist.staged_nested_file_names = set()
        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        _calls, notify = self._make_notify()

        self.assertTrue(pipeline._handle_queue(command, leaf, pc, [], notify))
        self.assertEqual({persist_key("pair-1", "Top/leaf.rar")}, pipeline._persist.staged_nested_file_names)

    def test_nested_queue_without_staging_adds_no_pending_move(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""
        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        _calls, notify = self._make_notify()

        self.assertTrue(pipeline._handle_queue(command, leaf, pc, [], notify))
        self.assertEqual(set(), pc.pending_nested_moves)
        self.assertEqual(set(), pc.staged_nested)

    def test_top_level_queue_does_not_touch_move_state(self):
        """The move-state clearing is nested-only (top-level files get a
        requeue diff instead); a top-level queue must not touch moved_file_keys
        or move_failed_file_names at all."""
        pc = self._make_pair_context("pair-1", effective_local_path="/staging/pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""
        move_key = persist_key("pair-1", "Top")
        pipeline.moved_file_keys.add(move_key)
        pipeline._persist.move_failed_file_names = {move_key}

        top = ModelFile("Top", True)
        top.remote_size = 100
        command = Command(Command.Action.QUEUE, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_queue(command, top, pc, [], notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        self.assertIn(move_key, pipeline.moved_file_keys)
        self.assertIn(move_key, pipeline._persist.move_failed_file_names)
        pipeline.sync_persist_callback.assert_not_called()
        self.assertEqual(set(), pc.pending_nested_moves)

    # --- find_overlapping_move ---

    @staticmethod
    def _fake_move_process(pair_id, file_name):
        move_process = MagicMock()
        move_process.pair_id = pair_id
        move_process.file_name = file_name
        return move_process

    def test_find_overlapping_move_same_name(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline.active_move_processes.append(self._fake_move_process("pair-1", "Top/Sub"))

        self.assertEqual("Top/Sub", pipeline.find_overlapping_move("Top/Sub", pc))

    def test_find_overlapping_move_ancestor_moving_blocks_descendant_queue(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline.active_move_processes.append(self._fake_move_process("pair-1", "Top"))

        self.assertEqual("Top", pipeline.find_overlapping_move("Top/Sub/f.bin", pc))

    def test_find_overlapping_move_descendant_moving_blocks_ancestor_queue(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline.active_move_processes.append(self._fake_move_process("pair-1", "Top/Sub/f.bin"))

        self.assertEqual("Top/Sub/f.bin", pipeline.find_overlapping_move("Top", pc))

    def test_find_overlapping_move_unrelated_name_no_overlap(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline.active_move_processes.append(self._fake_move_process("pair-1", "Other"))

        self.assertIsNone(pipeline.find_overlapping_move("Top", pc))

    def test_find_overlapping_move_different_pair_no_overlap(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline.active_move_processes.append(self._fake_move_process("pair-2", "Top"))

        self.assertIsNone(pipeline.find_overlapping_move("Top", pc))

    def test_find_overlapping_move_prefix_name_not_overlap(self):
        """'Top' vs 'TopX' must not be treated as overlapping - a string
        prefix without the path separator is just a different, unrelated name."""
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline.active_move_processes.append(self._fake_move_process("pair-1", "Top"))

        self.assertIsNone(pipeline.find_overlapping_move("TopX", pc))

    def test_handle_queue_refused_when_overlapping_move_in_progress(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline.active_move_processes.append(self._fake_move_process("pair-1", "Top"))

        leaf = ModelFile("leaf.rar", False)
        leaf.remote_size = 100
        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._handle_queue(command, leaf, pc, [], notify)

        self.assertFalse(result)
        self.assertEqual(1, len(calls))
        self.assertIn("Top", calls[0])
        pc.lftp.queue.assert_not_called()

    def test_top_level_queue_allowed_while_staging(self):
        pc = self._make_pair_context("pair-1", effective_local_path="/staging/pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=True)
        pipeline._context.config.general.exclude_patterns = ""
        top = ModelFile("Top", True)
        top.remote_size = 100
        command = Command(Command.Action.QUEUE, "Top", pair_id="pair-1")
        calls, notify = self._make_notify()

        result = pipeline._dispatch_command(command, top, pc, [], notify)

        self.assertTrue(result)
        self.assertEqual([], calls)
        pc.lftp.queue.assert_called_once_with("Top", True, exclude_patterns=[])

    def test_step_nested_queue_not_found_when_disabled(self):
        pc = self._make_pair_context("pair-1")
        pipeline = self._make_pipeline([pc], nested_enabled=False)
        pipeline._registry.get_file.side_effect = ModelError("not found")

        command = Command(Command.Action.QUEUE, "Top/leaf.rar", pair_id="pair-1")
        callback = MagicMock()
        command.add_callback(callback)
        pipeline.queue(command)

        pipeline.step()

        pipeline._registry.resolve_full_path.assert_not_called()
        callback.on_failure.assert_called_once()
        callback.on_success.assert_not_called()
