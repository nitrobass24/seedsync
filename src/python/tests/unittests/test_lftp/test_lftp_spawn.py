# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Offline unit tests for Lftp process spawning and protocol setup.

Unlike the @requires_live_ssh suite in ``test_lftp.py`` (which talks to a real
SSH/SFTP server), these tests patch ``pexpect.spawn`` with a fake recording
process so they run in CI with no network. They assert the exact connection
command (``-p`` port + scheme URL) and the ``set`` commands each protocol issues
during ``__setup``.
"""

import re
import unittest
from typing import override
from unittest.mock import patch

import timeout_decorator

import lftp.lftp as lftp_mod
from controller.pair_context import configure_lftp
from lftp import Lftp, LftpError
from seedsync import Seedsync


class FakeSpawn:
    """A stand-in for ``pexpect.spawn`` that records ``sendline`` calls and
    returns canned ``before`` output for ``__get`` read-backs.

    ``get_responses`` maps an lftp setting name to the value the fake should
    report when the code runs ``set -a | grep <setting>`` (used by the FTPS
    fail-closed read-back). Anything not listed defaults to ``true``.
    """

    def __init__(self, command, args, env=None, get_responses=None):
        self.command = command
        self.args = list(args)
        self.env = env
        self.sendlines: list[str] = []
        self._get_responses = get_responses or {}
        self._last_command: str | None = None
        self.before = b""
        self.after = b""
        self.closed = False

    # --- API used by Lftp ---------------------------------------------------
    def setwinsize(self, rows, cols):
        pass

    def isalive(self) -> bool:
        return not self.closed

    def sendline(self, command: str):
        self.sendlines.append(command)
        self._last_command = command

    def expect(self, pattern, timeout=None) -> int:
        # Produce a canned 'before' buffer for the previous sendline. For a
        # 'set -a | grep <setting>' query, echo the matching setting value so
        # Lftp.__get can parse it; otherwise an empty (error-free) buffer.
        cmd = self._last_command
        if cmd and cmd.startswith("set -a | grep "):
            setting = cmd[len("set -a | grep ") :].strip()
            value = self._get_responses.get(setting, "true")
            self.before = f"set {setting} {value}".encode()
        else:
            self.before = b""
        return 0

    def close(self, force=False):
        self.closed = True


def make_lftp(get_responses=None, **kwargs):
    """Construct a real Lftp, but with pexpect.spawn replaced by FakeSpawn.

    Returns ``(lftp, fake)`` where ``fake`` is the FakeSpawn instance the
    constructor used (so tests can inspect ``fake.sendlines`` / ``fake.args``).
    """
    created: list[FakeSpawn] = []

    def fake_spawn(command, args, env=None):
        fake = FakeSpawn(command, args, env=env, get_responses=get_responses)
        created.append(fake)
        return fake

    with patch.object(lftp_mod.pexpect, "spawn", side_effect=fake_spawn):
        lftp = Lftp(**kwargs)
    return lftp, created[-1]


def sent_settings(fake: FakeSpawn) -> dict[str, str]:
    """Parse the recorded ``set <name> <value>`` sendlines into a dict.

    The last value wins (matching lftp semantics). The fail-closed read-back's
    ``set -a | grep ...`` lines are ignored.
    """
    settings: dict[str, str] = {}
    for line in fake.sendlines:
        m = re.match(r"^set (?P<name>\S+) (?P<value>.+)$", line)
        if m and not line.startswith("set -a | grep "):
            settings[m.group("name")] = m.group("value")
    return settings


class TestLftpSpawn(unittest.TestCase):
    def test_lftp_spawn_sftp(self):
        """Regression: the default (sftp) protocol uses sftp:// + -p port and
        issues the two sftp:* settings."""
        lftp, fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)

        # Connection command: -p 22 and sftp://host
        self.assertIn("-p", fake.args)
        self.assertEqual("22", fake.args[fake.args.index("-p") + 1])
        self.assertIn("sftp://host.example.com", fake.args)
        self.assertNotIn("ftp://host.example.com", fake.args)
        # Key login: empty password on the command line, none in the environment
        self.assertEqual(["-p", "22", "-u", "bob,", "sftp://host.example.com"], fake.args)
        self.assertNotIn("LFTP_PASSWORD", fake.env)

        # sftp:* settings issued
        settings = sent_settings(fake)
        self.assertEqual("1", settings.get("sftp:auto-confirm"))
        # "sftp:set-permissions" is not an lftp variable (lftp 4.9: "no such
        # variable"); it was a no-op and is no longer sent (#811).
        self.assertNotIn("sftp:set-permissions", settings)
        # #791: mirror must not override the umask with the remote's mode
        self.assertEqual("false", settings.get("mirror:set-permissions"))
        # No FTPS settings
        self.assertNotIn("ftp:ssl-force", settings)
        self.assertNotIn("ssl:verify-certificate", settings)

    def test_sftp_pipelining_settings_send_the_exact_set_commands(self):
        """The lftp `set` stream is a contract: pin the variable names and values."""
        lftp, fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)

        lftp.sftp_max_packets_in_flight = 128
        lftp.sftp_size_read = 131072

        self.assertIn("set sftp:max-packets-in-flight 128", fake.sendlines)
        self.assertIn("set sftp:size-read 131072", fake.sendlines)
        for bad in (0, -1):
            with self.assertRaises(ValueError):
                lftp.sftp_max_packets_in_flight = bad
            with self.assertRaises(ValueError):
                lftp.sftp_size_read = bad

    def test_lftp_spawn_ftps(self):
        """FTPS protocol uses ftp:// + the FTP transfer port and issues the
        TLS settings, skipping the sftp:* settings."""
        lftp, fake = make_lftp(
            address="host.example.com",
            port=22,
            user="bob",
            password="secret",
            protocol="ftps",
            remote_ftp_port=21,
            ssl_verify_certificate=False,
        )

        # Connection command: -p 21 (the ftp port, NOT 22) and ftp://host
        self.assertEqual("21", fake.args[fake.args.index("-p") + 1])
        # Password in the environment, not on the command line (#920)
        self.assertEqual(["-p", "21", "--env-password", "ftp://bob@host.example.com"], fake.args)
        self.assertEqual("secret", fake.env["LFTP_PASSWORD"])

        settings = sent_settings(fake)
        # TLS hardcoded ON
        self.assertEqual("true", settings.get("ftp:ssl-force"))
        self.assertEqual("true", settings.get("ftp:ssl-protect-data"))
        # Verify cert off (from ssl_verify_certificate=False)
        self.assertEqual("false", settings.get("ssl:verify-certificate"))
        # Explicit AUTH TLS + passive mode
        self.assertEqual("TLS", settings.get("ftp:ssl-auth"))
        self.assertEqual("true", settings.get("ftp:passive-mode"))
        # sftp:* settings NOT issued
        self.assertNotIn("sftp:auto-confirm", settings)
        self.assertNotIn("sftp:set-permissions", settings)
        # mirror:set-permissions is protocol-agnostic and still issued (#791)
        self.assertEqual("false", settings.get("mirror:set-permissions"))

    def test_password_login_keeps_special_characters_in_the_user_name(self):
        """lftp splits a bare "-u" at a space, so its prompt never matched the default
        "<replace me>" user and a fresh install could not start (#920)."""
        for user, encoded in (("<replace me>", "%3Creplace%20me%3E"), ("a,b@c", "a%2Cb%40c")):
            with self.subTest(user=user):
                _lftp, fake = make_lftp(address="host", port=22, user=user, password="secret")
                self.assertEqual(["-p", "22", "--env-password", f"sftp://{encoded}@host"], fake.args)

    def test_lftp_spawn_ftps_verify_cert_true(self):
        """When ssl_verify_certificate=True, ssl:verify-certificate is 'true'
        and no MITM warning is logged."""
        with patch.object(lftp_mod.logging.getLogger("Lftp"), "warning") as warn:
            lftp, fake = make_lftp(
                address="host",
                port=22,
                user="u",
                password=None,
                protocol="ftps",
                remote_ftp_port=990,
                ssl_verify_certificate=True,
            )
        settings = sent_settings(fake)
        self.assertEqual("true", settings.get("ssl:verify-certificate"))
        # No MITM warning when verification is on
        warned_mitm = any(
            "man-in-the-middle" in str(c.args[0]).lower() if c.args else False for c in warn.call_args_list
        )
        self.assertFalse(warned_mitm)

    def test_lftp_spawn_ftps_warns_when_verify_disabled(self):
        """A per-spawn WARNING is emitted when FTPS runs without cert
        verification."""
        with patch.object(lftp_mod.logging.getLogger("Lftp"), "warning") as warn:
            make_lftp(
                address="host",
                port=22,
                user="u",
                password=None,
                protocol="ftps",
                remote_ftp_port=21,
                ssl_verify_certificate=False,
            )
        warned_mitm = any(
            ("man-in-the-middle" in str(c.args[0]).lower()) if c.args else False for c in warn.call_args_list
        )
        self.assertTrue(warned_mitm)

    def test_lftp_spawn_ftps_default_port_falls_back(self):
        """FTPS with no remote_ftp_port falls back to the given port."""
        lftp, fake = make_lftp(address="host", port=2121, user="u", password=None, protocol="ftps")
        self.assertEqual("2121", fake.args[fake.args.index("-p") + 1])
        self.assertIn("ftp://host", fake.args)

    def test_lftp_ftps_fail_closed(self):
        """If the ftp:ssl-force read-back reports 'false', construction raises
        LftpError (never falls back to cleartext)."""
        with self.assertRaises(LftpError) as ctx:
            make_lftp(
                get_responses={"ftp:ssl-force": "false"},
                address="host",
                port=22,
                user="u",
                password=None,
                protocol="ftps",
                remote_ftp_port=21,
            )
        self.assertIn("ssl-force", str(ctx.exception))

    def test_sftp_no_fail_closed_check(self):
        """The fail-closed read-back is FTPS-only: SFTP never queries
        ftp:ssl-force."""
        _lftp, fake = make_lftp(address="host", port=22, user="u", password=None)
        self.assertFalse(
            any("ftp:ssl-force" in line for line in fake.sendlines),
            "SFTP setup must not read back ftp:ssl-force",
        )

    def test_lftp_invalid_protocol_raises(self):
        """A bogus protocol fails fast with ValueError instead of silently
        downgrading to sftp; case is normalized."""
        with self.assertRaises(ValueError):
            make_lftp(address="host", port=22, user="u", password=None, protocol="ftp")
        # Uppercase is normalized (FTPS -> ftps), not rejected.
        _lftp, fake = make_lftp(address="host", port=22, user="u", password=None, protocol="FTPS", remote_ftp_port=21)
        self.assertIn("ftp://host", fake.args)

    def test_lftp_ftps_restart_reverifies_ssl_force(self):
        """A restart re-runs the FTPS fail-closed check: if the restarted
        process can no longer force TLS, the operation raises (carrying the
        underlying reason) rather than silently transferring over cleartext."""
        # First spawn forces TLS OK; the restart's spawn reports ssl-force=false.
        responses = [{"ftp:ssl-force": "true"}, {"ftp:ssl-force": "false"}]
        created: list[FakeSpawn] = []

        def fake_spawn(command, args, env=None):
            resp = responses[min(len(created), len(responses) - 1)]
            fake = FakeSpawn(command, args, env=env, get_responses=resp)
            created.append(fake)
            return fake

        with patch.object(lftp_mod.pexpect, "spawn", side_effect=fake_spawn):
            lftp = Lftp(
                address="host",
                port=22,
                user="u",
                password=None,
                protocol="ftps",
                remote_ftp_port=21,
            )
            self.assertEqual(1, len(created))  # construction succeeded (ssl-force=true)
            created[-1].close()  # kill the process so the next command restarts it
            with self.assertRaises(LftpError) as ctx:
                lftp.status()  # @with_check_process -> restart -> spawn 2 fails closed
        self.assertEqual(2, len(created), "a restart should have occurred")
        self.assertIn("restart failed", str(ctx.exception))
        self.assertIn("ssl-force", str(ctx.exception))


class TestConfigureLftpCommands(unittest.TestCase):
    """The ``set`` commands that the saved settings produce."""

    def test_default_settings(self):
        """Golden: a cleared bandwidth limit is sent as 0, or lftp keeps the old one (#1033)"""
        lftp, fake = make_lftp(address="host", port=22, user="u", password=None)
        fake.sendlines.clear()
        configure_lftp(lftp, Seedsync._create_default_config())
        self.assertEqual(
            [
                "set cmd:queue-parallel 2",
                "set mirror:parallel-transfer-count 3",
                "set pget:default-n 20",
                "set mirror:use-pget-n 20",
                "set net:connection-limit 0",
                "set xfer:use-temp-file 0",
                "set xfer:temp-file-name *.lftp",
                "set net:limit-rate 0",
                "set net:socket-buffer 8M",
                "set sftp:max-packets-in-flight 128",
                "set sftp:size-read 131072",
                "set pget:min-chunk-size 100M",
                "set mirror:parallel-directories 1",
                "set net:timeout 20",
                "set net:max-retries 2",
                "set net:reconnect-interval-base 3",
                "set net:reconnect-interval-multiplier 1",
                "set xfer:verify 1",
                "set xfer:verify-command md5sum",
            ],
            fake.sendlines,
        )


class TestLftpFtpsErrorDetection(unittest.TestCase):
    """The FTPS error signatures added to __detect_errors_from_output."""

    def _detect(self, out: str) -> bool:
        return Lftp._Lftp__detect_errors_from_output(out)

    def test_lftp_ftps_ssl_error_detected(self):
        cert_error = "mirror: Certificate verification: certificate common name doesn't match requested host name"
        self.assertTrue(self._detect(cert_error))

    def test_tls_handshake_error_detected(self):
        self.assertTrue(self._detect("Fatal error: gnutls_handshake: A TLS fatal alert has been received."))

    def test_data_connection_timeout_detected(self):
        self.assertTrue(self._detect("Make data connection: error: timeout"))

    def test_existing_sftp_errors_still_detected(self):
        # Regression: the original signatures must still trip.
        self.assertTrue(self._detect("mirror: Access failed: No such file"))
        self.assertTrue(self._detect("Login failed: Login incorrect"))

    def test_clean_output_not_flagged(self):
        self.assertFalse(self._detect("`file' at 100 (50%) 1.2M/s eta:30s [Receiving data/TLS]"))


class TestLftpStatusTimeout(unittest.TestCase):
    """A timed-out 'jobs -v' reads back as empty output, the same as no jobs.
    status() must report it as unavailable (None), or callers take every
    running job for finished."""

    def test_status_is_none_when_jobs_command_times_out(self):
        lftp, fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)
        with patch.object(fake, "expect", side_effect=lftp_mod.pexpect.exceptions.TIMEOUT("timed out")):
            self.assertIsNone(lftp.status())

    def test_kill_raises_when_status_is_unavailable(self):
        """An unreadable job list isn't "no such job": Stop must not report
        that there was nothing to stop, or count it as a finished job."""
        lftp, fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)
        with patch.object(fake, "expect", side_effect=lftp_mod.pexpect.exceptions.TIMEOUT("timed out")):
            with self.assertRaises(LftpError):
                lftp.kill("a.mkv")

    def test_kill_returns_false_when_the_job_is_not_listed(self):
        lftp, _fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)
        self.assertFalse(lftp.kill("a.mkv"))

    def test_status_is_empty_list_when_there_are_no_jobs(self):
        lftp, _fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)
        self.assertEqual([], lftp.status())

    def test_status_recovers_after_a_timeout(self):
        lftp, fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)
        with patch.object(fake, "expect", side_effect=lftp_mod.pexpect.exceptions.TIMEOUT("timed out")):
            lftp.status()
        self.assertEqual([], lftp.status())

    def test_status_is_none_when_error_output_read_times_out(self):
        """When 'jobs -v' output matches an error pattern, a second read drains it.
        A timeout on that read must also report the status as unavailable."""
        lftp, fake = make_lftp(address="host.example.com", port=22, user="bob", password=None)
        calls = {"n": 0}

        def expect(pattern, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                fake.before = b"pget: Access failed: Permission denied"
                return 0
            raise lftp_mod.pexpect.exceptions.TIMEOUT("timed out")

        with patch.object(fake, "expect", side_effect=expect):
            self.assertIsNone(lftp.status())
        self.assertEqual(2, calls["n"])
        with self.assertRaises(LftpError):
            lftp.raise_pending_error()


class TestLftpFailureIsAnLftpError(unittest.TestCase):
    """Callers handle LftpError only; anything else stops the whole app (#909, #919)."""

    EOF = lftp_mod.pexpect.exceptions.EOF("End Of File (EOF).")
    TIMEOUT = lftp_mod.pexpect.exceptions.TIMEOUT("timed out")

    @override
    def setUp(self):
        self.spawned: list[FakeSpawn] = []
        self.on_spawn = lambda fake: None

        def fake_spawn(command, args, env=None):
            fake = FakeSpawn(command, args, env=env)
            self.on_spawn(fake)
            self.spawned.append(fake)
            return fake

        patcher = patch.object(lftp_mod.pexpect, "spawn", side_effect=fake_spawn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make(self, **kwargs) -> tuple[Lftp, FakeSpawn]:
        lftp = Lftp(address="h", port=22, user="u", password="S3CRET", **kwargs)
        return lftp, self.spawned[-1]

    @staticmethod
    def _die(fake: FakeSpawn, error: Exception):
        def die(*_args, **_kwargs):
            fake.closed = True
            raise error

        return die

    @timeout_decorator.timeout(5)
    def test_lftp_dying_while_a_command_waits(self):
        commands = {
            "status": lambda lftp: lftp.status(),
            "queue": lambda lftp: lftp.queue("a.mkv", False),
            "kill": lambda lftp: lftp.kill("a.mkv"),
            "exit": lambda lftp: lftp.exit(),
            "setter": lambda lftp: setattr(lftp, "rate_limit", "1M"),
        }
        # macOS fails in sendline, Alpine in the expect after it
        for method, error in (("expect", self.EOF), ("sendline", OSError(5, "Input/output error"))):
            for name, command in commands.items():
                with self.subTest(command=name, method=method):
                    lftp, fake = self._make()
                    setattr(fake, method, self._die(fake, error))
                    with self.assertRaisesRegex(LftpError, type(error).__name__):
                        command(lftp)
                    self.assertEqual([], lftp.status())  # restarted

    @timeout_decorator.timeout(5)
    def test_lftp_dying_while_error_output_is_drained(self):
        lftp, fake = self._make()
        reads = iter([b"pget: Access failed: No such file"])

        def expect(*_args, **_kwargs):
            fake.before = next(reads, None)
            if fake.before is None:
                self._die(fake, self.EOF)()

        fake.expect = expect
        with self.assertRaises(LftpError):
            lftp.status()

    @timeout_decorator.timeout(5)
    def test_next_command_restarts_lftp_and_replays_the_settings(self):
        lftp, fake = self._make()
        lftp.num_parallel_jobs = 2
        fake.expect = self._die(fake, self.EOF)
        with self.assertRaises(LftpError):
            lftp.rate_limit = "1M"
        lftp.status()
        self.assertEqual(2, len(self.spawned))
        setup = ['set cmd:at-exit "kill all"', "set mirror:set-permissions false", "set sftp:auto-confirm 1"]
        self.assertEqual(
            [*setup, *setup, "set cmd:queue-parallel 2", "set net:limit-rate 1M", "jobs -v"],
            self.spawned[-1].sendlines,
        )

    @timeout_decorator.timeout(5)
    def test_failed_restart_after_timeouts(self):
        lftp, fake = self._make()
        fake.expect = self._raise_timeout
        self.on_spawn = lambda new: setattr(new, "expect", self._die(new, self.EOF))
        for _ in range(lftp_mod.MAX_CONSECUTIVE_TIMEOUTS - 1):
            self.assertIsNone(lftp.status())
        with self.assertRaises(LftpError):
            lftp.status()

        self.on_spawn = lambda new: None
        self.assertEqual([], lftp.status())
        self.assertEqual(3, len(self.spawned))
        self.assertIn('set cmd:at-exit "kill all"', self.spawned[-1].sendlines)

    @timeout_decorator.timeout(5)
    def test_half_started_ftps_process_is_never_used(self):
        """The replacement stays alive but hangs before its first prompt, so TLS
        was never forced on it. The app goes on after both of these."""
        for name, attempts in (("settings change", 1), ("timeouts", lftp_mod.MAX_CONSECUTIVE_TIMEOUTS)):
            with self.subTest(name):
                self.spawned.clear()
                self.on_spawn = lambda new: None
                lftp, fake = self._make(protocol="ftps")
                if name == "timeouts":
                    fake.expect = self._raise_timeout
                else:
                    fake.close()
                self.on_spawn = lambda new: setattr(new, "expect", self._raise_timeout)
                for _ in range(attempts - 1):
                    lftp.rate_limit = "1M"
                with self.assertRaises(LftpError):
                    lftp.rate_limit = "1M"

                self.on_spawn = lambda new: None
                lftp.queue("a.mkv", False)
                self.assertEqual(3, len(self.spawned))
                _, half_started, restarted = self.spawned
                self.assertEqual([], half_started.sendlines)
                self.assertTrue(half_started.closed)
                self.assertIn("set ftp:ssl-force true", restarted.sendlines)
                self.assertTrue(restarted.sendlines[-1].startswith("queue "))

    @timeout_decorator.timeout(5)
    def test_process_that_cannot_be_killed_is_given_up(self):
        """close() closes the fd before it raises, so another file may have its number by now"""
        lftp, stuck = self._make()
        stuck.expect = self._raise_timeout
        error = lftp_mod.pexpect.exceptions.ExceptionPexpect("Could not terminate the child.")
        with patch.object(stuck, "close", side_effect=error):  # still alive after it
            for _ in range(lftp_mod.MAX_CONSECUTIVE_TIMEOUTS - 1):
                self.assertIsNone(lftp.status())
            with self.assertRaises(LftpError):
                lftp.status()
            sent = list(stuck.sendlines)
            lftp.queue("a.mkv", False)
        self.assertEqual(sent, stuck.sendlines)
        self.assertEqual(2, len(self.spawned))
        self.assertTrue(self.spawned[-1].sendlines[-1].startswith("queue "))

    def _raise_timeout(self, *_args, **_kwargs):
        raise self.TIMEOUT

    def _print_junk(self, fake: FakeSpawn):
        def expect(*_args, **_kwargs):
            fake.before = b"junk"

        return patch.object(fake, "expect", side_effect=expect)

    @timeout_decorator.timeout(5)
    def test_status_raises_after_repeated_parse_errors_and_recovers(self):
        lftp, fake = self._make()
        with self._print_junk(fake):
            for _ in range(lftp_mod.MAX_CONSECUTIVE_STATUS_ERRORS - 1):
                self.assertIsNone(lftp.status())
            for _ in range(2):
                with self.assertRaises(LftpError):
                    lftp.status()
            with self.assertRaises(LftpError):
                lftp.kill("a.mkv")
        self.assertEqual([], lftp.status())
        with self._print_junk(fake):
            self.assertIsNone(lftp.status())  # counting from zero again
