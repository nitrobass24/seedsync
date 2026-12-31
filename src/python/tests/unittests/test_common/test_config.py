# Copyright 2017, Inderpreet Singh, All rights reserved.

import os
import tempfile
import unittest

from common import Config, ConfigError, PersistError
from common.config import Checkers, Converters, InnerConfig


class TestConverters(unittest.TestCase):
    def test_int(self):
        self.assertEqual(0, Converters.int(None, "", "0"))
        self.assertEqual(1, Converters.int(None, "", "1"))
        self.assertEqual(-1, Converters.int(None, "", "-1"))
        self.assertEqual(5000, Converters.int(None, "", "5000"))
        self.assertEqual(-5000, Converters.int(None, "", "-5000"))
        with self.assertRaises(ConfigError) as e:
            Converters.int(TestConverters, "bad", "")
        self.assertEqual("Bad config: TestConverters.bad is empty", str(e.exception))
        with self.assertRaises(ConfigError) as e:
            Converters.int(TestConverters, "bad", "3.14")
        self.assertEqual("Bad config: TestConverters.bad (3.14) must be an integer value", str(e.exception))
        with self.assertRaises(ConfigError) as e:
            Converters.int(TestConverters, "bad", "cat")
        self.assertEqual("Bad config: TestConverters.bad (cat) must be an integer value", str(e.exception))

    def test_bool(self):
        self.assertEqual(True, Converters.bool(None, "", "True"))
        self.assertEqual(False, Converters.bool(None, "", "False"))
        self.assertEqual(True, Converters.bool(None, "", "true"))
        self.assertEqual(False, Converters.bool(None, "", "false"))
        self.assertEqual(True, Converters.bool(None, "", "TRUE"))
        self.assertEqual(False, Converters.bool(None, "", "FALSE"))
        self.assertEqual(True, Converters.bool(None, "", "1"))
        self.assertEqual(False, Converters.bool(None, "", "0"))
        with self.assertRaises(ConfigError) as e:
            Converters.bool(TestConverters, "bad", "")
        self.assertEqual("Bad config: TestConverters.bad is empty", str(e.exception))
        with self.assertRaises(ConfigError) as e:
            Converters.bool(TestConverters, "bad", "cat")
        self.assertEqual("Bad config: TestConverters.bad (cat) must be a boolean value", str(e.exception))
        with self.assertRaises(ConfigError) as e:
            Converters.bool(TestConverters, "bad", "-3.14")
        self.assertEqual("Bad config: TestConverters.bad (-3.14) must be a boolean value", str(e.exception))


class TestCheckers(unittest.TestCase):
    def test_algorithm_allowed(self):
        self.assertEqual("md5", Checkers.algorithm_allowed(None, "", "md5"))
        self.assertEqual("sha1", Checkers.algorithm_allowed(None, "", "sha1"))
        self.assertEqual("sha256", Checkers.algorithm_allowed(None, "", "sha256"))
        # Case normalization
        self.assertEqual("md5", Checkers.algorithm_allowed(None, "", "MD5"))
        self.assertEqual("sha256", Checkers.algorithm_allowed(None, "", "SHA256"))
        # Invalid algorithm
        with self.assertRaises(ConfigError):
            Checkers.algorithm_allowed(TestCheckers, "algo", "sha-256")
        with self.assertRaises(ConfigError):
            Checkers.algorithm_allowed(TestCheckers, "algo", "")
        with self.assertRaises(ConfigError):
            Checkers.algorithm_allowed(TestCheckers, "algo", "invalid")

    def test_protocol_allowed(self):
        self.assertEqual("sftp", Checkers.protocol_allowed(None, "", "sftp"))
        self.assertEqual("ftps", Checkers.protocol_allowed(None, "", "ftps"))
        # Case + whitespace normalization
        self.assertEqual("sftp", Checkers.protocol_allowed(None, "", "SFTP"))
        self.assertEqual("ftps", Checkers.protocol_allowed(None, "", "  Ftps  "))
        # Invalid protocols
        with self.assertRaises(ConfigError):
            Checkers.protocol_allowed(TestCheckers, "protocol", "scp")
        with self.assertRaises(ConfigError):
            Checkers.protocol_allowed(TestCheckers, "protocol", "sptf")
        with self.assertRaises(ConfigError):
            Checkers.protocol_allowed(TestCheckers, "protocol", "")
        with self.assertRaises(ConfigError):
            Checkers.protocol_allowed(TestCheckers, "protocol", "ftp")

    def test_log_level_allowed(self):
        for level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            self.assertEqual(level, Checkers.log_level_allowed(None, "", level))
        # Case normalization
        self.assertEqual("DEBUG", Checkers.log_level_allowed(None, "", "debug"))
        self.assertEqual("INFO", Checkers.log_level_allowed(None, "", "Info"))
        # Invalid levels
        with self.assertRaises(ConfigError):
            Checkers.log_level_allowed(TestCheckers, "level", "WARN")
        with self.assertRaises(ConfigError):
            Checkers.log_level_allowed(TestCheckers, "level", "")
        with self.assertRaises(ConfigError):
            Checkers.log_level_allowed(TestCheckers, "level", "invalid")


class DummyInnerConfig(InnerConfig):
    c_prop1 = InnerConfig._create_property("prop1", Checkers.null, Converters.null)
    a_prop2 = InnerConfig._create_property("prop2", Checkers.null, Converters.null)
    b_prop3 = InnerConfig._create_property("prop3", Checkers.null, Converters.null)

    def __init__(self):
        self.c_prop1 = "1"
        self.a_prop2 = "2"
        self.b_prop3 = "3"


class DummyInnerConfig2(InnerConfig):
    prop_int = InnerConfig._create_property("prop_int", Checkers.null, Converters.int)
    prop_str = InnerConfig._create_property("prop_str", Checkers.string_nonempty, Converters.null)

    def __init__(self):
        self.prop_int = None
        self.prop_str = None


