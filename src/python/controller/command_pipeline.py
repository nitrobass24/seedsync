# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Command pipeline: queuing, dispatching, and lifecycle management.

Owns the command queue, active command/move processes, and related state.
Extracted from controller.py as part of the controller decomposition
(#394 Phase 2E).
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from queue import Queue

from common import AppOneShotProcess, Constants, Context, MultiprocessingLogger, UnrecoverableError
from lftp import LftpError
from model import ModelError, ModelFile, is_nested_name
from system import SystemScanner, SystemScannerError

from .commands import MAX_CONCURRENT_COMMAND_PROCESSES, Command, CommandProcessWrapper
from .controller_persist import ControllerPersist
from .delete import CleanupLocalProcess, DeleteLocalProcess, DeleteRemoteProcess
from .delete.delete_process import is_contained
from .exclude_patterns import parse_exclude_patterns
from .extract import ExtractProcess, ExtractRequest
from .model_registry import ModelRegistry
from .move import MoveProcess, prune_empty_staging_parents
from .pair_context import PairContext
from .persist_keys import persist_key, strip_persist_key
from .validate import ValidateProcess, ValidateRequest
from .validation_retries import ValidationRetries
from .worker_supervisor import WorkerSupervisor

_PGET_STATUS_SUFFIX = Constants.LFTP_TEMP_FILE_SUFFIX + "-pget-status"
# Longest wait before an automatic delete whose process could not be started is tried again
_MAX_START_RETRY_DELAY_IN_SECS = 60


def _find_local_only_paths(file: ModelFile) -> list[str]:
    """
    Recursively find paths (relative to the given file) of content that exists
    locally but not remotely. Once a local-only path is found, its descendants
    are not examined further since deleting it removes them too.
    """
    local_only_paths: list[str] = []

    def _walk(node: ModelFile, relative_prefix: str) -> None:
        for child in node.get_children():
            child_relative_path = os.path.join(relative_prefix, child.name) if relative_prefix else child.name
            if child.remote_size is None:
                local_only_paths.append(child_relative_path)
            elif child.is_dir:
                _walk(child, child_relative_path)

    _walk(file, "")
    return local_only_paths


def _overlaps(name: str, other: str) -> bool:
    """True if one path is the other, or lies inside it."""
    return name == other or name.startswith(other + "/") or other.startswith(name + "/")


def _is_empty_leftover(staging_path: str, local_path: str) -> bool:
    """True if staging_path is a dir with no file anywhere under it, such as one a
    nested download left behind, and local_path has the actual copy. False if part
    of it can't be listed."""
    errors: list[OSError] = []
    return (
        os.path.isdir(staging_path)
        and os.path.isdir(local_path)
        and not any(filenames for _, _, filenames in os.walk(staging_path, onerror=errors.append))
        and not errors
    )


def _is_repeat(command: Command, deferred: list[Command]) -> bool:
    """True if one of `deferred` already asks for the same."""
    return any(
        (c.action, c.filename, c.pair_id) == (command.action, command.filename, command.pair_id) for c in deferred
    )


def is_partial_copy(staged: str, local: str) -> bool:
    """True if the file `staged` is unfinished or smaller than the file `local`, or
    either can't be examined. An lftp temp file counts: `staged` doesn't exist then."""
    try:
        return os.path.exists(staged + _PGET_STATUS_SUFFIX) or os.path.getsize(staged) < os.path.getsize(local)
    except OSError:
        return True


def dir_to_validate(name: str, pc: PairContext) -> str:
    """Dir holding the copy of root `name` to validate: staging while it is there,
    other than as an empty leftover, else local_path."""
    path = os.path.join(pc.effective_local_path, name)
    if os.path.exists(path) and not _is_empty_leftover(path, os.path.join(pc.local_path, name)):
        return pc.effective_local_path
    return pc.local_path


def is_local_copy_deleted(root: str, pc: PairContext) -> bool:
    """True from the start of a Delete Local of `root`, or of something in it, until the
    model shows what is left. Not if what it deletes has no remote copy. Also while another
    pair replaces it (see CommandPipeline.forget_checks_in_shared_folder)."""
    return any(name.split("/", 1)[0] == root for name in pc.deleted_since_scan)


def _is_fully_local(file: ModelFile) -> bool:
    """True if `file`, or every remote file under it, is at full size locally."""
    if file.remote_size is None:
        return False
    if not file.is_dir:
        return file.local_size is not None and file.local_size >= file.remote_size
    return all(_is_fully_local(child) for child in file.iter_children() if child.remote_size is not None)


def _remote_listing_failure_reason(pc: PairContext, file: ModelFile) -> str | None:
    """Reason cleanup must be rejected if the remote tree isn't trustworthy, else None.

    A failed or not-yet-received remote scan cycle leaves the model with an empty
    remote tree, which would otherwise make every local child look local-only and
    let cleanup delete a folder that's actually fully mirrored.
    """
    if not pc.remote_scan_received or (pc.latest_remote_scan is not None and pc.latest_remote_scan.failed):
        return "remote listing unavailable"
    if file.remote_size is None:
        return "folder no longer exists remotely"
    return None


class CommandPipeline:
    """Owns the command queue and active command/move process lifecycle.

    All methods preserve the exact logic from their original Controller
    counterparts — this is a structural extraction, not a refactor.
    """

    def __init__(
        self,
        pair_contexts: list[PairContext],
        registry: ModelRegistry,
        persist: ControllerPersist,
        context: Context,
        password: str | None,
        mp_logger: MultiprocessingLogger,
        extract_process: WorkerSupervisor[ExtractProcess],
        validate_process: WorkerSupervisor[ValidateProcess],
        logger: logging.Logger,
        sync_persist_callback: Callable[[], None],
    ):
        self._pair_contexts = pair_contexts
        self._registry = registry
        self._persist = persist
        self._context = context
        self._password = password
        self._mp_logger = mp_logger
        self._extract_process = extract_process
        self._validate_process = validate_process
        self._logger = logger
        self.sync_persist_callback = sync_persist_callback

        # The command queue
        self.command_queue: Queue[Command] = Queue()
        # Those the last step() put back to retry, already logged
        self._deferred: list[Command] = []

        # Keep track of active command processes (shared)
        self.active_command_processes: list[CommandProcessWrapper] = []

        # Keep track of active move processes (staging -> final, shared)
        self.active_move_processes: list[MoveProcess] = []
        # Use composite keys (pair_id:name) to avoid collisions across pairs
        self.moved_file_keys: set[str] = set()

        # Roots with a validation requested and its result not applied yet. At most one
        # request each, so a key leaving the set means no result is still to come.
        self.pending_validation_keys: set[str] = set()
        # Of those, the ones a dead validate worker took with it
        self._lost_validation_keys: set[str] = set()
        self.validation_retries = ValidationRetries()
        # Roots with an extraction requested and its result not applied yet: the worker's
        # status can trail both
        self.pending_extraction_keys: set[str] = set()
        # Of those, the ones a dead extract worker took with it
        self._lost_extraction_keys: set[str] = set()

        # Worker ids already reported as dead, so a permanently-dead extract/
        # validate worker is surfaced once at ERROR rather than every cycle.
        self.__reported_dead_workers: set[int] = set()

        # (pair, full_path) of every accepted Queue that lftp has not answered a status
        # call since. The model can't show the new job before that, so commands
        # can't see it there.
        self._unconfirmed_queues: list[tuple[PairContext, str]] = []
        # See is_replaced_by_other_pair. True if the pair's own copy was still in staging
        self._replaced_keys: dict[str, bool] = {}

    def queue(self, command: Command) -> None:
        """Put a command on the queue for processing."""
        self.command_queue.put(command)

    def step(self):
        """Process commands from queue."""

        def _notify_failure(_command: Command, _msg: str):
            self._logger.warning(f"Command failed. {_msg}")
            for _callback in _command.callbacks:
                _callback.on_failure(_msg)

        deferred: list[Command] = []
        self._unconfirmed_queues = [(pc, path) for pc, path in self._unconfirmed_queues if pc.lftp_job_names is None]

        while not self.command_queue.empty():
            command = self.command_queue.get()
            if command not in self._deferred:
                self._logger.info(f"Received command {command.action!s} for file {command.filename}")

            pc = self._get_pair_context_for_command(command)
            if pc is None:
                _notify_failure(command, f"No pair context found for pair_id '{command.pair_id}'")
                continue

            try:
                file = self._resolve_command_file(command.filename, pc.pair_id)
            except ModelError:
                _notify_failure(command, f"File '{command.filename}' not found")
                continue

            success = self._dispatch_command(command, file, pc, deferred, _notify_failure)

            if not success:
                continue

            for callback in command.callbacks:
                callback.on_success()

        # A held AutoQueue Queue would download again what the user just deleted
        deleting = {
            (wrapper.deletes_local_of.pair_id, wrapper.filename)
            for wrapper in self.active_command_processes
            if wrapper.deletes_local_of is not None and wrapper.deletes_all
        }
        self._deferred = []
        for cmd in deferred:
            if cmd.action == Command.Action.QUEUE and (cmd.pair_id, cmd.filename) in deleting:
                self._logger.info(f"Dropping queue of '{cmd.filename}': a local delete of it is running")
                continue
            self._deferred.append(cmd)
            self.command_queue.put(cmd)

    def _resolve_command_file(self, filename: str, pair_id: str | None) -> ModelFile:
        """Resolve a command's filename to a ModelFile.

        Falls back to the plain top-level lookup unless nested navigation is
        enabled AND the filename looks nested (contains '/'), so behavior is
        byte-for-byte identical to before this feature when the toggle is off
        (no top-level name ever contains '/', so the plain lookup already
        raises "not found" for a nested-looking name).
        """
        if not is_nested_name(filename) or not self._context.config.controller.enable_nested_navigation:
            return self._registry.get_file(filename, pair_id=pair_id)
        return self._registry.resolve_full_path(filename, pair_id=pair_id)

    def _dispatch_command(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        deferred: list[Command],
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Dispatch a command to the appropriate handler. Returns True on success."""
        Action = Command.Action
        if command.action in (Action.EXTRACT, Action.VALIDATE) and file.parent is not None:
            _notify_failure(command, f"Nested {command.action.name} is not supported")
            return False
        if command.auto and command.action == Action.QUEUE and self._hold_queue(command, pc, deferred):
            return False
        handlers = {
            Action.QUEUE: lambda: self._handle_queue(command, file, pc, _notify_failure),
            Action.STOP: lambda: self._handle_stop(command, file, pc, _notify_failure),
            Action.EXTRACT: lambda: self._handle_extract(command, file, pc, deferred, _notify_failure),
            Action.DELETE_LOCAL: lambda: self._handle_delete_local(command, file, pc, deferred, _notify_failure),
            Action.DELETE_REMOTE: lambda: self._handle_delete_remote(command, file, pc, deferred, _notify_failure),
            Action.VALIDATE: lambda: self._handle_validate(command, file, pc, _notify_failure),
            Action.CLEANUP_LOCAL: lambda: self._handle_cleanup_local(command, file, pc, deferred, _notify_failure),
        }
        handler = handlers.get(command.action)
        if handler is None:
            return False
        return handler()

    def _handle_queue(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Handle the QUEUE action. Returns True on success, False on failure."""
        conflict = self._job_conflict(file, pc)
        if conflict is not None:
            _notify_failure(command, conflict)
            return False
        if file.remote_size is None:
            _notify_failure(command, f"File '{command.filename}' does not exist remotely")
            return False
        blocked = self._queue_blocked_reason(command.filename, pc)
        if blocked is not None:
            _notify_failure(command, blocked)
            return False
        # Before the job can create it
        starts_over = file.parent is None and file.local_size is None and not self._is_on_disk(command.filename, pc)
        try:
            exclude = parse_exclude_patterns(self._context.config.general.exclude_patterns)
            pc.lftp.queue(command.filename, file.is_dir, exclude_patterns=exclude)
        except LftpError as e:
            _notify_failure(command, f"Lftp error: {e!s}")
            return False
        if is_nested_name(command.filename):
            if pc.effective_local_path != pc.local_path:
                pc.pending_nested_moves.add(command.filename)
                pc.staged_nested.add(command.filename)
                self._persist.staged_nested_file_names.add(persist_key(pc.pair_id, command.filename))
            # A nested job's move has no requeue diff to reset it
            # (ModelUpdater._handle_requeued_file sees top-level files only).
            move_key = persist_key(pc.pair_id, command.filename)
            self.moved_file_keys.discard(move_key)
            if move_key in self._persist.move_failed_file_names:
                self._persist.move_failed_file_names.discard(move_key)
                self.sync_persist_callback()
        # What the root holds is about to change, so its last check no longer counts.
        # Nested jobs have no requeue diff, and a quick job may never show one.
        # Corrupt stays unless auto-validate or a full download will replace it: as
        # Downloaded, the root's remote copy could be deleted.
        root_key = persist_key(pc.pair_id, command.filename.split("/", 1)[0])
        outdated = [self._persist.validated_file_names]
        if self.auto_validate_enabled or starts_over:
            outdated.append(self._persist.corrupt_file_names)
        if any(root_key in names for names in outdated):
            for names in outdated:
                names.discard(root_key)
            self.sync_persist_callback()
        self.validation_retries.queued(root_key)
        self._forget_staged_files(command.filename, pc)
        # A scan begun before this shows the old files, and a quick job may never be listed
        pc.jobs_ended_since_scan[command.filename] = datetime.now()
        # The new job may change them, so they are no longer known to be complete
        queued = command.filename + "/"
        pc.nested_moving_with_root = {
            name
            for name in pc.nested_moving_with_root
            if not (name + "/").startswith(queued) and not queued.startswith(name + "/")
        }
        self._unconfirmed_queues.append((pc, file.full_path))
        self._replaced_keys.pop(root_key, None)
        # A staged download changes the shared folder only when its move starts
        if pc.effective_local_path == pc.local_path:
            self.forget_checks_in_shared_folder([command.filename], pc)
        return True

    def unconfirmed_job_names(self, pc: PairContext) -> set[str]:
        """What was queued in `pc` that lftp has not answered a status call since."""
        return {path for pair, path in self._unconfirmed_queues if pair is pc}

    @property
    def auto_validate_enabled(self) -> bool:
        return bool(self._context.config.validate.enabled and self._context.config.validate.auto_validate)

    @staticmethod
    def _is_on_disk(name: str, pc: PairContext) -> bool:
        """True if there is a local copy, partial or not. The model has none until the
        first local scan, e.g. for what AutoQueue queues right after a restart."""
        paths = [os.path.join(folder, name) for folder in (pc.effective_local_path, pc.local_path)]
        return any(os.path.exists(path) or os.path.exists(path + Constants.LFTP_TEMP_FILE_SUFFIX) for path in paths)

    def _queue_blocked_reason(self, name: str, pc: PairContext) -> str | None:
        """Why `name` can't be queued until a staging move, a local delete, a validation or
        an extraction ends, or None."""
        moving = self.find_overlapping_move(name, pc)
        if moving is not None:
            return f"A staging move is in progress for '{moving}'"
        # It would remove files of the new download too (#896)
        deleting = self.find_overlapping_local_delete(name, pc)
        if deleting is not None:
            return f"A local delete or cleanup is in progress for '{deleting}'"
        # The result would be recorded for the root, new files included (#881)
        root = name.split("/", 1)[0]
        if persist_key(pc.pair_id, root) in self.pending_validation_keys:
            return f"A validation is in progress for '{root}'"
        # Its end starts the root's move, which would take along what lftp is writing
        if persist_key(pc.pair_id, root) in self.pending_extraction_keys:
            return f"An extraction is in progress for '{root}'"
        return None

    def _hold_queue(self, command: Command, pc: PairContext, deferred: list[Command]) -> bool:
        """Defer an AutoQueue Queue that is blocked for now. True if it was. A
        validation can start the root's staging move, so all are waited out."""
        blocked = self._queue_blocked_reason(command.filename, pc)
        if blocked is None:
            return False
        # AutoQueue sends one each time the remote grows; one job covers them all
        if not _is_repeat(command, deferred):
            if command not in self._deferred:
                self._logger.info(f"Holding queue of '{command.filename}': {blocked}")
            deferred.append(command)
        return True

    def find_overlapping_move(self, name: str, pc: PairContext) -> str | None:
        """Name of an in-flight staging move for this pair that `name` is, lies
        inside, or contains, or None."""
        for move_process in self.active_move_processes:
            if move_process.pair_id != pc.pair_id:
                continue
            moving = move_process.file_name
            if _overlaps(name, moving):
                return moving
        return None

    def find_overlapping_local_delete(self, name: str, pc: PairContext) -> str | None:
        """Name of what a running Delete Local or Cleanup Local of this pair works
        on, if `name` is it, lies inside it, or contains it, or None."""
        for wrapper in self.active_command_processes:
            if wrapper.deletes_local_of is pc and _overlaps(name, wrapper.filename):
                return wrapper.filename
        return None

    def local_delete_overlaps(self, name: str, pc: PairContext) -> bool:
        """True while find_overlapping_local_delete finds one. A move must wait for it."""
        return self.find_overlapping_local_delete(name, pc) is not None

    def _job_conflict(self, file: ModelFile, pc: PairContext) -> str | None:
        """`_find_active_job_conflict`, plus accepted Queues that the model
        can't show as active yet."""
        conflict = self._find_active_job_conflict(file)
        if conflict is not None:
            return conflict
        path = file.full_path
        for pair, queued in self._unconfirmed_queues:
            if pair is pc and _overlaps(path, queued):
                return f"'{queued}' was just queued, which overlaps '{path}'"
        return None

    @staticmethod
    def _iter_active_descendants(file: ModelFile) -> Iterator[ModelFile]:
        """BFS over `file`'s descendants, yielding each independently active
        (Queued/Downloading) node.

        Each yielded node is the root of one independently active subtree (a
        standalone nested job); its own children aren't independently active
        while it is (no new job can start under an already-active node), so
        we don't descend past it - stopping it stops everything beneath it
        via the same lftp job.
        """
        active_states = (ModelFile.State.QUEUED, ModelFile.State.DOWNLOADING)
        frontier = deque(file.get_children())
        while frontier:
            descendant = frontier.popleft()
            if descendant.state in active_states:
                yield descendant
            else:
                frontier.extend(descendant.get_children())

    @staticmethod
    def _find_active_job_conflict(file: ModelFile) -> str | None:
        """Check for ancestor/descendant job conflicts before queuing or
        deleting `file`.

        If any ancestor is already queued/downloading, its mirror job owns
        `file`: a new nested job would race it, and a delete would pull files
        out from under it. Conversely, if anything inside a directory is
        queued/downloading, a new job on the directory would race it and a
        delete would remove an in-flight download. Returns a failure message,
        or None if there's no conflict.
        """
        active_states = (ModelFile.State.QUEUED, ModelFile.State.DOWNLOADING)
        ancestor = file.parent
        while ancestor is not None:
            if ancestor.state in active_states:
                return f"'{ancestor.full_path}' is already queued/downloading, which includes '{file.full_path}'"
            ancestor = ancestor.parent
        if file.is_dir:
            descendant = next(CommandPipeline._iter_active_descendants(file), None)
            if descendant is not None:
                return f"'{descendant.full_path}' inside this folder is already queued/downloading"
        return None

    @staticmethod
    def _find_active_nested_descendants(file: ModelFile) -> list[ModelFile]:
        """Find independently active (Queued/Downloading) descendants of `file`.

        See `_iter_active_descendants` for why we don't descend past an
        active node.
        """
        return list(CommandPipeline._iter_active_descendants(file))

    def _handle_stop(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Handle the STOP action. Returns True on success, False on failure."""
        if file.state in (ModelFile.State.DOWNLOADING, ModelFile.State.QUEUED):
            try:
                killed = pc.lftp.kill(command.filename)
            except LftpError as e:
                _notify_failure(command, f"Lftp error: {e!s}")
                return False
            if not killed:
                _notify_failure(
                    command,
                    f"File '{command.filename}' has no independent download job to stop "
                    "(it may be downloading as part of its parent folder)",
                )
                return False
            return True

        # "Stop Nested Downloads": a folder (top-level or nested) whose own
        # job isn't active but has independently active nested descendants.
        if self._context.config.controller.enable_nested_navigation and file.is_dir:
            nested_active = self._find_active_nested_descendants(file)
            if nested_active:
                return self._handle_stop_nested_descendants(command, nested_active, pc, _notify_failure)

        _notify_failure(command, f"File '{command.filename}' is not Queued or Downloading")
        return False

    def _handle_stop_nested_descendants(
        self,
        command: Command,
        nested_active: list[ModelFile],
        pc: PairContext,
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Stop every independently-active nested job under a folder whose own
        job isn't active. Tries every job even if one fails, and fails the
        command if any kill raised. A job lftp no longer has (it finished on
        its own since the last scan) counts as stopped, unless none of the
        jobs could be found at all.
        """
        any_killed = False
        errors: list[str] = []
        for descendant in nested_active:
            try:
                killed = pc.lftp.kill(descendant.full_path)
            except LftpError as e:
                errors.append(f"'{descendant.full_path}': {e!s}")
                continue
            any_killed = any_killed or killed
        if errors:
            message = (
                f"Failed to stop {len(errors)} of {len(nested_active)} nested downloads "
                f"in '{command.filename}': " + "; ".join(errors)
            )
            self._logger.error(message)
            _notify_failure(command, message)
            return False
        if not any_killed:
            _notify_failure(command, f"No nested download jobs found to stop in '{command.filename}'")
            return False
        return True

    def _handle_extract(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        deferred: list[Command],
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Handle the EXTRACT action. Returns True on success, False on failure/deferred."""
        pkey = persist_key(pc.pair_id, file.name)
        # The row can trail the request. One at a time, so a key leaving the set means none runs
        state = ModelFile.State.EXTRACTING if pkey in self.pending_extraction_keys else file.state
        # A pass turns the row Validated, which AutoQueue sends no new Extract for
        if command.auto and state == ModelFile.State.VALIDATING:
            deferred.append(command)
            return False
        if state not in (
            ModelFile.State.DEFAULT,
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
            ModelFile.State.VALIDATED,
            ModelFile.State.CORRUPT,
        ) or (command.auto and state == ModelFile.State.DEFAULT):  # sent again once it is Downloaded
            _notify_failure(command, f"File '{command.filename}' in state {state!s} cannot be extracted")
            return False
        # Extraction overwrites files in the folder a nested job is writing to, and a move
        # would take the archives away and delete what is extracted to staging (#950)
        conflict = self._job_conflict(file, pc)
        moving = self.find_overlapping_move(command.filename, pc)
        if conflict is None and moving is not None:
            conflict = f"A staging move is in progress for '{moving}'"
        if conflict is not None:
            if command.auto:  # AutoQueue sends it once, when the row turns Downloaded
                deferred.append(command)
                return False
            _notify_failure(command, conflict)
            return False
        if command.auto and is_local_copy_deleted(command.filename, pc):
            deferred.append(command)
            return False
        if file.local_size is None:
            _notify_failure(command, f"File '{command.filename}' does not exist locally")
            return False
        self._persist.extract_failed_file_names.discard(pkey)
        self.sync_persist_callback()
        req = self._build_extract_request(file, pc)
        self._extract_process.extract(req)
        self.pending_extraction_keys.add(pkey)
        return True

    def _handle_delete_local(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        deferred: list[Command],
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Handle the DELETE_LOCAL action. Returns True on success, False on failure/deferred."""
        if len(self.active_command_processes) >= MAX_CONCURRENT_COMMAND_PROCESSES:
            self._logger.debug(
                "Deferring %s for '%s': %d active processes at cap",
                command.action,
                command.filename,
                len(self.active_command_processes),
            )
            deferred.append(command)
            return False
        if file.state not in (
            ModelFile.State.DEFAULT,
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
            ModelFile.State.VALIDATED,
            ModelFile.State.CORRUPT,
        ):
            _notify_failure(
                command,
                f"Local file '{command.filename}' cannot be deleted in state {file.state!s}",
            )
            return False
        conflict = self._job_conflict(file, pc)
        if conflict is not None:
            _notify_failure(command, conflict)
            return False
        moving = self.find_overlapping_move(command.filename, pc)
        if moving is not None:
            _notify_failure(command, f"A staging move is in progress for '{moving}'")
            return False
        if file.local_size is None:
            _notify_failure(command, f"File '{command.filename}' does not exist locally")
            return False
        delete_path, staged_nested_path = self._local_copy_dirs(command.filename, pc)
        touched_staging = delete_path != pc.local_path or staged_nested_path is not None
        checked_pairs = self._pairs_with_checked_copy(command.filename, delete_path, pc)

        def post_callback(touched_staging: bool = touched_staging, _pc: PairContext = pc) -> None:
            # Noted first, so the forced scans count as begun after it
            for checked in checked_pairs:
                touched = checked.deleted_since_scan[command.filename][1]
                checked.deleted_since_scan[command.filename] = (datetime.now(), touched)
            _pc.local_scan_process.force_scan()
            if touched_staging:
                _pc.active_scan_process.force_scan()
                self.sweep_staged_nested(_pc)

        process = self._start_process(
            lambda: DeleteLocalProcess(
                local_path=delete_path, file_name=command.filename, second_local_path=staged_nested_path
            ),
            "local delete",
            command,
            deferred,
            _notify_failure,
        )
        if process is None:
            return False
        command_wrapper = CommandProcessWrapper(
            process=process,
            post_callback=post_callback,
            filename=command.filename,
            deletes_local_of=pc,
            deletes_all=True,
        )
        self.active_command_processes.append(command_wrapper)
        for checked in checked_pairs:
            # A second click can start another one meanwhile, for the copy the first leaves
            touched = checked.deleted_since_scan.get(command.filename, (None, False))[1]
            touched = touched or (touched_staging and checked is pc)
            checked.deleted_since_scan[command.filename] = (datetime.max, touched)
            root_key = persist_key(checked.pair_id, command.filename.split("/", 1)[0])
            self._persist.validated_until_restart.add(root_key)
        return True

    def _pairs_with_checked_copy(self, name: str, delete_path: str, pc: PairContext) -> list[PairContext]:
        """The pairs whose checks may have covered the copy of `name` in `delete_path`:
        `pc`, and those with the same local_path. A check covers only what has a remote
        copy, which isn't known before the first remote scan."""

        def is_checked(pair: PairContext) -> bool:
            if not pair.remote_scan_in_model:
                return True
            try:
                return self._resolve_command_file(name, pair.pair_id).remote_size is not None
            except ModelError:
                return False

        deleted_from = os.path.realpath(delete_path)
        return [
            pair
            for pair in self._pair_contexts
            if (pair is pc or os.path.realpath(pair.local_path) == deleted_from) and is_checked(pair)
        ]

    def forget_checks_in_shared_folder(self, names: Iterable[str], pc: PairContext) -> None:
        """Drop the Validated and Extracted records other pairs with the same local_path hold
        for `names`, which a download or staging move of `pc` is replacing (#966). As after a
        Delete Local, those pairs trust no check until a scan begun after this call. Repeated
        while the job or move is seen running, so that scan can begin just before it ends; what
        then follows starts after it ended.

        Disabled pairs have no context: Controller drops their records at startup."""
        names = list(names)
        if not names:
            return
        folder = os.path.realpath(pc.local_path)
        changed = False
        for pair in self._pair_contexts:
            if pair is pc or os.path.realpath(pair.local_path) != folder:
                continue
            own_downloads = {
                job.split("/", 1)[0] for job in pair.last_known_job_names | self.unconfirmed_job_names(pair)
            }
            for name in names:
                root = name.split("/", 1)[0]
                ended, touched_staging = pair.deleted_since_scan.get(name, (datetime.min, False))
                pair.deleted_since_scan[name] = (max(ended, datetime.now()), touched_staging)
                pair.replaced_since_scan.add(name)
                key = persist_key(pair.pair_id, root)
                if key in self._persist.validated_file_names:
                    self.validation_retries.unsettled(key)
                for records in (self._persist.validated_file_names, self._persist.extracted_file_names):
                    if key in records:
                        changed = True
                        records.discard(key)
                        if root not in own_downloads:
                            self._replaced_keys[key] = self.in_staging(root, pair)
        if changed:
            self.sync_persist_callback()

    def is_replaced_by_other_pair(self, file: ModelFile) -> bool:
        """True if another pair downloaded over the checked copy of root `file`, until its own
        pair queues it: what its row shows meanwhile isn't a download of its own. Except
        Validated, if its own copy was still in staging then: that reports its move."""
        own_staged = self._replaced_keys.get(persist_key(file.pair_id, file.name))
        return own_staged is not None and not (own_staged and file.state == ModelFile.State.VALIDATED)

    def _handle_delete_remote(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        deferred: list[Command],
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Handle the DELETE_REMOTE action. Returns True on success, False on failure/deferred."""
        if command.auto and _is_repeat(command, [c for c in deferred if c.auto]):
            return False  # AutoQueue sends one for each finished state; one delete covers them all
        if command.auto and (
            # The file may be downloading again; the model can't show it until lftp answers
            pc.lftp_job_names is None
            # Its local copy is being deleted, or was and the model doesn't show it yet
            or self.has_active_command(command.filename)
            or is_local_copy_deleted(command.filename, pc)
            # Its move is due but waits, so the copy in staging may be the only one
            or command.filename in pc.held_moves
        ):
            deferred.append(command)
            return False
        if len(self.active_command_processes) >= MAX_CONCURRENT_COMMAND_PROCESSES:
            self._logger.debug(
                "Deferring %s for '%s': %d active processes at cap",
                command.action,
                command.filename,
                len(self.active_command_processes),
            )
            deferred.append(command)
            return False
        if file.state not in (
            ModelFile.State.DEFAULT,
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
            ModelFile.State.VALIDATED,
            ModelFile.State.CORRUPT,
            ModelFile.State.DELETED,
        ):
            _notify_failure(
                command,
                f"Remote file '{command.filename}' cannot be deleted in state {file.state!s}",
            )
            return False
        conflict = self._job_conflict(file, pc)
        if conflict is not None:
            _notify_failure(command, conflict)
            return False
        if file.remote_size is None:
            _notify_failure(command, f"File '{command.filename}' does not exist remotely")
            return False
        if command.recheck is not None and not command.recheck(file):
            _notify_failure(command, f"Remote file '{command.filename}' is no longer ready for auto-delete")
            return False
        process = self._start_process(
            lambda: DeleteRemoteProcess(
                remote_address=self._context.config.lftp.remote_address,  # type: ignore[arg-type]
                remote_username=self._context.config.lftp.remote_username,  # type: ignore[arg-type]
                remote_password=self._password,
                remote_port=self._context.config.lftp.remote_port,  # type: ignore[arg-type]
                remote_path=pc.remote_path,
                file_name=command.filename,
            ),
            "remote delete",
            command,
            deferred,
            _notify_failure,
        )
        if process is None:
            return False
        command_wrapper = CommandProcessWrapper(
            process=process, post_callback=pc.remote_scan_process.force_scan, filename=command.filename
        )
        self.active_command_processes.append(command_wrapper)
        return True

    def _handle_cleanup_local(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        deferred: list[Command],
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Handle the CLEANUP_LOCAL action. Returns True on success, False on failure/deferred.

        Deletes any descendant with remote_size is None, stopping at the first
        local-only ancestor (deleting it removes its descendants too). Operates
        on the staging dir instead of local_path when the file is still staged,
        and on both when only nested downloads under it are.
        """
        if len(self.active_command_processes) >= MAX_CONCURRENT_COMMAND_PROCESSES:
            self._logger.debug(
                "Deferring %s for '%s': %d active processes at cap",
                command.action,
                command.filename,
                len(self.active_command_processes),
            )
            deferred.append(command)
            return False
        if not file.is_dir:
            _notify_failure(command, f"File '{command.filename}' is not a directory")
            return False
        if file.state not in (
            ModelFile.State.DEFAULT,
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
            ModelFile.State.VALIDATED,
            ModelFile.State.CORRUPT,
        ):
            _notify_failure(
                command,
                f"Local contents of '{command.filename}' cannot be cleaned up in state {file.state!s}",
            )
            return False
        if file.local_size is None:
            _notify_failure(command, f"File '{command.filename}' does not exist locally")
            return False
        blocked_reason = self._cleanup_blocked_reason(command, file, pc)
        if blocked_reason is not None:
            _notify_failure(command, blocked_reason)
            return False
        local_only_paths = _find_local_only_paths(file)
        if not local_only_paths:
            _notify_failure(command, f"No local-only content found in '{command.filename}'")
            return False
        cleanup_path, staged_nested_path = self._local_copy_dirs(command.filename, pc)
        # CleanupLocalProcess refuses this too, but only once the user was told it started
        for root in (cleanup_path, staged_nested_path):
            if root is not None and not is_contained(root, os.path.join(root, command.filename)):
                _notify_failure(command, f"Cannot clean up '{command.filename}': it is outside the download folder")
                return False
        touched_staging = cleanup_path != pc.local_path or staged_nested_path is not None

        def post_callback(touched_staging: bool = touched_staging, _pc: PairContext = pc) -> None:
            _pc.local_scan_process.force_scan()
            if touched_staging:
                _pc.active_scan_process.force_scan()
                self.sweep_staged_nested(_pc)

        process = self._start_process(
            lambda: CleanupLocalProcess(
                local_path=cleanup_path,
                file_name=command.filename,
                relative_paths=local_only_paths,
                second_local_path=staged_nested_path,
            ),
            "local cleanup",
            command,
            deferred,
            _notify_failure,
        )
        if process is None:
            return False
        command_wrapper = CommandProcessWrapper(
            process=process, post_callback=post_callback, filename=command.filename, deletes_local_of=pc
        )
        self.active_command_processes.append(command_wrapper)
        return True

    def _start_process(
        self,
        create: Callable[[], AppOneShotProcess],
        description: str,
        command: Command,
        deferred: list[Command],
        _notify_failure: Callable[[Command, str], None],
    ) -> AppOneShotProcess | None:
        """Create and start a delete or cleanup process. None if the system is out of
        file descriptors, processes or memory for it: the command fails, or is retried
        later if AutoQueue sent it, as it isn't sent again."""
        if time.monotonic() < command.not_before:
            deferred.append(command)
            return None
        process = None
        try:
            process = create()
            process.set_mp_log_queue(self._mp_logger.queue, self._mp_logger.log_level)
            process.start()
        except OSError as exc:
            if process is not None:
                process.close_queues()
            message = f"Failed to start {description} for '{command.filename}': {exc!s}"
            if not command.retry_delay:
                # No traceback: the web log cache would keep the process's file descriptors open
                self._logger.error(message)
            if command.auto:
                command.retry_delay = min(max(2, 2 * command.retry_delay), _MAX_START_RETRY_DELAY_IN_SECS)
                command.not_before = time.monotonic() + command.retry_delay
                deferred.append(command)
            else:
                _notify_failure(command, message)
            return None
        return process

    def _local_copy_dirs(self, name: str, pc: PairContext) -> tuple[str, str | None]:
        """Where `name`'s local copy is: staging while it is there, else local_path.

        With nested downloads staged under `name`, staging/<name> exists just to
        hold them once local_path has `name` too. The copy is then local_path's,
        and the staging dir is returned second (None otherwise). A staging dir
        without files is no copy when local_path has one."""
        staging = self._pair_staging_dir(pc)
        if staging is None or not self.in_staging(name, pc):
            return pc.local_path, None
        holds_nested = any(staged.startswith(name + "/") for staged in pc.staged_nested)
        if holds_nested and os.path.exists(os.path.join(pc.local_path, name)):
            return pc.local_path, staging
        if _is_empty_leftover(os.path.join(staging, name), os.path.join(pc.local_path, name)):
            return pc.local_path, None
        return staging, None

    def _cleanup_blocked_reason(self, command: Command, file: ModelFile, pc: PairContext) -> str | None:
        """Why cleanup of `file` must be rejected right now, or None.

        Blocked while a job inside or above the folder is active (an
        in-flight download's partial files look local-only), while a staging
        move overlaps it (both would change the same tree), while the remote
        listing can't be trusted, and when another pair may own files in it.
        """
        conflict = self._job_conflict(file, pc)
        if conflict is not None:
            return conflict
        moving = self.find_overlapping_move(command.filename, pc)
        if moving is not None:
            return f"A staging move is in progress for '{moving}'"
        remote_failure_reason = _remote_listing_failure_reason(pc, file)
        if remote_failure_reason is not None:
            return f"Cannot clean up '{command.filename}': {remote_failure_reason}"
        shared_reason = self._shared_folder_reason(command.filename, pc)
        if shared_reason is not None:
            return f"Cannot clean up '{command.filename}': {shared_reason}"
        return None

    def _shared_folder_reason(self, name: str, pc: PairContext) -> str | None:
        """Reason cleanup of `name` could delete another pair's files, or None. What is
        missing from `pc`'s remote can be from a pair with the same local_path. One that
        only sees its root locally has no row (see ModelUpdater._build_aggregate_model)."""
        root = name.split("/", 1)[0]
        local_path = os.path.realpath(pc.local_path)
        for pair in self._pair_contexts:
            if pair is pc or os.path.realpath(pair.local_path) != local_path:
                continue
            if not pair.remote_scan_in_model:
                return f"remote listing of '{pair.name}' unavailable"
            try:
                self._registry.get_file(root, pair_id=pair.pair_id)
            except ModelError:
                # No row yet if its remote copy is gone and it had no local scan since startup
                if persist_key(pair.pair_id, root) not in self._persist.downloaded_file_names:
                    continue
            return f"'{pair.name}' uses the same local folder and has, or had, '{root}'"
        # Nothing is known about what a pair has in its configured folder unless it runs there:
        # not if it is disabled, or was added or changed since startup (#953)
        cleaned = os.path.realpath(os.path.join(pc.local_path, name))
        running = {(pair.pair_id, os.path.realpath(pair.local_path)) for pair in self._pair_contexts}
        for pair in self._context.path_pairs_config.pairs:
            folder = os.path.realpath(pair.local_path)
            if pair.id == pc.pair_id or (pair.id, folder) in running:
                continue
            if os.path.commonpath([cleaned, folder]) in (cleaned, folder):
                return (
                    f"it may hold files of '{pair.name}', a path pair that is not running "
                    "in its overlapping local folder"
                )
        return None

    def _handle_validate(
        self,
        command: Command,
        file: ModelFile,
        pc: PairContext,
        _notify_failure: Callable[[Command, str], None],
    ) -> bool:
        """Handle the VALIDATE action. Returns True on success, False on failure."""
        if not self._context.config.validate.enabled:
            _notify_failure(command, "Validation is not enabled in config")
            return False
        if file.state not in (
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
            ModelFile.State.VALIDATED,
            ModelFile.State.CORRUPT,
        ):
            _notify_failure(command, f"File '{command.filename}' in state {file.state!s} cannot be validated")
            return False
        if file.local_size is None:
            _notify_failure(command, f"File '{command.filename}' does not exist locally")
            return False
        if file.remote_size is None:
            _notify_failure(command, f"File '{command.filename}' does not exist remotely")
            return False
        unscanned = self.request_staging_scan(file.name, pc)
        if unscanned is not None:
            _notify_failure(command, unscanned)
            return False
        pkey = persist_key(pc.pair_id, file.name)
        # Corrupt stays until the check passes: if it errors, nothing vouches for the file
        self._persist.validated_file_names.discard(pkey)
        self.sync_persist_callback()
        self.validation_retries.reset(pkey)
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
        if self.needs_validation_request(pkey):
            self._validate_process.validate(req)
            self.validation_requested(pkey)
        return True

    def request_staging_scan(self, name: str, pc: PairContext) -> str | None:
        """Why root `name` can't be validated yet, or None. The check would read its copy in
        staging while its row still shows the one in local_path, so this has it scanned there."""
        if dir_to_validate(name, pc) == pc.local_path or pc.model_builder.has_active_root(name):
            pc.unreadable_in_staging.pop(name, None)
            return None
        moving = self.find_overlapping_move(name, pc)
        if moving is not None:
            return f"A staging move is in progress for '{moving}'"
        # The root's copy in staging would hide its files in local_path, beside this one
        for nested in sorted(pc.staged_nested - pc.nested_moving_with_root):
            if nested.startswith(name + "/"):
                return f"Cannot validate '{name}' while '{nested}' is in staging"
        if name not in pc.staging_scan_requests:
            unreadable = f"The staging copy of '{name}' can't be read"
            # Until the next scan, so a big tree isn't walked every cycle
            if pc.unreadable_in_staging.get(name) == pc.active_scan_began:
                return unreadable
            scanner = SystemScanner(pc.effective_local_path)
            scanner.set_lftp_temp_suffix(Constants.LFTP_TEMP_FILE_SUFFIX)
            try:
                scanner.scan_single(name)
            except (OSError, SystemScannerError) as e:  # such an OSError would end the active scanner
                if name not in pc.unreadable_in_staging:
                    self._logger.warning(f"Not validating '{name}': its staging copy can't be read: {e!s}")
                pc.unreadable_in_staging[name] = pc.active_scan_began
                return unreadable
            pc.staging_scan_requests.add(name)
        return f"The staging copy of '{name}' has not been scanned yet, try again in a moment"

    def has_active_command(self, root: str) -> bool:
        """True while a delete or cleanup of `root`, or of something in it, runs. They don't
        record their pair: another pair's root of the same name counts too."""
        return any(cp.filename.split("/", 1)[0] == root for cp in self.active_command_processes)

    def cleanup(self):
        """
        Cleanup the list of active commands and do any callbacks
        :return:
        """
        still_active_processes: list[CommandProcessWrapper] = []
        for command_process in self.active_command_processes:
            if command_process.process.is_alive():
                still_active_processes.append(command_process)
            else:
                command_process.post_callback()
                try:
                    command_process.process.propagate_exception()
                except Exception:
                    self._logger.error(
                        "Command process failed for '%s': %s",
                        command_process.filename,
                        command_process.process.name,
                        exc_info=True,
                    )
        self.active_command_processes = still_active_processes

        still_active_moves: list[MoveProcess] = []
        for move_process in self.active_move_processes:
            if move_process.is_alive():
                still_active_moves.append(move_process)
            else:
                self._finalize_move_process(move_process)
                # Reap the finished process now (join + close its queues) so its
                # FDs are released immediately. It is dropped from
                # active_move_processes below, so Controller.exit() never sees it
                # and would otherwise leak its queue FDs until shutdown.
                move_process.join()
                move_process.close_queues()
        self.active_move_processes = still_active_moves

    def _finalize_move_process(self, move_process: MoveProcess) -> None:
        """Finalize a completed move: surface failures, discard key on failure, rescan.

        A move can fail two ways: by raising (propagate_exception) or by
        reporting a MoveFailedResult on its failed queue (silent return paths
        such as a vanished source or a size mismatch). In both cases the moved
        key is discarded so the next model-update cycle re-spawns the move
        (in-session retry, #536) and the file is surfaced as MOVE_FAILED so it is
        not silently shown as done. A successful move clears any prior MOVE_FAILED.
        """
        failed = False
        try:
            move_process.propagate_exception()
        except Exception:
            self._logger.warning("Move process failed: %s", move_process.name, exc_info=True)
            failed = True
        for result in move_process.pop_failed():
            self._logger.error(f"Move failed for '{result.name}': {result.error_message}")
            failed = True
        move_key = persist_key(move_process.pair_id, move_process.file_name)
        if failed:
            # Discard the moved key so the next cycle re-spawns the move (retry),
            # and surface the failure as a visible MOVE_FAILED model state.
            self.moved_file_keys.discard(move_key)
            self._persist.move_failed_file_names.add(move_key)
            self.sync_persist_callback()
        else:
            # Move succeeded -- clear any prior failure so the file proceeds normally.
            if move_key in self._persist.move_failed_file_names:
                self._persist.move_failed_file_names.discard(move_key)
                self.sync_persist_callback()
        # The move only changed the owning pair's local_path, so rescan just that
        # pair; fall back to all pairs only if the owner can't be located.
        owner = next((pc for pc in self._pair_contexts if pc.pair_id == move_process.pair_id), None)
        if owner is not None:
            staging = self._pair_staging_dir(owner)
            if not failed:
                self._forget_staged_files(move_process.file_name, owner)
            if not failed and staging is not None and is_nested_name(move_process.file_name):
                prune_empty_staging_parents(staging, move_process.file_name, owner.pending_nested_moves)
            self.sweep_staged_nested(owner)
            owner.local_scan_process.force_scan()
        else:
            for pc in self._pair_contexts:
                pc.local_scan_process.force_scan()

    def propagate_exceptions(self):
        """
        Propagate any exceptions from child processes/threads to this thread
        :return:
        """
        for pc in self._pair_contexts:
            try:
                pc.lftp.raise_pending_error()
            except LftpError as e:
                error_str = str(e)
                # Only errors that need a settings change stop the controller.
                # Other "Access failed" variants (No such file: the remote moved
                # a file mid-download, #793) end that job and the next scan
                # reconciles the model.
                permanent_patterns = ["Login failed:", "Access failed: Permission denied"]
                if any(p in error_str for p in permanent_patterns):
                    raise UnrecoverableError(error_str) from e
                self._logger.warning(f"Caught lftp error: {error_str}")
            pc.active_scan_process.propagate_exception()
            pc.local_scan_process.propagate_exception()
            pc.remote_scan_process.propagate_exception()
        self._mp_logger.propagate_exception()
        # A fault in an extract/validate worker that surfaces outside its
        # per-task guard (OOM, queue corruption, run_init/run_cleanup bug)
        # must degrade that feature only, not kill the whole controller.
        # Isolate each worker so one dead worker doesn't stop the other or
        # halt all downloads.
        try:
            self._extract_process.propagate_exception()
        except Exception:
            self._logger.warning("Extract worker process failed: %s", self._extract_process.name, exc_info=True)
        try:
            self._validate_process.propagate_exception()
        except Exception:
            self._logger.warning("Validate worker process failed: %s", self._validate_process.name, exc_info=True)
        # propagate_exception() consumes the queued fault once, so report the dead
        # state once at ERROR (per supervisor) to keep the degradation visible,
        # then recreate the worker so extract/validate resumes without a full
        # service restart (#535). The supervisor swaps in the fresh worker so the
        # pipeline and updater (which share the same supervisor) both see it.
        self.__report_if_worker_dead(self._extract_process, "Extract")
        self.__report_if_worker_dead(self._validate_process, "Validate")
        if self._extract_process.recreate_if_dead():
            self._lost_extraction_keys.update(self.pending_extraction_keys)
        if self._validate_process.recreate_if_dead():
            self._lost_validation_keys.update(self.pending_validation_keys)
            # The new worker reports nothing until it gets a request, so the row the
            # dead one was checking would stay Validating
            for pc in self._pair_contexts:
                pc.model_builder.set_validate_statuses([])

    def __report_if_worker_dead(
        self, worker: WorkerSupervisor[ExtractProcess] | WorkerSupervisor[ValidateProcess], feature: str
    ) -> None:
        # Dedupe on the live worker instance, not the supervisor: the supervisor's
        # id is stable across recreate_if_dead(), so keying on it would suppress the
        # ERROR for every death after the first. A recreated worker is a new
        # instance (new id), so its later death is reported again (#535 follow-up).
        worker_id = id(worker.worker)
        if worker_id in self.__reported_dead_workers:
            return
        try:
            alive = worker.is_alive()
        except (ValueError, AssertionError):
            # Never started or already closed — treat as not-running.
            alive = False
        if not alive:
            self.__reported_dead_workers.add(worker_id)
            self._logger.error(
                "%s worker process %s has died and will be restarted; %s will resume automatically.",
                feature,
                worker.name,
                feature.lower(),
            )

    def needs_validation_request(self, key: str) -> bool:
        """False while the live worker still owes a result for `key`."""
        return key not in self.pending_validation_keys or key in self._lost_validation_keys

    def validation_requested(self, key: str) -> None:
        """Wait for the result of a request just sent. The live worker has it, so
        it isn't lost with a dead one, whatever that one was asked."""
        self.pending_validation_keys.add(key)
        self._lost_validation_keys.discard(key)

    def release_lost_extractions(self) -> None:
        """Stop waiting for results that died with the extract worker. Called once those it
        did deliver are applied: until then a new Extract is refused, or one could end its wait."""
        self.pending_extraction_keys -= self._lost_extraction_keys
        self._lost_extraction_keys.clear()

    def release_lost_validations(self) -> None:
        """Stop waiting for results that died with the validate worker, and move
        those files as after any other validation error. Called once the results
        it did deliver are applied. One being downloaded again stays in staging.
        While lftp's status is unknown, so is that: the file is kept for the next
        cycle. AutoValidator requests the released ones again, after their move."""
        undecided: set[str] = set()
        for key in self._lost_validation_keys & self.pending_validation_keys:
            for pc in self._pair_contexts:
                name = strip_persist_key(key, pc.pair_id)
                if name != key or pc.pair_id is None:
                    if pc.lftp_job_names is None:
                        undecided.add(key)
                    elif name not in pc.lftp_job_names:
                        self.spawn_deferred_move(pc.pair_id, name)
                    break
            if key not in undecided:
                self.pending_validation_keys.discard(key)
                self.validation_retries.worker_died(key)
        self._lost_validation_keys = undecided

    def spawn_deferred_move(self, pair_id: str | None, file_name: str):
        """Spawn the staging->final move for a file whose validation just finished.

        Only acts when staging is enabled; looks up the owning pair context by pair_id.
        """
        cfg = self._context.config.controller
        if not (cfg.use_staging and cfg.staging_path):
            return
        pc = self.find_pair_by_id(pair_id)
        if pc is None:
            self._logger.warning(f"Cannot spawn deferred move for '{file_name}': pair '{pair_id}' not found")
            return
        self.spawn_move_process(file_name, pc)

    def spawn_move_process(self, file_name: str, pc: PairContext) -> bool:
        """Spawn a MoveProcess to move a file from staging to the final local_path.

        Returns True if a move process was actually spawned, False if the call was
        a no-op (already moved / in flight, staging disabled, or nothing left in
        staging) or the move was held or refused. A retry of a failed move uses this to tell
        a real retry from a resolved no-op so it can clear a stale MOVE_FAILED state (#536 follow-up).

        Unfinished nested downloads under file_name stay in staging.

        Refused while it would put a partial copy over a better one (see
        would_overwrite_with_partial).

        Held while its root is being extracted (#950), or a local delete or cleanup
        overlaps file_name, and started by ModelUpdater._resume_held_moves after it.
        Callers moving a nested name or retrying a failed move keep their own record,
        and check pending_extraction_keys and local_delete_overlaps first.
        """
        pc.held_moves.discard(file_name)  # added back below if it must still wait
        pair_id = pc.pair_id
        move_key = persist_key(pair_id, file_name)
        if not is_local_copy_deleted(file_name, pc):  # likewise; a delete has its own use for it
            self._persist.validated_until_restart.discard(move_key)
        if move_key in self.moved_file_keys:
            self._logger.debug(f"Skipping move for {file_name} - already moved")
            return False

        dest_path = pc.local_path
        staging_source = self._pair_staging_dir(pc)
        if staging_source is None:
            self._logger.debug(f"Skipping move for {file_name} - staging is not enabled")
            return False

        # Skip if the file doesn't exist in staging (e.g. already moved in a prior session)
        staging_file = os.path.join(staging_source, file_name)
        if not os.path.exists(staging_file):
            self._logger.debug(f"Skipping move for {file_name} - not found in staging")
            self.moved_file_keys.add(move_key)
            return False

        # Before looking for partial files: the extraction may be writing one
        if persist_key(pair_id, file_name.split("/", 1)[0]) in self.pending_extraction_keys:
            self._logger.info(f"Holding move for {file_name}: an extraction is running on it")
            # A restart would cut the extraction short. Saved as Validated, the root would then
            # move with what was written so far. As Downloaded, auto-extract extracts it again
            # first. An extraction that auto-extract would not request is not repeated (#997).
            # Corrupt is saved: forgotten, it could let the good remote copy be deleted. So that
            # root does move after a restart, maybe with a partial extracted file (#997)
            self._persist.validated_until_restart.add(move_key)
            pc.held_moves.add(file_name)
            return False

        if self.would_overwrite_with_partial(file_name, pc):
            return False

        if self.local_delete_overlaps(file_name, pc):
            self._logger.info(f"Holding move for {file_name}: a local delete or cleanup is running on it")
            pc.held_moves.add(file_name)
            return False

        process = MoveProcess(
            source_path=staging_source,
            dest_path=dest_path,
            file_name=file_name,
            pair_id=pair_id,
            umask=self._context.args.umask,
            leave_in_staging=self._unfinished_staged_nested(file_name, pc),
        )
        process.set_mp_log_queue(self._mp_logger.queue, self._mp_logger.log_level)
        # Start before publishing bookkeeping: if start() raises we must not leave
        # a stale move_key (which would block every future retry of this move) or
        # a never-started process in active_move_processes (cleanup() would then
        # join()/close_queues() it and raise AssertionError).
        process.start()
        self.moved_file_keys.add(move_key)
        # What a scan still finds there is half moved, or a nested download left behind
        pc.staging_scan_requests.discard(file_name)
        self.active_move_processes.append(process)
        self.forget_checks_in_shared_folder([file_name], pc)
        self._logger.info(f"Spawned move process for {file_name} (staging -> local)")
        return True

    def would_overwrite_with_partial(self, name: str, pc: PairContext) -> bool:
        """True if moving `name` would put a partial file over a better one in local_path.

        Its state can't tell: until a scan of staging lists a root, its row shows the
        local_path copy, and a partial an older version recorded, or whose remote files
        went one by one (#917), reads Downloaded too. A refusal stands
        until the next scan, so a big tree isn't walked every cycle."""
        staging = self._pair_staging_dir(pc)
        if staging is None:
            return False
        scans = (pc.local_scan_began, pc.active_scan_began)
        if pc.refused_moves.get(name) == scans:
            return True
        partial = self._find_partial_file(name, staging, pc)
        if partial is None:
            pc.refused_moves.pop(name, None)
            return False
        if name not in pc.refused_moves:
            self._logger.warning(f"Not moving '{name}' out of staging: '{partial}' is not known to be complete there")
        pc.refused_moves[name] = scans
        return True

    def _find_partial_file(self, name: str, staging: str, pc: PairContext) -> str | None:
        """A file of `name` in staging that is unfinished, or smaller than the one in
        local_path it would replace, or None. Not one that is still as a scan had it
        complete, nor one of the nested downloads the move leaves behind."""
        top = os.path.join(staging, name)
        paths = [os.path.join(folder, file) for folder, _, files in os.walk(top) for file in files]
        if not os.path.isdir(top):
            paths = [path for path in (top, top + _PGET_STATUS_SUFFIX) if os.path.isfile(path)]
        left_behind = [f"{name}/{nested}" for nested in self._unfinished_staged_nested(name, pc)]
        for path in paths:
            staged = path.removesuffix(_PGET_STATUS_SUFFIX).removesuffix(Constants.LFTP_TEMP_FILE_SUFFIX)
            file = os.path.relpath(staged, staging)
            if any(_overlaps(file, nested) for nested in left_behind):
                continue
            if path.endswith(_PGET_STATUS_SUFFIX):
                return file
            local = os.path.join(pc.local_path, file)
            if not os.path.exists(local) or not is_partial_copy(staged, local):
                continue
            with contextlib.suppress(OSError):  # gone meanwhile
                if path == staged and os.path.getsize(path) == pc.complete_in_staging.get(file):
                    continue
            return file
        return None

    @staticmethod
    def _forget_staged_files(name: str, pc: PairContext) -> None:
        """What staging has of `name` is about to change, or has moved."""
        pc.complete_in_staging = {
            file: size for file, size in pc.complete_in_staging.items() if not _overlaps(file, name)
        }
        pc.refused_moves = {other: scans for other, scans in pc.refused_moves.items() if not _overlaps(other, name)}

    def staged_nested_complete(self, name: str, pc: PairContext) -> bool:
        """True if the model has every remote file of nested download `name`
        at full size locally. A row that can't be resolved isn't complete.

        The model's local sizes come from the scanner, which reads pget's
        status file, and its remote tree has the exclude patterns applied."""
        if name in pc.nested_moving_with_root:
            return True
        if not pc.model_builder.has_staged_nested(name):
            # Not scanned in staging yet: the row would show local_path's copy
            return False
        try:
            return _is_fully_local(self._registry.resolve_full_path(name, pair_id=pc.pair_id))
        except ModelError:
            return False

    def _unfinished_staged_nested(self, file_name: str, pc: PairContext) -> list[str]:
        """Paths relative to file_name of the staged nested downloads under it
        that aren't complete."""
        prefix = file_name + "/"
        return [
            name[len(prefix) :]
            for name in pc.staged_nested
            if name.startswith(prefix) and not self.staged_nested_complete(name, pc)
        ]

    def in_staging(self, name: str, pc: PairContext) -> bool:
        """True if `name`, or its lftp temp file, is in the pair's staging dir."""
        staging = self._pair_staging_dir(pc)
        if staging is None:
            return False
        path = os.path.join(staging, name)
        return os.path.exists(path) or os.path.exists(path + Constants.LFTP_TEMP_FILE_SUFFIX)

    def sweep_staged_nested(self, pc: PairContext) -> None:
        """Forget staged nested downloads that are no longer pending and no
        longer in staging (moved, deleted, or carried along by an ancestor's move)."""
        # A name still pending stays: a queued job has nothing in staging yet
        gone = [
            name
            for name in pc.staged_nested
            if self._pair_staging_dir(pc) is None
            or (name not in pc.pending_nested_moves and not self.in_staging(name, pc))
        ]
        pc.staged_nested.difference_update(gone)
        self._persist.staged_nested_file_names.difference_update(persist_key(pc.pair_id, name) for name in gone)

    def _get_pair_context_for_command(self, command: Command) -> PairContext | None:
        """Find the pair context for a command based on pair_id."""
        return self.find_pair_by_id(command.pair_id)

    def get_pair_context_for_file(self, file: ModelFile) -> PairContext | None:
        """Find the pair context that owns a ModelFile based on its pair_id."""
        for pc in self._pair_contexts:
            if pc.pair_id == file.pair_id:
                return pc
        return None

    def find_pair_by_id(self, pair_id: str | None) -> PairContext | None:
        """Find the pair context by pair_id.
        Returns default (first) pair when pair_id is None.
        Returns None when pair_id is provided but not found.
        """
        if pair_id:
            for pc in self._pair_contexts:
                if pc.pair_id == pair_id:
                    return pc
            return None
        return self._pair_contexts[0] if self._pair_contexts else None

    def _pair_staging_dir(self, pc: PairContext) -> str | None:
        """Return the per-pair staging directory, or None if staging is disabled."""
        cfg = self._context.config.controller
        if not (cfg.use_staging and cfg.staging_path):
            return None
        return os.path.join(cfg.staging_path, pc.pair_id) if pc.pair_id else cfg.staging_path  # type: ignore[arg-type]

    def _build_extract_request(self, file: ModelFile, pc: PairContext) -> ExtractRequest:
        """Build an ExtractRequest with the correct pair-specific paths."""
        # Determine output directory
        if self._context.config.controller.use_local_path_as_extract_path:
            extract_out_dir = pc.local_path
        else:
            extract_out_dir = self._context.config.controller.extract_path  # type: ignore[assignment]

        # When staging is enabled, archives live in the staging subdir
        pair_staging = self._pair_staging_dir(pc)
        if pair_staging:
            out_dir_path = pair_staging
            out_dir_path_fallback = extract_out_dir
        else:
            out_dir_path = extract_out_dir
            out_dir_path_fallback = None

        local_path_fallback = None
        if pc.effective_local_path != pc.local_path:
            local_path_fallback = pc.local_path

        return ExtractRequest(
            model_file=file,
            local_path=pc.effective_local_path,
            out_dir_path=out_dir_path,  # type: ignore[arg-type]
            pair_id=pc.pair_id,
            local_path_fallback=local_path_fallback,
            out_dir_path_fallback=out_dir_path_fallback,
            # Perhaps partial, with no remote copy to finish it from: it would fail the rest
            skip_paths=pc.model_builder.staged_only_paths(),
        )
