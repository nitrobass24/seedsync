# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Requests the automatic validation of downloaded roots."""

from __future__ import annotations

import logging

from common import Context
from model import ModelFile

from .command_pipeline import CommandPipeline, dir_to_validate, is_local_copy_deleted
from .model_registry import ModelRegistry
from .pair_context import PairContext
from .persist_keys import persist_key
from .validate import ValidateProcess, ValidateRequest
from .worker_supervisor import WorkerSupervisor

# A root in one of these has nothing running on it and no validation result (Validated and
# Corrupt take precedence in ModelBuilder). Except that Extract Failed hides a pass, but
# then ValidationRetries owes it nothing
_UNCHECKED_STATES = frozenset(
    {ModelFile.State.DOWNLOADED, ModelFile.State.EXTRACTED, ModelFile.State.EXTRACT_FAILED},
)

_Due = tuple[ModelFile, str, PairContext]


class AutoValidator:
    """Requests validations from what the model shows each cycle, not from a state
    change: a request that is held, lost or failed leaves no later change to react to."""

    def __init__(
        self,
        pair_contexts: list[PairContext],
        pipeline: CommandPipeline,
        registry: ModelRegistry,
        validate_process: WorkerSupervisor[ValidateProcess],
        context: Context,
        password: str | None,
        logger: logging.Logger,
    ):
        self._pair_contexts = pair_contexts
        self._pipeline = pipeline
        self._registry = registry
        self._validate_process = validate_process
        self._context = context
        self._password = password
        self._logger = logger
        # The automatic request whose result isn't in yet
        self._requested_key: str | None = None

    def _is_enabled(self) -> bool:
        return bool(self._context.config.validate.enabled and self._context.config.validate.auto_validate)

    def will_validate(self, file: ModelFile) -> bool:
        """True if a Downloaded root gets validated, so its staging move waits for that."""
        return self._is_enabled() and file.remote_size is not None

    def request_due(self) -> None:
        """Request the next validation that is due, unless one is still running.

        One at a time, because a root can't be queued while its validation is pending,
        and a dead worker or a changed setting should affect only the root being checked.
        """
        if self._requested_key is not None and self._pipeline.needs_validation_request(self._requested_key):
            self._requested_key = None
        if not self._is_enabled():
            return
        # Collected even while one is running: this also notes which roots are owed a
        # validation, which auto-extract can hide later by changing their state
        due = self._find_due()
        if self._requested_key is not None:
            return
        for file, pkey, pc in sorted(due, key=self._priority):
            if not self._is_held(file.name, pc):
                self._request(file, pkey, pc)
                return

    def _find_due(self) -> list[_Due]:
        pairs = {pc.pair_id: pc for pc in self._pair_contexts}
        due: list[_Due] = []
        for file in self._registry.get_all_files():
            if file.state not in _UNCHECKED_STATES or file.remote_size is None or file.local_size is None:
                continue
            pkey = persist_key(file.pair_id, file.name)
            if not self._pipeline.needs_validation_request(pkey):
                continue
            if self._pipeline.validation_retries.is_due(pkey, downloaded=file.state == ModelFile.State.DOWNLOADED):
                due.append((file, pkey, pairs[file.pair_id]))
        return due

    def _priority(self, due: _Due) -> tuple[bool, float]:
        """New downloads and roots waiting in staging before the files that were already
        there, then never tried before retries."""
        file, pkey, pc = due
        retries = self._pipeline.validation_retries
        is_new = retries.was_queued(pkey) or file.name in pc.pending_completion
        return not is_new, retries.not_before(pkey)

    def _is_held(self, name: str, pc: PairContext) -> bool:
        """True while something is about to change the root's files, or is doing so."""
        # Without this cycle's lftp status the row may predate a job just queued on it
        if pc.lftp_job_names is None or name in pc.deferred_post_download:
            return True
        # A nested download that is running, or in staging away from the rest of the root.
        # One that leaves staging with the root must not hold it: it waits for the root.
        apart = set[str]() if pc.model_builder.has_active_root(name) else pc.staged_nested - pc.nested_moving_with_root
        if any(nested.startswith(name + "/") for nested in pc.lftp_job_names | apart):
            return True
        if self._pipeline.has_active_command(name) or is_local_copy_deleted(name, pc):
            return True
        if self._pipeline.request_staging_scan(name, pc) is not None:
            return True
        cfg = self._context.config.controller
        return bool(cfg.use_staging and cfg.staging_path) and (
            self._pipeline.find_overlapping_move(name, pc) is not None
        )

    def _request(self, file: ModelFile, pkey: str, pc: PairContext) -> None:
        req = ValidateRequest(
            name=file.name,
            is_dir=file.is_dir,
            pair_id=pc.pair_id,
            local_path=dir_to_validate(file.name, pc),
            remote_path=pc.remote_path,
            algorithm=self._context.config.validate.algorithm,  # type: ignore[arg-type]
            remote_address=self._context.config.lftp.remote_address,  # type: ignore[arg-type]
            remote_username=self._context.config.lftp.remote_username,  # type: ignore[arg-type]
            remote_password=self._password,
            remote_port=self._context.config.lftp.remote_port,  # type: ignore[arg-type]
            exclude_patterns=self._context.config.general.exclude_patterns,
        )
        self._validate_process.validate(req)
        self._pipeline.validation_requested(pkey)
        self._requested_key = pkey
        self._logger.info(f"Auto-queued validation for '{file.name}'")
