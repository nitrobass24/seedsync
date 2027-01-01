# Copyright 2017, Inderpreet Singh, All rights reserved.

import io
import json
import logging
import os
import shutil
import tempfile
import traceback
import unittest
from logging.handlers import RotatingFileHandler
from unittest.mock import MagicMock, patch

from common import (
    AppError,
    Config,
    DamagedFile,
    IntegrationsConfig,
    Localization,
    PathPair,
    PathPairsConfig,
    ServiceExit,
    ServiceRestart,
    UnrecoverableError,
)
from controller import Controller, ControllerPersist
from controller.persist_keys import persist_key
from controller.scan import ScannerError
from seedsync import Seedsync, parse_umask
from web.serialize.serialize_status import SerializeStatusJson


class TestSeedsync(unittest.TestCase):
    def test_args_config(self):
        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertEqual("/path/to/config", args.config_dir)

        argv = []
        argv.append("--config_dir")
        argv.append("/path/to/config")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertEqual("/path/to/config", args.config_dir)

        argv = []
        with self.assertRaises(SystemExit):
            Seedsync._parse_args(argv)

    def test_args_html(self):
        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        argv.append("--html")
        argv.append("/path/to/html")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertEqual("/path/to/html", args.html)

    def test_args_scanfs(self):
        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertEqual("/path/to/scanfs", args.scanfs)

    def test_args_logdir(self):
        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--logdir")
        argv.append("/path/to/logdir")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertEqual("/path/to/logdir", args.logdir)

        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertIsNone(args.logdir)

    def test_args_debug(self):
        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        argv.append("-d")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertTrue(args.debug)

        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--debug")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertTrue(args.debug)

        argv = []
        argv.append("-c")
        argv.append("/path/to/config")
        argv.append("--html")
        argv.append("/path/to/html")
        argv.append("--scanfs")
        argv.append("/path/to/scanfs")
        args = Seedsync._parse_args(argv)
        self.assertIsNotNone(args)
        self.assertFalse(args.debug)

    def test_default_config(self):
        config = Seedsync._create_default_config()
        # Test that default config doesn't have any uninitialized values
        config_dict = config.as_dict()
        for section, inner_config in config_dict.items():
            for key in inner_config:
                self.assertIsNotNone(inner_config[key], msg=f"{section}.{key} is uninitialized")

        # FTPS keys default to the sftp-safe baseline (must match Lftp.__init__)
        self.assertEqual("sftp", config.lftp.protocol)
        self.assertEqual(21, config.lftp.remote_ftp_port)
        self.assertEqual(False, config.lftp.ftp_ssl_verify_certificate)

        # Test that default config is a valid config
        config_dict = config.as_dict()
        config2 = Config.from_dict(config_dict)
        config2_dict = config2.as_dict()
        self.assertEqual(config_dict, config2_dict)

    def test_default_config_round_trip_str(self):
        """Creating default config, converting to string, and parsing back should not raise"""
        config = Seedsync._create_default_config()
        config_str = config.to_str()
        config2 = Config.from_str(config_str)
        self.assertEqual(config.as_dict(), config2.as_dict())

    def test_detect_incomplete_config(self):
        # Test a complete config
        config = Seedsync._create_default_config()
        incomplete_value = config.lftp.remote_address
        config.lftp.remote_address = "value"
        config.lftp.remote_password = "value"
        config.lftp.remote_username = "value"
        config.lftp.remote_path = "value"
        config.lftp.local_path = "value"
        config.lftp.remote_path_to_scan_script = "value"
        self.assertFalse(Seedsync._detect_incomplete_config(config))

        # Test incomplete configs
        config.lftp.remote_address = incomplete_value
        self.assertTrue(Seedsync._detect_incomplete_config(config))
        config.lftp.remote_address = "value"

        config.lftp.remote_username = incomplete_value
        self.assertTrue(Seedsync._detect_incomplete_config(config))
        config.lftp.remote_username = "value"

        config.lftp.remote_path = incomplete_value
        self.assertTrue(Seedsync._detect_incomplete_config(config))
        config.lftp.remote_path = "value"

        config.lftp.local_path = incomplete_value
        self.assertTrue(Seedsync._detect_incomplete_config(config))
        config.lftp.local_path = "value"

        config.lftp.remote_path_to_scan_script = incomplete_value
        self.assertTrue(Seedsync._detect_incomplete_config(config))
        config.lftp.remote_path_to_scan_script = "value"


# settings.cfg as v1.0.3, v1.2.0 and v1.2.1 wrote it
_SETTINGS_V1_0_3 = """\
[General]
log_level = INFO
verbose = False
exclude_patterns = *.nfo,[x]*

[Lftp]
remote_address = host
remote_username = user
remote_password = p%a=ss;#[x]
remote_port = 22
remote_path = /remote
local_path = /local
remote_path_to_scan_script = /tmp
remote_python_path =
use_ssh_key = False
num_max_parallel_downloads = 2
num_max_parallel_files_per_download = 3
num_max_connections_per_root_file = 20
num_max_connections_per_dir_file = 20
num_max_total_connections = 0
use_temp_file = False
net_limit_rate =
net_socket_buffer = 8M
pget_min_chunk_size = 100M
mirror_parallel_directories = True
net_timeout = 20
net_max_retries = 2
net_reconnect_interval_base = 3
net_reconnect_interval_multiplier = 1
protocol = sftp
remote_ftp_port = 21
ftp_ssl_verify_certificate = False

[Controller]
interval_ms_remote_scan = 30000
interval_ms_local_scan = 10000
interval_ms_downloading_scan = 1000
extract_path = /tmp
use_local_path_as_extract_path = True
use_staging = False
staging_path = /staging

[Web]
port = 8800
api_key = KEY

[AutoQueue]
enabled = False
patterns_only = False
auto_extract = True
auto_delete_remote = False

[Logging]
log_format = standard

[Notifications]
webhook_url =
notify_on_download_start = False
notify_on_download_complete = True
notify_on_extraction_complete = True
notify_on_extraction_failed = True
notify_on_delete_complete = True
discord_webhook_url =
telegram_bot_token =
telegram_chat_id =

[Validate]
enabled = False
algorithm = md5
auto_validate = True
xfer_verify = True
"""


