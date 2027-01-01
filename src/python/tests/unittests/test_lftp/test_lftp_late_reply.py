"""After a command times out its reply still arrives, and must not be read as the
next command's reply (#915)."""

import re
import unittest
from typing import override
from unittest.mock import patch

import timeout_decorator

import lftp.lftp as lftp_mod
from common import Config
from controller.pair_context import configure_lftp
from lftp import Lftp, LftpError

from .test_lftp_spawn import FakeSpawn

PROMPT = b"lftp u@h:~> "
SHOW_JOB = (
    b"[0] queue (sftp://u:@h)\r\nsftp://u:@h/home/u\r\n"
    b"Now executing: [1] mirror -c /r/Show /l/ -- 0/10 (0%) 0 B/s\r\n"
    b"[1] mirror -c /r/Show /l/  -- 0/10 (0%) 0 B/s\r\n"
)


class StreamSpawn(FakeSpawn):
    """A fake lftp with an output stream: a reply that isn't read stays in it.
    Each chunk arrives on its own; a None chunk is one read that times out."""

    def __init__(self, command, args, env=None):
        super().__init__(command, args, env=env)
        self.buffer = b""
        self.unread: list[bytes | None] = [PROMPT]
        self.stall = 0  # reads that time out before the next command (not an echo) is answered
        self.echo_stall = 0  # the same for the prompt after an echo's output
        self.jobs = b""
        self.rate = b"0"

    @override
    def sendline(self, command: str):
        super().sendline(command)
        line = command.encode() + b"\r\n"
        if self.unread:
            self.buffer += line  # typed ahead: the terminal echoes it at once
        self.unread.append(line)
        if command.startswith("echo "):
            self.unread += [self._output(command), *[None] * self.echo_stall, PROMPT]
            self.echo_stall = 0
        else:
            self.unread += [None] * self.stall + [self._output(command) + PROMPT]
            self.stall = 0

    def _output(self, command: str) -> bytes:
        if command.startswith("queue '"):
            self.jobs = SHOW_JOB
        elif command == "jobs -v":
            return self.jobs
        elif command.startswith("set net:limit-rate"):
            self.rate = command.split()[-1].encode()
        elif command.startswith("set -a"):
            return b"set net:limit-rate " + self.rate + b"\r\n"
        elif command.startswith("echo "):
            return command[len("echo ") :].encode() + b"\r\n"
        return b""

    @override
    def expect(self, pattern, timeout=None) -> int:
        while not (match := re.search(pattern.encode(), self.buffer, re.DOTALL)):
            chunk = self.unread.pop(0) if self.unread else None
            if chunk is None:
                raise lftp_mod.pexpect.exceptions.TIMEOUT("timed out")
            self.buffer += chunk
        self.before, self.after = self.buffer[: match.start()], match.group()
        self.buffer = self.buffer[match.end() :]
        return 0


