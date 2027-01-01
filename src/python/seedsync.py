# Copyright 2017, Inderpreet Singh, All rights reserved.

import argparse
import json
import logging
import multiprocessing
import os
import platform
import re
import signal
import sys
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from types import FrameType
from typing import TypeVar

if sys.hexversion < 0x030C0000:
    sys.exit("Python 3.12 or newer is required to run this program.")

# my libs
import configparser

from common import (
    AppError,
    Args,
    Config,
    ConfigError,
    Constants,
    Context,
    DamagedFile,
    IntegrationsConfig,
    Localization,
    PathPairsConfig,
    Persist,
    PersistError,
    ServiceExit,
    ServiceRestart,
    Status,
    UnrecoverableError,
)
from common.json_formatter import JsonFormatter
from controller import AutoQueue, AutoQueuePersist, Controller, ControllerJob, ControllerPersist
from controller.arr_notifier import ArrNotifier
from controller.notifier import WebhookNotifier
from web import WebAppBuilder, WebAppJob

T_Persist = TypeVar("T_Persist", bound=Persist)


def parse_umask(value: str | None) -> int | None:
    """The UMASK env var as an int, or None when unset/blank/invalid."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return int(value, 8)
    except ValueError:
        return None


class Seedsync:
    """
    Implements the service for seedsync
    It is run in the main thread (no daemonization)
    """

    __FILE_CONFIG = "settings.cfg"
    __FILE_PATH_PAIRS = "path_pairs.json"
    __FILE_INTEGRATIONS = "integrations.json"
    __FILE_AUTO_QUEUE_PERSIST = "autoqueue.persist"
    __FILE_CONTROLLER_PERSIST = "controller.persist"
    __CONFIG_DUMMY_VALUE = Config.DUMMY_VALUE

    # This logger is used to print any exceptions caught at top module
    logger = None

    def __init__(self):
        # Parse the args
        args = self._parse_args(sys.argv[1:])

        # Create/load config
        config = None
        self.config_path = os.path.join(args.config_dir, Seedsync.__FILE_CONFIG)
        create_default_config = False
        backfill_pending = False
        if os.path.isfile(self.config_path):
            try:
                config = Config.from_file(self.config_path)
                Seedsync._check_settings_not_cut_off(self.config_path)
                # Backfill in-memory only — defer the to_file write until after
                # the legacy [Integrations] section has been migrated, otherwise
                # the rewrite drops the section before we can read it.
                backfill_pending = Seedsync._backfill_config_defaults(config)
            except Exception as e:
                # Without the settings the web UI would come up with no API key, so don't start.
                # SystemExit prints only this message; from None keeps file content out of it.
                raise SystemExit(
                    f"ERROR: {self.config_path} is damaged or can't be read: {self._describe_load_error(e)}. "
                    "SeedSync did not start and did not change the file. Fix it, then start again."
                ) from None
        else:
            create_default_config = True

        if create_default_config:
            # Default config has no [Integrations] section to migrate, so it's
            # safe to write immediately.
            config = Seedsync._create_default_config()
            config.to_file(self.config_path)

        # Determine the effective log level
        assert config is not None
        # --debug CLI flag overrides config to DEBUG for backward compatibility
        if args.debug:
            effective_log_level = "DEBUG"
        else:
            effective_log_level = config.general.log_level or "INFO"
        is_debug = effective_log_level == "DEBUG"

        # Create context args
        ctx_args = Args()
        ctx_args.local_path_to_scanfs = args.scanfs
        ctx_args.html_path = args.html
        ctx_args.debug = is_debug
        ctx_args.exit = args.exit
        ctx_args.logdir = args.logdir
        ctx_args.umask = parse_umask(os.environ.get("UMASK"))

        # Logger setup
        # We separate the main log from the web-access log
        log_format = config.logging.log_format or "standard"
        logger = self._create_logger(
            name=Constants.SERVICE_NAME, log_level=effective_log_level, logdir=args.logdir, log_format=log_format
        )
        Seedsync.logger = logger
        web_access_logger = self._create_logger(
            name=Constants.WEB_ACCESS_LOG_NAME, log_level=effective_log_level, logdir=args.logdir, log_format=log_format
        )
        logger.info(f"Log level: {effective_log_level}")

        # Create status
        status = Status()

        # Load every saved file before the migrations below write any
        self.path_pairs_path = os.path.join(args.config_dir, Seedsync.__FILE_PATH_PAIRS)
        self.integrations_path = os.path.join(args.config_dir, Seedsync.__FILE_INTEGRATIONS)
        self.controller_persist_path = os.path.join(args.config_dir, Seedsync.__FILE_CONTROLLER_PERSIST)
        self.auto_queue_persist_path = os.path.join(args.config_dir, Seedsync.__FILE_AUTO_QUEUE_PERSIST)
        damaged: list[DamagedFile] = []
        path_pairs_config = self._load_persist(PathPairsConfig, self.path_pairs_path, damaged)
        integrations_config = self._load_persist(IntegrationsConfig, self.integrations_path, damaged)
        self.controller_persist = self._load_persist(ControllerPersist, self.controller_persist_path, damaged)
        self.auto_queue_persist = self._load_persist(AutoQueuePersist, self.auto_queue_persist_path, damaged)

        if damaged:
            # run() keeps the controller stopped. Write nothing, neither from here nor from the
            # web UI, so that the user can repair the file and restart.
            status.server.damaged_files = tuple(damaged)
            for persist in (
                config,
                path_pairs_config,
                integrations_config,
                self.controller_persist,
                self.auto_queue_persist,
            ):
                persist.read_only = True
        else:
            path_pairs_config = self._load_path_pairs_config(self.path_pairs_path, config)

            # Load or migrate integrations config (Sonarr/Radarr instances).
            # Reads the legacy [Integrations] section from settings.cfg before any
            # backfill rewrite drops it.
            integrations_config = self._load_integrations_config(
                self.integrations_path, self.path_pairs_path, self.config_path, path_pairs_config
            )

            # Now safe to rewrite settings.cfg with backfilled defaults; this drops
            # the legacy [Integrations] section, which has already been migrated.
            if backfill_pending:
                config.to_file(self.config_path)

        # Create context
        self.context = Context(
            logger=logger,
            web_access_logger=web_access_logger,
            config=config,
            args=ctx_args,
            status=status,
            path_pairs_config=path_pairs_config,
            integrations_config=integrations_config,
            config_path=self.config_path,
            path_pairs_path=self.path_pairs_path,
            integrations_path=self.integrations_path,
        )

        # Register the signal handlers
        signal.signal(signal.SIGTERM, self.signal)
        signal.signal(signal.SIGINT, self.signal)

        # Print context to log
        self.context.print_to_log()

        # Set persist paths on context (these are determined after context creation)
        self.context.controller_persist_path = self.controller_persist_path
        self.context.auto_queue_persist_path = self.auto_queue_persist_path

    @staticmethod
    def _check_settings_not_cut_off(config_path: str) -> None:
        """
        Config gives a missing section its defaults, which for a file cut off before [Web] means no
        API key. Every release has written these sections, [AutoQueue] right after [Web], so with it
        there [Web] is whole. An empty file is a first run.
        """
        with open(config_path) as f:
            content = f.read()
        parser = configparser.RawConfigParser()
        parser.read_string(content)
        missing = [f"[{name}]" for name in ("Lftp", "Web", "AutoQueue") if not parser.has_section(name)]
        if content.strip() and missing:
            raise PersistError(f"missing section {', '.join(missing)}, the file may be cut off")

    @staticmethod
    def _describe_load_error(e: Exception) -> str:
        """Describe why a saved file can't be loaded without quoting it: it can hold passwords and keys."""
        if isinstance(e, OSError):
            hint = " (check its owner and permissions, PUID and PGID)" if isinstance(e, PermissionError) else ""
            return f"the file can't be read: {e.strerror or type(e).__name__}{hint}"
        if not isinstance(e, ConfigError | PersistError):
            return type(e).__name__
        cause = e.__cause__
        if isinstance(
            cause,
            # A password line with no separator can end up in the option name, so give only the line
            configparser.MissingSectionHeaderError
            | configparser.DuplicateSectionError
            | configparser.DuplicateOptionError,
        ):
            return f"{type(cause).__name__} at line {cause.lineno}"
        if isinstance(cause, configparser.ParsingError):
            return f"{type(cause).__name__} at line {', '.join(str(lineno) for lineno, _ in cause.errors)}"
        if isinstance(cause, json.JSONDecodeError):
            return f"invalid JSON at line {cause.lineno} column {cause.colno}"
        if isinstance(cause, KeyError):
            return f"{cause} is missing"
        if isinstance(cause, ValueError):
            # e.g. "name 'X' already exists"
            return "an entry has a duplicate or invalid value"
        # ConfigError puts the bad value in "(...)"; an indented next line is part of that value
        return re.sub(r" \(.*\)", "", str(e), flags=re.DOTALL)

    def run(self):
        self.context.logger.info("Starting SeedSync")
        self.context.logger.info(f"Platform: {platform.machine()}")

        # Create controller
        controller = Controller(self.context, self.controller_persist)

        # Create webhook notifier
        webhook_notifier = WebhookNotifier(
            self.context.config, self.context.logger, controller.is_replaced_by_other_pair
        )
        controller.add_model_listener(webhook_notifier)

        # Create arr notifier (Sonarr/Radarr integration)
        arr_notifier = ArrNotifier(
            self.context.integrations_config,
            self.context.path_pairs_config,
            self.context.logger,
            controller.is_replaced_by_other_pair,
        )
        controller.add_model_listener(arr_notifier)

        # Create auto queue
        auto_queue = AutoQueue(self.context, self.auto_queue_persist, controller)

        # Create web app
        web_app_builder = WebAppBuilder(self.context, controller, self.auto_queue_persist)
        web_app = web_app_builder.build()

        # Define child threads
        controller_job = ControllerJob(
            context=self.context.create_child_context(ControllerJob.__name__),
            controller=controller,
            auto_queue=auto_queue,
        )
        webapp_job = WebAppJob(context=self.context.create_child_context(WebAppJob.__name__), web_app=web_app)

        do_start_controller = self._can_start_controller()

        # Start child threads here
        if do_start_controller:
            controller_job.start()
        webapp_job.start()

        try:
            prev_persist_timestamp = datetime.now()

            # Thread loop
            while True:
                # Persist to file occasionally
                now = datetime.now()
                if (now - prev_persist_timestamp).total_seconds() > Constants.MIN_PERSIST_TO_FILE_INTERVAL_IN_SECS:
                    prev_persist_timestamp = now
                    self._persist_periodic()

                # Propagate exceptions from child threads.
                # webapp_job exceptions still exit the main loop for a clean
                # shutdown. A controller_job UnrecoverableError is handled
                # locally instead (see _handle_controller_failure).
                webapp_job.propagate_exception()
                if do_start_controller:
                    try:
                        controller_job.propagate_exception()
                    except Exception as e:
                        self._handle_controller_failure(controller_job, e)
                        do_start_controller = False

                # Check if a restart is requested
                if web_app_builder.server_handler.is_restart_requested():
                    raise ServiceRestart()

                # Nothing else to do
                time.sleep(Constants.MAIN_THREAD_SLEEP_INTERVAL_IN_SECS)

        except Exception as e:
            self._log_shutdown_cause(e)

            # This sleep is important to allow the jobs to finish setup before we terminate them
            # If we kill too early, the jobs may leave lingering threads around
            # Note: There might be a better way to ensure that job setup has completed, but this
            #       will do for now
            time.sleep(Constants.MAIN_THREAD_SLEEP_INTERVAL_IN_SECS)

            # Join all the threads here
            if do_start_controller:
                controller_job.terminate()
            webapp_job.terminate()

            # Wait for the threads to close
            if do_start_controller:
                controller_job.join()
            webapp_job.join()

            # Drain in-flight notifications
            webhook_notifier.shutdown()
            arr_notifier.shutdown()

            # Last persist; guarded so a write failure cannot mask the original
            # in-flight exception that is re-raised below.
            self._final_persist()

            # Raise any exceptions so they can be logged properly
            # Note: ServiceRestart and ServiceExit will be caught and handled
            #       by outer code
            raise

    def _can_start_controller(self) -> bool:
        """Initial checks to see if we should bother starting the controller"""
        server = self.context.status.server
        if server.damaged_files:
            log_msg = error_msg = Localization.Error.DAMAGED_FILES.format(server.describe_damaged_files())
        elif Seedsync._detect_incomplete_config(self.context.config):
            log_msg = "Config is incomplete"
            error_msg = Localization.Error.SETTINGS_INCOMPLETE
        else:
            return True
        if self.context.args.exit:
            raise AppError(log_msg)
        self.context.logger.error(log_msg)
        server.up = False
        server.error_msg = error_msg
        return False

    def _handle_controller_failure(self, controller_job: ControllerJob, e: Exception) -> None:
        """Handle an exception propagated from controller_job.

        Re-raises (exiting the process, so Docker's restart policy retries) for
        everything except an UnrecoverableError: ServiceExit/ServiceRestart
        raised by a signal mid-check, --exit, and unexpected errors. An
        UnrecoverableError (bad credentials, wrong path, missing remote shell)
        never heals on its own, and exiting would just crash-loop the
        container without ever letting the user reach Settings to fix it.

        For those, stop just the controller and leave the web app
        running. Mirrors the "config incomplete" state
        set up before the loop starts: status.server.up/error_msg surface the
        error in the UI, and the controller only restarts via an explicit
        restart request (same as any other change requiring one), not
        automatically. controller_job's thread records the exception before
        running its cleanup (see Job.run()/ControllerJob.cleanup(), which
        calls Controller.exit()), so join() here waits for that teardown.
        """
        if isinstance(e, (ServiceExit, ServiceRestart)) or self.context.args.exit:
            raise e
        if not isinstance(e, UnrecoverableError):
            raise e
        self.context.logger.exception("Controller stopped; fix the error in Settings and restart")
        # Publish the error first: join() waits for Controller.exit() to finish.
        self.context.status.server.up = False
        self.context.status.server.error_msg = str(e)
        controller_job.terminate()
        controller_job.join()

    def persist(self):
        if self.context.status.server.damaged_files:
            return
        # Save the persists
        self.context.logger.debug("Persisting states to file")
        self.controller_persist.to_file(self.controller_persist_path)
        self.auto_queue_persist.to_file(self.auto_queue_persist_path)
        self.context.config.to_file(self.config_path)
        self.context.path_pairs_config.to_file(self.path_pairs_path)
        self.context.integrations_config.to_file(self.integrations_path)

    def _persist_periodic(self) -> None:
        # A transient write failure (disk full, read-only mount, permission change)
        # during a routine periodic save must never terminate the service. Catch
        # broad Exception (not BaseException, so KeyboardInterrupt/SystemExit still
        # propagate), log the traceback at ERROR, and let the supervisor loop continue.
        try:
            self.persist()
        except Exception:
            self.context.logger.exception("Periodic persist failed; continuing")

    def _log_shutdown_cause(self, e: BaseException) -> None:
        # Intentional exit/restart stay friendly at INFO; genuine crashes surface
        # at ERROR with a traceback so an abnormal shutdown is visible (not
        # conflated with a normal exit). Call from within the handling `except`
        # so logger.exception() captures the live traceback.
        if isinstance(e, (ServiceExit, ServiceRestart)):
            self.context.logger.info("Exiting Seedsync")
        else:
            self.context.logger.exception("Seedsync exiting due to unexpected error")

    def _final_persist(self) -> None:
        # Last persist during shutdown. Guard it so a write failure here cannot
        # mask the original in-flight exception that run() re-raises afterwards.
        try:
            self.persist()
        except Exception:
            self.context.logger.exception("Final persist during shutdown failed")

    def signal(self, signum: int, _: FrameType | None) -> None:
        # noinspection PyUnresolvedReferences
        # Signals is a generated enum
        self.context.logger.info(f"Caught signal {signal.Signals(signum).name}")
        raise ServiceExit()

    @staticmethod
    def _parse_args(args: list[str]) -> argparse.Namespace:
        parser = argparse.ArgumentParser(description="Seedsync daemon")
        parser.add_argument("-c", "--config_dir", required=True, help="Path to config directory")
        parser.add_argument("--logdir", help="Directory for log files")
        parser.add_argument("-d", "--debug", action="store_true", help="Enable debug logs")
        parser.add_argument("--exit", action="store_true", help="Exit on error")

        # Whether package is frozen
        is_frozen = getattr(sys, "frozen", False)

        # Html path is only required if not running a frozen package
        # For a frozen package, set default to root/html
        # noinspection PyUnresolvedReferences
        # noinspection PyProtectedMember
        default_html_path = os.path.join(sys._MEIPASS, "html") if is_frozen else None  # type: ignore[attr-defined]
        parser.add_argument(
            "--html",
            required=not is_frozen,
            default=default_html_path,
            help="Path to directory containing html resources",
        )

        parser.add_argument("--scanfs", required=True, help="Path to scan_fs.py script")

        return parser.parse_args(args)

    @staticmethod
    def _create_logger(name: str, log_level: str, logdir: str | None, log_format: str = "standard") -> logging.Logger:
        logger = logging.getLogger(name)

        # Remove any existing handlers (needed when restarting)
        handlers = logger.handlers[:]
        for handler in handlers:
            handler.close()
            logger.removeHandler(handler)

        numeric_level = getattr(logging, log_level.upper(), logging.INFO)
        logger.setLevel(numeric_level)
        if log_format == "json":
            formatter: logging.Formatter = JsonFormatter()
        else:
            formatter = logging.Formatter(
                "%(asctime)s - %(levelname)s - %(name)s (%(processName)s/%(threadName)s) - %(message)s"
            )
        # Always log to stdout (docker logs); a logdir adds the rotating file
        # the web UI's log viewer reads (#792).
        handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
        if logdir is not None:
            log_path = f"{logdir}/{name}.log"
            try:
                handlers.append(
                    RotatingFileHandler(
                        log_path,
                        maxBytes=Constants.MAX_LOG_SIZE_IN_BYTES,
                        backupCount=Constants.LOG_BACKUP_COUNT,
                        # A file name that isn't UTF-8 would otherwise drop the whole line
                        errors="backslashreplace",
                    )
                )
            except OSError as e:
                # e.g. a log file left behind by a previous PUID. Keep stdout
                # rather than failing startup over the log viewer.
                print(f"WARNING: cannot open {log_path} ({e}); logging to stdout only", file=sys.stderr)
        for handler in handlers:
            handler.setFormatter(formatter)
            logger.addHandler(handler)
        return logger

    @staticmethod
    def _create_default_config() -> Config:
        """
        Create a config with default values
        :return:
        """
        config = Config()

        config.general.log_level = "INFO"
        config.general.verbose = False

        config.lftp.remote_address = Seedsync.__CONFIG_DUMMY_VALUE
        config.lftp.remote_username = Seedsync.__CONFIG_DUMMY_VALUE
        config.lftp.remote_password = Seedsync.__CONFIG_DUMMY_VALUE
        config.lftp.remote_port = 22
        config.lftp.remote_path = Seedsync.__CONFIG_DUMMY_VALUE
        config.lftp.local_path = Seedsync.__CONFIG_DUMMY_VALUE
        config.lftp.remote_path_to_scan_script = "/tmp"
        config.lftp.use_ssh_key = False
        config.lftp.num_max_parallel_downloads = 2
        config.lftp.num_max_parallel_files_per_download = 3
        config.lftp.num_max_connections_per_root_file = 20
        config.lftp.num_max_connections_per_dir_file = 20
        config.lftp.num_max_total_connections = 0
        config.lftp.use_temp_file = False
        config.lftp.protocol = "sftp"
        config.lftp.remote_ftp_port = 21
        config.lftp.ftp_ssl_verify_certificate = False

        config.controller.interval_ms_remote_scan = 30000
        config.controller.interval_ms_local_scan = 10000
        config.controller.interval_ms_downloading_scan = 1000
        config.controller.extract_path = "/tmp"
        config.controller.use_local_path_as_extract_path = True
        config.controller.use_staging = False
        config.controller.staging_path = "/staging"
        config.controller.enable_nested_navigation = False

        config.web.port = 8800

        config.autoqueue.enabled = False
        config.autoqueue.patterns_only = False
        config.autoqueue.auto_extract = True
        config.autoqueue.auto_delete_remote = False

        config.logging.log_format = "standard"

        config.notifications.webhook_url = ""
        config.notifications.notify_on_download_complete = True
        config.notifications.notify_on_extraction_complete = True
        config.notifications.notify_on_extraction_failed = True
        config.notifications.notify_on_delete_complete = True
        config.notifications.discord_webhook_url = ""
        config.notifications.telegram_bot_token = ""
        config.notifications.telegram_chat_id = ""

        config.lftp.net_limit_rate = ""
        config.lftp.net_socket_buffer = "8M"
        # lftp's sftp defaults (16 packets x 32K reads = 512K in flight) cap each
        # connection at ~window/RTT, e.g. ~4.4 MB/s at 115ms RTT. Deeper
        # pipelining lifts the per-connection ceiling; on low-latency links these
        # just act as generous caps.
        config.lftp.sftp_max_packets_in_flight = 128
        config.lftp.sftp_size_read = 131072
        config.lftp.pget_min_chunk_size = "100M"
        config.lftp.mirror_parallel_directories = True
        config.lftp.net_timeout = 20
        config.lftp.net_max_retries = 2
        config.lftp.net_reconnect_interval_base = 3
        config.lftp.net_reconnect_interval_multiplier = 1

        return config

    @staticmethod
    def _backfill_config_defaults(config: Config) -> bool:
        """
        Fill in default values for any config properties that are None.
        Uses _create_default_config() as the single source of truth.
        Returns True if any properties were backfilled.
        """
        defaults = Seedsync._create_default_config()
        changed = False
        for section_attr in [
            "general",
            "lftp",
            "controller",
            "web",
            "autoqueue",
            "logging",
            "notifications",
            "validate",
        ]:
            section = getattr(config, section_attr)
            default_section = getattr(defaults, section_attr)
            for key in section.as_dict():
                # A blank password is a valid setting for key login (#942)
                if key == "remote_password" and not config.lftp.requires_password():
                    continue
                if getattr(section, key) is None:
                    default_value = getattr(default_section, key)
                    if default_value is not None:
                        setattr(section, key, default_value)
                        changed = True
        return changed

    @staticmethod
    def _load_integrations_config(
        integrations_path: str,
        path_pairs_path: str,
        config_path: str,
        path_pairs_config: PathPairsConfig,
    ) -> IntegrationsConfig:
        """Load integrations.json, falling back to migration from the legacy
        [Integrations] section in settings.cfg the first time we see it.

        On migration, every existing path pair has the new instance(s) attached
        so behavior is preserved. We persist path_pairs.json BEFORE
        integrations.json so a crash between writes can't leave us with
        instances and no pairs referencing them — on the next boot the absence
        of integrations.json would re-run the migration and overwrite the
        attached IDs cleanly.
        """
        if os.path.isfile(integrations_path):
            return IntegrationsConfig.from_file(integrations_path)

        ic = Seedsync.__migrate_legacy_integrations(config_path)
        if ic is None:
            return IntegrationsConfig()

        if ic.instances:
            instance_ids = [i.id for i in ic.instances]
            for pair in path_pairs_config.pairs:
                pair.arr_target_ids = list(instance_ids)
                path_pairs_config.update_pair(pair)
            if Seedsync.logger:
                Seedsync.logger.info(
                    "Migrated %d *arr instance(s) from settings.cfg; attached to %d path pair(s)",
                    len(ic.instances),
                    len(path_pairs_config.pairs),
                )
            path_pairs_config.to_file(path_pairs_path)

        ic.to_file(integrations_path)
        return ic

    @staticmethod
    def __migrate_legacy_integrations(config_path: str) -> IntegrationsConfig | None:
        """Read the [Integrations] section directly from settings.cfg (Config has
        dropped it) and build an IntegrationsConfig from the legacy fields.

        Returns None if no migration is needed.
        """
        if not os.path.isfile(config_path):
            return None
        parser = configparser.RawConfigParser()
        try:
            parser.read(config_path)
        except configparser.Error:
            if Seedsync.logger:
                Seedsync.logger.warning(
                    "Could not parse settings.cfg for legacy [Integrations] migration; "
                    "integrations may need to be reconfigured manually"
                )
            return None
        if not parser.has_section("Integrations"):
            return None

        def _get_str(option: str) -> str:
            return parser.get("Integrations", option, fallback="").strip()

        def _get_bool(option: str) -> bool:
            try:
                return parser.getboolean("Integrations", option, fallback=False)
            except ValueError:
                return False

        return IntegrationsConfig.migrate_from_legacy(
            sonarr_url=_get_str("sonarr_url"),
            sonarr_api_key=_get_str("sonarr_api_key"),
            sonarr_enabled=_get_bool("sonarr_enabled"),
            radarr_url=_get_str("radarr_url"),
            radarr_api_key=_get_str("radarr_api_key"),
            radarr_enabled=_get_bool("radarr_enabled"),
        )

    @staticmethod
    def _load_path_pairs_config(file_path: str, config: Config) -> PathPairsConfig:
        if os.path.isfile(file_path):
            return PathPairsConfig.from_file(file_path)
        # Migrate from legacy single remote_path/local_path
        dummy = Seedsync.__CONFIG_DUMMY_VALUE
        remote_path = config.lftp.remote_path if config.lftp.remote_path != dummy else ""
        local_path = config.lftp.local_path if config.lftp.local_path != dummy else ""
        if remote_path and local_path:
            ppc = PathPairsConfig.migrate_from_legacy(remote_path, local_path, bool(config.autoqueue.enabled))
            ppc.to_file(file_path)
            return ppc
        return PathPairsConfig()

    @staticmethod
    def _detect_incomplete_config(config: Config) -> bool:
        config_dict = config.as_dict()
        for sec_name in config_dict:
            for key in config_dict[sec_name]:
                if key == "remote_password" and not config.lftp.requires_password():
                    continue
                if config_dict[sec_name][key] == Seedsync.__CONFIG_DUMMY_VALUE:
                    return True
        return False

    @staticmethod
    def _load_persist(persist_cls: type[T_Persist], file_path: str, damaged: list[DamagedFile]) -> T_Persist:
        """
        Loads a persist from file. A missing file gives a new blank persist.
        So does a damaged one, which is also added to damaged and left as it is.
        """
        if os.path.isfile(file_path):
            try:
                return persist_cls.from_file(file_path)
            except Exception as e:
                # Any failure, or the blank persist would be acted on and saved over the file
                damaged.append(DamagedFile(os.path.basename(file_path), Seedsync._describe_load_error(e)))
        # noinspection PyCallingNonCallable
        return persist_cls()


