# Copyright 2017, Inderpreet Singh, All rights reserved.
from __future__ import annotations

import datetime
import hashlib
import hmac
import multiprocessing
import os
import queue
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, override

from common import AppProcess, PipeStream, escape_remote_path_double, escape_remote_path_single

from ..exclude_patterns import is_excluded_file

if TYPE_CHECKING:
    from ssh import Sshcp


@dataclass
class ValidateRequest:
    """Request to validate a file by comparing local and remote checksums."""

    name: str
    is_dir: bool
    pair_id: str | None
    local_path: str
    remote_path: str
    algorithm: str
    remote_address: str
    remote_username: str
    remote_password: str | None
    remote_port: int
    exclude_patterns: str


@dataclass
class ValidateStatus:
    """Status of an in-progress validation."""

    class State(Enum):
        VALIDATING = 0

    name: str
    is_dir: bool
    state: ValidateStatus.State
    pair_id: str | None = None


@dataclass
class ValidateStatusResult:
    timestamp: datetime.datetime
    statuses: list[ValidateStatus]


@dataclass
class ValidateCompletedResult:
    timestamp: datetime.datetime
    name: str
    is_dir: bool
    pair_id: str | None = None


@dataclass
class ValidateFailedResult:
    timestamp: datetime.datetime
    name: str
    is_dir: bool
    pair_id: str | None = None
    error_message: str | None = None
    is_checksum_mismatch: bool = False
    # Set if the mismatch is only that the local copy lacks these files
    missing_files: list[str] = field(default_factory=list[str])
    # Set if, beside the mismatch, some files couldn't be compared
    has_errors: bool = False


class ChecksumMismatchError(ValueError):
    """Raised when local and remote checksums don't match."""

    def __init__(self, message: str, missing_files: list[str] | None = None, has_errors: bool = False):
        super().__init__(message)
        self.missing_files = missing_files or []
        self.has_errors = has_errors


_ALLOWED_ALGORITHMS = frozenset({"md5", "sha1", "sha256"})

# Slowest rate a remote is expected to hash at; sets how long to wait for a large file
_MIN_HASH_BYTES_PER_SEC = 10_000_000


