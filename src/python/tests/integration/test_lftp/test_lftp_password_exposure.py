# Copyright 2017, Inderpreet Singh, All rights reserved.

"""The remote password must not reach a log, an exception text or an HTTP response (#920).

Runs the real pexpect against a shell script that stands in for lftp, because the
leaks are in pexpect's own error text and in what lftp prints back. Like lftp, the
script prints the password in its URLs only when it was given on the command line.
"""

import logging
import os
import tempfile
import traceback
from typing import override
from unittest.mock import MagicMock, patch

import pexpect
from timeout_decorator import timeout_decorator

import lftp.lftp as lftp_mod
from controller.command_pipeline import CommandPipeline
from controller.model_updater import ModelUpdater
from lftp import Lftp, LftpJobStatusParserError
from model import ModelFile
from tests.integration.test_web.test_web_app import BaseTestWebApp

PASSWORD = "S3CRET"

FAKE_LFTP = """#!/bin/sh
for arg in "$@"; do
    [ "$prev" = "-u" ] && login=$arg
    prev=$arg
done
url=$arg
[ -n "$login" ] && url="sftp://$(printf %s "$login" | tr , :)@h"
mode=$(cat "$0.mode")
[ "$mode" = silent ] && exec cat
[ "$mode" = dead ] && { echo "$url"; exit 1; }
printf 'lftp u@h:~> '
while read -r line; do
    if [ "$line" = "jobs -v" ]; then
        case "$mode" in
            dies) echo "$url"; exit 1 ;;
            garbage) echo "garbage $url" ;;
            two_prompts) cat <<EOF
lftp u@h:~> [0] queue ($url)
$url/home/u
lftp u@h:~>
EOF
                continue ;;
        esac
    fi
    printf 'lftp u@h:~> '
done
"""


