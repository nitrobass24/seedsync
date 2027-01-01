# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Model update logic: scan processing, diff application, and persist sync.

Owns the per-cycle model-update loop that was formerly Controller.__update_model.
Extracted from controller.py as part of the controller decomposition
(#394 Phase 3F).
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Collection
from datetime import datetime

from common import Context
from lftp import LftpError, LftpJobStatus
from model import Model, ModelDiff, ModelError, ModelFile, is_nested_name
from system import apply_umask_modes

from .auto_validator import AutoValidator
from .command_pipeline import CommandPipeline, dir_to_validate, is_local_copy_deleted
from .controller_persist import ControllerPersist
from .exclude_patterns import filter_excluded_files
from .extract import ExtractCompletedResult, ExtractFailedResult, ExtractProcess, ExtractStatus, ExtractStatusResult
from .model_registry import ModelRegistry
from .pair_context import PairContext
from .persist_keys import KEY_SEP, persist_key, strip_persist_key
from .persist_sync import PersistSync
from .scan.scanner_process import ScannerResult
from .validate import (
    ValidateCompletedResult,
    ValidateFailedResult,
    ValidateProcess,
    ValidateStatusResult,
)
from .worker_supervisor import WorkerSupervisor

# States that end a download's time in pending_completion (with staging on,
# DOWNLOADED doesn't: the file still waits there for its move)
_SETTLED_STATES = frozenset(
    {
        ModelFile.State.DELETED,
        ModelFile.State.EXTRACTED,
        ModelFile.State.EXTRACT_FAILED,
        ModelFile.State.VALIDATED,
        ModelFile.State.CORRUPT,
    }
)
# Of those, the ones that are always moved out of staging (see _is_moved_when_settled)
_MOVED_SETTLED_STATES = _SETTLED_STATES - {ModelFile.State.DELETED, ModelFile.State.EXTRACT_FAILED}
# The builder gives these only to a root it has complete, or already recorded as downloaded
_COMPLETE_STATES = _SETTLED_STATES - {ModelFile.State.DELETED} | {
    ModelFile.State.DOWNLOADED,
    ModelFile.State.MOVE_FAILED,
}


class ModelUpdater:
    """Runs the per-cycle model-update loop.

    All methods preserve the exact logic from their original Controller
    counterparts — this is a structural extraction, not a refactor.
    """

    # Bound the in-session staging->final move retry so a permanently-failing
    # move does not re-spawn on every cycle forever (#536).
    MAX_MOVE_RETRIES = 3

    def __init__(
        self,
        pair_contexts: list[PairContext],
        persist: ControllerPersist,
        pipeline: CommandPipeline,
        registry: ModelRegistry,
        extract_process: WorkerSupervisor[ExtractProcess],
        validate_process: WorkerSupervisor[ValidateProcess],
        context: Context,
        password: str | None,
        logger: logging.Logger,
        persist_sync: PersistSync | None = None,
    ):
        self._pair_contexts = pair_contexts
        self._persist = persist
        self._pipeline = pipeline
        self._registry = registry
        self._extract_process = extract_process
        self._validate_process = validate_process
        self._context = context
        self._logger = logger
        self._auto_validator = AutoValidator(
            pair_contexts, pipeline, registry, validate_process, context, password, logger
        )
        # Share the same PersistSync instance with the CommandPipeline when one
        # is injected; otherwise build one over the same pair_contexts/persist so
        # standalone use (and unit tests) behaves identically.
        self._persist_sync = persist_sync or PersistSync(pair_contexts, persist)
        # In-memory per-file budget for the in-session staging->final move retry
        # (#536). Keyed by persist key; bounded by MAX_MOVE_RETRIES so a
        # permanently-failing move (e.g. a full disk) does not re-spawn forever.
        # Held in memory only, so a restart grants a fresh budget.
        self._move_retry_counts: dict[str, int] = {}
        # Roots that passed their check but whose extraction failed, already reported
        # as available. Those of an earlier session count as reported
        self._reported_available = persist.extract_failed_file_names & persist.validated_file_names

    def update(self) -> None:
        # Grab the latest extract results. Completed/failed go through the
        # supervisor (not .worker) so results buffered from a dead worker during
        # recreation are surfaced exactly once (#571); statuses are display-only
        # and read straight off the live worker.
        latest_extract_statuses = self._extract_process.worker.pop_latest_statuses()
        latest_extracted_results = self._extract_process.pop_completed()
        latest_failed_extractions = self._extract_process.pop_failed()

        # Grab the latest validate results (same #571 contract as extract).
        latest_validate_statuses = self._validate_process.worker.pop_latest_statuses()
        latest_validated_results = self._validate_process.pop_completed()
        latest_failed_validations = self._validate_process.pop_failed()

        # Process each pair context's scan results and LFTP status
        first_scans_before = [(pc, pc.active_scan_received, pc.remote_scan_received) for pc in self._pair_contexts]
        for pc in self._pair_contexts:
            self._update_pair_model_state(pc, latest_extract_statuses, latest_validate_statuses)

        # Before the model is built, or a validated root whose extraction just failed
        # would read Validated for a cycle, and its remote copy be deleted (#949)
        self._process_extraction_completions(latest_extracted_results)
        self._process_extraction_failures(latest_failed_extractions)
        # Likewise: this cycle's statuses no longer list a finished validation, so
        # without its result the root would read Downloaded again and be validated a
        # second time, racing the remote delete a pass allows (#881).
        self._process_validation_results(latest_validated_results, latest_failed_validations)
        self._forget_scanned_deletes()

        new_model = self._build_aggregate_model()
        model_diff = None if new_model is None else self._registry.apply_diff(new_model)
        self._note_remote_scans_in_model()
        # Not until the registry has this cycle's scans: the move leaves behind nested
        # downloads that are incomplete there, and an old row can look complete.
        for result in (*latest_validated_results, *latest_failed_validations):
            self._pipeline.spawn_deferred_move(result.pair_id, result.name)
        # After the registry has this cycle's scans, before the diffs: a root
        # turning Downloaded is held while a nested move overlaps it.
        for pc in self._pair_contexts:
            turned_downloaded = {
                diff.new_file.name
                for diff in model_diff or ()
                if diff.new_file is not None and diff.new_file.pair_id == pc.pair_id and self._is_newly_downloaded(diff)
            }
            self._spawn_nested_moves(pc, turned_downloaded)
        if model_diff is not None:
            self._process_model_diffs(model_diff)
        for pc, had_active_scan, had_remote_scan in first_scans_before:
            if pc.active_scan_received and (had_active_scan, had_remote_scan) != (
                pc.active_scan_received,
                pc.remote_scan_received,
            ):
                self._recheck_pending_completion(pc)

        self._prune_stale_persist()
        self._pipeline.release_lost_extractions()
        self._pipeline.release_lost_validations()
        self._retry_failed_moves()
        self._resume_deferred_post_downloads()
        self._resume_held_moves()
        self._report_available_roots()
        # Last: roots held above are known, and rows are this cycle's
        self._auto_validator.request_due()
        self._update_controller_status()

    def _process_extraction_completions(self, latest_extracted_results: list[ExtractCompletedResult]) -> None:
        """Process extraction completions once (shared across all pairs)."""
        if not latest_extracted_results:
            return
        for result in latest_extracted_results:
            pkey = persist_key(result.pair_id, result.name)
            self._pipeline.pending_extraction_keys.discard(pkey)
            owner_pc = self._pipeline.find_pair_by_id(result.pair_id)
            if owner_pc is None:
                self._logger.warning(
                    f"Ignoring extract completion for '{result.name}': pair '{result.pair_id}' no longer exists"
                )
                continue
            self._persist.extracted_file_names.add(pkey)
            if pkey in self._persist.extract_failed_file_names:
                self._persist.extract_failed_file_names.discard(pkey)
                # A failure from an earlier session may never have been checked
                if self._pipeline.auto_validate_enabled and pkey not in self._persist.validated_file_names:
                    self._pipeline.validation_retries.unsettled(pkey)
            if self._context.config.controller.use_staging and self._context.config.controller.staging_path:
                if pkey not in self._pipeline.pending_validation_keys:
                    self._pipeline.spawn_move_process(result.name, owner_pc)
        self.sync_persist_to_all_builders()

    def _build_aggregate_model(self) -> Model | None:
        """Build an aggregate new model from all pairs, or None if no changes."""
        any_pair_has_changes = any(pc.model_builder.has_changes() for pc in self._pair_contexts)
        if not any_pair_has_changes:
            return None

        new_model = Model()
        _dummy = logging.getLogger("dummy")
        _dummy.propagate = False
        new_model.set_base_logger(_dummy)  # silence logs for temp model

        # When multiple pairs share the same local directory, a file that
        # exists only locally (no remote counterpart) would appear in every
        # pair's model.  Deduplicate by scoping per local path, symlinks resolved:
        #   1) adding all "managed" files first (have a remote, or non-DEFAULT state),
        #   2) then adding local-only files only if no other pair with the
        #      same local directory already claims a file with that name.
        seen_names_by_path: dict[str, set[str]] = {}
        deferred_local_only: list[tuple[ModelFile, str]] = []
        for pc in self._pair_contexts:
            norm_path = os.path.realpath(pc.local_path)
            if norm_path not in seen_names_by_path:
                seen_names_by_path[norm_path] = set()
            pair_model = pc.model_builder.build_model()
            for file in pair_model.get_all_files():
                is_local_only = file.remote_size is None and file.state == ModelFile.State.DEFAULT
                if is_local_only:
                    deferred_local_only.append((file, norm_path))
                else:
                    new_model.add_file(file)
                    seen_names_by_path[norm_path].add(file.name)

        for file, norm_path in deferred_local_only:
            if file.name not in seen_names_by_path[norm_path]:
                new_model.add_file(file)
                seen_names_by_path[norm_path].add(file.name)

        return new_model

    def _process_model_diffs(self, model_diff: list[ModelDiff]) -> None:
        """Process each diff: update persist state, staging moves, pending completion."""
        for diff in model_diff:
            diff_file = diff.new_file or diff.old_file
            assert diff_file is not None
            pc = self._pipeline.get_pair_context_for_file(diff_file)

            self._handle_requeued_file(diff, pc)
            self._handle_downloaded_file(diff, pc)
            self._handle_pending_completion(diff.new_file, pc)

    def _handle_requeued_file(self, diff: ModelDiff, pc: PairContext | None) -> None:
        """Clear persist state when a file goes back to QUEUED/DOWNLOADING.

        Corrupt stays when no automatic check will replace it: the file would end
        up Downloaded, and its remote copy be deleted, with nothing re-checked."""
        if diff.new_file is not None and diff.new_file.state in (
            ModelFile.State.QUEUED,
            ModelFile.State.DOWNLOADING,
        ):
            pkey = persist_key(diff.new_file.pair_id, diff.new_file.name)
            self._pipeline.moved_file_keys.discard(pkey)
            if pc is not None:
                pc.held_moves.discard(diff.new_file.name)
            for names in self._persist.all_sets().values():
                if names is not self._persist.corrupt_file_names or self._pipeline.auto_validate_enabled:
                    names.discard(pkey)
            self._move_retry_counts.pop(pkey, None)
            self.sync_persist_to_all_builders()

    def _finished_states(self) -> set[ModelFile.State]:
        """The states a download that ended shows. Corrupt is where a re-queued Corrupt
        file ends up with auto-validate off (see _handle_requeued_file)."""
        if self._pipeline.auto_validate_enabled:
            return {ModelFile.State.DOWNLOADED}
        return {ModelFile.State.DOWNLOADED, ModelFile.State.CORRUPT}

    def _is_newly_downloaded(self, diff: ModelDiff) -> bool:
        """True if the diff's row turned Downloaded, or was added as Downloaded."""
        finished = self._finished_states()
        return (
            diff.new_file is not None
            and diff.new_file.state in finished
            and (diff.old_file is None or diff.old_file.state not in finished)
        )

    def _handle_downloaded_file(self, diff: ModelDiff, pc: PairContext | None) -> None:
        """Handle a newly downloaded file: persist, staging move."""
        if diff.new_file is None or diff.new_file.state not in _COMPLETE_STATES:
            return
        # Also one that never showed as Downloaded, such as Extracting -> Extracted
        pkey = persist_key(diff.new_file.pair_id, diff.new_file.name)
        if pkey not in self._persist.downloaded_file_names:  # a sync per row is slow at startup
            self._persist.downloaded_file_names.add(pkey)
            self.sync_persist_to_all_builders()
        if not self._is_newly_downloaded(diff):
            return

        assert pc is not None

        # lftp creates 0664/0775 whatever the umask; honour UMASK ourselves (#811).
        # With staging on, MoveProcess applies the modes at the final location
        # (out of process); otherwise a thread does it so a large tree on a slow
        # filesystem can't stall the controller loop.
        self._apply_umask_modes_async(diff.new_file.name, pc)

        # A nested download still in staging counts toward its root, so the root
        # can turn Downloaded while that download's own move is in flight, its
        # files split between staging and local_path. Validating or moving it
        # then would be wrong; resume once that move is done.
        use_staging = self._context.config.controller.use_staging and self._context.config.controller.staging_path
        if use_staging:
            overlapping = self._pipeline.find_overlapping_move(diff.new_file.name, pc)
            if overlapping is not None:
                self._logger.info(f"Holding '{diff.new_file.name}': '{overlapping}' is moving out of staging")
                pc.deferred_post_download.add(diff.new_file.name)
                return
        self._start_post_download(diff.new_file, pc)

    def _will_auto_extract(self, file: ModelFile) -> bool:
        """Not one that is still Downloaded after waiting for a validation: AutoQueue asks
        for the extraction at once, or not at all (patterns_only with no match)."""
        return (
            bool(self._context.config.autoqueue.auto_extract)
            and file.is_extractable
            and file.state != ModelFile.State.CORRUPT
            and not self._pipeline.validation_retries.has_waited(persist_key(file.pair_id, file.name))
        )

    def _start_post_download(self, file: ModelFile, pc: PairContext) -> None:
        """With staging on, move a Downloaded root to local_path, unless validation
        (see AutoValidator) or extraction will run first and move it after."""
        if self._context.config.controller.use_staging and self._context.config.controller.staging_path:
            if not self._will_auto_extract(file) and not self._auto_validator.will_validate(file):
                self._pipeline.spawn_move_process(file.name, pc)

    def _resume_deferred_post_downloads(self) -> None:
        """Start the post-download step of each held root no move overlaps any more.

        Also of each root still in staging: its move waited for a validation that may
        no longer come (auto-validate turned off, or the remote copy gone)."""
        for pc in self._pair_contexts:
            for name in pc.deferred_post_download | pc.pending_completion:
                if name in pc.held_moves:
                    continue  # past that step: _resume_held_moves starts its move
                if self._pipeline.find_overlapping_move(name, pc) is not None:
                    continue
                # A job inside the root still writes there, though the root can read Downloaded
                if pc.lftp_job_names is None or any(job.startswith(name + "/") for job in pc.lftp_job_names):
                    continue
                pc.deferred_post_download.discard(name)
                try:
                    file = self._registry.get_file(name, pair_id=pc.pair_id)
                except ModelError:
                    continue
                pkey = persist_key(pc.pair_id, name)
                if pkey in self._pipeline.moved_file_keys or pkey in self._pipeline.pending_validation_keys:
                    continue
                # Otherwise its state moved on; a later Downloaded diff starts it afresh
                if file.state in self._finished_states():
                    self._start_post_download(file, pc)
                elif self._is_moved_when_settled(file):
                    # Its move was refused until a scan had the staging copy complete
                    self._pipeline.spawn_move_process(name, pc)

    def _is_moved_when_settled(self, file: ModelFile) -> bool:
        """True if a root is moved in the state it ended in. One whose extraction failed
        is moved once a check passed."""
        return file.state in _MOVED_SETTLED_STATES or (
            file.state == ModelFile.State.EXTRACT_FAILED
            and persist_key(file.pair_id, file.name) in self._persist.validated_file_names
        )

    def _report_available_roots(self) -> None:
        """Report each root that passed its check, whose extraction failed, once it is in
        local_path. Whichever of the three comes last, no state change shows it."""
        checked = self._persist.extract_failed_file_names & self._persist.validated_file_names
        self._reported_available &= checked
        if checked == self._reported_available:
            return
        for file in self._registry.get_all_files():
            key = persist_key(file.pair_id, file.name)
            if (
                file.state != ModelFile.State.EXTRACT_FAILED
                or key not in checked - self._reported_available
                or self._is_leaving_staging(file)
            ):
                continue
            self._reported_available.add(key)
            self._registry.notify(lambda listener, file=file: listener.checked_root_available(file))

    def _is_leaving_staging(self, file: ModelFile) -> bool:
        """True if the root is still in staging, or its move hasn't ended."""
        pc = self._pipeline.get_pair_context_for_file(file)
        assert pc is not None
        moved = persist_key(file.pair_id, file.name) in self._pipeline.moved_file_keys
        return self._pipeline.find_overlapping_move(file.name, pc) is not None or (
            not moved and self._pipeline.in_staging(file.name, pc)
        )

    def _is_root_extracting(self, name: str, pc: PairContext) -> bool:
        """True while an extraction of `name`'s root is requested and its result isn't applied."""
        return persist_key(pc.pair_id, name.split("/", 1)[0]) in self._pipeline.pending_extraction_keys

    def _resume_held_moves(self) -> None:
        """Start each move held behind an extraction, local delete or cleanup that is done.

        The move was already due when it was held, so the row's state doesn't
        matter: a partial delete can leave the root incomplete."""
        for pc in self._pair_contexts:
            for name in list(pc.held_moves):
                if (
                    # Queued again, or a job inside it still writes there
                    pc.lftp_job_names is None
                    or any((job + "/").startswith(name + "/") for job in pc.lftp_job_names)
                    or self._pipeline.local_delete_overlaps(name, pc)
                    or self._pipeline.find_overlapping_move(name, pc) is not None
                    or self._is_root_extracting(name, pc)
                    # Validation ending starts the move
                    or persist_key(pc.pair_id, name) in self._pipeline.pending_validation_keys
                ):
                    continue
                self._pipeline.spawn_move_process(name, pc)
                try:
                    file = self._registry.get_file(name, pair_id=pc.pair_id)
                except ModelError:
                    continue
                # The move may bring no diff to drop the pending name on
                self._handle_pending_completion(file, pc)

    def _recheck_pending_completion(self, pc: PairContext) -> None:
        """Re-check each pending name once the first active scan is in the model,
        and again when the first remote listing is. Diffs before that scan were
        skipped, and a name the scan found gone may produce no new diff.

        With both in, this also drops whatever was seeded from the staging dir
        at startup that isn't a finished download: one a scan had complete is
        persisted, so it reads DOWNLOADED once the listing doesn't have it. A
        row still DEFAULT with no remote size was never seen complete.

        Reads the pair's own model: the aggregate one can leave out a staged
        local-only row when another pair with the same local_path has that name."""
        pair_model = pc.model_builder.build_model()
        for name in list(pc.pending_completion):
            try:
                file = pair_model.get_file(name, pair_id=pc.pair_id)
            except ModelError:
                # Neither listed remotely nor found locally
                pc.pending_completion.discard(name)
                continue
            if pc.remote_scan_received and file.state == ModelFile.State.DEFAULT and file.remote_size is None:
                pc.pending_completion.discard(name)
                continue
            self._handle_pending_completion(file, pc)

    def _apply_umask_modes_async(self, name: str, pc: PairContext) -> None:
        """Apply the UMASK modes to a finished download under local_path, off
        the controller thread. No-op without a UMASK, or with staging on."""
        use_staging = self._context.config.controller.use_staging and self._context.config.controller.staging_path
        if self._context.args.umask is not None and not use_staging:
            threading.Thread(
                target=apply_umask_modes,
                args=(os.path.join(pc.local_path, name), self._context.args.umask, self._logger),
                name=f"umask-{name}",
                daemon=True,
            ).start()

    def _handle_pending_completion(self, file: ModelFile | None, pc: PairContext | None) -> None:
        """Track pending_completion state for a file's new model row."""
        if file is None or pc is None or file.name not in pc.pending_completion:
            return
        if file.name in pc.deferred_post_download:
            return  # held for a nested move; _resume_deferred_post_downloads moves it
        if not pc.active_scan_received:
            # A download left in staging by a previous session has no local
            # size until the active scanner's first scan, which the first
            # remote listing can beat. Dropping it here would hide it for good.
            return
        use_staging = self._context.config.controller.use_staging and self._context.config.controller.staging_path
        # A file with no local presence and DEFAULT state means
        # it was deleted locally (e.g. stopped download whose files
        # were removed). Nothing left to track.
        if file.state == ModelFile.State.DEFAULT and file.local_size is None:
            pc.pending_completion.discard(file.name)
        elif use_staging:
            move_key = persist_key(file.pair_id, file.name)
            if (
                self._is_moved_when_settled(file)
                and move_key not in self._pipeline.moved_file_keys
                and move_key not in self._pipeline.pending_validation_keys
            ):
                # Done with extract/validate but never moved: a restart cut its
                # move short. In-session, that move is already spawned by now.
                spawned = self._pipeline.spawn_move_process(file.name, pc)
                if not spawned and move_key not in self._pipeline.moved_file_keys:
                    return  # held or refused: the active scan must keep seeing it in staging
            if file.name in pc.held_moves:
                # The active scan must keep seeing it in staging
                return
            if (
                file.state == ModelFile.State.EXTRACT_FAILED
                and self._pipeline.auto_validate_enabled
                and not self._is_moved_when_settled(file)
            ):
                # It may have failed in an earlier session, before its check passed
                self._pipeline.validation_retries.unsettled(move_key)
            # One whose extraction failed stays in staging until it is extracted or checked;
            # dropped, it would no longer be scanned and never get either (#995)
            if move_key in self._pipeline.moved_file_keys or (
                file.state in _SETTLED_STATES and file.state != ModelFile.State.EXTRACT_FAILED
            ):
                pc.pending_completion.discard(file.name)
        elif file.state == ModelFile.State.DOWNLOADED or file.state in _SETTLED_STATES:
            pc.pending_completion.discard(file.name)

    def _prune_stale_persist(self) -> None:
        """Prune extracted files list and remove persist entries for absent files."""
        self._prune_extracted_files()
        self._prune_absent_persist_entries()

    def _prune_extracted_files(self) -> None:
        """Remove extracted-file entries for files that were deleted locally."""
        remove_extracted_keys: set[str] = set()
        for pkey in self._persist.extracted_file_names:
            for _pc in self._pair_contexts:
                bare_name = strip_persist_key(pkey, _pc.pair_id)
                if bare_name != pkey or _pc.pair_id is None:
                    try:
                        file = self._registry.get_file(bare_name, pair_id=_pc.pair_id)
                        if file.state == ModelFile.State.DELETED:
                            remove_extracted_keys.add(pkey)
                    except ModelError:
                        pass
        if remove_extracted_keys:
            self._logger.info(f"Removing from extracted list: {remove_extracted_keys}")
            self._persist.extracted_file_names.difference_update(remove_extracted_keys)
            self.sync_persist_to_all_builders()

    def _prune_absent_persist_entries(self) -> None:
        """Remove persist entries for files absent from all sources."""
        # The active scan counts too: after a restart it is the only source for
        # a download left in staging whose remote copy is gone, and pruning that
        # record first would leave the download unmoved.
        all_scans_received = all(
            _pc.remote_scan_received and _pc.local_scan_received and _pc.active_scan_received
            for _pc in self._pair_contexts
        )
        if not all_scans_received:
            return
        model_keys: set[str] = set()
        for f in self._registry.get_all_files():
            model_keys.add(persist_key(f.pair_id, f.name))
        # A pair disabled at startup has no context, so no rows: keep its records
        # for when it is enabled again (#954).
        pairs_without_rows = {pair.id for pair in self._context.path_pairs_config.pairs} - {
            pc.pair_id for pc in self._pair_contexts
        }
        absent_keys: set[str] = set()
        for pkey in self._persist.downloaded_file_names:
            if pkey.partition(KEY_SEP)[0] in pairs_without_rows:
                continue
            if pkey not in model_keys and pkey not in self._pipeline.moved_file_keys:
                absent_keys.add(pkey)
        if absent_keys:
            self._logger.info(f"Persist cleanup (both absent): {absent_keys}")
            for names in self._persist.all_sets().values():
                names.difference_update(absent_keys)
            for key in absent_keys:
                self._move_retry_counts.pop(key, None)
            self.sync_persist_to_all_builders()
        self._prune_absent_nested_move_failures()

    def _prune_absent_nested_move_failures(self) -> None:
        """Drop nested move_failed keys whose row is gone (remote and local).

        Nested keys never reach downloaded_file_names, which drives the prune
        above, so they need their own pass. Called once all scans are in.
        """
        absent_keys: set[str] = set()
        for key in self._persist.move_failed_file_names:
            for pc in self._pair_contexts:
                bare_name = strip_persist_key(key, pc.pair_id)
                if bare_name == key and pc.pair_id is not None:
                    continue
                if is_nested_name(bare_name):
                    try:
                        self._registry.resolve_full_path(bare_name, pair_id=pc.pair_id)
                    except ModelError:
                        absent_keys.add(key)
                break
        if absent_keys:
            self._logger.info(f"Persist cleanup (nested move failures gone): {absent_keys}")
            self._persist.move_failed_file_names.difference_update(absent_keys)
            self.sync_persist_to_all_builders()

    def _process_extraction_failures(self, latest_failed_extractions: list[ExtractFailedResult]) -> None:
        """Process extraction failures -- mark as failed and report each one."""
        for result in latest_failed_extractions:
            self._logger.error(f"Extraction failed for '{result.name}'")
            fail_key = persist_key(result.pair_id, result.name)
            self._pipeline.pending_extraction_keys.discard(fail_key)
            self._persist.extract_failed_file_names.add(fail_key)
            self.sync_persist_to_all_builders()
            self._registry.notify(
                lambda listener, result=result: listener.extraction_failed(result.name, result.pair_id)
            )

    def _process_validation_results(
        self,
        latest_validated_results: list[ValidateCompletedResult],
        latest_failed_validations: list[ValidateFailedResult],
    ) -> None:
        """Process validation completions and failures."""
        # Process validation completions -- mark as validated
        for result in latest_validated_results:
            pkey = persist_key(result.pair_id, result.name)
            self._pipeline.pending_validation_keys.discard(pkey)
            pc = self._pipeline.find_pair_by_id(result.pair_id)
            if pc is not None and is_local_copy_deleted(result.name, pc):
                # What is left may be another copy, even one known to be Corrupt
                self._logger.info(f"Ignoring the passed validation of '{result.name}': its local copy was deleted")
                continue
            self._logger.info(f"Validation passed for '{result.name}'")
            self._pipeline.validation_retries.settled(pkey)
            self._persist.validated_file_names.add(pkey)
            self._persist.corrupt_file_names.discard(pkey)
            self.sync_persist_to_all_builders()

        # Process validation failures
        for result in latest_failed_validations:
            pkey = persist_key(result.pair_id, result.name)
            self._pipeline.pending_validation_keys.discard(pkey)
            pc = self._pipeline.find_pair_by_id(result.pair_id)
            misses_only_deleted = pc is not None and self._misses_only_deleted_files(result, pc)
            if misses_only_deleted and not result.has_errors:
                # As for a pass: it says nothing about what is left, so a Corrupt record stays
                self._logger.info(f"Ignoring the failed validation of '{result.name}': it only misses deleted files")
                continue
            self._logger.error(f"Validation failed for '{result.name}': {result.error_message}")
            if result.is_checksum_mismatch and not misses_only_deleted:
                # Checksum mismatch -- mark as corrupt
                self._pipeline.validation_retries.settled(pkey)
                self._persist.corrupt_file_names.add(pkey)
                self._persist.validated_file_names.discard(pkey)
                self.sync_persist_to_all_builders()
            else:
                # Non-mismatch failure (SSH error, etc.) -- don't mark corrupt,
                # retry later
                self._pipeline.validation_retries.failed(pkey)
                self._logger.warning(
                    f"Validation error for '{result.name}' (not marking corrupt): {result.error_message}"
                )

    @staticmethod
    def _misses_only_deleted_files(result: ValidateFailedResult, pc: PairContext) -> bool:
        """True if all the check found wrong is that files a Delete Local removed are missing.
        A wrong checksum, or a file missing for another reason, still counts (#956)."""
        deleted = tuple(name + "/" for name in pc.deleted_since_scan)
        return bool(result.missing_files) and all((file + "/").startswith(deleted) for file in result.missing_files)

    def _retry_failed_moves(self) -> None:
        """Re-spawn staging->final moves that previously failed, within the session.

        A failed move leaves the file DOWNLOADED-in-staging with its moved key
        discarded (no completed move), so a bare force_scan produces no new
        DOWNLOADED transition and the move would otherwise only retry on restart.
        Each cycle we re-spawn the move for any file still in
        move_failed_file_names that is not already moving, bounded by a per-file
        budget so a permanently-failing move does not re-spawn forever (#536).
        """
        # A count outlives its failure when the key is cleared without a requeue
        # diff (a nested re-queue, see CommandPipeline._handle_queue); drop it so
        # a later failure starts a fresh budget.
        for key in [k for k in self._move_retry_counts if k not in self._persist.move_failed_file_names]:
            del self._move_retry_counts[key]
        cfg = self._context.config.controller
        if not (cfg.use_staging and cfg.staging_path):
            return
        if not self._persist.move_failed_file_names:
            return
        for fail_key in list(self._persist.move_failed_file_names):
            # Skip files whose move is already in flight (its key is re-added to
            # moved_file_keys by spawn_move_process); we only retry idle ones.
            if fail_key in self._pipeline.moved_file_keys:
                continue
            if self._move_retry_counts.get(fail_key, 0) >= self.MAX_MOVE_RETRIES:
                continue
            self._respawn_failed_move(fail_key)

    def _respawn_failed_move(self, fail_key: str) -> None:
        """Resolve the owning pair for a failed-move key and re-spawn its move."""
        for pc in self._pair_contexts:
            bare_name = strip_persist_key(fail_key, pc.pair_id)
            # strip_persist_key returns the key unchanged when the prefix doesn't
            # match; for the default pair (pair_id None) it always matches, so
            # only treat it as this pair's file when the key is actually scoped to
            # this pair (changed) or this is the default pair.
            if bare_name == fail_key and pc.pair_id is not None:
                continue
            if (
                self._is_root_extracting(bare_name, pc)
                or self._pipeline.local_delete_overlaps(bare_name, pc)
                or self._pipeline.would_overwrite_with_partial(bare_name, pc)
            ):
                return  # still failed, so tried again next cycle
            if self._pipeline.spawn_move_process(bare_name, pc):
                self._move_retry_counts[fail_key] = self._move_retry_counts.get(fail_key, 0) + 1
                self._logger.info(
                    f"Retrying failed move for '{bare_name}' (attempt {self._move_retry_counts[fail_key]})"
                )
            elif fail_key in self._persist.move_failed_file_names:
                # Nothing left to move in staging (the move already completed in a
                # prior session, or the staging copy vanished): no real MoveProcess
                # will ever complete to clear this, so resolve it now instead of
                # leaving the file stuck in MOVE_FAILED forever (#536 follow-up).
                self._persist.move_failed_file_names.discard(fail_key)
                self.sync_persist_to_all_builders()
                self._logger.info(f"Cleared MOVE_FAILED for '{bare_name}': nothing to move in staging")
            return

    def _update_controller_status(self) -> None:
        """Update the controller status (use most recent across all pairs).

        Note: remote scans set failed/error fields; local scans don't surface errors.
        """
        for pc in self._pair_contexts:
            if pc.latest_remote_scan is not None:
                current = self._context.status.controller.latest_remote_scan_time
                if current is None or pc.latest_remote_scan.timestamp > current:
                    self._context.status.controller.latest_remote_scan_time = pc.latest_remote_scan.timestamp
                    self._context.status.controller.latest_remote_scan_failed = pc.latest_remote_scan.failed
                    self._context.status.controller.latest_remote_scan_error = pc.latest_remote_scan.error_message
            if pc.latest_local_scan is not None:
                current = self._context.status.controller.latest_local_scan_time
                if current is None or pc.latest_local_scan.timestamp > current:
                    self._context.status.controller.latest_local_scan_time = pc.latest_local_scan.timestamp

    @staticmethod
    def _record_scan_results(
        pc: PairContext, latest_remote_scan: ScannerResult | None, latest_local_scan: ScannerResult | None
    ) -> None:
        """Track the newest scan result per side.

        The last result (including a failed one) is kept across cycles with no
        new scan, so "is the remote listing trustworthy" checks like the cleanup
        guard still see the failure until a scan succeeds. A failed scan carries
        no files and does not count as "received": that flag opens the
        absent-persist prune gate, which would drop persist records for
        downloads that simply aren't visible right now.
        """
        if latest_remote_scan is not None:
            pc.latest_remote_scan = latest_remote_scan
            if not latest_remote_scan.failed:
                pc.remote_scan_received = True
        if latest_local_scan is not None:
            pc.latest_local_scan = latest_local_scan
            if not latest_local_scan.failed:
                pc.local_scan_received = True

    def _update_pair_model_state(
        self,
        pc: PairContext,
        latest_extract_statuses: ExtractStatusResult | None,
        latest_validate_statuses: ValidateStatusResult | None,
    ) -> None:
        """
        Update a single pair context's scan results, LFTP status, and model builder state.
        """
        latest_remote_scan = pc.remote_scan_process.pop_latest_result()
        latest_local_scan = pc.local_scan_process.pop_latest_result()
        latest_active_scan = pc.active_scan_process.pop_latest_result()

        self._record_scan_results(pc, latest_remote_scan, latest_local_scan)

        lftp_statuses = None
        try:
            lftp_statuses = pc.lftp.status()
        except LftpError as e:
            self._logger.warning(f"Caught lftp error (pair {pc.name}): {e!s}")

        self._detect_lftp_completions(pc, lftp_statuses)

        if latest_extract_statuses is not None:
            # Only include extract statuses for files that belong to this pair
            pc.active_extracting_file_names = [
                s.name
                for s in latest_extract_statuses.statuses
                if s.pair_id == pc.pair_id
                and s.state == ExtractStatus.State.EXTRACTING
                and persist_key(pc.pair_id, s.name) in self._persist.downloaded_file_names
            ]

        active_files = pc.active_downloading_file_names + pc.active_extracting_file_names
        active_files += list(pc.pending_completion)
        # Nested downloads in staging, finished or not: the local scan covers
        # only local_path, so this is the only scan that sees them. The builder
        # puts each on its nested row, not at the top level.
        active_files += list(pc.staged_nested)
        pc.staging_scan_requests = {
            name for name in pc.staging_scan_requests if dir_to_validate(name, pc) != pc.local_path
        }
        active_files += list(pc.staging_scan_requests - pc.pending_completion)
        pc.active_scanner.set_active_files(active_files)

        pc.model_builder.set_auto_delete_remote(bool(self._context.config.autoqueue.auto_delete_remote))

        # Likewise keep the last good listing on a failed scan: an empty remote
        # list would prune persist records and later re-queue every download;
        # an empty local list would make every download look deleted.
        if latest_remote_scan is not None and not latest_remote_scan.failed:
            remote_files = filter_excluded_files(
                latest_remote_scan.files, self._context.config.general.exclude_patterns
            )
            pc.model_builder.set_remote_files(remote_files)
        if latest_local_scan is not None and not latest_local_scan.failed:
            pc.model_builder.set_local_files(latest_local_scan.files)
            pc.local_scan_began = latest_local_scan.timestamp
        if latest_active_scan is not None:
            pc.model_builder.set_active_files(latest_active_scan.files)
            pc.active_scan_began = latest_active_scan.timestamp
            for name, ended in list(pc.jobs_ended_since_scan.items()):
                if ended <= latest_active_scan.timestamp:
                    del pc.jobs_ended_since_scan[name]
            self._note_complete_staged_files(pc)
            if not latest_active_scan.failed:
                pc.active_scan_received = True
        if lftp_statuses is not None:
            pc.model_builder.set_lftp_statuses(lftp_statuses)
        if latest_extract_statuses is not None:
            pair_statuses = [s for s in latest_extract_statuses.statuses if s.pair_id == pc.pair_id]
            pc.model_builder.set_extract_statuses(pair_statuses)
        if latest_validate_statuses is not None:
            pair_validate_statuses = [s for s in latest_validate_statuses.statuses if s.pair_id == pc.pair_id]
            pc.model_builder.set_validate_statuses(pair_validate_statuses)

    @staticmethod
    def _note_complete_staged_files(pc: PairContext) -> None:
        """Remember which files staging has complete, except where a job runs or ended
        since the scan: it may show what was there before that job."""
        if pc.effective_local_path == pc.local_path or pc.lftp_job_names is None:
            return
        busy = tuple(job + "/" for job in pc.lftp_job_names | pc.jobs_ended_since_scan.keys())
        pc.complete_in_staging.update(
            (file, size) for file, size in pc.model_builder.complete_active_files() if not (file + "/").startswith(busy)
        )

    def _forget_scanned_deletes(self) -> None:
        """Forget each Delete Local whose effect is in this cycle's scans. A pass from
        before it doesn't vouch for what is left, such as an older copy in local_path
        after a delete from staging. Not while a check of the root runs: its pass
        wouldn't either (see _process_validation_results)."""
        for pc in self._pair_contexts:
            for name, (ended, touched_staging) in list(pc.deleted_since_scan.items()):
                root = name.split("/", 1)[0]
                key = persist_key(pc.pair_id, root)
                if (
                    ended <= pc.local_scan_began
                    and (ended <= pc.active_scan_began or not touched_staging)
                    and key not in self._pipeline.pending_validation_keys
                    and not self._pipeline.has_active_command(root)  # another Delete Local of it
                ):
                    del pc.deleted_since_scan[name]
                    self._persist.validated_until_restart.discard(key)
                    if key in self._persist.validated_file_names:
                        self._persist.validated_file_names.discard(key)
                        self._pipeline.validation_retries.unsettled(key)
                        self.sync_persist_to_all_builders()

    def _detect_lftp_completions(self, pc: PairContext, lftp_statuses: list[LftpJobStatus] | None) -> None:
        """Detect ended LFTP jobs and update pending state. A job that ended may not have
        finished (Stop, an error), so it is only recorded as downloaded once a scan has it
        complete (see _handle_downloaded_file)."""
        pc.lftp_job_names = None if lftp_statuses is None else {s.name for s in lftp_statuses}
        if lftp_statuses is not None:
            current_downloading = {s.name for s in lftp_statuses if s.state == LftpJobStatus.State.RUNNING}
            just_completed = pc.prev_downloading_file_names - current_downloading
            if just_completed:
                for name in just_completed:
                    self._logger.info(f"Download job ended: {name}")
                    pc.jobs_ended_since_scan[name] = datetime.now()
                # Same "/" filter as active_downloading_file_names below, same
                # reason: pending_completion feeds active_scanner too (see the
                # comment on that assignment). A nested name slipping through
                # here got stat'd as a literal top-level path (e.g.
                # "TopDir/leaf.rar" under the local root) and injected a
                # phantom top-level entry with the full nested name baked into
                # it, distinct from the correctly nested row. Nested
                # completions are picked up by the regular recursive local
                # scan instead.
                pc.pending_completion.update(name for name in just_completed if not is_nested_name(name))
                # A nested completion never becomes a top-level DOWNLOADED diff
                # unless its whole root finishes, so its UMASK modes are applied here.
                for name in just_completed:
                    if is_nested_name(name):
                        self._apply_umask_modes_async(name, pc)
                pc.local_scan_process.force_scan()
                # Before an auto-delete can take away the listing it is checked against
                pc.active_scan_process.force_scan()

            # The active scanner is a top-level-only fast path (it stats a name
            # directly under the local root), so nested (path-containing) names
            # are excluded here regardless of the nested-navigation toggle -
            # feeding one through would inject a fake top-level entry into the
            # model. Nested downloads still get picked up by the regular
            # recursive local scan, just less often.
            pc.active_downloading_file_names = [name for name in current_downloading if not is_nested_name(name)]
            pc.prev_downloading_file_names = current_downloading

    def _spawn_nested_moves(self, pc: PairContext, turned_downloaded: Collection[str] = ()) -> None:
        """Move each nested job queued under staging from staging to local_path
        once lftp no longer lists it.

        Top-level moves start from the DOWNLOADED diff; nested rows have no
        diffs, so they start here. Driven by the queue rather than a
        running->gone transition, which a job finishing between two status
        polls (a small file, or one already complete in staging) never shows.
        The job ending doesn't mean it finished (a Stop ends it too), and the
        scan showing its last bytes can trail the job, so a name stays pending
        until the model has it complete: a stopped partial until it is queued
        again or deleted. It also waits out a move, local delete or cleanup that
        overlaps it. Runs after this cycle's scans are in the registry: a row
        from the cycle before can look complete against a remote size that has
        since grown.

        One whose root is about to move whole is left for that move instead:
        taken out first, it would leave the root incomplete in staging, never to
        be moved. `turned_downloaded` are the roots this cycle's diffs show
        turning Downloaded. The wait ends as soon as the root's move is no
        longer due, whatever the reason.
        """
        if pc.lftp_job_names is None or not pc.remote_scan_in_model:
            # After a restart the pending moves come back before the first remote
            # scan; without it in the model every row looks unresolvable.
            return
        # Sorted: a folder goes before what is inside it, and carries it along
        for name in sorted(pc.pending_nested_moves - pc.lftp_job_names):
            if not self._pipeline.in_staging(name, pc):
                # Deleted, or carried to local_path by an ancestor's move
                pc.pending_nested_moves.discard(name)
                pc.nested_moving_with_root.discard(name)
                self._pipeline.sweep_staged_nested(pc)
                continue
            if (
                any(name.startswith(job + "/") or job.startswith(name + "/") for job in pc.lftp_job_names)
                or self._pipeline.find_overlapping_move(name, pc) is not None
                or not self._pipeline.staged_nested_complete(name, pc)
            ):
                continue
            if self._root_move_due(name.split("/", 1)[0], pc, turned_downloaded):
                pc.nested_moving_with_root.add(name)
                self._persist.staged_nested_file_names.discard(persist_key(pc.pair_id, name))
            elif (
                not self._is_root_extracting(name, pc)
                and not self._pipeline.local_delete_overlaps(name, pc)
                and not any(name.startswith(job + "/") for job in pc.jobs_ended_since_scan)
                and not self._pipeline.would_overwrite_with_partial(name, pc)
            ):
                # (else an extraction, delete or cleanup is running on it, or the folder's job
                # just ended: wait for the scan that shows whether it finished,
                # and so whether its own move is due. Or the move would be refused)
                pc.pending_nested_moves.discard(name)
                pc.nested_moving_with_root.discard(name)
                self._pipeline.spawn_move_process(name, pc)

    def _root_move_due(self, root: str, pc: PairContext, turned_downloaded: Collection[str]) -> bool:
        """True only if a move of `root` out of staging is certain to be spawned:
        when its validation ends (however it ends), requested already or still
        waiting for its turn, when the local delete or cleanup holding it ends, by
        the failed-move retry, or by this cycle's Downloaded diff. Not when that
        diff leaves the move to an extraction, which may never be requested or may
        fail."""
        key = persist_key(pc.pair_id, root)
        if key in self._pipeline.moved_file_keys:
            return False
        if root in pc.held_moves:
            return True
        # Not when the check is of a copy already in local_path. A root extracted
        # meanwhile is no longer scanned; what already waits for it shows it was staged
        is_staged = pc.model_builder.has_active_root(root)
        was_staged = is_staged or any(name.startswith(root + "/") for name in pc.nested_moving_with_root)
        if key in self._pipeline.pending_validation_keys:
            return was_staged
        if key in self._persist.move_failed_file_names:
            has_retries = self._move_retry_counts.get(key, 0) < self.MAX_MOVE_RETRIES
            return has_retries and not self._pipeline.would_overwrite_with_partial(root, pc)
        if self._pipeline.find_overlapping_move(root, pc) is not None:
            return False
        # Otherwise its copy is in local_path, or split: validating staging would miss part of it
        if root in turned_downloaded:
            return is_staged and self._will_leave_staging(root, pc)
        return was_staged and self._is_waiting_for_validation(root, pc) and self._will_leave_staging(root, pc)

    def _is_waiting_for_validation(self, root: str, pc: PairContext) -> bool:
        """True if AutoValidator owes `root` a request it hasn't sent. It sends none for
        a Corrupt root, also when a manual check of one ended in an error."""
        key = persist_key(pc.pair_id, root)
        return (
            self._pipeline.validation_retries.is_owed(key)
            and key not in self._persist.corrupt_file_names
            and root not in pc.deferred_post_download
        )

    def _will_leave_staging(self, root: str, pc: PairContext) -> bool:
        """True if what `root` is waiting for ends in its move."""
        try:
            file = self._registry.get_file(root, pair_id=pc.pair_id)
        except ModelError:
            return False
        will_validate = self._auto_validator.will_validate(file)
        if file.state in self._finished_states():
            return will_validate or not self._will_auto_extract(file)
        # The remote gained a file while the root waited: it moves once that is downloaded.
        # Not a root queued again and stopped, which may stay partial: that empties the set.
        if file.state == ModelFile.State.DEFAULT:
            return any(name.startswith(root + "/") for name in pc.nested_moving_with_root)
        # Moved when the extraction is done; if it fails, when validated
        return will_validate and file.state in (ModelFile.State.EXTRACTING, ModelFile.State.EXTRACT_FAILED)

    def _note_remote_scans_in_model(self) -> None:
        """Mark each pair whose remote scan has reached the registry."""
        for pc in self._pair_contexts:
            if pc.remote_scan_received:
                pc.remote_scan_in_model = True

    def sync_persist_to_all_builders(self):
        """Push current persist state to all pair model builders, filtered by pair_id."""
        self._persist_sync.sync()