if __name__ == "__main__":
    multiprocessing.set_start_method("spawn")

    # Apply UMASK env var before spawning any child processes (e.g. lftp via pexpect).
    # The shell umask set in entrypoint.sh is not reliably inherited through the
    # setpriv exec chain in all container environments, so we set it explicitly here.
    # lftp creates files as 0664 and directories as 0775 regardless, so completed
    # downloads are additionally chmod'ed to 0666/0777 & ~umask (#811).
    _umask_str = os.environ.get("UMASK", "").strip()
    _umask = parse_umask(_umask_str)
    if _umask is not None:
        _prev_umask = os.umask(_umask)
        print(f"Applied umask {_umask_str} (previous: {_prev_umask:04o})", file=sys.stderr)
    elif _umask_str:
        print(f"WARNING: Invalid UMASK value {_umask_str!r}, ignoring", file=sys.stderr)

    while True:
        try:
            seedsync = Seedsync()
            seedsync.run()
        except ServiceExit:
            break
        except ServiceRestart:
            if Seedsync.logger:
                Seedsync.logger.info("Restarting...")
            continue
        except Exception:
            if Seedsync.logger:
                Seedsync.logger.exception("Caught exception")
            raise

        if Seedsync.logger:
            Seedsync.logger.info("Exited successfully")