class TestLftpPasswordExposure(BaseTestWebApp):
    @override
    def setUp(self):
        super().setUp()
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.fake_lftp = os.path.join(tmpdir.name, "lftp")
        with open(self.fake_lftp, "w") as f:
            f.write(FAKE_LFTP)
        os.chmod(self.fake_lftp, 0o755)

        self.spawned: list[pexpect.spawn] = []
        real_spawn = pexpect.spawn

        def spawn(_command, args, env):
            # The constructor waits for the first prompt with pexpect's default timeout (30 s)
            process = real_spawn(self.fake_lftp, args, env=env, timeout=1 if self.mode == "silent" else 10)
            self.spawned.append(process)
            self.addCleanup(process.close, force=True)
            return process

        patcher = patch.object(lftp_mod.pexpect, "spawn", side_effect=spawn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _set_mode(self, mode: str):
        self.mode = mode
        with open(self.fake_lftp + ".mode", "w") as f:
            f.write(mode)

    def _make_lftp(self, mode: str, password: str | None = PASSWORD) -> Lftp:
        self._set_mode(mode)
        return Lftp(address="h", port=22, user="u", password=password)

    def _make_lftp_that_cannot_restart(self) -> Lftp:
        lftp = self._make_lftp("ok")
        self.spawned[-1].close(force=True)
        self._set_mode("dead")
        return lftp

    def _assert_no_password(self, logs, *texts: str):
        self.assertNotIn(PASSWORD, "\n".join([*logs.output, *texts]))

    @timeout_decorator.timeout(20)
    def test_constructor_failure(self):
        for mode, error in (("dead", pexpect.EOF), ("silent", pexpect.TIMEOUT)):
            with self.subTest(mode=mode), self.assertLogs(level="DEBUG") as logs:
                try:
                    self._make_lftp(mode)
                    self.fail("lftp must not start")
                except error:
                    logging.getLogger().exception("Caught exception")
            self._assert_no_password(logs)

    @timeout_decorator.timeout(20)
    def test_restart_failure_seen_by_the_updater(self):
        pc = MagicMock(lftp=self._make_lftp_that_cannot_restart(), pending_completion=set())
        pc.active_downloading_file_names = []
        pc.active_extracting_file_names = []
        updater = ModelUpdater(
            pair_contexts=[pc],
            persist=MagicMock(),
            pipeline=MagicMock(),
            registry=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            context=MagicMock(),
            password=PASSWORD,
            logger=logging.getLogger("updater"),
        )
        with self.assertLogs(level="DEBUG") as logs:
            updater._update_pair_model_state(pc, None, None)
        self.assertIn("restart failed", "\n".join(logs.output))
        self._assert_no_password(logs)

    @timeout_decorator.timeout(20)
    def test_restart_failure_seen_by_a_queue_request(self):
        pc = MagicMock(lftp=self._make_lftp_that_cannot_restart(), pair_id=None)
        file = ModelFile("a.mkv", False)
        file.remote_size = 1
        registry = MagicMock()
        registry.get_file.return_value = file
        pipeline = CommandPipeline(
            pair_contexts=[pc],
            registry=registry,
            persist=MagicMock(),
            context=MagicMock(),
            password=PASSWORD,
            mp_logger=MagicMock(),
            extract_process=MagicMock(),
            validate_process=MagicMock(),
            logger=logging.getLogger("pipeline"),
            sync_persist_callback=MagicMock(),
        )

        def queue_command(command):
            pipeline.queue(command)
            pipeline.step()

        self.controller.queue_command = queue_command
        with self.assertLogs(level="DEBUG") as logs:
            response = self.test_app.get("/server/command/queue/a.mkv", expect_errors=True)
        self.assertEqual(400, response.status_int)
        self.assertIn("restart failed", response.text)
        self._assert_no_password(logs, response.text)

    @timeout_decorator.timeout(20)
    def test_lftp_dies_during_a_command(self):
        lftp = self._make_lftp("dies")
        with self.assertLogs(level="DEBUG") as logs:
            try:
                lftp.status()
                self.fail("lftp must die")
            except (pexpect.EOF, lftp_mod.LftpError):
                logging.getLogger().exception("Caught exception")
        self._assert_no_password(logs)

    @timeout_decorator.timeout(20)
    def test_repeated_parse_errors(self):
        lftp = self._make_lftp("garbage")
        with self.assertLogs(level="DEBUG") as logs:
            for _ in range(lftp_mod.MAX_CONSECUTIVE_STATUS_ERRORS - 1):
                self.assertIsNone(lftp.status())
            with self.assertRaises(LftpJobStatusParserError) as ctx:
                lftp.status()
        text = "".join(traceback.format_exception(ctx.exception))
        self.assertIn("garbage", text)
        self._assert_no_password(logs, text)

    @timeout_decorator.timeout(20)
    def test_verbose_logging_with_two_prompts_in_one_read(self):
        lftp = self._make_lftp("two_prompts")
        lftp.set_verbose_logging(True)
        with self.assertLogs(level="DEBUG") as logs:
            lftp.status()
        after = [line for line in logs.output if "after: " in line]
        self.assertIn("sftp://u", "\n".join(after))
        self._assert_no_password(logs)

    @timeout_decorator.timeout(20)
    def test_password_is_in_the_environment_only_and_again_after_a_restart(self):
        lftp = self._make_lftp("ok")
        self.spawned[-1].close(force=True)
        lftp.status()
        self.assertEqual(2, len(self.spawned))
        for process in self.spawned:
            self.assertEqual(["-p", "22", "--env-password", "sftp://u@h"], process.args[1:])
            self.assertEqual(PASSWORD, process.env["LFTP_PASSWORD"])

    @timeout_decorator.timeout(20)
    def test_key_login_is_unchanged(self):
        self._make_lftp("ok", password=None)
        self.assertEqual(["-p", "22", "-u", "u,", "sftp://h"], self.spawned[-1].args[1:])
        self.assertNotIn("LFTP_PASSWORD", self.spawned[-1].env)