class TestLftpLateReply(unittest.TestCase):
    @override
    def setUp(self):
        self.spawned: list[StreamSpawn] = []
        self.first_stall = 0

        def spawn(command, args, env=None):
            self.spawned.append(StreamSpawn(command, args, env=env))
            self.spawned[-1].stall = self.first_stall
            return self.spawned[-1]

        patcher = patch.object(lftp_mod.pexpect, "spawn", side_effect=spawn)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lftp = Lftp(address="h", port=22, user="u", password=None)
        self.lftp.set_base_remote_dir_path("/r")
        self.lftp.set_base_local_dir_path("/l")
        self.fake = self.spawned[0]

    def _job_names(self):
        statuses = self.lftp.status()
        return None if statuses is None else [s.name for s in statuses]

    @timeout_decorator.timeout(5)
    def test_status_after_a_queue_timeout_lists_the_running_job(self):
        self.fake.stall = 1
        self.lftp.queue("Show", True)
        self.assertEqual(["Show"], self._job_names())

    @timeout_decorator.timeout(5)
    def test_error_in_a_late_reply_is_still_reported(self):
        self.fake.stall = 1
        self.fake.jobs = b"mirror: Login failed: Login incorrect\r\n"
        self.assertIsNone(self.lftp.status())
        self.fake.jobs = b""
        self.assertEqual([], self.lftp.status())
        with self.assertRaisesRegex(LftpError, "Login failed"):
            self.lftp.raise_pending_error()

    @timeout_decorator.timeout(5)
    def test_error_in_a_late_reply_is_reported_when_lftp_stalls_again(self):
        self.fake.stall = self.fake.echo_stall = 1
        self.fake.jobs = b"mirror: Login failed: Login incorrect\r\n"
        self.assertIsNone(self.lftp.status())
        self.fake.jobs = b""
        with self.assertRaisesRegex(LftpError, "not answered"):
            self.lftp.status()
        with self.assertRaisesRegex(LftpError, "Login failed"):
            self.lftp.raise_pending_error()
        self.assertEqual([], self.lftp.status())

    @timeout_decorator.timeout(5)
    def test_exit_closes_lftp_that_does_not_answer(self):
        self.fake.stall = 2
        with self.assertRaises(LftpError):
            self.lftp.exit()
        self.assertTrue(self.fake.closed)

    @timeout_decorator.timeout(5)
    def test_slow_lftp_that_answers_in_between_is_not_restarted(self):
        """A restart drops every job, so only timeouts in a row may cause one."""
        for _ in range(lftp_mod.MAX_CONSECUTIVE_TIMEOUTS + 1):
            self.fake.stall = 1
            self.assertIsNone(self.lftp.status())
        self.assertEqual([], self.lftp.status())
        self.assertEqual(1, len(self.spawned))

    @timeout_decorator.timeout(5)
    def test_commands_get_their_own_reply_after_a_timeout(self):
        self.fake.stall = 1
        self.lftp.rate_limit = "1M"
        self.assertEqual("1M", self.lftp.rate_limit)
        self.lftp.queue("Show", True)
        self.assertEqual(["Show"], self._job_names())
        self.lftp.rate_limit = "2M"
        self.assertEqual("2M", self.lftp.rate_limit)
        self.assertEqual(["Show"], self._job_names())

    @timeout_decorator.timeout(5)
    def test_timeout_while_error_output_is_drained(self):
        self.fake.jobs = b"pget: Access failed: No such file\r\n" + PROMPT
        self.fake.unread = []
        self.assertIsNone(self.lftp.status())  # the prompt after the error never came
        self.fake.unread = [PROMPT]  # now it does
        self.fake.jobs = SHOW_JOB
        self.assertEqual(["Show"], self._job_names())

    @timeout_decorator.timeout(5)
    def test_command_is_not_sent_while_an_earlier_one_is_unanswered(self):
        self.fake.stall = 2
        self.assertIsNone(self.lftp.status())
        with self.assertRaises(LftpError):
            self.lftp.queue("Show", True)
        self.assertEqual([], self.lftp.status())
        self.assertFalse([c for c in self.fake.sendlines if c.startswith("queue")])

    @timeout_decorator.timeout(5)
    def test_third_timeout_in_a_row_restarts_lftp(self):
        self.fake.stall = 3
        self.assertIsNone(self.lftp.status())
        for _ in range(2):
            with self.assertRaises(LftpError):
                self.lftp.status()
        self.assertEqual([], self.lftp.status())
        self.assertEqual(2, len(self.spawned))
        self.assertEqual("jobs -v", self.spawned[1].sendlines[-1])
        self.assertFalse([c for c in self.spawned[1].sendlines if c.startswith("echo")])

    @timeout_decorator.timeout(5)
    def test_command_stream_without_a_timeout(self):
        """The `set` stream is a contract: pin every command, in order. No echo in it."""
        configure_lftp(self.lftp, self._config())
        self.lftp.status()
        self.assertEqual(
            [
                'set cmd:at-exit "kill all"',
                "set mirror:set-permissions false",
                "set sftp:auto-confirm 1",
                "set cmd:queue-parallel 1",
                "set mirror:parallel-transfer-count 2",
                "set pget:default-n 3",
                "set mirror:use-pget-n 4",
                "set net:connection-limit 5",
                "set xfer:use-temp-file 1",
                "set xfer:temp-file-name *.lftp",
                "set net:limit-rate 6",
                "set net:socket-buffer 7",
                "set sftp:max-packets-in-flight 8",
                "set sftp:size-read 9",
                "set pget:min-chunk-size 10",
                "set mirror:parallel-directories 1",
                "set net:timeout 11",
                "set net:max-retries 12",
                "set net:reconnect-interval-base 13",
                "set net:reconnect-interval-multiplier 14",
                "set xfer:verify 1",
                "set xfer:verify-command sha256sum",
                "jobs -v",
            ],
            self.fake.sendlines,
        )

    @staticmethod
    def _config() -> Config:
        config = Config()
        config.lftp.num_max_parallel_downloads = 1
        config.lftp.num_max_parallel_files_per_download = 2
        config.lftp.num_max_connections_per_root_file = 3
        config.lftp.num_max_connections_per_dir_file = 4
        config.lftp.num_max_total_connections = 5
        config.lftp.use_temp_file = True
        config.lftp.net_limit_rate = "6"
        config.lftp.net_socket_buffer = "7"
        config.lftp.sftp_max_packets_in_flight = 8
        config.lftp.sftp_size_read = 9
        config.lftp.pget_min_chunk_size = "10"
        config.lftp.mirror_parallel_directories = True
        config.lftp.net_timeout = 11
        config.lftp.net_max_retries = 12
        config.lftp.net_reconnect_interval_base = 13
        config.lftp.net_reconnect_interval_multiplier = 14
        config.validate.xfer_verify = True
        config.validate.algorithm = "sha256"
        return config

    @timeout_decorator.timeout(5)
    def test_startup_survives_two_timeouts_in_a_row(self):
        """An LftpError there stops the app (#943). Nothing reads the reply of a set, so
        the next one doesn't have to wait for it."""
        self.first_stall = 2  # in the constructor
        lftp = Lftp(address="h", port=22, user="u", password=None)
        fake = self.spawned[-1]
        fake.stall = 2
        configure_lftp(lftp, self._config())
        self.assertEqual("6", lftp.rate_limit)
        self.assertEqual([], lftp.status())
        self.assertEqual(2, len(self.spawned))

    @timeout_decorator.timeout(5)
    def test_error_in_a_late_reply_is_reported_after_a_settings_change(self):
        """The set can read up to the last of several prompts, with the error between them"""
        self.fake.stall = 1
        self.fake.jobs = PROMPT + b"mirror: Login failed: Login incorrect\r\n"
        self.assertIsNone(self.lftp.status())
        self.fake.jobs = b""
        self.lftp.rate_limit = "1M"
        with self.assertRaisesRegex(LftpError, "Login failed"):
            self.lftp.raise_pending_error()
        self.assertEqual([], self.lftp.status())