def _start(config_dir, *extra_args):
    argv = ["seedsync.py", "-c", config_dir, "--html", config_dir, "--scanfs", config_dir, *extra_args]
    with patch("sys.argv", argv), patch("seedsync.signal.signal"), patch.object(Seedsync, "logger", None):
        return Seedsync()


def _read_dir(config_dir):
    """The content of every file in config_dir, by path."""
    contents = {}
    for dirpath, _, names in os.walk(config_dir):
        for name in names:
            path = os.path.join(dirpath, name)
            with open(path, "rb") as f:
                contents[os.path.relpath(path, config_dir)] = f.read()
    return contents


class TestDamagedSettings(unittest.TestCase):
    """A damaged settings.cfg stops startup: defaults would serve the UI with no API key (#926, #947)."""

    def test_startup_stops_naming_the_problem_without_quoting_the_file(self):
        good = Seedsync._create_default_config().to_str()
        for content, reason in (
            ("remote_password S3CRET\n", "MissingSectionHeaderError at line 1"),
            ("[Lftp]\nremote_port = 22\nremote_password S3CRET\n", "ParsingError at line 3"),
            # An indented line is part of the value above it
            (
                good.replace("remote_port = 22", "remote_port = 22\n  remote_password = S3CRET"),
                "Bad config: Lftp.remote_port must be an integer value",
            ),
            ("[Lftp]\nremote_password = S3CRET\nRemote_Password = S3CRET\n", "DuplicateOptionError at line 3"),
            # Without a separator after the name, a password containing "=" becomes part of the option name
            ("[Lftp]\nremote_password S3CRET==\nremote_password S3CRET==\n", "DuplicateOptionError at line 3"),
            ("[Lftp]\nremote_password = S3CRET\n[Lftp]\n", "DuplicateSectionError at line 3"),
            ("[Lftp]\nremote_password = S3CRET\u00e9\n", "not valid utf-8: bad byte at position 31"),
            ("# remote_password = S3CRET\n", "missing section [Lftp], [Web], [AutoQueue], the file may be cut off"),
            (good[: good.index("[Web]")], "missing section [Web], [AutoQueue], the file may be cut off"),
            # Cut off inside [Web], before the API key
            (good[: good.index("api_key")], "missing section [AutoQueue], the file may be cut off"),
            (good.replace("[Lftp]", "[Other]"), "missing section [Lftp], the file may be cut off"),
        ):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as config_dir:
                config_path = os.path.join(config_dir, "settings.cfg")
                with open(config_path, "w", encoding="latin-1") as f:
                    f.write(content)
                before = _read_dir(config_dir)

                with self.assertRaises(SystemExit) as raised, self.assertNoLogs():
                    _start(config_dir)

                # A string code is printed to stderr and exits with status 1
                self.assertIn(f"{config_path} is damaged or can't be read: {reason}.", raised.exception.code)
                # configparser lowercases option names
                shown = "".join(traceback.format_exception(raised.exception)).lower()
                self.assertNotIn("s3cret", shown)
                self.assertEqual(before, _read_dir(config_dir))

    def test_unreadable_file_is_not_called_damaged_only(self):
        with tempfile.TemporaryDirectory() as config_dir:
            Seedsync._create_default_config().to_file(os.path.join(config_dir, "settings.cfg"))
            with (
                patch.object(Config, "from_file", side_effect=PermissionError(13, "Permission denied")),
                self.assertRaises(SystemExit) as raised,
            ):
                _start(config_dir)
            self.assertIn("the file can't be read: Permission denied", raised.exception.code)
            self.assertNotIn("remove", raised.exception.code.lower())

    def test_settings_written_by_older_releases_load(self):
        v1_3_0 = _SETTINGS_V1_0_3.replace(
            "pget_min_chunk_size", "sftp_max_packets_in_flight = 128\nsftp_size_read = 131072\npget_min_chunk_size"
        ).replace("[Web]", "enable_nested_navigation = False\n\n[Web]")
        # Before v0.13.0 [AutoQueue] was the last section; [Integrations] was written until it got its own file
        v0_12 = _SETTINGS_V1_0_3[: _SETTINGS_V1_0_3.index("[Logging]")]
        legacy = _SETTINGS_V1_0_3 + "\n[Integrations]\nsonarr_url = http://sonarr\nsonarr_api_key = k\n"
        for name, content, instances in (
            ("v1.0.3 to v1.2.1", _SETTINGS_V1_0_3, 0),
            ("v1.3.0", v1_3_0, 0),
            ("v0.12", v0_12, 0),
            ("legacy integrations", legacy, 1),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as config_dir:
                with open(os.path.join(config_dir, "settings.cfg"), "w") as f:
                    f.write(content)
                seedsync = _start(config_dir)
                self.assertTrue(seedsync._can_start_controller())
                self.assertEqual("KEY", seedsync.context.config.web.api_key)
                self.assertEqual("p%a=ss;#[x]", seedsync.context.config.lftp.remote_password)
                self.assertEqual(["/remote"], [pair.remote_path for pair in seedsync.context.path_pairs_config.pairs])
                self.assertEqual(instances, len(seedsync.context.integrations_config.instances))

    def test_empty_file_is_a_first_run(self):
        for content in ("", " \n\n"):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as config_dir:
                with open(os.path.join(config_dir, "settings.cfg"), "w") as f:
                    f.write(content)
                seedsync = _start(config_dir)
                self.assertFalse(seedsync._can_start_controller())
                self.assertEqual(Localization.Error.SETTINGS_INCOMPLETE, seedsync.context.status.server.error_msg)


class TestDamagedFiles(unittest.TestCase):
    """Any other damaged file leaves the controller stopped and every file as it is (#926, #945, #947)."""

    _PAIR = {"id": "S3CRET", "name": "S3CRET", "remote_path": "/r", "local_path": "/l"}
    _DAMAGE = (
        ("path_pairs.json", b"{S3CRET", "invalid JSON at line 1 column 2"),
        ("path_pairs.json", b'"S3CRET\xe9"', "not valid utf-8: bad byte at position 7"),
        ("path_pairs.json", b"[]", "Expected JSON object in PathPairsConfig"),
        (
            "path_pairs.json",
            json.dumps({"path_pairs": [_PAIR, _PAIR]}).encode(),
            "an entry has a duplicate or invalid value",
        ),
        ("integrations.json", b"{S3CRET", "invalid JSON at line 1 column 2"),
        ("integrations.json", b'"S3CRET\xe9"', "not valid utf-8: bad byte at position 7"),
        ("integrations.json", b'{"instances": "S3CRET"}', "Expected 'instances' to be a list"),
        (
            "integrations.json",
            b'{"instances": [{"id": "1", "kind": "S3CRET"}]}',
            "an entry has a duplicate or invalid value",
        ),
        ("controller.persist", b"{S3CRET", "invalid JSON at line 1 column 2"),
        ("controller.persist", b'"S3CRET\xe9"', "not valid utf-8: bad byte at position 7"),
        ("controller.persist", b'["S3CRET"]', "Expected JSON object in ControllerPersist"),
        (
            "controller.persist",
            b'{"downloaded": null, "extracted": []}',
            "Expected 'downloaded' to be a list of strings",
        ),
        ("controller.persist", b'{"downloaded": "S3CRET", "extracted": []}', "Expected 'downloaded' to be a list"),
        ("controller.persist", b'{"downloaded": [], "extracted": [1]}', "Expected 'extracted' to be a list of strings"),
        ("controller.persist", b'{"downloaded": []}', "'extracted' is missing"),
        ("autoqueue.persist", b"{S3CRET", "invalid JSON at line 1 column 2"),
        ("autoqueue.persist", b'"S3CRET\xe9"', "not valid utf-8: bad byte at position 7"),
        ("autoqueue.persist", b"[]", "Expected JSON object in AutoQueuePersist"),
        ("autoqueue.persist", b'{"patterns": "S3CRET"}', "Expected 'patterns' to be a list"),
        ("autoqueue.persist", b'{"patterns": [1]}', "Malformed auto-queue pattern: entry 1"),
        ("autoqueue.persist", b'{"patterns": ["S3CRET"]}', "Malformed auto-queue pattern: entry 1"),
        ("autoqueue.persist", b'{"patterns": ["{\\"pattern\\": \\"\\"}"]}', "Malformed auto-queue pattern: entry 1"),
    )

    def _write_settings(self, config_dir):
        """An older settings.cfg: startup would migrate its paths and [Integrations], and rewrite it."""
        config = Seedsync._create_default_config()
        config.web.api_key = "KEY"
        config.lftp.remote_address = config.lftp.remote_username = config.lftp.remote_password = "value"
        config.lftp.remote_path = config.lftp.local_path = "/value"
        content = config.to_str().replace("net_timeout = 20\n", "")
        with open(os.path.join(config_dir, "settings.cfg"), "w") as f:
            f.write(content + "[Integrations]\nsonarr_url = http://sonarr\nsonarr_api_key = S3CRET\n")

    def test_controller_stays_stopped_and_no_file_changes(self):
        for name, content, problem in self._DAMAGE:
            with self.subTest(name=name, content=content), tempfile.TemporaryDirectory() as config_dir:
                self._write_settings(config_dir)
                with open(os.path.join(config_dir, name), "wb") as f:
                    f.write(content)
                before = _read_dir(config_dir)

                with self.assertLogs(level="DEBUG") as logs:
                    seedsync = _start(config_dir, "--debug")
                    can_start = seedsync._can_start_controller()
                    seedsync._persist_periodic()
                    seedsync._final_persist()
                self.assertFalse(can_start)

                server = json.loads(SerializeStatusJson.status(seedsync.context.status))["server"]
                self.assertFalse(server["up"])
                self.assertEqual([name], [file["name"] for file in server["damaged_files"]])
                self.assertIn(problem, server["damaged_files"][0]["problem"])
                self.assertIn(f"{name}: {problem}", server["error_msg"])
                self.assertNotIn("S3CRET", json.dumps(server) + "\n".join(logs.output))
                self.assertFalse([record for record in logs.records if record.exc_info])
                self.assertEqual("KEY", seedsync.context.config.web.api_key)
                # Also when a web handler tries to save
                for persist in (
                    seedsync.context.config,
                    seedsync.context.path_pairs_config,
                    seedsync.context.integrations_config,
                    seedsync.controller_persist,
                    seedsync.auto_queue_persist,
                ):
                    with self.assertRaises(OSError):
                        persist.to_file(os.path.join(config_dir, name))
                self.assertEqual(before, _read_dir(config_dir))

    def test_any_load_failure_counts_as_damage(self):
        for error, problem in (
            (
                PermissionError(13, "Permission denied"),
                "the file can't be read: Permission denied (check its owner and permissions, PUID and PGID)",
            ),
            (OSError(5, "Input/output error"), "the file can't be read: Input/output error"),
            (RecursionError("S3CRET"), "RecursionError"),
        ):
            with self.subTest(problem=problem), tempfile.TemporaryDirectory() as config_dir:
                self._write_settings(config_dir)
                ControllerPersist().to_file(os.path.join(config_dir, "controller.persist"))
                with patch.object(ControllerPersist, "from_file", side_effect=error):
                    seedsync = _start(config_dir)
                self.assertEqual(
                    (DamagedFile("controller.persist", problem),), seedsync.context.status.server.damaged_files
                )
                self.assertFalse(seedsync._can_start_controller())
                self.assertNotIn("remove", seedsync.context.status.server.error_msg.lower())

    def _build_controller(self, damaged, *, recorded=True, staging=None):
        """Start with a pair whose local folder is missing. Returns the dir it would be created in."""
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        config_dir, disk = os.path.join(root, "config"), os.path.join(root, "disk")
        os.mkdir(config_dir)
        os.mkdir(disk)
        local = os.path.join(disk, "tv")
        config = Seedsync._create_default_config()
        config.lftp.remote_address = config.lftp.remote_username = config.lftp.remote_password = "value"
        config.lftp.remote_path, config.lftp.local_path = "/remote", local
        if staging:
            config.controller.use_staging, config.controller.staging_path = True, os.path.join(disk, staging)
        config.to_file(os.path.join(config_dir, "settings.cfg"))
        pairs = PathPairsConfig()
        pairs.add_pair(PathPair(pair_id="p1", name="TV", remote_path="/remote", local_path=local))
        pairs.to_file(os.path.join(config_dir, "path_pairs.json"))
        persist = ControllerPersist()
        if recorded:
            persist.downloaded_file_names.add(persist_key("p1", "Show"))
        persist.to_file(os.path.join(config_dir, "controller.persist"))
        if damaged:
            with open(os.path.join(config_dir, damaged), "w") as f:
                f.write("{")
        seedsync = _start(config_dir)
        self.assertEqual(not damaged, seedsync._can_start_controller())
        with patch("controller.controller.Lftp"):
            Controller(seedsync.context, seedsync.controller_persist)
        return disk

    def test_missing_local_folder_is_not_created(self):
        """It may be on an unmounted disk: the next start would scan it as empty and lose the records (#916)"""
        for damaged in ("controller.persist", "path_pairs.json", "integrations.json", "autoqueue.persist"):
            for recorded in (True, False):
                with self.subTest(damaged=damaged, recorded=recorded):
                    self.assertEqual([], os.listdir(self._build_controller(damaged, recorded=recorded)))

    def test_missing_staging_folder_is_not_created(self):
        """Creating one inside the local folder would create that too"""
        for damaged in ("controller.persist", "path_pairs.json"):
            for staging in ("tv/.staging", "staging"):
                with self.subTest(damaged=damaged, staging=staging):
                    self.assertEqual([], os.listdir(self._build_controller(damaged, staging=staging)))

    def test_exit_flag_raises(self):
        with tempfile.TemporaryDirectory() as config_dir:
            self._write_settings(config_dir)
            with open(os.path.join(config_dir, "controller.persist"), "w") as f:
                f.write("{")
            with self.assertRaisesRegex(AppError, "controller.persist"):
                _start(config_dir, "--exit")._can_start_controller()

    def test_starts_normally_once_the_file_is_repaired(self):
        with tempfile.TemporaryDirectory() as config_dir:
            self._write_settings(config_dir)
            path = os.path.join(config_dir, "controller.persist")
            with open(path, "w") as f:
                f.write("{")
            self.assertFalse(_start(config_dir)._can_start_controller())

            with open(path, "w") as f:
                f.write('{"downloaded": ["a"], "extracted": []}')
            seedsync = _start(config_dir)
            self.assertTrue(seedsync._can_start_controller())
            self.assertEqual((), seedsync.context.status.server.damaged_files)
            self.assertEqual({"a"}, seedsync.controller_persist.downloaded_file_names)
            # The migrations put off by the damage have run, and saving works again
            self.assertEqual(1, len(seedsync.context.path_pairs_config.pairs))
            self.assertEqual(1, len(seedsync.context.integrations_config.instances))
            seedsync.persist()
            self.assertIn("autoqueue.persist", _read_dir(config_dir))


class TestRunStartsController(unittest.TestCase):
    """run() starts the web app in every case, and the controller only when nothing is wrong."""

    def _run(self, seedsync):
        """Run until the first check for a restart. Returns the controller and web app jobs."""
        with (
            patch("seedsync.Controller"),
            patch("seedsync.AutoQueue"),
            patch("seedsync.WebAppBuilder") as builder,
            patch("seedsync.ControllerJob", __name__="ControllerJob") as controller_job,
            patch("seedsync.WebAppJob", __name__="WebAppJob") as webapp_job,
            patch("seedsync.time.sleep"),
            self.assertRaises(ServiceRestart),
        ):
            builder.return_value.server_handler.is_restart_requested.return_value = True
            seedsync.run()
        return controller_job.return_value, webapp_job.return_value

    def test_run(self):
        incomplete = Seedsync._create_default_config().to_str()
        for name, settings, damaged, error in (
            ("complete", _SETTINGS_V1_0_3, False, None),
            ("damaged", _SETTINGS_V1_0_3, True, "controller.persist: invalid JSON at line 1 column 2"),
            ("incomplete", incomplete, False, Localization.Error.SETTINGS_INCOMPLETE),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as config_dir:
                with open(os.path.join(config_dir, "settings.cfg"), "w") as f:
                    f.write(settings)
                if damaged:
                    with open(os.path.join(config_dir, "controller.persist"), "w") as f:
                        f.write("{")
                before = _read_dir(config_dir)
                seedsync = _start(config_dir)
                controller_job, webapp_job = self._run(seedsync)

                webapp_job.start.assert_called_once_with()
                self.assertEqual(error is None, controller_job.start.called)
                self.assertEqual(error is None, seedsync.context.status.server.up)
                self.assertIn(error or "", seedsync.context.status.server.error_msg or "")
                # The save at shutdown runs unless a file is damaged
                self.assertEqual(damaged, before == _read_dir(config_dir))

    def test_exit_flag_with_incomplete_settings(self):
        with tempfile.TemporaryDirectory() as config_dir, self.assertRaisesRegex(AppError, "^Config is incomplete$"):
            _start(config_dir, "--exit")._can_start_controller()


class TestLoadIntegrationsConfig(unittest.TestCase):
    """Migration of legacy [Integrations] settings to integrations.json."""

    def setUp(self):
        self._tmpdir_obj = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmpdir_obj.name
        self.config_path = os.path.join(self.tmpdir, "settings.cfg")
        self.path_pairs_path = os.path.join(self.tmpdir, "path_pairs.json")
        self.integrations_path = os.path.join(self.tmpdir, "integrations.json")

    def tearDown(self):
        self._tmpdir_obj.cleanup()

    def _write_settings_with_integrations(self):
        with open(self.config_path, "w") as f:
            f.write(
                "[Integrations]\n"
                "sonarr_url = http://sonarr.local\n"
                "sonarr_api_key = sk-key\n"
                "sonarr_enabled = True\n"
                "radarr_url = \n"
                "radarr_api_key = \n"
                "radarr_enabled = False\n"
            )

    def _path_pairs_with_one(self) -> PathPairsConfig:
        from common import PathPair

        ppc = PathPairsConfig()
        ppc.add_pair(PathPair(name="TV", remote_path="/r", local_path="/l"))
        return ppc

    def test_migration_persists_path_pairs_before_integrations(self):
        """If a crash happens between integrations.json and path_pairs.json, we
        must have written path_pairs.json first so the next boot can re-run the
        migration cleanly. Otherwise we'd end up with instances that no pair
        references.
        """
        self._write_settings_with_integrations()
        ppc = self._path_pairs_with_one()
        ic = Seedsync._load_integrations_config(self.integrations_path, self.path_pairs_path, self.config_path, ppc)

        self.assertEqual(1, len(ic.instances))
        # path_pairs.json was written with the new instance attached
        with open(self.path_pairs_path) as f:
            persisted = json.load(f)
        attached = persisted["path_pairs"][0]["arr_target_ids"]
        self.assertEqual([ic.instances[0].id], attached)

    def test_existing_integrations_json_skips_migration(self):
        IntegrationsConfig().to_file(self.integrations_path)
        self._write_settings_with_integrations()
        ppc = self._path_pairs_with_one()
        ic = Seedsync._load_integrations_config(self.integrations_path, self.path_pairs_path, self.config_path, ppc)
        # Empty file already on disk → returned as-is, no migration
        self.assertEqual([], ic.instances)
        self.assertEqual([], ppc.pairs[0].arr_target_ids)

    def test_no_integrations_section_returns_empty_config(self):
        with open(self.config_path, "w") as f:
            f.write("[Lftp]\nremote_address = host\n")
        ppc = self._path_pairs_with_one()
        ic = Seedsync._load_integrations_config(self.integrations_path, self.path_pairs_path, self.config_path, ppc)
        self.assertEqual([], ic.instances)
        # path_pairs.json not rewritten when nothing to migrate
        self.assertFalse(os.path.exists(self.path_pairs_path))


class TestBackfillConfigDefaults(unittest.TestCase):
    """Tests for Seedsync._backfill_config_defaults()."""

    def test_none_fields_are_filled_with_defaults(self):
        """A config with None fields gets them filled with defaults and returns True."""
        config = Seedsync._create_default_config()
        # Simulate an upgrade: set some fields to None
        config.lftp.use_ssh_key = None
        config.controller.use_staging = None
        config.autoqueue.enabled = None

        changed = Seedsync._backfill_config_defaults(config)

        self.assertTrue(changed)
        # Verify that None fields were filled with default values
        defaults = Seedsync._create_default_config()
        self.assertEqual(defaults.lftp.use_ssh_key, config.lftp.use_ssh_key)
        self.assertEqual(defaults.controller.use_staging, config.controller.use_staging)
        self.assertEqual(defaults.autoqueue.enabled, config.autoqueue.enabled)

    def test_fully_populated_config_returns_false(self):
        """A fully populated config returns False and nothing changes."""
        config = Seedsync._create_default_config()
        original_dict = config.as_dict()

        changed = Seedsync._backfill_config_defaults(config)

        self.assertFalse(changed)
        self.assertEqual(original_dict, config.as_dict())


class TestPasswordRequired(unittest.TestCase):
    """When a blank or placeholder password leaves the config incomplete (#942)."""

    def _start(self, path):
        """What startup does with settings.cfg: load, backfill, save if changed, check"""
        config = Config.from_file(path)
        if Seedsync._backfill_config_defaults(config):
            config.to_file(path)
        return config, Seedsync._detect_incomplete_config(config)

    def test_password_required_unless_key_login_over_ssh(self):
        dummy = Config.DUMMY_VALUE
        for protocol, use_ssh_key, password, incomplete, stored in (
            ("sftp", True, "", False, ""),
            ("sftp", True, dummy, False, dummy),
            ("sftp", True, "S3CRET", False, "S3CRET"),
            ("sftp", False, "", True, dummy),
            ("sftp", False, dummy, True, dummy),
            ("ftps", True, "", True, dummy),
            ("ftps", True, dummy, True, dummy),
            ("ftps", True, "S3CRET", False, "S3CRET"),
        ):
            with (
                self.subTest(protocol=protocol, use_ssh_key=use_ssh_key, password=password),
                tempfile.TemporaryDirectory() as tmpdir,
            ):
                path = os.path.join(tmpdir, "settings.cfg")
                config = Seedsync._create_default_config()
                config.lftp.remote_address = "value"
                config.lftp.remote_username = "value"
                config.lftp.remote_path = "value"
                config.lftp.local_path = "value"
                config.lftp.protocol = protocol
                config.lftp.use_ssh_key = use_ssh_key
                config.lftp.remote_password = password
                config.to_file(path)

                # The second start reads what the first one saved, then a Settings change saves again
                for _ in range(2):
                    config, detected = self._start(path)
                    self.assertEqual(incomplete, detected)
                    config.to_file(path)
                    with open(path) as f:
                        self.assertIn(f"remote_password = {stored}\n", f.read())

    def test_blank_password_is_incomplete_again_when_key_login_is_turned_off(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "settings.cfg")
            config = Seedsync._create_default_config()
            for key in ("remote_address", "remote_username", "remote_path", "local_path"):
                config.lftp.set_property(key, "value")
            config.lftp.use_ssh_key = True
            config.lftp.remote_password = ""
            config.to_file(path)
            config, detected = self._start(path)
            self.assertFalse(detected)

            config.lftp.use_ssh_key = False
            config.to_file(path)
            self.assertTrue(self._start(path)[1])


class TestLoadPathPairsConfig(unittest.TestCase):
    """Tests for Seedsync._load_path_pairs_config()."""

    def setUp(self):
        self._tmpdir_obj = tempfile.TemporaryDirectory()
        self.tmpdir = self._tmpdir_obj.name
        self.path_pairs_path = os.path.join(self.tmpdir, "path_pairs.json")

    def tearDown(self):
        self._tmpdir_obj.cleanup()

    def _make_config_with_paths(self, remote_path, local_path):
        config = Seedsync._create_default_config()
        config.lftp.remote_path = remote_path
        config.lftp.local_path = local_path
        return config

    def test_happy_path_migration(self):
        """path_pairs.json absent, valid remote_path/local_path -> returns config with one 'Default' pair."""
        config = self._make_config_with_paths("/remote/data", "/local/data")
        ppc = Seedsync._load_path_pairs_config(self.path_pairs_path, config)

        self.assertEqual(1, len(ppc.pairs))
        self.assertEqual("Default", ppc.pairs[0].name)
        self.assertEqual("/remote/data", ppc.pairs[0].remote_path)
        self.assertEqual("/local/data", ppc.pairs[0].local_path)
        # File should have been persisted
        self.assertTrue(os.path.isfile(self.path_pairs_path))

    def test_migration_keeps_global_auto_queue_setting(self):
        """The migrated pair's flag replaces [AutoQueue] enabled, so it must start with the same value (#936)."""
        for enabled in (False, True):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as tmpdir:
                path = os.path.join(tmpdir, "path_pairs.json")
                config = self._make_config_with_paths("/remote/data", "/local/data")
                config.autoqueue.enabled = enabled
                ppc = Seedsync._load_path_pairs_config(path, config)

                self.assertIs(enabled, ppc.pairs[0].auto_queue)
                with open(path) as f:
                    self.assertIs(enabled, json.load(f)["path_pairs"][0]["auto_queue"])

    def test_no_migration_with_dummy_values(self):
        """path_pairs.json absent, dummy sentinel values -> returns empty config."""
        config = self._make_config_with_paths("<replace me>", "<replace me>")
        ppc = Seedsync._load_path_pairs_config(self.path_pairs_path, config)

        self.assertEqual(0, len(ppc.pairs))
        # File should NOT have been persisted
        self.assertFalse(os.path.isfile(self.path_pairs_path))

    def test_clean_load_from_existing_file(self):
        """path_pairs.json exists and is valid -> loads from file."""
        from common import PathPair, PathPairsConfig

        ppc = PathPairsConfig()
        ppc.add_pair(PathPair(name="Movies", remote_path="/r/movies", local_path="/l/movies"))
        ppc.to_file(self.path_pairs_path)

        config = self._make_config_with_paths("/other/remote", "/other/local")
        loaded = Seedsync._load_path_pairs_config(self.path_pairs_path, config)

        self.assertEqual(1, len(loaded.pairs))
        self.assertEqual("Movies", loaded.pairs[0].name)


class TestPersistResilience(unittest.TestCase):
    """Tests for issue #512: a transient persist() write failure must not kill the service.

    run() builds Controller/WebApp/real threads and loops forever, so it cannot be
    exercised directly. We test the extracted _persist_periodic() helper on a bare
    instance via Seedsync.__new__ with a mocked context/logger. (The need for
    __new__ here itself signals that run()'s shutdown/persist coupling is a future
    extraction candidate.)
    """

    def _make_bare_seedsync(self):
        s = Seedsync.__new__(Seedsync)
        s.context = MagicMock()
        return s

    def test_periodic_persist_failure_is_swallowed_and_logged(self):
        """A transient OSError (e.g. ENOSPC) during periodic persist must not propagate."""
        s = self._make_bare_seedsync()
        s.persist = MagicMock(side_effect=OSError("ENOSPC"))

        # Must NOT raise — the supervisor loop has to keep running.
        s._persist_periodic()

        s.persist.assert_called_once()
        s.context.logger.exception.assert_called_once()

    def test_periodic_persist_success_no_error_log(self):
        """On a successful persist, no error is logged."""
        s = self._make_bare_seedsync()
        s.persist = MagicMock()

        s._persist_periodic()

        s.persist.assert_called_once()
        s.context.logger.exception.assert_not_called()

    def test_periodic_persist_does_not_swallow_keyboardinterrupt(self):
        """The guard is `except Exception`, so BaseException-derived signals propagate."""
        s = self._make_bare_seedsync()
        s.persist = MagicMock(side_effect=KeyboardInterrupt())

        with self.assertRaises(KeyboardInterrupt):
            s._persist_periodic()

    def test_periodic_persist_does_not_swallow_systemexit(self):
        """SystemExit (also BaseException) must propagate, not be swallowed."""
        s = self._make_bare_seedsync()
        s.persist = MagicMock(side_effect=SystemExit())

        with self.assertRaises(SystemExit):
            s._persist_periodic()

    def test_final_persist_failure_is_swallowed_and_logged(self):
        """AC3: a write failure during the shutdown persist must not propagate,
        or it would mask the original in-flight exception run() re-raises."""
        s = self._make_bare_seedsync()
        s.persist = MagicMock(side_effect=OSError("ENOSPC"))

        s._final_persist()  # must NOT raise

        s.persist.assert_called_once()
        s.context.logger.exception.assert_called_once()

    def test_final_persist_success_no_error_log(self):
        s = self._make_bare_seedsync()
        s.persist = MagicMock()

        s._final_persist()

        s.persist.assert_called_once()
        s.context.logger.exception.assert_not_called()

    def test_shutdown_cause_intentional_exit_logged_at_info(self):
        """AC2: an intentional ServiceExit/ServiceRestart is logged at INFO, not
        surfaced as an error."""
        for exc in (ServiceExit(), ServiceRestart()):
            with self.subTest(exc=type(exc).__name__):
                s = self._make_bare_seedsync()
                try:
                    raise exc
                except (ServiceExit, ServiceRestart) as e:
                    s._log_shutdown_cause(e)
                s.context.logger.info.assert_called_once()
                s.context.logger.exception.assert_not_called()

    def test_shutdown_cause_unexpected_error_logged_at_exception(self):
        """AC2: a genuine crash is surfaced at ERROR/exception with a traceback,
        not the friendly INFO line — so an abnormal shutdown is visible."""
        s = self._make_bare_seedsync()
        try:
            raise RuntimeError("child thread blew up")
        except RuntimeError as e:
            s._log_shutdown_cause(e)
        s.context.logger.exception.assert_called_once()
        s.context.logger.info.assert_not_called()

    def test_service_exit_and_restart_are_app_errors_caught_by_shutdown_handler(self):
        """ServiceExit/ServiceRestart subclass Exception, so run()'s `except Exception`
        still catches them and the bare `raise` re-propagates them to the outer loop.
        This guards the invariant the fix must preserve."""
        self.assertIsInstance(ServiceExit(), Exception)
        self.assertIsInstance(ServiceRestart(), Exception)


class TestParseUmask(unittest.TestCase):
    def test_parses_octal_and_rejects_junk(self):
        self.assertEqual(0o000, parse_umask("000"))
        self.assertEqual(0o022, parse_umask(" 022 "))
        self.assertIsNone(parse_umask(None))
        self.assertIsNone(parse_umask(""))
        self.assertIsNone(parse_umask("abc"))


class TestCreateLogger(unittest.TestCase):
    """#792: a logdir adds the rotating file the Logs page reads; stdout
    (docker logs) must keep working either way."""

    def _handler_types(self, logdir):
        logger = Seedsync._create_logger("test-create-logger", "INFO", logdir)
        try:
            return {type(h) for h in logger.handlers}
        finally:
            for h in logger.handlers[:]:
                h.close()
                logger.removeHandler(h)

    def test_without_logdir_logs_to_stdout_only(self):
        self.assertEqual({logging.StreamHandler}, self._handler_types(None))

    def test_with_logdir_logs_to_stdout_and_file(self):
        with tempfile.TemporaryDirectory() as logdir:
            self.assertEqual({logging.StreamHandler, RotatingFileHandler}, self._handler_types(logdir))
            self.assertTrue(os.path.exists(os.path.join(logdir, "test-create-logger.log")))

    def test_file_name_that_is_not_utf8_reaches_the_log_file(self):
        """#955: a strict file handler drops the whole line."""
        with tempfile.TemporaryDirectory() as logdir, patch("sys.stdout", io.StringIO()):
            logger = Seedsync._create_logger("test-create-logger", "INFO", logdir)
            try:
                logger.error("Checksum mismatch for caf\udce9.txt")
            finally:
                for h in logger.handlers[:]:
                    h.close()
                    logger.removeHandler(h)
            with open(os.path.join(logdir, "test-create-logger.log"), encoding="utf-8") as f:
                self.assertIn("Checksum mismatch for caf\\udce9.txt", f.read())

    def test_unopenable_log_file_falls_back_to_stdout(self):
        """A log file left behind by a previous PUID must not stop startup."""
        with tempfile.TemporaryDirectory() as logdir:
            log_path = os.path.join(logdir, "test-create-logger.log")
            with open(log_path, "w"):
                pass
            os.chmod(log_path, 0o000)
            if os.access(log_path, os.W_OK):
                self.skipTest("running as root; chmod 000 does not block writes")
            try:
                with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    self.assertEqual({logging.StreamHandler}, self._handler_types(logdir))
                self.assertIn("logging to stdout only", stderr.getvalue())
            finally:
                os.chmod(log_path, 0o600)


class TestHandleControllerFailure(unittest.TestCase):
    """Tests for _handle_controller_failure(): an UnrecoverableError from
    controller_job (bad credentials, wrong path, missing remote shell) must
    stop only the controller, not the whole app -- taking the whole process
    down just crash-loops the container on every restart attempt instead of
    letting the user fix the config. Everything else re-raises so the process
    exits as before.
    """

    def _make_bare_seedsync(self, exit_on_error=False):
        s = Seedsync.__new__(Seedsync)
        s.context = MagicMock()
        s.context.args.exit = exit_on_error
        return s

    def test_stops_and_joins_the_controller_job(self):
        s = self._make_bare_seedsync()
        controller_job = MagicMock()

        s._handle_controller_failure(controller_job, UnrecoverableError("Incorrect password"))

        controller_job.terminate.assert_called_once()
        controller_job.join.assert_called_once()

    def test_logs_loudly_so_the_failure_stays_visible(self):
        s = self._make_bare_seedsync()

        s._handle_controller_failure(MagicMock(), UnrecoverableError("Permission denied (publickey,password)"))

        s.context.logger.exception.assert_called_once()

    def test_nonrecoverable_scanner_error_stops_only_the_controller(self):
        """ScannerError is the type a bad Server Script Path / missing remote
        shell / bad credentials arrive as from the scanner process."""
        s = self._make_bare_seedsync()
        controller_job = MagicMock()

        s._handle_controller_failure(controller_job, ScannerError("Server Script Path is a directory"))

        controller_job.terminate.assert_called_once()
        self.assertFalse(s.context.status.server.up)

    def test_surfaces_the_error_via_status_for_the_ui(self):
        """This reuses the same status.server fields the "config incomplete"
        path (and the frontend's danger banner) already use, so the error is
        visible on Settings without any new UI plumbing."""
        s = self._make_bare_seedsync()

        s._handle_controller_failure(MagicMock(), UnrecoverableError("Incorrect password"))

        self.assertFalse(s.context.status.server.up)
        self.assertEqual("Incorrect password", s.context.status.server.error_msg)

    def test_status_is_published_before_waiting_on_controller_teardown(self):
        """join() blocks on Controller.exit(); the UI shouldn't wait on that."""
        s = self._make_bare_seedsync()
        controller_job = MagicMock()
        seen_on_join = {}
        controller_job.join.side_effect = lambda: seen_on_join.update(
            up=s.context.status.server.up, error_msg=s.context.status.server.error_msg
        )

        s._handle_controller_failure(controller_job, UnrecoverableError("Incorrect password"))

        self.assertEqual({"up": False, "error_msg": "Incorrect password"}, seen_on_join)

    def test_unexpected_error_is_reraised(self):
        """Anything that isn't an UnrecoverableError is a bug or something
        that may heal on its own; keep exiting so Docker's restart policy
        retries it. The message no longer matters, only the type."""
        s = self._make_bare_seedsync()
        controller_job = MagicMock()
        for exc in (RuntimeError("Failed to scan local directory"), PermissionError("Permission denied (publickey)")):
            with self.subTest(exc=exc), self.assertRaises(type(exc)):
                s._handle_controller_failure(controller_job, exc)

        controller_job.terminate.assert_not_called()

    def test_service_exit_and_restart_are_reraised(self):
        """A signal can raise these asynchronously while the main loop is
        inside propagate_exception(); they must still shut the process down."""
        s = self._make_bare_seedsync()
        for exc in (ServiceExit(), ServiceRestart()):
            with self.subTest(exc=type(exc).__name__), self.assertRaises(type(exc)):
                s._handle_controller_failure(MagicMock(), exc)

    def test_exit_flag_reraises_unrecoverable_error(self):
        s = self._make_bare_seedsync(exit_on_error=True)

        with self.assertRaises(UnrecoverableError):
            s._handle_controller_failure(MagicMock(), UnrecoverableError("Incorrect password"))
