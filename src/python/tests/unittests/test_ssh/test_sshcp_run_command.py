# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import os
import shlex
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pexpect
import timeout_decorator

from ssh import RemoteCommandError, Sshcp, SshcpError


# noinspection SpellCheckingInspection
class TestSshcpRunCommand(unittest.TestCase):
    """Offline unit tests for Sshcp.__run_command().

    Pin the ssh option flags and the expect() timeouts without needing a live
    SSH server by patching pexpect.spawn. These guard two fixes:
      * the password-prompt wait must use the full __TIMEOUT_SECS, not
        pexpect's silent 30s default;
      * the ``-o GSSAPIAuthentication=no`` flag must NOT be set — the Alpine
        openssh-client lacks GSSAPI and rejects it as an unsupported option.
    """

    __TIMEOUT = Sshcp._Sshcp__TIMEOUT_SECS

    def _make_sshcp(self, password: str | None) -> Sshcp:
        sshcp = Sshcp.__new__(Sshcp)
        sshcp._Sshcp__host = "host"
        sshcp._Sshcp__port = 22
        sshcp._Sshcp__user = "user"
        sshcp._Sshcp__password = password
        sshcp.logger = logging.getLogger("test_sshcp_run_command")
        return sshcp

    def _run(self, password: str | None):
        """Run __run_command with a mocked pexpect spawn that succeeds.

        Returns (command_string, expect_calls) where command_string is the
        full ssh command handed to pexpect.spawn and expect_calls is the list
        of expect() call objects in invocation order.
        """
        sshcp = self._make_sshcp(password)
        sp = MagicMock()
        sp.expect.return_value = 0  # always match index 0 (prompt / EOF success)
        sp.before = b"output"
        sp.after = b""
        sp.exitstatus = 0
        with patch("ssh.sshcp.pexpect.spawn", return_value=sp) as mock_spawn:
            out = sshcp._Sshcp__run_command(command="ssh", flags="-p 22", args='user@host "ls"')
        self.assertEqual(b"output", out)
        return mock_spawn.call_args.args[0], sp.expect.call_args_list

    def test_password_prompt_uses_full_timeout(self):
        # Regression: the password-prompt expect() previously had no timeout=
        # and fell back to pexpect's 30s default. Both expects must use 180s.
        _, expect_calls = self._run(password="secret")
        self.assertEqual(2, len(expect_calls))
        self.assertEqual(self.__TIMEOUT, expect_calls[0].kwargs.get("timeout"))
        self.assertEqual(self.__TIMEOUT, expect_calls[1].kwargs.get("timeout"))

    def test_keyauth_output_expect_uses_full_timeout(self):
        # Key auth skips the password branch: a single expect with the full timeout.
        _, expect_calls = self._run(password=None)
        self.assertEqual(1, len(expect_calls))
        self.assertEqual(self.__TIMEOUT, expect_calls[0].kwargs.get("timeout"))

    def test_output_wait_searches_only_the_latest_output(self):
        # Without a window pexpect searches all output so far on every read: minutes for a large scan
        for password in ("S3CRET", None):
            with self.subTest(password=password):
                _, expect_calls = self._run(password=password)
                self.assertEqual(16384, expect_calls[-1].kwargs.get("searchwindowsize"))

    def test_shell_extra_timeout_extends_only_the_output_wait(self):
        sshcp = self._make_sshcp("secret")
        sp = MagicMock(before=b"output", after=b"", exitstatus=0)
        sp.expect.return_value = 0
        with patch("ssh.sshcp.pexpect.spawn", return_value=sp):
            sshcp.shell("ls")
            sshcp.shell("md5sum big", extra_timeout=5000)
        timeouts = [c.kwargs["timeout"] for c in sp.expect.call_args_list]
        self.assertEqual([self.__TIMEOUT, self.__TIMEOUT, self.__TIMEOUT, self.__TIMEOUT + 5000], timeouts)

    def test_timeout_log_reports_the_limit_of_the_wait_that_ended(self):
        for expects, limit in (([pexpect.TIMEOUT("")], 180), ([0, pexpect.TIMEOUT("")], 5180)):
            with self.subTest(limit=limit):
                sshcp = self._make_sshcp("secret")
                sp = MagicMock(before=b"")
                sp.expect.side_effect = expects
                with (
                    patch("ssh.sshcp.pexpect.spawn", return_value=sp),
                    self.assertLogs(sshcp.logger, "ERROR") as logs,
                    self.assertRaises(SshcpError),
                ):
                    sshcp.shell("md5sum big", extra_timeout=5000)
                self.assertIn(f"(limit: {limit}s)", logs.output[0])

    def test_gssapi_option_not_set(self):
        # The Alpine openssh-client in the runtime image is built without GSSAPI,
        # so passing ``-o GSSAPIAuthentication=no`` is rejected as an unsupported
        # option and breaks shell detection (#562 regression). It must NOT appear.
        for password in ("secret", None):
            with self.subTest(password=password):
                command, _ = self._run(password=password)
                self.assertNotIn("GSSAPIAuthentication", command)

    def test_password_auth_disables_pubkey(self):
        command, _ = self._run(password="secret")
        self.assertIn("PubkeyAuthentication=no", command)
        self.assertNotIn("PasswordAuthentication=no", command)

    def test_keyauth_disables_password(self):
        command, _ = self._run(password=None)
        self.assertIn("PasswordAuthentication=no", command)
        self.assertNotIn("PubkeyAuthentication=no", command)


