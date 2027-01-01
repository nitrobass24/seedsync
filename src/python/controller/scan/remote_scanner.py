# Copyright 2017, Inderpreet Singh, All rights reserved.

import hashlib
import json
import logging
import os
import time
from typing import override

from common import Localization
from common import escape_remote_path_double as _escape_remote_path_double
from common import escape_remote_path_single as _escape_remote_path_single
from ssh import Sshcp, SshcpError
from ssh.lftp_ssh import is_credential_error
from system import SystemFile

from .scanner_process import IScanner, ScannerError


class RemoteScanner(IScanner):
    """
    Scanner implementation to scan the remote filesystem.
    Uploads scan_fs.py to the remote and runs it via python3.
    """

    _SCAN_MAX_RETRIES = 3
    _SCAN_RETRY_DELAY_SECS = 5

    def __init__(
        self,
        remote_address: str,
        remote_username: str,
        remote_password: str | None,
        remote_port: int,
        remote_path_to_scan: str,
        local_path_to_scan_script: str,
        remote_path_to_scan_script: str,
        remote_python_path: str = "",
    ):
        self.logger = logging.getLogger("RemoteScanner")
        self.__remote_path_to_scan = remote_path_to_scan
        self.__local_path_to_scan_script = local_path_to_scan_script
        self.__remote_path_to_scan_script = remote_path_to_scan_script
        self.__remote_python_cmd = (
            remote_python_path.strip() if remote_python_path and remote_python_path.strip() else "python3"
        )
        self.__ssh = Sshcp(host=remote_address, port=remote_port, user=remote_username, password=remote_password)
        self.__first_run = True

        # Append scan script name to remote path if not there already
        script_name = os.path.basename(self.__local_path_to_scan_script)
        if os.path.basename(self.__remote_path_to_scan_script) != script_name:
            self.__remote_path_to_scan_script = os.path.join(self.__remote_path_to_scan_script, script_name)

    @override
    def set_base_logger(self, base_logger: logging.Logger):
        self.logger = base_logger.getChild("RemoteScanner")
        self.__ssh.set_base_logger(self.logger)

    @override
    def scan(self) -> list[SystemFile]:
        if self.__first_run:
            self._install_scanfs()

        out = self._run_scanfs_with_retry()

        try:
            data = json.loads(out)
            remote_files = [SystemFile.from_dict(d) for d in data]
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, AttributeError) as err:
            self.logger.error(f"JSON parse error: {err!s}\n{out[:500]}")
            raise ScannerError(
                Localization.Error.REMOTE_SERVER_SCAN.format("Invalid JSON data from scanner"), recoverable=True
            ) from err

        self.__first_run = False
        return remote_files

    def _run_scanfs_with_retry(self) -> bytes:
        """
        Run the scanfs command on the remote with retries for transient errors.
        """
        last_error = None
        for attempt in range(1, self._SCAN_MAX_RETRIES + 1):
            try:
                # Use consistent quoting: double quotes if scan path has tilde
                # (for $HOME expansion), single quotes otherwise
                if self.__remote_path_to_scan.startswith("~"):
                    cmd = (
                        f"{_escape_remote_path_double(self.__remote_python_cmd)} "
                        f"{_escape_remote_path_double(self.__remote_path_to_scan_script)} "
                        f"{_escape_remote_path_double(self.__remote_path_to_scan)}"
                    )
                    return self.__ssh.shell(cmd)
                cmd = (
                    f"{_escape_remote_path_single(self.__remote_python_cmd)} "
                    f"{_escape_remote_path_single(self.__remote_path_to_scan_script)} "
                    f"{_escape_remote_path_single(self.__remote_path_to_scan)}"
                )
                return self.__ssh.shell(cmd)
            except SshcpError as e:
                last_error = e
                error_str = str(e)
                self.logger.warning(f"Scan attempt {attempt}/{self._SCAN_MAX_RETRIES} failed: {error_str}")

                # Non-recoverable errors: don't retry
                if "Is a directory" in error_str:
                    raise ScannerError(
                        f"Server Script Path '{self.__remote_path_to_scan_script}' "
                        "is a directory on the remote server. "
                        "Change the 'Server Script Path' setting to a writable location "
                        "outside your sync tree (e.g. '~' or '~/.local') and remove the "
                        "conflicting directory from the remote server.",
                        recoverable=False,
                    ) from e

                # The remote script says the scan path is missing / not a
                # directory. Recoverable: a seedbox mount can go away and come
                # back (same as the local scanner), and the error stays
                # visible in the header until it does. No in-scan retry: the
                # next scan interval is soon enough.
                if "SystemScannerError" in error_str:
                    raise ScannerError(
                        Localization.Error.REMOTE_SERVER_SCAN.format(error_str.strip()), recoverable=True
                    ) from e

                if self._is_fatal_error(error_str):
                    raise ScannerError(
                        Localization.Error.REMOTE_SERVER_SCAN.format(error_str.strip()), recoverable=False
                    ) from e

                # Retry everything else
                if attempt < self._SCAN_MAX_RETRIES:
                    self.logger.info(f"Retrying in {self._SCAN_RETRY_DELAY_SECS}s...")
                    time.sleep(self._SCAN_RETRY_DELAY_SECS)

        # All retries exhausted
        self.logger.error(f"All {self._SCAN_MAX_RETRIES} scan attempts failed")
        raise ScannerError(Localization.Error.REMOTE_SERVER_SCAN.format(str(last_error).strip()), recoverable=True)

    @staticmethod
    def _is_fatal_error(error_str: str) -> bool:
        """Only errors that need a settings change are fatal: bad credentials
        and a missing login shell. Everything else (host down, DNS, timeouts,
        connection resets, ...) is treated as transient and retried on the
        normal scan interval, so an offline seedbox doesn't crash-loop the
        process (#770). Retrying bad credentials would risk a fail2ban ban.
        """
        return is_credential_error(error_str) or "login shell not found" in error_str

    def _install_scanfs(self):
        # Detect available shell on first run to provide clear errors
        # if the login shell is broken (e.g., /bin/bash not found)
        try:
            self.__ssh.detect_shell()
        except SshcpError as e:
            self.logger.exception("Shell detection failed")
            recoverable = not self._is_fatal_error(str(e))
            raise ScannerError(
                Localization.Error.REMOTE_SERVER_INSTALL.format(str(e).strip()), recoverable=recoverable
            ) from e

        # Resolve tilde in the script path to an absolute path.
        # SCP expands ~ natively, but the path is shell-quoted for md5sum
        # and execution commands where ~ does not expand inside quotes.
        # Resolve by fetching the remote home dir via `echo ~` (no user
        # input in the command) and substituting in Python.
        if self.__remote_path_to_scan_script.startswith("~"):
            try:
                home = self.__ssh.shell("echo ~").decode().strip()
                if home and not home.startswith("~"):
                    expanded = home + self.__remote_path_to_scan_script[1:]
                    self.logger.debug(f"Resolved script path '{self.__remote_path_to_scan_script}' -> '{expanded}'")
                    self.__remote_path_to_scan_script = expanded
            except SshcpError as e:
                self.logger.warning(f"Could not resolve tilde in script path: {e!s}")

        # Check md5sum on remote to see if we can skip installation
        with open(self.__local_path_to_scan_script, "rb") as f:
            local_md5sum = hashlib.md5(f.read()).hexdigest()
        self.logger.debug(f"Local scanfs md5sum = {local_md5sum}")
        try:
            out = self.__ssh.shell(
                f"md5sum {_escape_remote_path_single(self.__remote_path_to_scan_script)} | awk '{{print $1}}' || echo"
            )
            out = out.decode().strip()
            if out == local_md5sum:
                self.logger.info("Skipping remote scanfs installation: already installed")
                return
        except SshcpError as e:
            self.logger.exception("Caught SSH exception during md5sum check")
            recoverable = not self._is_fatal_error(str(e))
            raise ScannerError(
                Localization.Error.REMOTE_SERVER_INSTALL.format(str(e).strip()), recoverable=recoverable
            ) from e

        # Guard: if the target path is already a directory on the remote, the
        # copy would succeed (scp deposits the file inside the dir) but
        # execution would then fail with "Is a directory". Catch this early.
        try:
            result = (
                self.__ssh.shell(
                    f"[ -d {_escape_remote_path_single(self.__remote_path_to_scan_script)} ] "
                    "&& echo IS_DIRECTORY || echo OK"
                )
                .decode()
                .strip()
            )
            if result == "IS_DIRECTORY":
                raise ScannerError(
                    f"Server Script Path '{self.__remote_path_to_scan_script}' is a directory on the remote server. "
                    "This usually means it overlaps with your sync directory. "
                    "Change the 'Server Script Path' setting to a writable location "
                    "outside your sync tree (e.g. '~' or '~/.local') and remove the "
                    "conflicting directory from the remote server.",
                    recoverable=False,
                )
        except SshcpError as e:
            self.logger.warning(f"Could not check remote path type: {e!s}")

        # Go ahead and install
        self.logger.info(
            f"Installing local:{self.__local_path_to_scan_script} to remote:{self.__remote_path_to_scan_script}"
        )
        if not os.path.isfile(self.__local_path_to_scan_script):
            raise ScannerError(
                Localization.Error.REMOTE_SERVER_SCAN.format(
                    f"Failed to find scan script at {self.__local_path_to_scan_script}"
                ),
                recoverable=False,
            )
        try:
            self.__ssh.copy(local_path=self.__local_path_to_scan_script, remote_path=self.__remote_path_to_scan_script)
        except SshcpError as e:
            if "Permission denied" in str(e) and not self._is_fatal_error(str(e)):
                self._install_scanfs_with_home_fallback(str(e))
            else:
                self.logger.exception("Caught scp exception")
                recoverable = not self._is_fatal_error(str(e))
                raise ScannerError(
                    Localization.Error.REMOTE_SERVER_INSTALL.format(str(e).strip()), recoverable=recoverable
                ) from e

    def _install_scanfs_with_home_fallback(self, original_error: str):
        """
        Called when SCP to the configured script path is denied.
        Falls back to the user's home directory and retries.
        Warns the user to update their Server Script Path setting.
        """
        script_name = os.path.basename(self.__local_path_to_scan_script)

        # Resolve ~ to an absolute path so quoting works for all operations.
        # Use `echo ~` with no arguments — no user input reaches the shell.
        fallback_path = "~/" + script_name
        try:
            home = self.__ssh.shell("echo ~").decode().strip()
            if home and not home.startswith("~"):
                fallback_path = home + "/" + script_name
        except SshcpError:
            pass

        self.logger.warning(
            f"Script path '{self.__remote_path_to_scan_script}' is not writable (Permission denied). "
            f"Retrying with home directory: '{fallback_path}'"
        )
        self.logger.warning("Update 'Server Script Path' in Settings to '~' to avoid this fallback on restart.")

        # Guard: if the fallback path is already a directory, SCP would deposit
        # the script inside it and execution would fail with "Is a directory".
        try:
            result = (
                self.__ssh.shell(f"[ -d {_escape_remote_path_single(fallback_path)} ] && echo IS_DIRECTORY || echo OK")
                .decode()
                .strip()
            )
            if result == "IS_DIRECTORY":
                raise ScannerError(
                    f"Fallback script path '{fallback_path}' is already a directory on the remote server. "
                    "Remove it and update 'Server Script Path' in Settings to a writable "
                    "location (e.g. '~' or '~/.local'). "
                    f"Original error: {original_error.strip()}",
                    recoverable=False,
                )
        except SshcpError as e:
            self.logger.warning(f"Could not check fallback path type: {e!s}")

        try:
            self.__ssh.copy(local_path=self.__local_path_to_scan_script, remote_path=fallback_path)
            self.__remote_path_to_scan_script = fallback_path
            self.logger.info(f"Scanner installed to fallback path: {fallback_path}")
        except SshcpError as fallback_e:
            # Neither path writable is a Server Script Path problem (fatal); a
            # connection drop during the fallback copy is retried like any other.
            message = str(fallback_e)
            fatal = self._is_fatal_error(message) or "Permission denied" in message
            raise ScannerError(
                Localization.Error.REMOTE_SERVER_INSTALL.format(
                    f"Could not install scanner to '{self.__remote_path_to_scan_script}' "
                    f"({original_error.strip()}), fallback to '{fallback_path}' "
                    f"also failed: {message.strip()}"
                ),
                recoverable=not fatal,
            ) from fallback_e
