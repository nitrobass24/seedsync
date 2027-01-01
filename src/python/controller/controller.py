# Copyright 2017, Inderpreet Singh, All rights reserved.

from __future__ import annotations

import contextlib
import os
import threading
from collections.abc import Callable, Iterator, Set

from common import AppProcess, Constants, Context, MultiprocessingLogger, PathPair
from lftp import Lftp, LftpError
from model import IModelListener, Model, ModelFile

from .command_pipeline import CommandPipeline, is_partial_copy
from .commands import MAX_CONCURRENT_COMMAND_PROCESSES, Command, CommandProcessWrapper
from .controller_persist import ControllerPersist

# my libs
from .extract import ExtractProcess
from .model_builder import ModelBuilder
from .model_registry import ModelRegistry
from .model_updater import ModelUpdater
from .pair_context import ControllerError, PairContext, configure_lftp, validate_config
from .persist_keys import strip_persist_key
from .persist_sync import PersistSync
from .scan import ActiveScanner, LocalScanner, RemoteScanner, ScannerProcess
from .validate import ValidateProcess
from .worker_supervisor import WorkerSupervisor

# Anything torn down in Controller.exit(): a raw worker AppProcess or a WorkerSupervisor
# wrapping one (both expose terminate/join/is_alive/close_queues/name).
_TerminableWorker = AppProcess | WorkerSupervisor[ExtractProcess] | WorkerSupervisor[ValidateProcess]


def staged_top_level_names(staging_dir: str) -> set[str]:
    """Names of the top-level entries in staging_dir, as download names.

    lftp's "<name>.lftp" temp file is listed as <name>; its
    "<name>.lftp-pget-status" progress file is skipped. A missing dir lists
    nothing. Anything else left in the dir is listed too: ModelUpdater drops
    what turns out not to be a download once the first remote listing is in.
    """
    try:
        entries = os.listdir(staging_dir)
    except FileNotFoundError:
        return set()
    suffix = Constants.LFTP_TEMP_FILE_SUFFIX
    return {entry.removesuffix(suffix) for entry in entries if not entry.endswith(suffix + "-pget-status")}


def restore_staged_nested(persist: ControllerPersist, pair_id: str | None, staging_dir: str) -> set[str]:
    """Names of the pair's nested downloads a previous session left in
    staging_dir. Persisted names no longer there are forgotten."""
    names: set[str] = set()
    for key in list(persist.staged_nested_file_names):
        name = strip_persist_key(key, pair_id)
        if name == key and pair_id is not None:
            continue  # another pair's
        path = os.path.join(staging_dir, name)
        if os.path.exists(path) or os.path.exists(path + Constants.LFTP_TEMP_FILE_SUFFIX):
            names.add(name)
        else:
            persist.staged_nested_file_names.discard(key)
    return names


def holds_top_level_download(staging_dir: str, name: str, staged_nested: set[str]) -> bool:
    """False if staging_dir/name is a dir with no file in it, other than those of
    the nested downloads in staged_nested: left empty by a delete or a move, or
    there only to hold nested downloads."""
    if not os.path.isdir(os.path.join(staging_dir, name)):
        return True
    nested = tuple(path for path in staged_nested if path.startswith(name + "/"))
    suffix = Constants.LFTP_TEMP_FILE_SUFFIX
    for dirpath, _, filenames in os.walk(os.path.join(staging_dir, name)):
        for filename in filenames:
            if filename.endswith(suffix + "-pget-status"):
                continue
            path = os.path.relpath(os.path.join(dirpath, filename), staging_dir)
            path = path.removesuffix(suffix)
            if not any(path == other or path.startswith(other + "/") for other in nested):
                return True
    return False