class TestInnerConfig(unittest.TestCase):
    def test_property_order(self):
        dummy_config = DummyInnerConfig()
        self.assertEqual(["c_prop1", "a_prop2", "b_prop3"], list(dummy_config.as_dict().keys()))

    def test_has_property(self):
        dummy_config = DummyInnerConfig()
        self.assertTrue(dummy_config.has_property("c_prop1"))
        self.assertTrue(dummy_config.has_property("a_prop2"))
        self.assertTrue(dummy_config.has_property("b_prop3"))
        self.assertFalse(dummy_config.has_property("not_prop"))
        self.assertFalse(dummy_config.has_property("__init__"))
        self.assertFalse(dummy_config.has_property(""))

    def test_checker_is_called(self):
        dummy_config = DummyInnerConfig2()
        dummy_config.prop_str = "a string"
        self.assertEqual("a string", dummy_config.prop_str)
        with self.assertRaises(ConfigError) as e:
            dummy_config.prop_str = ""
        self.assertEqual("Bad config: DummyInnerConfig2.prop_str is empty", str(e.exception))

    def test_converter_is_called(self):
        dummy_config = DummyInnerConfig2.from_dict({"prop_int": "5", "prop_str": "a"})
        self.assertEqual(5, dummy_config.prop_int)
        with self.assertRaises(ConfigError) as e:
            DummyInnerConfig2.from_dict({"prop_int": "cat", "prop_str": "a"})
        self.assertEqual("Bad config: DummyInnerConfig2.prop_int (cat) must be an integer value", str(e.exception))


