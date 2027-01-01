"""After a command times out its reply still arrives, and must not be read as the
next command's reply (#915)."""

import re
import unittest
from typing import override
from unittest.mock import patch

import timeout_decorator

import lftp.lftp as lftp_mod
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
        self.jobs = b""
        self.rate = b"0"

    @override
    def sendline(self, command: str):
        super().sendline(command)
        line = command.encode() + b"\r\n"
        if self.unread:
            self.buffer += line  # typed ahead: the terminal echoes it at once
        self.unread.append(line)
        if not command.startswith("echo "):
            self.unread += [None] * self.stall
            self.stall = 0
        self.unread.append(self._output(command) + PROMPT)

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

        def spawn(command, args, env=None):
            self.spawned.append(StreamSpawn(command, args, env=env))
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
    def test_nothing_extra_is_sent_without_a_timeout(self):
        self.lftp.rate_limit = "1M"
        self.lftp.status()
        setup = ['set cmd:at-exit "kill all"', "set mirror:set-permissions false", "set sftp:auto-confirm 1"]
        self.assertEqual([*setup, "set net:limit-rate 1M", "jobs -v"], self.fake.sendlines)