def hides_local_files(staged_root: str, local_root: str) -> bool:
    """True if local_root has a file that staged_root lacks, or has only in part:
    scanning the staging copy in its place would hide it. A link counts as
    one, and so does a file or dir that can't be examined: this must not stop startup."""
    errors: list[OSError] = []
    for dirpath, dirnames, filenames in os.walk(local_root, onerror=errors.append):
        if any(os.path.islink(os.path.join(dirpath, name)) for name in [*dirnames, *filenames]):
            return True
        for filename in filenames:
            path = os.path.join(dirpath, filename)
            staged = os.path.join(staged_root, os.path.relpath(path, local_root))
            if is_partial_copy(staged, path):  # also if it isn't in staging
                return True
    # A missing dir, such as local_root itself, has nothing to hide
    return any(not isinstance(error, FileNotFoundError) for error in errors)


class Controller:
    """
    Top-level class that controls the behaviour of the app
    """

    # Re-exported from .commands so existing Controller.Command,
    # Controller.CommandProcessWrapper, and Controller.MAX_CONCURRENT_COMMAND_PROCESSES
    # references resolve to the same objects shared with CommandPipeline.
    Command = Command
    CommandProcessWrapper = CommandProcessWrapper
    MAX_CONCURRENT_COMMAND_PROCESSES = MAX_CONCURRENT_COMMAND_PROCESSES

    def __init__(self, context: Context, persist: ControllerPersist):
        self.__context = context
        self.__persist = persist
        self.logger = context.logger.getChild("Controller")

        # Password for SSH: None means log in with the key
        self.__password = context.config.lftp.remote_password if not context.config.lftp.use_ssh_key else None

        # Validate required config fields before building anything
        self._validate_config()

        # The model registry (shared across all pairs, thread-safe)
        _model = Model()
        _model.set_base_logger(self.logger)
        self.__registry = ModelRegistry(_model)

        # Setup multiprocess logging (shared)
        self.__mp_logger = MultiprocessingLogger(self.logger)

        # Build pair contexts (persist state is seeded after updater creation below)
        self.__pair_contexts: list[PairContext] = self._build_pair_contexts()

        # Setup extract process (global -- extraction is local-only).
        # The supervisor holds the live worker plus a factory so a dead worker
        # can be recreated in place (#535); the pipeline and updater share this
        # same supervisor, so a swap re-wires all three readers at once.
        self.__extract_process: WorkerSupervisor[ExtractProcess] = WorkerSupervisor(
            factory=ExtractProcess, logger=self.logger, feature="Extract"
        )
        self.__extract_process.set_mp_log_queue(self.__mp_logger.queue, self.__mp_logger.log_level)

        # Setup validate process (global -- validation uses SSH to remote)
        self.__validate_process: WorkerSupervisor[ValidateProcess] = WorkerSupervisor(
            factory=ValidateProcess, logger=self.logger, feature="Validate"
        )
        self.__validate_process.set_mp_log_queue(self.__mp_logger.queue, self.__mp_logger.log_level)

        # Persist sync is a standalone collaborator so the pipeline and updater
        # share the exact same instance with no construction-order placeholder.
        self.__persist_sync = PersistSync(self.__pair_contexts, self.__persist)

        # Command pipeline owns the queue, active processes, and move state.
        self.__pipeline = CommandPipeline(
            pair_contexts=self.__pair_contexts,
            registry=self.__registry,
            persist=self.__persist,
            context=self.__context,
            password=self.__password,
            mp_logger=self.__mp_logger,
            extract_process=self.__extract_process,
            validate_process=self.__validate_process,
            logger=self.logger,
            sync_persist_callback=self.__persist_sync.sync,
        )

        # Model updater owns the per-cycle update loop
        self.__updater = ModelUpdater(
            pair_contexts=self.__pair_contexts,
            persist=self.__persist,
            pipeline=self.__pipeline,
            registry=self.__registry,
            extract_process=self.__extract_process,
            validate_process=self.__validate_process,
            context=self.__context,
            password=self.__password,
            logger=self.logger,
            persist_sync=self.__persist_sync,
        )

        # Seed each builder with filtered persist state
        self.__persist_sync.sync()

        # Flag for hot-reloading LFTP tuning settings (set from REST thread)
        self.__needs_lftp_reconfigure = threading.Event()

        self.__started = False

    def _validate_config(self) -> None:
        validate_config(self.__context)

    def _build_pair_contexts(self) -> list[PairContext]:
        """
        Build a PairContext for each configured path pair.
        If no path pairs are configured, create a single default pair from config.lftp
        for backward compatibility.
        """
        pairs = self.__context.path_pairs_config.pairs
        enabled_pairs = [p for p in pairs if p.enabled]
        self._forget_checks_in_shared_folders(pairs)

        if not enabled_pairs:
            if pairs:
                # All configured pairs are disabled — signal idle state
                self.__context.status.controller.no_enabled_pairs = True
                self.logger.warning("All path pairs are disabled. Enable a pair in Settings to start syncing.")
                return []
            # Backward compatibility: no path pairs configured, use config.lftp
            remote_path = self.__context.config.lftp.remote_path
            local_path = self.__context.config.lftp.local_path
            if remote_path is None or local_path is None:
                missing = [
                    name
                    for name, val in [("Lftp.remote_path", remote_path), ("Lftp.local_path", local_path)]
                    if val is None
                ]
                fields = ", ".join(missing)
                raise ControllerError(
                    f"No path pairs configured and {fields} not set. "
                    f"Configure at least one path pair in Settings, or set {fields}."
                )
            return [
                self._create_pair_context(
                    pair_id=None,
                    name="Default",
                    remote_path=remote_path,
                    local_path=local_path,
                )
            ]

        self.__context.status.controller.no_enabled_pairs = False
        contexts: list[PairContext] = []
        for pair in enabled_pairs:
            contexts.append(
                self._create_pair_context(
                    pair_id=pair.id, name=pair.name, remote_path=pair.remote_path, local_path=pair.local_path
                )
            )
        return contexts

    def _forget_checks_in_shared_folders(self, pairs: list[PathPair]) -> None:
        """Drop the Validated and Extracted records of disabled pairs whose local folder an
        enabled pair uses: it can replace the files they are about, and enabled again, the
        pair would auto-delete remote copies on the strength of them (#954)."""
        in_use = {os.path.realpath(pair.local_path) for pair in pairs if pair.enabled}
        for pair in pairs:
            if not pair.enabled and os.path.realpath(pair.local_path) in in_use:
                for names in (self.__persist.validated_file_names, self.__persist.extracted_file_names):
                    names.difference_update([key for key in names if strip_persist_key(key, pair.id) != key])

    def _may_be_unmounted(self, pair_id: str | None, local_path: str) -> bool:
        """True if a pair with records has its missing folder at, above or below local_path.
        It may be on an unmounted disk: created, it would scan as empty and lose them (#916).
        A new pair's folder may just not exist yet."""
        records = set[str]().union(*self.__persist.all_sets().values())
        target = os.path.realpath(local_path)
        pairs = [(pair.id, pair.local_path) for pair in self.__context.path_pairs_config.pairs]
        for other_id, other_path in [(pair_id, local_path), *pairs]:
            folder = os.path.realpath(other_path)
            if os.path.exists(folder):
                continue
            if os.path.commonpath([target, folder]) in (target, folder) and any(
                other_id is None or strip_persist_key(key, other_id) != key for key in records
            ):
                return True
        return False

    def _create_pair_context(self, pair_id: str | None, name: str, remote_path: str, local_path: str) -> PairContext:
        """
        Create a fully wired PairContext with its own LFTP, scanners, and model builder.
        """
        pair_label = name or pair_id or "default"
        pair_logger = self.logger.getChild(f"Pair[{pair_label}]")
        # With a saved file damaged the records or pairs are unknown, and the controller won't
        # start. The next start creates what is missing, unless it may be unmounted
        may_create_folders = not self.__context.status.server.damaged_files

        # Determine effective local path: use staging_path when staging is enabled
        # Each pair gets its own staging subdirectory to prevent cross-pair collisions
        if self.__context.config.controller.use_staging and self.__context.config.controller.staging_path:
            if pair_id:
                effective_local_path = os.path.join(self.__context.config.controller.staging_path, pair_id)  # type: ignore[arg-type]
            else:
                effective_local_path = self.__context.config.controller.staging_path  # type: ignore[arg-type]
            if may_create_folders:
                os.makedirs(effective_local_path, exist_ok=True)
        else:
            effective_local_path = local_path

        if may_create_folders and not self._may_be_unmounted(pair_id, local_path):
            with contextlib.suppress(OSError):  # the local scan reports it
                os.makedirs(local_path, exist_ok=True)

        # LFTP instance. Transfer port: SSH/SFTP control port for sftp, the
        # dedicated FTPS port for ftps (the Lftp class falls back to ``port``
        # when remote_ftp_port is None under ftps).
        lftp_cfg = self.__context.config.lftp
        transfer_port = lftp_cfg.remote_ftp_port if lftp_cfg.protocol == "ftps" else lftp_cfg.remote_port
        lftp = Lftp(
            address=lftp_cfg.remote_address,  # type: ignore[arg-type]
            port=transfer_port,  # type: ignore[arg-type]
            user=lftp_cfg.remote_username,  # type: ignore[arg-type]
            # FTPS has no key login: it needs the password even when SSH uses the key
            password=lftp_cfg.remote_password if lftp_cfg.protocol == "ftps" else self.__password,
            protocol=lftp_cfg.protocol,  # type: ignore[arg-type]
            remote_ftp_port=lftp_cfg.remote_ftp_port,  # type: ignore[arg-type]
            ssl_verify_certificate=lftp_cfg.ftp_ssl_verify_certificate,  # type: ignore[arg-type]
        )
        lftp.set_base_logger(pair_logger)
        lftp.set_base_remote_dir_path(remote_path)
        lftp.set_base_local_dir_path(effective_local_path)
        self._configure_lftp(lftp)

        # Scanners. Both always recognise lftp temp files, whatever
        # use_temp_file is set to: the setting is hot-applied to lftp
        # (_LFTP_TUNING_KEYS), so it can change after these are built, and
        # temp files from an earlier interrupted download can outlive it.
        # pending_completion is in memory only: re-seed it with what a previous
        # session left in staging (finished or stopped), so the active scanner
        # shows it and a finished one still gets its move. The scanner gets the
        # names now so its first scan covers them: ModelUpdater holds off on
        # pending_completion until that scan.
        left_in_staging: set[str] = set()
        staged_nested: set[str] = set()
        if effective_local_path != local_path:
            staged_nested = restore_staged_nested(self.__persist, pair_id, effective_local_path)
            # A top-level name holding nested downloads is scanned through them
            # when it is there only for them, or lacks files it has in local_path:
            # its staging copy would stand in for the local_path one and hide those.
            nested_roots = {path.split("/", 1)[0] for path in staged_nested}
            left_in_staging = {
                name
                for name in staged_top_level_names(effective_local_path)
                if holds_top_level_download(effective_local_path, name, staged_nested)
                and not (
                    name in nested_roots
                    and hides_local_files(os.path.join(effective_local_path, name), os.path.join(local_path, name))
                )
            }
        active_scanner = ActiveScanner(
            effective_local_path,
            lftp_temp_suffix=Constants.LFTP_TEMP_FILE_SUFFIX,
            initial_files=sorted(left_in_staging | staged_nested),
        )
        local_scanner = LocalScanner(local_path=local_path)
        remote_scanner = RemoteScanner(
            remote_address=self.__context.config.lftp.remote_address,  # type: ignore[arg-type]
            remote_username=self.__context.config.lftp.remote_username,  # type: ignore[arg-type]
            remote_password=self.__password,
            remote_port=self.__context.config.lftp.remote_port,  # type: ignore[arg-type]
            remote_path_to_scan=remote_path,
            local_path_to_scan_script=self.__context.args.local_path_to_scanfs,  # type: ignore[arg-type]
            remote_path_to_scan_script=self.__context.config.lftp.remote_path_to_scan_script,  # type: ignore[arg-type]
            remote_python_path=self.__context.config.lftp.remote_python_path,  # type: ignore[arg-type]
        )

        # Scanner processes
        active_scan_process = ScannerProcess(
            scanner=active_scanner,
            interval_in_ms=self.__context.config.controller.interval_ms_downloading_scan,  # type: ignore[arg-type]
        )
        local_scan_process = ScannerProcess(
            scanner=local_scanner,
            interval_in_ms=self.__context.config.controller.interval_ms_local_scan,  # type: ignore[arg-type]
        )
        remote_scan_process = ScannerProcess(
            scanner=remote_scanner,
            interval_in_ms=self.__context.config.controller.interval_ms_remote_scan,  # type: ignore[arg-type]
        )

        # Wire multiprocess logging
        active_scan_process.set_mp_log_queue(self.__mp_logger.queue, self.__mp_logger.log_level)
        local_scan_process.set_mp_log_queue(self.__mp_logger.queue, self.__mp_logger.log_level)
        remote_scan_process.set_mp_log_queue(self.__mp_logger.queue, self.__mp_logger.log_level)

        # Model builder
        model_builder = ModelBuilder(pair_id=pair_id)
        model_builder.set_base_logger(pair_logger)
        # Persist state is filtered per-pair by ModelUpdater.sync_persist_to_all_builders()
        # called after all pair contexts are built. Initialize with empty sets.
        model_builder.set_downloaded_files(set())
        model_builder.set_extracted_files(set())
        model_builder.set_extract_failed_files(set())
        model_builder.set_validated_files(set())
        model_builder.set_corrupt_files(set())
        model_builder.set_move_failed_files(set())
        model_builder.set_auto_delete_remote(bool(self.__context.config.autoqueue.auto_delete_remote))  # type: ignore[arg-type]

        return PairContext(
            pair_id=pair_id,
            name=name,
            remote_path=remote_path,
            local_path=local_path,
            effective_local_path=effective_local_path,
            lftp=lftp,
            active_scanner=active_scanner,
            local_scanner=local_scanner,
            remote_scanner=remote_scanner,
            active_scan_process=active_scan_process,
            local_scan_process=local_scan_process,
            remote_scan_process=remote_scan_process,
            model_builder=model_builder,
            pending_completion=left_in_staging,
            staged_nested=staged_nested,
            # One move per outermost name: it carries the complete ones inside it
            pending_nested_moves={
                name for name in staged_nested if not any(name.startswith(other + "/") for other in staged_nested)
            },
        )

    def _configure_lftp(self, lftp: Lftp):
        configure_lftp(lftp, self.__context.config)
        lftp.set_verbose_logging(self.__context.config.general.verbose)  # type: ignore[arg-type]

    def start(self):
        """
        Start the controller
        Must be called after ctor and before process()
        :return:
        """
        self.logger.debug("Starting controller")
        # Mark started before launching children so that a partial failure here
        # still lets exit() tear down whatever did start (exit() is best-effort).
        # Otherwise exit() would early-return on __started=False and leak the
        # already-started processes and their queue FDs.
        self.__started = True
        for pc in self.__pair_contexts:
            pc.active_scan_process.start()
            pc.local_scan_process.start()
            pc.remote_scan_process.start()
        self.__extract_process.start()
        self.__validate_process.start()
        self.__mp_logger.start()

    def request_lftp_reconfigure(self) -> None:
        """Signal that LFTP tuning settings have changed and should be reapplied.

        Thread-safe: called from the REST handler thread.
        """
        self.__needs_lftp_reconfigure.set()

    def process(self):
        """
        Advance the controller state
        This method should return relatively quickly as the heavy lifting is done by concurrent tasks
        :return:
        """
        if not self.__started:
            raise ControllerError("Cannot process, controller is not started")
        if self.__needs_lftp_reconfigure.is_set():
            self.__needs_lftp_reconfigure.clear()
            for pc in self.__pair_contexts:
                try:
                    self._configure_lftp(pc.lftp)
                except LftpError as e:
                    self.logger.warning(f"Caught lftp error, retrying the settings (pair {pc.name}): {e!s}")
                    self.__needs_lftp_reconfigure.set()
            if not self.__needs_lftp_reconfigure.is_set():
                self.logger.info("Reapplied LFTP tuning settings")
        self.__pipeline.propagate_exceptions()
        self.__pipeline.cleanup()
        self.__pipeline.step()
        self.__updater.update()

    def __shutdown_lftp_best_effort(self):
        # A hung/dead lftp PTY can raise here; guard each call so one failure
        # does not abort teardown of the remaining pairs or the worker
        # terminate/join/close_queues phases in exit() (otherwise orphaned
        # processes leak FDs on every restart).
        for pc in self.__pair_contexts:
            try:
                pc.lftp.exit()
            except Exception:
                self.logger.exception(
                    "Error shutting down lftp for pair %s; continuing teardown",
                    getattr(pc, "pair_id", None),
                )

    def __iter_worker_processes(self) -> Iterator[_TerminableWorker]:
        """All terminable worker processes, in teardown order."""
        for pc in self.__pair_contexts:
            yield pc.active_scan_process
            yield pc.local_scan_process
            yield pc.remote_scan_process
        yield self.__extract_process
        yield self.__validate_process
        for cp in self.__pipeline.active_command_processes:
            yield cp.process
        yield from self.__pipeline.active_move_processes

    # Bound each worker join during teardown: a worker stuck in uninterruptible
    # I/O (e.g. a dead NAS mount that ignores the SIGTERM from terminate()) would
    # otherwise hang join() — and thus exit() — forever, wedging ServiceRestart.
    __JOIN_TIMEOUT_IN_SECS = 2

    def __safe_teardown(self, description: str, action: Callable[[], object]) -> None:
        # Teardown is best-effort: a raise from any single terminate/join/
        # close_queues call (a hung or already-closed worker) must not skip the
        # remaining reaping or the FD-releasing close_queues phase, nor propagate
        # out of exit(). Otherwise each restart leaks queue FDs until the OS
        # limit (OSError: [Errno 24] No file descriptors available) is hit.
        try:
            action()
        except Exception:
            self.logger.exception("Error during controller teardown: %s", description)

    def __bounded_join(self, p: _TerminableWorker) -> None:
        self.__safe_teardown("join", lambda: p.join(self.__JOIN_TIMEOUT_IN_SECS))
        try:
            still_alive = p.is_alive()
        except (ValueError, AssertionError):
            still_alive = False
        if still_alive:
            self.logger.warning(
                "Worker %s did not exit within %ss; continuing teardown",
                getattr(p, "name", "?"),
                self.__JOIN_TIMEOUT_IN_SECS,
            )

    def exit(self):
        self.logger.debug("Exiting controller")
        if not self.__started:
            return

        self.__shutdown_lftp_best_effort()
        processes = list(self.__iter_worker_processes())
        for p in processes:
            self.__safe_teardown("terminate", p.terminate)
        for p in processes:
            self.__bounded_join(p)
        self.__safe_teardown("stop mp_logger", self.__mp_logger.stop)

        # Close multiprocessing queues to release file descriptors; this must run
        # even if a terminate()/join() above failed, or each restart cycle leaks
        # FDs until the OS limit is exhausted.
        for p in processes:
            self.__safe_teardown("close_queues", p.close_queues)
        for pc in self.__pair_contexts:
            self.__safe_teardown("close active_scanner", pc.active_scanner.close)
        self.__pipeline.active_command_processes.clear()
        self.__pipeline.active_move_processes.clear()
        self.__started = False
        self.logger.info("Exited controller")

    def get_model_files(self) -> list[ModelFile]:
        return self.__registry.get_files()

    def add_model_listener(self, listener: IModelListener):
        self.__registry.add_listener(listener)

    def remove_model_listener(self, listener: IModelListener):
        self.__registry.remove_listener(listener)

    def get_model_files_and_add_listener(self, listener: IModelListener):
        return self.__registry.get_files_and_add_listener(listener)

    @property
    def pending_validation_keys(self) -> Set[str]:
        """Persist keys of the roots with a validation requested and no result yet.
        Controller thread only."""
        return self.__pipeline.pending_validation_keys

    def queue_command(self, command: Command):
        self.__pipeline.queue(command)
