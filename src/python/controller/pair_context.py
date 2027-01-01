# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Per-pair context, config validation, and LFTP configuration.

Extracted from controller.py as part of the controller decomposition
(#394 Phase 1C).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from common import AppError, Config, Constants, Context
from lftp import Lftp

from .model_builder import ModelBuilder
from .scan import ActiveScanner, LocalScanner, RemoteScanner, ScannerProcess, ScannerResult


class ControllerError(AppError):
    """
    Exception indicating a controller error
    """

    pass


@dataclass
class PairContext:
    """
    Holds all per-pair state: LFTP instance, scanners, scanner processes,
    model builder, and download tracking.
    """

    pair_id: str | None
    name: str
    remote_path: str
    local_path: str
    effective_local_path: str
    lftp: Lftp
    active_scanner: ActiveScanner
    local_scanner: LocalScanner
    remote_scanner: RemoteScanner
    active_scan_process: ScannerProcess
    local_scan_process: ScannerProcess
    remote_scan_process: ScannerProcess
    model_builder: ModelBuilder

    # Per-pair tracking state
    active_downloading_file_names: list[str] = field(default_factory=list[str])
    active_extracting_file_names: list[str] = field(default_factory=list[str])
    prev_downloading_file_names: set[str] = field(default_factory=set[str])
    pending_completion: set[str] = field(default_factory=set[str])
    # Nested names queued while staging is on, awaiting their staging->final
    # move once lftp no longer lists the job (see ModelUpdater._spawn_nested_moves)
    pending_nested_moves: set[str] = field(default_factory=set[str])
    # Of those, the finished ones waiting to be carried out by their root's own
    # move. Known complete, so losing the remote copy meanwhile doesn't leave
    # them behind. Not persisted: after a restart they are part of the root.
    nested_moving_with_root: set[str] = field(default_factory=set[str])
    # When each job was queued or stopped running, until an active scan begun after
    # that is in
    jobs_ended_since_scan: dict[str, datetime] = field(default_factory=dict[str, datetime])
    # Size of each file (full path) a staging scan had complete after its last job. Kept
    # once the remote copy is gone, until it is queued again or moved. In memory only
    complete_in_staging: dict[str, int] = field(default_factory=dict[str, int])
    # Each move refused for a partial file, with when the scans in the model began then
    # (see CommandPipeline.would_overwrite_with_partial)
    refused_moves: dict[str, tuple[datetime, datetime]] = field(default_factory=dict[str, tuple[datetime, datetime]])
    # Each Delete Local of something with a remote copy, until the model shows its
    # effect: when it ended (datetime.max while it runs), and whether it touched
    # staging, which only the active scan covers
    deleted_since_scan: dict[str, tuple[datetime, bool]] = field(default_factory=dict[str, tuple[datetime, bool]])
    # When the scans in the model began
    local_scan_began: datetime = datetime.min
    active_scan_began: datetime = datetime.min
    # Every job in this cycle's lftp status; None when the status call failed
    lftp_job_names: set[str] | None = None
    # Nested names queued while staging is on whose download still sits in
    # staging (finished or not). A top-level move leaves the incomplete ones
    # behind (see CommandPipeline.spawn_move_process).
    staged_nested: set[str] = field(default_factory=set[str])
    # Roots scanned in staging because a validation would read them there, until their
    # move starts or they are gone. Unlike pending_completion, this never starts a move
    staging_scan_requests: set[str] = field(default_factory=set[str])
    # Roots that can't be, as staging can't be read, with when the last scan began then
    unreadable_in_staging: dict[str, datetime] = field(default_factory=dict[str, datetime])
    # Downloaded roots whose validation/move waits for an overlapping move (see
    # ModelUpdater._handle_downloaded_file)
    deferred_post_download: set[str] = field(default_factory=set[str])
    # Roots due to move, whatever their state turns into, once their extraction has ended
    # and no local delete or cleanup overlaps them (see CommandPipeline.spawn_move_process)
    held_moves: set[str] = field(default_factory=set[str])
    remote_scan_received: bool = False
    # True once a model built from a remote scan is in the registry, so a
    # nested row's remote size can be resolved (see ModelUpdater._spawn_nested_moves)
    remote_scan_in_model: bool = False
    local_scan_received: bool = False
    # pending_completion names get their local size from the active scanner;
    # until its first scan, a row with none isn't known to be gone
    active_scan_received: bool = False

    # Temporary storage for latest scan results (set during ModelUpdater._update_pair_model_state)
    latest_remote_scan: ScannerResult | None = None
    latest_local_scan: ScannerResult | None = None


def is_local_folder_unavailable(pc: PairContext) -> bool:
    """True if the last local scan failed: local_path may be an unmounted disk, and
    writing there would create it on the wrong one (#916)."""
    return pc.latest_local_scan is not None and pc.latest_local_scan.failed is True


def is_local_folder_ready(pc: PairContext) -> bool:
    """True if the last local scan worked. False also before the first one."""
    return pc.local_scan_received and not is_local_folder_unavailable(pc)


def validate_config(context: Context) -> None:
    """Validate that all required config fields are set (non-None) at startup.

    Collects all missing fields and raises a single ControllerError listing them.
    """
    missing: list[str] = []
    config = context.config

    # Lftp required fields
    lftp_fields = [
        "remote_address",
        "remote_username",
        "remote_port",
        "remote_path_to_scan_script",
        "use_ssh_key",
        "use_temp_file",
        "num_max_parallel_downloads",
        "num_max_parallel_files_per_download",
        "num_max_connections_per_root_file",
        "num_max_connections_per_dir_file",
        "num_max_total_connections",
        "protocol",
    ]
    for name in lftp_fields:
        if getattr(config.lftp, name) is None:
            missing.append(f"Lftp.{name}")

    # FTP port: when protocol is ftps, remote_ftp_port must be set
    if config.lftp.protocol == "ftps" and config.lftp.remote_ftp_port is None:
        missing.append("Lftp.remote_ftp_port")

    # Controller required fields
    controller_fields = [
        "interval_ms_remote_scan",
        "interval_ms_local_scan",
        "interval_ms_downloading_scan",
    ]
    for name in controller_fields:
        if getattr(config.controller, name) is None:
            missing.append(f"Controller.{name}")

    # Extract path: when use_local_path_as_extract_path is False, extract_path must be set
    if config.controller.use_local_path_as_extract_path is None:
        missing.append("Controller.use_local_path_as_extract_path")
    elif not config.controller.use_local_path_as_extract_path and not config.controller.extract_path:
        missing.append("Controller.extract_path")

    # General required fields
    if config.general.verbose is None:
        missing.append("General.verbose")

    # AutoQueue required fields
    if config.autoqueue.auto_delete_remote is None:
        missing.append("AutoQueue.auto_delete_remote")

    # Args required fields
    if context.args.local_path_to_scanfs is None:
        missing.append("Args.local_path_to_scanfs")

    if missing:
        raise ControllerError(f"Required config fields are not set: {', '.join(missing)}")


def configure_lftp(lftp: Lftp, config: Config) -> None:
    """Apply shared LFTP configuration settings.

    Parallelism comes from the persisted Connections settings for both
    protocols. FTPS previously overrode these with a fixed profile derived at
    apply-time, which silently ignored the user's Connections settings (the
    Settings UI showed values that were never applied); that override has been
    removed so what the UI shows is what lftp runs.
    """
    cfg = config.lftp
    lftp.num_parallel_jobs = cfg.num_max_parallel_downloads  # type: ignore[assignment]
    lftp.num_parallel_files = cfg.num_max_parallel_files_per_download  # type: ignore[assignment]
    lftp.num_connections_per_root_file = cfg.num_max_connections_per_root_file  # type: ignore[assignment]
    lftp.num_connections_per_dir_file = cfg.num_max_connections_per_dir_file  # type: ignore[assignment]
    lftp.num_max_total_connections = cfg.num_max_total_connections  # type: ignore[assignment]
    lftp.use_temp_file = cfg.use_temp_file  # type: ignore[assignment]
    lftp.temp_file_name = "*" + Constants.LFTP_TEMP_FILE_SUFFIX
    if cfg.net_limit_rate:
        lftp.rate_limit = cfg.net_limit_rate
    if cfg.net_socket_buffer:
        lftp.net_socket_buffer = cfg.net_socket_buffer
    if cfg.sftp_max_packets_in_flight is not None:
        lftp.sftp_max_packets_in_flight = cfg.sftp_max_packets_in_flight
    if cfg.sftp_size_read is not None:
        lftp.sftp_size_read = cfg.sftp_size_read
    if cfg.pget_min_chunk_size:
        lftp.min_chunk_size = cfg.pget_min_chunk_size
    if cfg.mirror_parallel_directories is not None:
        lftp.mirror_parallel_directories = cfg.mirror_parallel_directories
    if cfg.net_timeout is not None:
        lftp.net_timeout = cfg.net_timeout
    if cfg.net_max_retries is not None:
        lftp.net_max_retries = cfg.net_max_retries
    if cfg.net_reconnect_interval_base is not None:
        lftp.net_reconnect_interval_base = cfg.net_reconnect_interval_base
    if cfg.net_reconnect_interval_multiplier is not None:
        lftp.net_reconnect_interval_multiplier = cfg.net_reconnect_interval_multiplier
    # Configure inline transfer verification
    validate_cfg = config.validate
    if validate_cfg.xfer_verify:
        lftp.xfer_verify = True
        lftp.xfer_verify_command = f"{validate_cfg.algorithm}sum"
    else:
        lftp.xfer_verify = False