class ValidateProcess(AppProcess):
    """Process to validate file integrity by comparing local and remote checksums."""

    __DEFAULT_SLEEP_INTERVAL_IN_SECS = 0.5

    def __init__(self):
        super().__init__(name=self.__class__.__name__)
        self.__command_queue: multiprocessing.Queue[ValidateRequest] = multiprocessing.Queue()
        self.__status_result_queue = PipeStream()
        self.__completed_result_queue = PipeStream()
        self.__failed_result_queue = PipeStream()
        self.__active_validations: dict[tuple[str | None, str], ValidateRequest] = {}

    @override
    def run_init(self):
        pass

    @override
    def run_cleanup(self):
        pass

    @override
    def run_loop(self):
        # Pick up new validation requests
        try:
            while True:
                req = self.__command_queue.get(block=False)
                key = (req.pair_id, req.name)
                if key in self.__active_validations:
                    self.logger.warning(f"Validation already in progress for {req.name}")
                    continue
                self.__active_validations[key] = req
        except queue.Empty:
            pass

        # Publish current status BEFORE the blocking call so the active request
        # appears as VALIDATING to the UI.
        if self.__active_validations:
            statuses = [
                ValidateStatus(
                    name=req.name, is_dir=req.is_dir, state=ValidateStatus.State.VALIDATING, pair_id=req.pair_id
                )
                for req in self.__active_validations.values()
            ]
            self.__status_result_queue.put(
                ValidateStatusResult(
                    timestamp=datetime.datetime.now(),
                    statuses=statuses,
                )
            )

        # Process one validation at a time (blocking but in child process)
        if self.__active_validations:
            key, req = next(iter(self.__active_validations.items()))
            try:
                self._validate_file(req)
                completed = ValidateCompletedResult(
                    timestamp=datetime.datetime.now(),
                    name=req.name,
                    is_dir=req.is_dir,
                    pair_id=req.pair_id,
                )
                self.__completed_result_queue.put(completed)
            except ChecksumMismatchError as e:
                self.logger.error(f"Checksum mismatch for {req.name}: {e!s}")
                failed = ValidateFailedResult(
                    timestamp=datetime.datetime.now(),
                    name=req.name,
                    is_dir=req.is_dir,
                    pair_id=req.pair_id,
                    error_message=str(e),
                    is_checksum_mismatch=True,
                    missing_files=e.missing_files,
                    has_errors=e.has_errors,
                )
                self.__failed_result_queue.put(failed)
            except Exception as e:
                self.logger.error(f"Validation failed for {req.name}: {e!s}")
                failed = ValidateFailedResult(
                    timestamp=datetime.datetime.now(),
                    name=req.name,
                    is_dir=req.is_dir,
                    pair_id=req.pair_id,
                    error_message=str(e),
                    is_checksum_mismatch=False,
                )
                self.__failed_result_queue.put(failed)
            finally:
                del self.__active_validations[key]

            # Publish post-completion status (the completed item is now removed)
            statuses = [
                ValidateStatus(name=r.name, is_dir=r.is_dir, state=ValidateStatus.State.VALIDATING, pair_id=r.pair_id)
                for r in self.__active_validations.values()
            ]
            self.__status_result_queue.put(
                ValidateStatusResult(
                    timestamp=datetime.datetime.now(),
                    statuses=statuses,
                )
            )
        else:
            time.sleep(ValidateProcess.__DEFAULT_SLEEP_INTERVAL_IN_SECS)

    def _validate_file(self, req: ValidateRequest):
        """Compare local and remote checksums for a single file or directory."""
        file_path = os.path.join(req.local_path, req.name)

        if req.algorithm not in _ALLOWED_ALGORITHMS:
            raise ValueError(f"Unsupported hash algorithm: {req.algorithm}")

        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Local path does not exist: {file_path}")

        sshcp = self._create_ssh(req)

        if req.is_dir:
            if not os.path.isdir(file_path):
                raise ValueError(f"Expected directory but found file: {file_path}")
            self._validate_directory(req, file_path, sshcp)
        else:
            local_hash = self._hash_local_file(file_path, req.algorithm)
            remote_hash = self._hash_remote_file(req, req.name, req.algorithm, sshcp)
            if not hmac.compare_digest(local_hash, remote_hash):
                raise ChecksumMismatchError(
                    f"Checksum mismatch for {req.name}: local={local_hash} remote={remote_hash}"
                )
            self.logger.info(f"Validated {req.name}: {local_hash}")

    def _validate_directory(self, req: ValidateRequest, local_dir: str, sshcp: Sshcp) -> None:
        """Check that every remote file in a directory exists locally with the same checksum.

        A remote file that is missing locally is fine if it matches the exclude
        patterns; one that was downloaded anyway is compared like any other.
        Local-only files (e.g. extracted archive contents) say nothing about the
        download and don't fail it.
        """

        def fail(error: OSError) -> None:
            raise error

        # Both sets hold paths relative to the validated directory. os.walk skips a folder it
        # can't read, whose files would then pass for ones that were never downloaded.
        local_paths: set[str] = set()
        for root, _dirs, files in os.walk(local_dir, onerror=fail):
            for filename in files:
                local_paths.add(os.path.relpath(os.path.join(root, filename), local_dir))

        # List from inside the directory: the shell may expand a leading ~ (#519), so
        # the prefix of absolute paths wouldn't be known here. NUL-separated, so names that
        # differ only in whitespace stay distinct. fsdecode is what os.walk names files with: it
        # keeps bytes that aren't UTF-8, and they turn back into the same bytes in the hash command.
        remote_dir = os.path.join(req.remote_path, req.name)
        # cd would look a relative path up in the remote user's CDPATH too
        cd_path = remote_dir if remote_dir.startswith(("/", "~/")) else f"~/{remote_dir}"
        find_cmd = f"cd {self._escape_remote(cd_path)} && find . -type f -print0"
        try:
            listing = os.fsdecode(sshcp.shell(find_cmd))
        except Exception as e:
            raise ValueError(f"Failed to list remote directory {remote_dir}: {e!s}") from e
        remote_paths = {path.removeprefix("./") for path in listing.split("\0") if path}
        if local_paths and not remote_paths:
            # Not a mismatch: they may have been deleted since the check was requested
            raise ValueError(f"Directory validation failed for {req.name}: No remote files to compare")

        # lftp excludes less than is_excluded_file does (it is case-sensitive, and "Sample"
        # doesn't match a folder), so skip only what really wasn't downloaded
        remote_paths = {
            path for path in remote_paths if path in local_paths or not is_excluded_file(path, req.exclude_patterns)
        }

        for path in sorted(local_paths - remote_paths):
            self.logger.debug(f"Not validated, local-only: {os.path.join(req.name, path)}")

        self._compare_files(req, local_paths, remote_paths, sshcp)

    def _compare_files(self, req: ValidateRequest, local_paths: set[str], remote_paths: set[str], sshcp: Sshcp) -> None:
        """Compare each remote file with its local copy. A file that can't be compared fails
        the check, but never hides a mismatch found in another one (#973)."""
        from ssh import RemoteCommandError

        mismatches: list[str] = []
        missing_files: list[str] = []
        errors: list[str] = []
        for path in sorted(remote_paths):
            rel_path = os.path.join(req.name, path)
            if path not in local_paths:
                mismatches.append(f"Remote-only file: {rel_path}")
                missing_files.append(rel_path)
                continue

            try:
                local_hash = self._hash_local_file(os.path.join(req.local_path, rel_path), req.algorithm)
                remote_hash = self._hash_remote_file(req, rel_path, req.algorithm, sshcp)
            except Exception as e:
                errors.append(f"Could not compare {rel_path}: {e!s}")
                # Only this file, such as one deleted since it was listed
                if isinstance(e, (OSError, RemoteCommandError)):
                    continue
                break  # the remote may be unreachable: don't wait for a timeout on every file
            if not hmac.compare_digest(local_hash, remote_hash):
                mismatches.append(f"Checksum mismatch for {rel_path}: local={local_hash} remote={remote_hash}")
            else:
                self.logger.debug(f"Validated file {rel_path}: {local_hash}")

        if mismatches:
            raise ChecksumMismatchError(
                "Directory validation failed for {}: {}".format(req.name, "; ".join(mismatches + errors)),
                missing_files=missing_files if len(missing_files) == len(mismatches) else None,
                has_errors=bool(errors),
            )
        if errors:
            raise ValueError("Directory validation failed for {}: {}".format(req.name, "; ".join(errors)))
        self.logger.info(f"Validated directory {req.name}")

    @staticmethod
    def _hash_local_file(file_path: str, algorithm: str) -> str:
        """Compute hash of a local file using streaming reads."""
        # Normalize algorithm name for hashlib (e.g. sha-256 -> sha256)
        hashlib_name = algorithm.replace("-", "")
        h = hashlib.new(hashlib_name)
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(8192)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()

    def _create_ssh(self, req: ValidateRequest):
        """Create an SSH connection for use across multiple remote hash operations."""
        from ssh import Sshcp

        sshcp = Sshcp(
            host=req.remote_address,
            port=req.remote_port,
            user=req.remote_username,
            password=req.remote_password,
        )
        sshcp.set_base_logger(self.logger)
        return sshcp

    @staticmethod
    def _escape_remote(path: str) -> str:
        """Quote a remote path, expanding a leading ~ to $HOME (mirrors scanner/delete)."""
        if path.startswith("~"):
            return escape_remote_path_double(path)
        return escape_remote_path_single(path)

    @staticmethod
    def _build_hash_cmd(algorithm: str, quoted_file: str) -> str:
        """Build the remote hash command for the given algorithm."""
        if algorithm == "md5":
            return f"md5sum {quoted_file}"
        if algorithm == "sha256":
            return f"sha256sum {quoted_file}"
        if algorithm == "sha1":
            return f"sha1sum {quoted_file}"
        raise ValueError(f"Unsupported algorithm: {algorithm}")

    def _hash_remote_file(self, req: ValidateRequest, rel_path: str, algorithm: str, sshcp: Sshcp) -> str:
        """Compute hash of a remote file via SSH."""
        remote_file = os.path.join(req.remote_path, rel_path)
        quoted_file = self._escape_remote(remote_file)
        cmd = self._build_hash_cmd(algorithm, quoted_file)

        # The command prints nothing until it is done, so its timeout has to cover the
        # whole file. The local copy stands in for the remote size: if they differ,
        # validation can't pass anyway.
        size = os.path.getsize(os.path.join(req.local_path, rel_path))
        output = sshcp.shell(cmd, extra_timeout=size / _MIN_HASH_BYTES_PER_SEC)
        # Output format: "<hash>  <filename>\n"; the name may not be UTF-8 and isn't used
        decoded = output.decode(errors="replace").strip()
        parts = decoded.split()
        if not parts:
            raise ValueError(f"Empty or unexpected output from remote hash command for {rel_path}: {decoded!r}")
        # GNU tools start the line with a backslash when they escape the filename
        return parts[0].removeprefix("\\")

    @override
    def close_queues(self):
        self.__command_queue.close()
        self.__command_queue.join_thread()
        self.__status_result_queue.close()
        self.__completed_result_queue.close()
        self.__failed_result_queue.close()
        super().close_queues()

    def validate(self, req: ValidateRequest):
        """Process-safe method to queue a validation request."""
        self.__command_queue.put(req)

    def pop_latest_statuses(self) -> ValidateStatusResult | None:
        """Process-safe method to retrieve latest validation status."""
        results = self.__status_result_queue.pop_all()
        return results[-1] if results else None

    def pop_completed(self) -> list[ValidateCompletedResult]:
        """Process-safe method to retrieve newly completed validations."""
        return self.__completed_result_queue.pop_all()

    def pop_failed(self) -> list[ValidateFailedResult]:
        """Process-safe method to retrieve newly failed validations."""
        return self.__failed_result_queue.pop_all()
