# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Requests the automatic validation of downloaded roots."""

from __future__ import annotations

import logging
import os

from common import Context
from model import ModelFile

from .command_pipeline import CommandPipeline
from .model_registry import ModelRegistry
from .pair_context import PairContext
from .persist_keys import persist_key
from .validate import ValidateProcess, ValidateRequest
from .worker_supervisor import WorkerSupervisor

# A root in one of these has no validation result (Validated and Corrupt take
# precedence in ModelBuilder) and nothing running on it
_UNCHECKED_STATES = frozenset(
    {ModelFile.State.DOWNLOADED, ModelFile.State.EXTRACTED, ModelFile.State.EXTRACT_FAILED},
)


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

    def _is_enabled(self) -> bool:
        return bool(self._context.config.validate.enabled and self._context.config.validate.auto_validate)

    def will_validate(self, file: ModelFile) -> bool:
        """True if a Downloaded root gets validated, so its staging move waits for that."""
        return self._is_enabled() and file.remote_size is not None

    def request_due(self) -> None:
        """Request the validation of every root that is due one."""
        if not self._is_enabled():
            return
        pairs = {pc.pair_id: pc for pc in self._pair_contexts}
        for file in self._registry.get_all_files():
            if file.state not in _UNCHECKED_STATES or file.remote_size is None or file.local_size is None:
                continue
            pkey = persist_key(file.pair_id, file.name)
            if pkey in self._pipeline.pending_validation_keys:
                continue
            # Before the checks for a hold: a held root is owed its validation even if
            # auto-extract changes its state meanwhile
            if not self._pipeline.validation_retries.is_due(pkey, downloaded=file.state == ModelFile.State.DOWNLOADED):
                continue
            pc = pairs[file.pair_id]
            if not self._is_held(file.name, pc):
                self._request(file, pkey, pc)

    def _is_held(self, name: str, pc: PairContext) -> bool:
        # Without this cycle's lftp status the row may predate a job just queued on it
        if pc.lftp_job_names is None or name in pc.deferred_post_download:
            return True
        cfg = self._context.config.controller
        return bool(cfg.use_staging and cfg.staging_path) and (
            self._pipeline.find_overlapping_move(name, pc) is not None
        )

    def _request(self, file: ModelFile, pkey: str, pc: PairContext) -> None:
        # Where the root is: staging, or local_path once it (or nested moves that
        # made up all of it) has been moved there
        staged = os.path.exists(os.path.join(pc.effective_local_path, file.name))
        req = ValidateRequest(
            name=file.name,
            is_dir=file.is_dir,
            pair_id=pc.pair_id,
            local_path=pc.effective_local_path if staged else pc.local_path,
            remote_path=pc.remote_path,
            algorithm=self._context.config.validate.algorithm,  # type: ignore[arg-type]
            remote_address=self._context.config.lftp.remote_address,  # type: ignore[arg-type]
            remote_username=self._context.config.lftp.remote_username,  # type: ignore[arg-type]
            remote_password=self._password,
            remote_port=self._context.config.lftp.remote_port,  # type: ignore[arg-type]
        )
        self._validate_process.validate(req)
        self._pipeline.pending_validation_keys.add(pkey)
        self._logger.info(f"Auto-queued validation for '{file.name}'")