class TestConfig(unittest.TestCase):
    def __check_empty_error(self, cls, good_dict, key):
        """
        Helper method to check that a config class rejects empty/whitespace values.
        For properties with None defaults, "" is treated as "missing" by from_dict
        (round-trip preservation: None -> "" -> None). In that case we verify the
        property stays None. Whitespace-only values should always raise ConfigError.
        """
        bad_dict = dict(good_dict)
        bad_dict[key] = ""
        try:
            result = cls.from_dict(bad_dict)
            # No error means the round-trip guard preserved the None default
            self.assertIsNone(getattr(result, key))
        except ConfigError as error:
            self.assertTrue(str(error).startswith("Bad config"))
        bad_dict[key] = "   "
        with self.assertRaises(ConfigError) as error:
            cls.from_dict(bad_dict)
        self.assertTrue(str(error.exception).startswith("Bad config"))

    def check_common(self, cls, good_dict, keys):
        """
        Helper method to run some common checks
        :param cls:
        :param good_dict:
        :param keys:
        :return:
        """
        for key in keys:
            # empty value
            self.__check_empty_error(cls, good_dict, key)

    def check_bad_value_error(self, cls, good_dict, key, value):
        """
        Helper method to check that a config class raises an error on
        a bad value
        :param cls:
        :param good_dict:
        :param key:
        :param value:
        :return:
        """
        bad_dict = dict(good_dict)
        bad_dict[key] = value
        with self.assertRaises(ConfigError) as error:
            cls.from_dict(bad_dict)
        self.assertTrue(str(error.exception).startswith("Bad config"))

    def test_has_section(self):
        config = Config()
        self.assertTrue(config.has_section("general"))
        self.assertTrue(config.has_section("lftp"))
        self.assertTrue(config.has_section("controller"))
        self.assertTrue(config.has_section("web"))
        self.assertTrue(config.has_section("autoqueue"))
        self.assertFalse(config.has_section("nope"))
        self.assertFalse(config.has_section("from_file"))
        self.assertFalse(config.has_section("__init__"))

    def test_general(self):
        good_dict = {
            "log_level": "DEBUG",
            "verbose": "False",
        }
        general = Config.General.from_dict(good_dict)
        self.assertEqual("DEBUG", general.log_level)
        self.assertEqual(False, general.verbose)

        self.check_common(Config.General, good_dict, {"verbose"})

        # bad values
        self.check_bad_value_error(Config.General, good_dict, "log_level", "SomeString")
        self.check_bad_value_error(Config.General, good_dict, "log_level", "-1")
        self.check_bad_value_error(Config.General, good_dict, "verbose", "SomeString")
        self.check_bad_value_error(Config.General, good_dict, "verbose", "-1")

        # all valid log levels
        for level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            general = Config.General.from_dict({"log_level": level, "verbose": "False"})
            self.assertEqual(level, general.log_level)

        # case insensitive input is normalized to uppercase
        general = Config.General.from_dict({"log_level": "info", "verbose": "False"})
        self.assertEqual("INFO", general.log_level)

    def test_general_old_debug_key_ignored(self):
        """Old config files with 'debug' key should be silently ignored"""
        old_dict = {
            "debug": "True",
            "verbose": "False",
        }
        general = Config.General.from_dict(old_dict)
        # 'debug' is unknown and silently ignored; log_level gets its default
        self.assertEqual("INFO", general.log_level)
        self.assertEqual(False, general.verbose)

    def test_lftp(self):
        good_dict = {
            "remote_address": "remote.server.com",
            "remote_username": "remote-user",
            "remote_password": "password",
            "remote_port": "3456",
            "remote_path": "/path/on/remote/server",
            "local_path": "/path/on/local/server",
            "remote_path_to_scan_script": "/path/on/remote/server/to/scan/script",
            "use_ssh_key": "False",
            "num_max_parallel_downloads": "2",
            "num_max_parallel_files_per_download": "3",
            "num_max_connections_per_root_file": "4",
            "num_max_connections_per_dir_file": "6",
            "num_max_total_connections": "7",
            "use_temp_file": "True",
            "net_limit_rate": "500K",
            "net_socket_buffer": "8M",
            "sftp_max_packets_in_flight": "128",
            "sftp_size_read": "131072",
            "pget_min_chunk_size": "100M",
            "mirror_parallel_directories": "True",
            "net_timeout": "20",
            "net_max_retries": "2",
            "net_reconnect_interval_base": "3",
            "net_reconnect_interval_multiplier": "1",
            "protocol": "ftps",
            "remote_ftp_port": "21",
            "ftp_ssl_verify_certificate": "True",
        }
        lftp = Config.Lftp.from_dict(good_dict)
        self.assertEqual("remote.server.com", lftp.remote_address)
        self.assertEqual("remote-user", lftp.remote_username)
        self.assertEqual("password", lftp.remote_password)
        self.assertEqual(3456, lftp.remote_port)
        self.assertEqual("/path/on/remote/server", lftp.remote_path)
        self.assertEqual("/path/on/local/server", lftp.local_path)
        self.assertEqual("/path/on/remote/server/to/scan/script", lftp.remote_path_to_scan_script)
        self.assertEqual(False, lftp.use_ssh_key)
        self.assertEqual(2, lftp.num_max_parallel_downloads)
        self.assertEqual(3, lftp.num_max_parallel_files_per_download)
        self.assertEqual(4, lftp.num_max_connections_per_root_file)
        self.assertEqual(6, lftp.num_max_connections_per_dir_file)
        self.assertEqual(7, lftp.num_max_total_connections)
        self.assertEqual(True, lftp.use_temp_file)
        self.assertEqual("500K", lftp.net_limit_rate)
        self.assertEqual("8M", lftp.net_socket_buffer)
        self.assertEqual(128, lftp.sftp_max_packets_in_flight)
        self.assertEqual(131072, lftp.sftp_size_read)
        self.assertEqual("100M", lftp.pget_min_chunk_size)
        self.assertEqual(True, lftp.mirror_parallel_directories)
        self.assertEqual(20, lftp.net_timeout)
        self.assertEqual(2, lftp.net_max_retries)
        self.assertEqual(3, lftp.net_reconnect_interval_base)
        self.assertEqual(1, lftp.net_reconnect_interval_multiplier)
        self.assertEqual("ftps", lftp.protocol)
        self.assertEqual(21, lftp.remote_ftp_port)
        self.assertEqual(True, lftp.ftp_ssl_verify_certificate)

        self.check_common(
            Config.Lftp,
            good_dict,
            {
                "remote_address",
                "remote_username",
                "remote_port",
                "remote_path",
                "local_path",
                "remote_path_to_scan_script",
                "use_ssh_key",
                "num_max_parallel_downloads",
                "num_max_parallel_files_per_download",
                "num_max_connections_per_root_file",
                "num_max_connections_per_dir_file",
                "num_max_total_connections",
                "use_temp_file",
                "mirror_parallel_directories",
                "net_timeout",
                "net_max_retries",
                "net_reconnect_interval_base",
                "net_reconnect_interval_multiplier",
            },
        )

        # remote_password allows empty values (for SSH key auth)
        # Note: from_dict treats "" as "missing" for None-default properties
        # (round-trip preservation), so empty password resolves to None
        empty_pw_dict = dict(good_dict)
        empty_pw_dict["remote_password"] = ""
        lftp_empty_pw = Config.Lftp.from_dict(empty_pw_dict)
        self.assertIsNone(lftp_empty_pw.remote_password)

        # net_limit_rate allows empty values (means unlimited)
        empty_rate_dict = dict(good_dict)
        empty_rate_dict["net_limit_rate"] = ""
        lftp_empty_rate = Config.Lftp.from_dict(empty_rate_dict)
        self.assertEqual("", lftp_empty_rate.net_limit_rate)

        # net_socket_buffer and pget_min_chunk_size default to None, so ""
        # is treated as "missing" by from_dict (round-trip preservation)
        empty_buf_dict = dict(good_dict)
        empty_buf_dict["net_socket_buffer"] = ""
        lftp_empty_buf = Config.Lftp.from_dict(empty_buf_dict)
        self.assertIsNone(lftp_empty_buf.net_socket_buffer)

        empty_chunk_dict = dict(good_dict)
        empty_chunk_dict["pget_min_chunk_size"] = ""
        lftp_empty_chunk = Config.Lftp.from_dict(empty_chunk_dict)
        self.assertIsNone(lftp_empty_chunk.pget_min_chunk_size)

        # bad values
        self.check_bad_value_error(Config.Lftp, good_dict, "remote_port", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "remote_port", "0")
        self.check_bad_value_error(Config.Lftp, good_dict, "use_ssh_key", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "use_ssh_key", "SomeString")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_parallel_downloads", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_parallel_downloads", "0")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_parallel_files_per_download", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_parallel_files_per_download", "0")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_connections_per_root_file", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_connections_per_root_file", "0")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_connections_per_dir_file", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_connections_per_dir_file", "0")
        self.check_bad_value_error(Config.Lftp, good_dict, "num_max_total_connections", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "use_temp_file", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "use_temp_file", "SomeString")
        self.check_bad_value_error(Config.Lftp, good_dict, "mirror_parallel_directories", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "mirror_parallel_directories", "SomeString")
        self.check_bad_value_error(Config.Lftp, good_dict, "net_timeout", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "net_max_retries", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "net_reconnect_interval_base", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "net_reconnect_interval_multiplier", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "protocol", "scp")
        self.check_bad_value_error(Config.Lftp, good_dict, "protocol", "sptf")
        self.check_bad_value_error(Config.Lftp, good_dict, "remote_ftp_port", "-1")
        self.check_bad_value_error(Config.Lftp, good_dict, "remote_ftp_port", "0")

    def test_controller(self):
        good_dict = {
            "interval_ms_remote_scan": "30000",
            "interval_ms_local_scan": "10000",
            "interval_ms_downloading_scan": "2000",
            "extract_path": "/extract/path",
            "use_local_path_as_extract_path": "True",
            "use_staging": "False",
            "staging_path": "/staging/path",
            "enable_nested_navigation": "False",
        }
        controller = Config.Controller.from_dict(good_dict)
        self.assertEqual(30000, controller.interval_ms_remote_scan)
        self.assertEqual(10000, controller.interval_ms_local_scan)
        self.assertEqual(2000, controller.interval_ms_downloading_scan)
        self.assertEqual("/extract/path", controller.extract_path)
        self.assertEqual(True, controller.use_local_path_as_extract_path)
        self.assertEqual(False, controller.use_staging)
        self.assertEqual("/staging/path", controller.staging_path)
        self.assertEqual(False, controller.enable_nested_navigation)

        self.check_common(
            Config.Controller,
            good_dict,
            {
                "interval_ms_remote_scan",
                "interval_ms_local_scan",
                "interval_ms_downloading_scan",
                "extract_path",
                "use_local_path_as_extract_path",
                "use_staging",
                "staging_path",
                "enable_nested_navigation",
            },
        )

        # bad values
        self.check_bad_value_error(Config.Controller, good_dict, "interval_ms_remote_scan", "-1")
        self.check_bad_value_error(Config.Controller, good_dict, "interval_ms_remote_scan", "0")
        self.check_bad_value_error(Config.Controller, good_dict, "interval_ms_local_scan", "-1")
        self.check_bad_value_error(Config.Controller, good_dict, "interval_ms_local_scan", "0")
        self.check_bad_value_error(Config.Controller, good_dict, "interval_ms_downloading_scan", "-1")
        self.check_bad_value_error(Config.Controller, good_dict, "interval_ms_downloading_scan", "0")
        self.check_bad_value_error(Config.Controller, good_dict, "use_local_path_as_extract_path", "SomeString")
        self.check_bad_value_error(Config.Controller, good_dict, "use_local_path_as_extract_path", "-1")
        self.check_bad_value_error(Config.Controller, good_dict, "use_staging", "SomeString")
        self.check_bad_value_error(Config.Controller, good_dict, "use_staging", "-1")
        self.check_bad_value_error(Config.Controller, good_dict, "enable_nested_navigation", "SomeString")
        self.check_bad_value_error(Config.Controller, good_dict, "enable_nested_navigation", "-1")

    def test_web(self):
        good_dict = {
            "port": "1234",
        }
        web = Config.Web.from_dict(good_dict)
        self.assertEqual(1234, web.port)

        self.check_common(Config.Web, good_dict, {"port"})

        # bad values
        self.check_bad_value_error(Config.Web, good_dict, "port", "-1")
        self.check_bad_value_error(Config.Web, good_dict, "port", "0")

    def test_autoqueue(self):
        good_dict = {"enabled": "True", "patterns_only": "False", "auto_extract": "True", "auto_delete_remote": "False"}
        autoqueue = Config.AutoQueue.from_dict(good_dict)
        self.assertEqual(True, autoqueue.enabled)
        self.assertEqual(False, autoqueue.patterns_only)
        self.assertEqual(True, autoqueue.auto_extract)
        self.assertEqual(False, autoqueue.auto_delete_remote)

        self.check_common(
            Config.AutoQueue, good_dict, {"enabled", "patterns_only", "auto_extract", "auto_delete_remote"}
        )

        # bad values
        self.check_bad_value_error(Config.AutoQueue, good_dict, "enabled", "SomeString")
        self.check_bad_value_error(Config.AutoQueue, good_dict, "enabled", "-1")
        self.check_bad_value_error(Config.AutoQueue, good_dict, "patterns_only", "SomeString")
        self.check_bad_value_error(Config.AutoQueue, good_dict, "patterns_only", "-1")
        self.check_bad_value_error(Config.AutoQueue, good_dict, "auto_extract", "SomeString")
        self.check_bad_value_error(Config.AutoQueue, good_dict, "auto_extract", "-1")
        self.check_bad_value_error(Config.AutoQueue, good_dict, "auto_delete_remote", "SomeString")
        self.check_bad_value_error(Config.AutoQueue, good_dict, "auto_delete_remote", "-1")

    def test_validate(self):
        good_dict = {"enabled": "True", "algorithm": "sha256", "auto_validate": "False", "xfer_verify": "True"}
        validate = Config.Validate.from_dict(good_dict)
        self.assertEqual(True, validate.enabled)
        self.assertEqual("sha256", validate.algorithm)
        self.assertEqual(False, validate.auto_validate)
        self.assertEqual(True, validate.xfer_verify)

        self.check_common(Config.Validate, good_dict, {"enabled", "auto_validate", "xfer_verify"})

        # bad values
        self.check_bad_value_error(Config.Validate, good_dict, "enabled", "SomeString")
        self.check_bad_value_error(Config.Validate, good_dict, "enabled", "-1")
        self.check_bad_value_error(Config.Validate, good_dict, "auto_validate", "SomeString")
        self.check_bad_value_error(Config.Validate, good_dict, "auto_validate", "-1")
        self.check_bad_value_error(Config.Validate, good_dict, "xfer_verify", "SomeString")
        self.check_bad_value_error(Config.Validate, good_dict, "xfer_verify", "-1")
        self.check_bad_value_error(Config.Validate, good_dict, "algorithm", "invalid")
        self.check_bad_value_error(Config.Validate, good_dict, "algorithm", "")

    def test_validate_defaults(self):
        """Validate section should have sensible defaults"""
        validate = Config.Validate()
        self.assertEqual(False, validate.enabled)
        self.assertEqual("md5", validate.algorithm)
        self.assertEqual(True, validate.auto_validate)
        self.assertEqual(True, validate.xfer_verify)

    def test_validate_missing_xfer_verify_uses_default(self):
        """Missing xfer_verify key should use default True (backward compat)"""
        good_dict = {
            "enabled": "True",
            "algorithm": "md5",
            "auto_validate": "True",
            # xfer_verify intentionally omitted
        }
        validate = Config.Validate.from_dict(good_dict)
        self.assertEqual(True, validate.enabled)
        self.assertEqual(True, validate.xfer_verify)

    def test_from_file(self):
        # Create empty config file
        fd, config_file_path = tempfile.mkstemp(suffix="test_config")
        os.close(fd)
        config_file = open(config_file_path, "w")

        config_file.write("""
        [General]
        log_level=WARNING
        verbose=True

        [Lftp]
        remote_address=remote.server.com
        remote_username=remote-user
        remote_password=remote-pass
        remote_port = 3456
        remote_path=/path/on/remote/server
        local_path=/path/on/local/server
        remote_path_to_scan_script=/path/on/remote/server/to/scan/script
        use_ssh_key=True
        num_max_parallel_downloads=2
        num_max_parallel_files_per_download=3
        num_max_connections_per_root_file=4
        num_max_connections_per_dir_file=5
        num_max_total_connections=7
        use_temp_file=False
        net_limit_rate=500K

        [Controller]
        interval_ms_remote_scan=30000
        interval_ms_local_scan=10000
        interval_ms_downloading_scan=2000
        extract_path=/path/where/to/extract/stuff
        use_local_path_as_extract_path=False
        use_staging=True
        staging_path=/path/to/staging

        [Web]
        port=88

        [AutoQueue]
        enabled=False
        patterns_only=True
        auto_extract=True
        auto_delete_remote=False
        """)
        config_file.flush()
        config = Config.from_file(config_file.name)

        self.assertEqual("WARNING", config.general.log_level)
        self.assertEqual(True, config.general.verbose)

        self.assertEqual("remote.server.com", config.lftp.remote_address)
        self.assertEqual("remote-user", config.lftp.remote_username)
        self.assertEqual("remote-pass", config.lftp.remote_password)
        self.assertEqual(3456, config.lftp.remote_port)
        self.assertEqual("/path/on/remote/server", config.lftp.remote_path)
        self.assertEqual("/path/on/local/server", config.lftp.local_path)
        self.assertEqual("/path/on/remote/server/to/scan/script", config.lftp.remote_path_to_scan_script)
        self.assertEqual(True, config.lftp.use_ssh_key)
        self.assertEqual(2, config.lftp.num_max_parallel_downloads)
        self.assertEqual(3, config.lftp.num_max_parallel_files_per_download)
        self.assertEqual(4, config.lftp.num_max_connections_per_root_file)
        self.assertEqual(5, config.lftp.num_max_connections_per_dir_file)
        self.assertEqual(7, config.lftp.num_max_total_connections)
        self.assertEqual(False, config.lftp.use_temp_file)
        self.assertEqual("500K", config.lftp.net_limit_rate)

        self.assertEqual(30000, config.controller.interval_ms_remote_scan)
        self.assertEqual(10000, config.controller.interval_ms_local_scan)
        self.assertEqual(2000, config.controller.interval_ms_downloading_scan)
        self.assertEqual("/path/where/to/extract/stuff", config.controller.extract_path)
        self.assertEqual(False, config.controller.use_local_path_as_extract_path)
        self.assertEqual(True, config.controller.use_staging)
        self.assertEqual("/path/to/staging", config.controller.staging_path)

        self.assertEqual(88, config.web.port)

        self.assertEqual(False, config.autoqueue.enabled)
        self.assertEqual(True, config.autoqueue.patterns_only)
        self.assertEqual(True, config.autoqueue.auto_extract)
        self.assertEqual(False, config.autoqueue.auto_delete_remote)

        # unknown sections are silently ignored (forward/backward compatibility)
        config_file.write("""
        [Unknown]
        key=value
        """)
        config_file.flush()
        config2 = Config.from_file(config_file.name)
        # Should load without error, known sections still valid
        self.assertEqual("WARNING", config2.general.log_level)

        # Remove config file
        config_file.close()
        os.remove(config_file.name)

    def test_to_file(self):
        fd, config_file_path = tempfile.mkstemp(suffix="test_config")
        os.close(fd)

        config = Config()
        config.general.log_level = "DEBUG"
        config.general.verbose = False
        config.lftp.remote_address = "server.remote.com"
        config.lftp.remote_username = "user-on-remote-server"
        config.lftp.remote_password = "pass-on-remote-server"
        config.lftp.remote_port = 3456
        config.lftp.remote_path = "/remote/server/path"
        config.lftp.local_path = "/local/server/path"
        config.lftp.remote_path_to_scan_script = "/remote/server/path/to/script"
        config.lftp.remote_python_path = "/opt/python/bin/python3"
        config.lftp.use_ssh_key = True
        config.lftp.num_max_parallel_downloads = 6
        config.lftp.num_max_parallel_files_per_download = 7
        config.lftp.num_max_connections_per_root_file = 2
        config.lftp.num_max_connections_per_dir_file = 3
        config.lftp.num_max_total_connections = 4
        config.lftp.use_temp_file = True
        config.lftp.net_limit_rate = "500K"
        config.lftp.net_socket_buffer = "8M"
        config.lftp.sftp_max_packets_in_flight = 128
        config.lftp.sftp_size_read = 131072
        config.lftp.pget_min_chunk_size = "100M"
        config.lftp.mirror_parallel_directories = True
        config.lftp.net_timeout = 20
        config.lftp.net_max_retries = 2
        config.lftp.net_reconnect_interval_base = 3
        config.lftp.net_reconnect_interval_multiplier = 1
        config.controller.interval_ms_remote_scan = 1234
        config.controller.interval_ms_local_scan = 5678
        config.controller.interval_ms_downloading_scan = 9012
        config.controller.extract_path = "/path/extract/stuff"
        config.controller.use_local_path_as_extract_path = True
        config.controller.use_staging = False
        config.controller.staging_path = "/staging"
        config.controller.enable_nested_navigation = False
        config.web.port = 13
        config.autoqueue.enabled = True
        config.autoqueue.patterns_only = True
        config.autoqueue.auto_extract = False
        config.autoqueue.auto_delete_remote = True
        config.to_file(config_file_path)
        with open(config_file_path) as f:
            actual_str = f.read()
        print(actual_str)

        golden_str = """
        [General]
        log_level = DEBUG
        verbose = False
        exclude_patterns =

        [Lftp]
        remote_address = server.remote.com
        remote_username = user-on-remote-server
        remote_password = pass-on-remote-server
        remote_port = 3456
        remote_path = /remote/server/path
        local_path = /local/server/path
        remote_path_to_scan_script = /remote/server/path/to/script
        remote_python_path = /opt/python/bin/python3
        use_ssh_key = True
        num_max_parallel_downloads = 6
        num_max_parallel_files_per_download = 7
        num_max_connections_per_root_file = 2
        num_max_connections_per_dir_file = 3
        num_max_total_connections = 4
        use_temp_file = True
        net_limit_rate = 500K
        net_socket_buffer = 8M
        sftp_max_packets_in_flight = 128
        sftp_size_read = 131072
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
        interval_ms_remote_scan = 1234
        interval_ms_local_scan = 5678
        interval_ms_downloading_scan = 9012
        extract_path = /path/extract/stuff
        use_local_path_as_extract_path = True
        use_staging = False
        staging_path = /staging
        enable_nested_navigation = False

        [Web]
        port = 13
        api_key =

        [AutoQueue]
        enabled = True
        patterns_only = True
        auto_extract = False
        auto_delete_remote = True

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

        golden_lines = [s.strip() for s in golden_str.splitlines()]
        golden_lines = list(filter(None, golden_lines))  # remove blank lines
        actual_lines = [s.strip() for s in actual_str.splitlines()]
        actual_lines = list(filter(None, actual_lines))  # remove blank lines

        self.assertEqual(len(golden_lines), len(actual_lines))
        for i, _ in enumerate(golden_lines):
            self.assertEqual(golden_lines[i], actual_lines[i])

    def test_persist_read_error(self):
        # bad section
        content = """
        [Web
        port=88
        """
        with self.assertRaises(PersistError):
            Config.from_str(content)

        # bad value
        content = """
        [Web]
        port88
        """
        with self.assertRaises(PersistError):
            Config.from_str(content)

        # bad line
        content = """
        [Web]
        port=88
        what am i doing here
        """
        with self.assertRaises(PersistError):
            Config.from_str(content)

        # duplicate option (names are case-insensitive)
        with self.assertRaises(PersistError):
            Config.from_str("[Web]\nport=88\nPort=89\n")

        # duplicate section
        with self.assertRaises(PersistError):
            Config.from_str("[Web]\nport=88\n[Web]\n")

    def test_from_dict_missing_key_uses_default(self):
        """Missing keys in from_dict should use the __init__ default value"""
        # Config.General has defaults: log_level="INFO", verbose=None
        # Config.AutoQueue has defaults: enabled=None, etc.
        # Use Config.Web which has a single property 'port' with default None
        # Test with Lftp which has net_limit_rate defaulting to ""
        good_dict = {
            "remote_address": "addr",
            "remote_username": "user",
            "remote_password": "pass",
            "remote_port": "22",
            "remote_path": "/remote",
            "local_path": "/local",
            "remote_path_to_scan_script": "/scan",
            "use_ssh_key": "False",
            "num_max_parallel_downloads": "1",
            "num_max_parallel_files_per_download": "1",
            "num_max_connections_per_root_file": "1",
            "num_max_connections_per_dir_file": "1",
            "num_max_total_connections": "0",
            "use_temp_file": "False",
            # net_limit_rate intentionally omitted
        }
        lftp = Config.Lftp.from_dict(good_dict)
        self.assertEqual("addr", lftp.remote_address)
        # net_limit_rate should get default from __init__ which is ""
        self.assertEqual("", lftp.net_limit_rate)

    def test_from_dict_extra_key_ignored(self):
        """Extra keys in from_dict should be silently ignored"""
        good_dict = {"c_prop1": "1", "a_prop2": "2", "b_prop3": "3", "extra_key": "extra_value"}
        result = DummyInnerConfig.from_dict(good_dict)
        self.assertEqual("1", result.c_prop1)
        self.assertEqual("2", result.a_prop2)
        self.assertEqual("3", result.b_prop3)

    def test_from_dict_missing_section_uses_defaults(self):
        """Missing sections in from_dict should use defaults instead of raising"""
        # Only General section present - all others should get defaults
        config_dict = {
            "General": {"log_level": "DEBUG", "verbose": "False"},
        }
        config = Config.from_dict(config_dict)
        self.assertEqual("DEBUG", config.general.log_level)
        self.assertEqual(False, config.general.verbose)
        # Other sections should have default (None) values
        self.assertIsNone(config.lftp.remote_address)
        self.assertIsNone(config.controller.interval_ms_remote_scan)
        self.assertIsNone(config.web.port)
        self.assertIsNone(config.autoqueue.enabled)

    def test_from_dict_empty_uses_all_defaults(self):
        """Completely empty dict should return config with all defaults"""
        config = Config.from_dict({})
        self.assertEqual("INFO", config.general.log_level)
        self.assertIsNone(config.lftp.remote_address)
        self.assertIsNone(config.controller.interval_ms_remote_scan)
        self.assertIsNone(config.web.port)
        self.assertIsNone(config.autoqueue.enabled)

    def test_from_str_missing_section_uses_defaults(self):
        """Parsing a config string with missing sections should use defaults"""
        content = """
        [General]
        log_level=DEBUG
        verbose=False

        [Web]
        port=9999
        """
        config = Config.from_str(content)
        self.assertEqual("DEBUG", config.general.log_level)
        self.assertEqual(9999, config.web.port)
        # Missing sections get defaults
        self.assertIsNone(config.lftp.remote_address)
        self.assertIsNone(config.controller.interval_ms_remote_scan)
        self.assertIsNone(config.autoqueue.enabled)

    def test_default_config_round_trip(self):
        """Default config should survive a write-then-read round trip"""
        config = Config()
        config.general.log_level = "INFO"
        config.general.verbose = False
        config.lftp.remote_address = "addr"
        config.lftp.remote_username = "user"
        config.lftp.remote_password = "pass"
        config.lftp.remote_port = 22
        config.lftp.remote_path = "/remote"
        config.lftp.local_path = "/local"
        config.lftp.remote_path_to_scan_script = "/scan"
        config.lftp.use_ssh_key = False
        config.lftp.num_max_parallel_downloads = 1
        config.lftp.num_max_parallel_files_per_download = 1
        config.lftp.num_max_connections_per_root_file = 1
        config.lftp.num_max_connections_per_dir_file = 1
        config.lftp.num_max_total_connections = 0
        config.lftp.use_temp_file = False
        config.lftp.net_limit_rate = ""
        config.lftp.net_socket_buffer = "8M"
        config.lftp.pget_min_chunk_size = "100M"
        config.lftp.mirror_parallel_directories = True
        config.lftp.net_timeout = 20
        config.lftp.net_max_retries = 2
        config.lftp.net_reconnect_interval_base = 3
        config.lftp.net_reconnect_interval_multiplier = 1
        config.lftp.protocol = "sftp"
        config.lftp.remote_ftp_port = 21
        config.lftp.ftp_ssl_verify_certificate = False
        config.controller.interval_ms_remote_scan = 1000
        config.controller.interval_ms_local_scan = 1000
        config.controller.interval_ms_downloading_scan = 1000
        config.controller.extract_path = "/tmp"
        config.controller.use_local_path_as_extract_path = True
        config.controller.use_staging = False
        config.controller.staging_path = "/staging"
        config.web.port = 8800
        config.autoqueue.enabled = True
        config.autoqueue.patterns_only = False
        config.autoqueue.auto_extract = True
        config.autoqueue.auto_delete_remote = False

        # Round trip: to string, then back from string
        config_str = config.to_str()
        config2 = Config.from_str(config_str)
        self.assertEqual(config.as_dict(), config2.as_dict())

    def _full_config(self) -> Config:
        """Build a complete, valid Config (all required fields set)."""
        config = Config()
        config.general.log_level = "INFO"
        config.general.verbose = False
        config.general.exclude_patterns = ""
        config.lftp.remote_address = "addr"
        config.lftp.remote_username = "user"
        config.lftp.remote_password = "pass"
        config.lftp.remote_port = 22
        config.lftp.remote_path = "/remote"
        config.lftp.local_path = "/local"
        config.lftp.remote_path_to_scan_script = "/scan"
        config.lftp.use_ssh_key = False
        config.lftp.num_max_parallel_downloads = 1
        config.lftp.num_max_parallel_files_per_download = 1
        config.lftp.num_max_connections_per_root_file = 1
        config.lftp.num_max_connections_per_dir_file = 1
        config.lftp.num_max_total_connections = 0
        config.lftp.use_temp_file = False
        config.lftp.net_limit_rate = ""
        config.lftp.net_socket_buffer = "8M"
        config.lftp.pget_min_chunk_size = "100M"
        config.lftp.mirror_parallel_directories = True
        config.lftp.net_timeout = 20
        config.lftp.net_max_retries = 2
        config.lftp.net_reconnect_interval_base = 3
        config.lftp.net_reconnect_interval_multiplier = 1
        config.lftp.protocol = "sftp"
        config.lftp.remote_ftp_port = 21
        config.lftp.ftp_ssl_verify_certificate = False
        config.controller.interval_ms_remote_scan = 1000
        config.controller.interval_ms_local_scan = 1000
        config.controller.interval_ms_downloading_scan = 1000
        config.controller.extract_path = "/tmp"
        config.controller.use_local_path_as_extract_path = True
        config.controller.use_staging = False
        config.controller.staging_path = "/staging"
        config.web.port = 8800
        config.autoqueue.enabled = True
        config.autoqueue.patterns_only = False
        config.autoqueue.auto_extract = True
        config.autoqueue.auto_delete_remote = False
        return config

    def test_special_char_values_round_trip(self):
        """Values containing '%', quotes, and unicode must survive a
        to_str/from_str round trip verbatim.

        Regression guard for the '%' interpolation crash (#507): the default
        configparser BasicInterpolation treats '%' as a format token and raises
        on both write and read. These run across free-text and secret fields.
        """
        specials = [
            "100%secret",
            "%%escaped%%",
            "rate=50%",
            'has"double',
            "has'single",
            "mix'\"both",
            "ünïcødé☃",
            "$(whoami)`id`",
        ]
        for value in specials:
            with self.subTest(value=value):
                config = self._full_config()
                config.lftp.remote_password = value  # sensitive free-text
                config.general.exclude_patterns = value  # free-text
                config.lftp.net_limit_rate = value  # free-text
                config.notifications.webhook_url = value  # sensitive free-text

                config2 = Config.from_str(config.to_str())

                self.assertEqual(value, config2.lftp.remote_password)
                self.assertEqual(value, config2.general.exclude_patterns)
                self.assertEqual(value, config2.lftp.net_limit_rate)
                self.assertEqual(value, config2.notifications.webhook_url)
                # Full structural equality as a backstop.
                self.assertEqual(config.as_dict(), config2.as_dict())

    def test_controller_staging_missing_keys_use_defaults(self):
        """Staging properties missing from config should use None defaults (backward compat)"""
        good_dict = {
            "interval_ms_remote_scan": "30000",
            "interval_ms_local_scan": "10000",
            "interval_ms_downloading_scan": "2000",
            "extract_path": "/extract/path",
            "use_local_path_as_extract_path": "True",
            # use_staging and staging_path intentionally omitted
        }
        controller = Config.Controller.from_dict(good_dict)
        self.assertEqual(30000, controller.interval_ms_remote_scan)
        self.assertEqual("/extract/path", controller.extract_path)
        self.assertIsNone(controller.use_staging)
        self.assertIsNone(controller.staging_path)

    def test_empty_string_for_none_default_stays_none(self):
        """Empty strings in config file for properties with None defaults should stay None"""
        # This simulates a config saved when the property was None:
        # to_str() writes None as "", and from_dict() should restore it as None
        good_dict = {
            "remote_address": "addr",
            "remote_username": "user",
            "remote_password": "pass",
            "remote_port": "22",
            "remote_path": "/remote",
            "local_path": "/local",
            "remote_path_to_scan_script": "/scan",
            "use_ssh_key": "False",
            "num_max_parallel_downloads": "1",
            "num_max_parallel_files_per_download": "1",
            "num_max_connections_per_root_file": "1",
            "num_max_connections_per_dir_file": "1",
            "num_max_total_connections": "0",
            "use_temp_file": "False",
            "net_limit_rate": "",
            "net_socket_buffer": "",
            "pget_min_chunk_size": "",
            "mirror_parallel_directories": "",
            "net_timeout": "",
            "net_max_retries": "",
            "net_reconnect_interval_base": "",
            "net_reconnect_interval_multiplier": "",
        }
        lftp = Config.Lftp.from_dict(good_dict)
        # net_limit_rate has "" as __init__ default, so "" stays as ""
        self.assertEqual("", lftp.net_limit_rate)
        # Properties with None __init__ defaults: "" restores to None
        self.assertIsNone(lftp.net_socket_buffer)
        self.assertIsNone(lftp.pget_min_chunk_size)
        self.assertIsNone(lftp.mirror_parallel_directories)
        self.assertIsNone(lftp.net_timeout)
        self.assertIsNone(lftp.net_max_retries)
        self.assertIsNone(lftp.net_reconnect_interval_base)
        self.assertIsNone(lftp.net_reconnect_interval_multiplier)

    def test_lftp_missing_advanced_keys_uses_defaults(self):
        """Advanced LFTP properties missing from config should use None defaults (backward compat)"""
        good_dict = {
            "remote_address": "addr",
            "remote_username": "user",
            "remote_password": "pass",
            "remote_port": "22",
            "remote_path": "/remote",
            "local_path": "/local",
            "remote_path_to_scan_script": "/scan",
            "use_ssh_key": "False",
            "num_max_parallel_downloads": "1",
            "num_max_parallel_files_per_download": "1",
            "num_max_connections_per_root_file": "1",
            "num_max_connections_per_dir_file": "1",
            "num_max_total_connections": "0",
            "use_temp_file": "False",
            "net_limit_rate": "500K",
            # All advanced keys intentionally omitted
        }
        lftp = Config.Lftp.from_dict(good_dict)
        self.assertEqual("addr", lftp.remote_address)
        self.assertEqual("500K", lftp.net_limit_rate)
        self.assertIsNone(lftp.net_socket_buffer)
        self.assertIsNone(lftp.pget_min_chunk_size)
        self.assertIsNone(lftp.mirror_parallel_directories)
        self.assertIsNone(lftp.net_timeout)
        self.assertIsNone(lftp.net_max_retries)
        self.assertIsNone(lftp.net_reconnect_interval_base)
        self.assertIsNone(lftp.net_reconnect_interval_multiplier)

    def test_lftp_missing_ftps_keys_uses_defaults(self):
        """Pre-feature configs with no FTPS keys must default to sftp/21/False (backward compat)"""
        good_dict = {
            "remote_address": "addr",
            "remote_username": "user",
            "remote_password": "pass",
            "remote_port": "22",
            "remote_path": "/remote",
            "local_path": "/local",
            "remote_path_to_scan_script": "/scan",
            "use_ssh_key": "False",
            "num_max_parallel_downloads": "1",
            "num_max_parallel_files_per_download": "1",
            "num_max_connections_per_root_file": "1",
            "num_max_connections_per_dir_file": "1",
            "num_max_total_connections": "0",
            "use_temp_file": "False",
            "net_limit_rate": "500K",
            # protocol / remote_ftp_port / ftp_ssl_verify_certificate intentionally omitted
        }
        lftp = Config.Lftp.from_dict(good_dict)
        self.assertEqual("sftp", lftp.protocol)
        self.assertEqual(21, lftp.remote_ftp_port)
        self.assertEqual(False, lftp.ftp_ssl_verify_certificate)

    def test_controller_staging_round_trip(self):
        """Staging properties should survive a serialization round trip"""
        config = Config()
        config.general.log_level = "INFO"
        config.general.verbose = False
        config.lftp.remote_address = "addr"
        config.lftp.remote_username = "user"
        config.lftp.remote_password = ""
        config.lftp.remote_port = 22
        config.lftp.remote_path = "/remote"
        config.lftp.local_path = "/local"
        config.lftp.remote_path_to_scan_script = "/scan"
        config.lftp.use_ssh_key = False
        config.lftp.num_max_parallel_downloads = 1
        config.lftp.num_max_parallel_files_per_download = 1
        config.lftp.num_max_connections_per_root_file = 1
        config.lftp.num_max_connections_per_dir_file = 1
        config.lftp.num_max_total_connections = 0
        config.lftp.use_temp_file = False
        config.lftp.net_limit_rate = ""
        config.lftp.net_socket_buffer = "8M"
        config.lftp.pget_min_chunk_size = "100M"
        config.lftp.mirror_parallel_directories = True
        config.lftp.net_timeout = 20
        config.lftp.net_max_retries = 2
        config.lftp.net_reconnect_interval_base = 3
        config.lftp.net_reconnect_interval_multiplier = 1
        config.controller.interval_ms_remote_scan = 1000
        config.controller.interval_ms_local_scan = 1000
        config.controller.interval_ms_downloading_scan = 1000
        config.controller.extract_path = "/tmp"
        config.controller.use_local_path_as_extract_path = True
        config.controller.use_staging = True
        config.controller.staging_path = "/my/staging"
        config.web.port = 8800
        config.autoqueue.enabled = True
        config.autoqueue.patterns_only = False
        config.autoqueue.auto_extract = True
        config.autoqueue.auto_delete_remote = False

        config_str = config.to_str()
        config2 = Config.from_str(config_str)
        self.assertEqual(True, config2.controller.use_staging)
        self.assertEqual("/my/staging", config2.controller.staging_path)