# noinspection SpellCheckingInspection
class TestSshcpOutputMatching(unittest.TestCase):
    """Runs Sshcp on a real terminal against a stand-in ssh/scp that replays what
    Alpine's OpenSSH 10.2 prints, prompts included (they start with a carriage return).
    """

    PROMPT = "\ruser@host's password: "
    PROMPT_KBD = "\r(user@host) LDAP password: "
    PROMPT_PAM = "\r(user@host) Password: "
    PROMPT_KBD_LINES = "\r(user@host) Your account expires in 3 days\r\npassword: "
    PROMPT_EXPIRED = "\rEnter user@host's old password: "

    def _sshcp(
        self,
        password: str | None,
        prompts: tuple[str, ...] = (),
        output: str = "",
        status: int = 0,
        user: str = "user",
    ) -> Sshcp:
        """An Sshcp whose ssh asks each prompt in turn, then prints output and exits with status."""
        bin_dir = tempfile.TemporaryDirectory()
        self.addCleanup(bin_dir.cleanup)
        lines = ["#!/bin/sh", "stty -echo"]
        for prompt in prompts:
            lines.append(f"printf %s {shlex.quote(prompt)}; read -r _; echo")
        output_path = os.path.join(bin_dir.name, "output")
        with open(output_path, "w", newline="") as f:
            f.write(output)
        if status == 255:
            # scp -q also silences ssh, leaving only this line of its own
            lines.append('case " $* " in *" -q "*) echo scp: Connection closed; exit 255;; esac')
        lines += [f"cat {shlex.quote(output_path)}", f"exit {status}"]
        for name in ("ssh", "scp"):
            path = os.path.join(bin_dir.name, name)
            with open(path, "w", newline="") as f:
                f.write("\n".join(lines))
            os.chmod(path, 0o700)
        env = patch.dict(os.environ, {"PATH": f"{bin_dir.name}:{os.environ['PATH']}"})
        # A missed prompt hangs until this timeout
        timeout = patch.object(Sshcp, "_Sshcp__TIMEOUT_SECS", 3)
        for patcher in (env, timeout):
            patcher.start()
            self.addCleanup(patcher.stop)
        return Sshcp(host="host", port=22, user=user, password=password)

    def _assert_fails(self, expected: str, sshcp: Sshcp):
        for run in (lambda: sshcp.shell("scan"), lambda: sshcp.copy("a", "b")):
            with self.assertRaises(SshcpError) as ctx:
                run()
            self.assertEqual(expected, str(ctx.exception))

    @timeout_decorator.timeout(20)
    def test_error_texts_in_file_names_are_output(self):
        outputs = [
            f'[{{"name": "{name}"}}]'
            for name in (
                "archive password: 1.txt",
                "user@host's password: 1.txt",
                "(user@host) password: 1.txt",
                "lost connection.mkv",
                "Connection refused.mkv",
                "Could not resolve hostname.mkv",
            )
        ]
        # find -print0, as used by validation and by the remote folder picker
        outputs += [
            "./password: 1.txt\0./user@host's password: 2.txt\0",
            "/r/user@host's password: 1\0",
            "./line\n(user@host) break\0./password: 1.txt\0",
        ]
        for password, prompts in ((None, ()), ("S3CRET", (self.PROMPT,))):
            for output in outputs:
                with self.subTest(prompts=prompts, output=output):
                    self.assertEqual(output.encode(), self._sshcp(password, prompts, output).shell("scan"))

    @timeout_decorator.timeout(20)
    def test_output_larger_than_the_search_window_is_complete(self):
        output = "".join(f"./{i} password: x\0" for i in range(5000))
        self.assertEqual(output.encode(), self._sshcp("S3CRET", (self.PROMPT,), output).shell("scan"))

    @timeout_decorator.timeout(10)
    def test_remote_command_failure_is_not_a_connection_error(self):
        output = "rm: can't remove '/r/Connection refused.mkv': Permission denied"
        self._assert_fails(output, self._sshcp(None, (), output, status=1))

    @timeout_decorator.timeout(10)
    def test_login_with_capital_p_prompt(self):
        sshcp = self._sshcp("S3CRET", (self.PROMPT_PAM,), "out")
        with self.assertLogs(sshcp.logger, "DEBUG") as logs:
            self.assertEqual(b"out", sshcp.shell("scan"))
            sshcp.copy("a", "b")
        self.assertNotIn("S3CRET", "".join(logs.output))

    @timeout_decorator.timeout(10)
    def test_password_is_not_sent_to_a_server_that_does_not_ask(self):
        output = "a.txt\nPassword: \npassword: 1\n"
        for password in (None, "S3CRET"):
            sshcp = self._sshcp(password, (), output)
            with (
                self.subTest(password=password),
                patch.object(pexpect.spawn, "sendline") as sendline,
                self.assertLogs(sshcp.logger, "DEBUG") as logs,
            ):
                if password is None:
                    self.assertEqual(output.strip().encode(), sshcp.shell("scan"))
                else:
                    # Login without the configured password is an error, whatever the output
                    with self.assertRaisesRegex(SshcpError, "^Unknown error - a.txt"):
                        sshcp.shell("scan")
                sendline.assert_not_called()
                self.assertNotIn("S3CRET", "".join(logs.output))

    @timeout_decorator.timeout(10)
    def test_first_prompt_accepts_every_form_ssh_prints(self):
        for prompt in (
            self.PROMPT,
            self.PROMPT_KBD,
            self.PROMPT_KBD_LINES,
            "\rDOMAIN/user@host's password: ",
            "Some banner\r\n\r(DOMAIN/user@::1) Password: ",
            "\rtwo words@host's password: ",
            "\r(user@my alias) Password: ",
            "\r(user@domain@host) Password: ",
            "\r(user@host) " + "Your account expires soon\r\n" * 100 + "Password: ",
            "Some long banner\r\n" * 2000 + self.PROMPT_PAM,
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(b"out", self._sshcp("S3CRET", (prompt,), "out").shell("scan"))

    @timeout_decorator.timeout(60)
    def test_waiting_for_the_prompt_is_fast_for_any_output(self):
        # Output that almost looks like a prompt, over and over: a slow search runs into the 3 s limit
        size = 32768
        for text in ("a@", "@", "(a@b)", "(a@b) ", "\n(a@b) ", "a@b's "):
            for start in ("\n", "\n("):
                sshcp = self._sshcp("S3CRET", (), start + text * (size // len(text)))
                with self.subTest(start=start, text=text), self.assertRaisesRegex(SshcpError, "^Unknown error"):
                    sshcp.shell("scan")

    @timeout_decorator.timeout(10)
    def test_repeated_password_prompt_is_incorrect_password(self):
        # The second prompt is never answered: anything but an immediate match hangs
        denied = "\nPermission denied, please try again.\r\n"
        for prompts in (
            (self.PROMPT, denied + self.PROMPT),
            (self.PROMPT, self.PROMPT),
            (self.PROMPT_KBD, self.PROMPT_KBD),
            (self.PROMPT_KBD, self.PROMPT),
            (self.PROMPT_PAM, self.PROMPT_PAM),
            (self.PROMPT_KBD_LINES, self.PROMPT_KBD_LINES),
            (self.PROMPT, self.PROMPT_EXPIRED),
        ):
            with self.subTest(prompts=prompts):
                self._assert_fails("Incorrect password", self._sshcp("S3CRET", prompts))

    @timeout_decorator.timeout(20)
    def test_repeated_prompt_for_a_user_name_with_a_slash_or_space_is_incorrect_password(self):
        # A space must be entered escaped for the command line
        for user, shown in (("DOMAIN/user", "DOMAIN/user"), ("two\\ words", "two words")):
            password, pam = f"\r{shown}@host's password: ", f"\r({shown}@host) Password: "
            for login, prompts in (("S3CRET", (password, password)), ("S3CRET", (pam, pam)), (None, (pam,))):
                with self.subTest(prompts=prompts):
                    self._assert_fails("Incorrect password", self._sshcp(login, prompts, user=user))

    @timeout_decorator.timeout(20)
    def test_file_names_are_output_for_a_user_name_with_a_slash(self):
        prompt = "\rDOMAIN/user@host's password: "
        for output in (
            "/r/DOMAIN/user@host's password: 1\0",
            "./line\n/r/DOMAIN/user@host's password: 1\0",
            "./line\nDOMAIN/user@host\0./x's password: 1\0",
            "./line\n(DOMAIN/user@host) break\0./password: 1.txt\0",
            '[{"name": "DOMAIN/user@host\'s password: 1"}]',
        ):
            for login, prompts in ((None, ()), ("S3CRET", (prompt,))):
                with self.subTest(prompts=prompts, output=output):
                    sshcp = self._sshcp(login, prompts, output, user="DOMAIN/user")
                    self.assertEqual(output.encode(), sshcp.shell("scan"))

    def test_login_with_a_user_name_outside_ascii(self):
        sshcp = self._sshcp("S3CRET", ("\rDOMAIN/müller@host's password: ",), "out", user="DOMAIN/müller")
        self.assertEqual(b"out", sshcp.shell("scan"))

    @timeout_decorator.timeout(10)
    def test_password_prompt_with_key_login_is_incorrect_password(self):
        for prompt in (self.PROMPT_KBD, self.PROMPT_KBD_LINES):
            with self.subTest(prompt=prompt):
                self._assert_fails("Incorrect password", self._sshcp(None, (prompt,)))

    @timeout_decorator.timeout(20)
    def test_connection_failures(self):
        for output, expected in (
            (
                "ssh: connect to host host port 22: Connection refused\r\n",
                "Connection refused by server - ssh: connect to host host port 22:",
            ),
            ("lost connection\r\n", "Connection refused by server"),
            ("ssh: Could not resolve hostname host: Name does not resolve\r\n", "Bad hostname: host"),
        ):
            for password in (None, "S3CRET"):
                with self.subTest(output=output, password=password):
                    self._assert_fails(expected, self._sshcp(password, (), output, status=255))

    @timeout_decorator.timeout(10)
    def test_other_ssh_failures_keep_their_text(self):
        for output in (
            "user@host: Permission denied (publickey).",
            "Host key verification failed.",
            "ssh: connect to host host port 22: Operation timed out",
        ):
            with self.subTest(output=output):
                self._assert_fails(output, self._sshcp(None, (), output, status=255))
                self._assert_fails(f"Unknown error - {output}", self._sshcp("S3CRET", (), output, status=255))

    @timeout_decorator.timeout(20)
    def test_only_a_command_that_ran_and_failed_is_a_remote_command_error(self):
        """#979. 126 and 127: the command can't be run, 255: ssh itself failed"""
        output = "sha256sum: /remote/a: No such file or directory"
        for status, expected in ((1, RemoteCommandError), (126, SshcpError), (127, SshcpError), (255, SshcpError)):
            for password in (None, "S3CRET"):
                with self.subTest(status=status, password=password), self.assertRaises(SshcpError) as ctx:
                    prompts = (self.PROMPT,) if password else ()
                    self._sshcp(password, prompts, output, status=status).shell("sha256sum /remote/a")
                self.assertEqual((expected, output), (type(ctx.exception), str(ctx.exception)))

    @timeout_decorator.timeout(20)
    def test_shell_path_inside_a_file_name_is_not_a_missing_login_shell(self):
        """#979. sshd reports a missing login shell with status 1 too, but at the start of a line"""
        output = "sha256sum: /remote/Show/bin/shared.dat: No such file or directory"
        with self.assertRaises(RemoteCommandError) as ctx:
            self._sshcp(None, (), output, status=1).shell("sha256sum x")
        self.assertEqual(output, str(ctx.exception))

        for output in ("/bin/sh: No such file or directory", "Welcome\r\n/bin/sh: No such file or directory"):
            with (
                self.subTest(output=output),
                self.assertRaisesRegex(SshcpError, "login shell not found: /bin/sh") as ctx,
            ):
                self._sshcp(None, (), output, status=1).shell("sha256sum x")
            self.assertNotIsInstance(ctx.exception, RemoteCommandError)

    @timeout_decorator.timeout(20)
    def test_missing_login_shell_error_lists_the_shells_found_over_sftp(self):
        for password, prompts in ((None, ()), ("S3CRET", (self.PROMPT,)), ("S3CRET", (self.PROMPT_PAM,))):
            with self.subTest(prompts=prompts):
                sshcp = self._sshcp(password, prompts, "/bin/zsh: No such file or directory", status=1)
                # sftp on a server that only has /bin/sh. Batch mode never asks for a password,
                # and without a remote path sftp waits for commands.
                lines = ["#!/bin/sh", 'case "$*" in *BatchMode=yes*) test -z "$PROMPT" || exit 255;; esac']
                lines += ['if test -n "$PROMPT"; then stty -echo; printf %s "$PROMPT"; read -r _; echo; fi']
                lines += ['case "$*" in *"user@host:/bin/sh "*) exit 0;; *user@host:/*) ;; *) read -r _;; esac']
                lines += ["echo 'File not found.'; exit 1"]
                path = os.path.join(os.environ["PATH"].split(":")[0], "sftp")
                with open(path, "w", newline="") as f:
                    f.write("\n".join(lines))
                os.chmod(path, 0o700)
                with (
                    patch.dict(os.environ, {"PROMPT": "".join(prompts)}),
                    self.assertLogs(sshcp.logger, "DEBUG") as logs,
                    self.assertRaises(SshcpError) as ctx,
                ):
                    sshcp.detect_shell()
                self.assertEqual(
                    "Remote user's login shell not found. Available shells on the remote server: /bin/sh. "
                    "Fix by running on the remote server: sudo chsh -s /bin/sh user",
                    str(ctx.exception),
                )
                self.assertNotIn("S3CRET", "".join(logs.output))
