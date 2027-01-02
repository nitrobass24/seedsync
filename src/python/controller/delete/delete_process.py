# Copyright 2017, Inderpreet Singh, All rights reserved.

import os
import shutil

from common import AppOneShotProcess, Constants, escape_remote_path_double, escape_remote_path_single
from ssh import Sshcp


def is_contained(base_path: str, target_path: str) -> bool:
    """Return True if the resolved target_path is strictly inside resolved base_path."""
    real_base = os.path.realpath(base_path)
    real_target = os.path.realpath(target_path)
    try:
        common = os.path.commonpath([real_base, real_target])
    except ValueError:
        return False
    return common == real_base and real_target != real_base


def _resolve_child_path(base_path: str, relative_path: str) -> str | None:
    """Resolve relative_path under base_path without following a final symlink.

    Ancestor components are resolved, so a symlinked directory cannot be used to
    reach outside base_path. The final component is deliberately left unresolved:
    a local-only symlink must be unlinked where it sits, not followed to its
    target (resolving it would flag a link pointing outside as traversal and
    leave it undeletable).

    Returns the resolved path, or None if it escapes base_path.
    """
    name = os.path.basename(relative_path)
    if name in ("", ".", ".."):
        return None
    real_base = os.path.realpath(base_path)
    real_parent = os.path.realpath(os.path.join(real_base, os.path.dirname(relative_path)))
    try:
        common = os.path.commonpath([real_base, real_parent])
    except ValueError:
        return None
    if common != real_base:
        return None
    return os.path.join(real_parent, name)


def _lftp_partial_files(file_path: str) -> list[str]:
    """The files lftp left beside file_path for a download it hasn't finished:
    its temp file, and pget's status file if it was segmented. Files only: a
    directory named like one is somebody's directory."""
    temp = Constants.LFTP_TEMP_FILE_SUFFIX
    status = temp + "-pget-status"
    return [path for path in (file_path + temp, file_path + status, file_path + temp + status) if os.path.isfile(path)]


class DeleteLocalProcess(AppOneShotProcess):
    """Deletes ``file_name`` under ``local_path``, and under ``second_local_path``
    when given: a download can be split between staging and the final dir.
    Raises, with nothing deleted, if either copy resolves outside its root. One
    that is already gone is no failure."""

    def __init__(self, local_path: str, file_name: str, second_local_path: str | None = None):
        super().__init__(name=self.__class__.__name__)
        self.__local_paths = [local_path] if second_local_path is None else [local_path, second_local_path]
        self.__file_name = file_name

    def run_once(self):
        for local_path in self.__local_paths:
            file_path = os.path.join(local_path, self.__file_name)
            if not is_contained(local_path, file_path):
                self.logger.error(f"Path traversal blocked: {file_path} escapes {local_path}")
                raise RuntimeError(f"Failed to delete {self.__file_name}: escapes {local_path}")
        errors: list[OSError] = []
        for local_path in self.__local_paths:
            try:
                self.__delete_under(local_path)
            except OSError as e:
                self.logger.error(f"Failed to delete {self.__file_name} under {local_path}: {e!s}")
                errors.append(e)
        if errors:
            raise errors[0]

    def __delete_under(self, local_path: str) -> None:
        file_path = os.path.join(local_path, self.__file_name)
        self.logger.debug(f"Deleting local file {self.__file_name}")
        targets = [file_path] if os.path.exists(file_path) else []
        targets += [path for path in _lftp_partial_files(file_path) if is_contained(local_path, path)]
        if not targets:
            self.logger.error(f"Failed to delete non-existing file: {file_path}")
        for path in targets:
            try:
                if os.path.isfile(path):
                    os.remove(path)
                else:
                    shutil.rmtree(path)
            except FileNotFoundError:
                # An overlapping delete can get there first
                if os.path.lexists(path):
                    raise


class CleanupLocalProcess(AppOneShotProcess):
    """
    Deletes each of ``relative_paths`` beneath ``<local_path>/<file_name>``, and
    beneath ``<second_local_path>/<file_name>`` when given: the folder can be
    split between the final dir and staging. An unfinished download's lftp temp
    and status files go with it. Nothing is removed if either folder resolves
    outside its root. Each path is containment-checked against the folder it is
    under and skipped there (with an error log) if it escapes.
    Symlinks are unlinked, never followed, so a link is removed without touching
    whatever it points at. The folder itself is never removed. The caller is
    responsible for choosing only local-only paths; ``local_path`` may be a
    staging dir.

    Raises RuntimeError if a folder is outside its root, or if any path fails to
    delete or is in no base, so the caller never treats a partial cleanup as a
    full success.
    """

    def __init__(
        self, local_path: str, file_name: str, relative_paths: list[str], second_local_path: str | None = None
    ):
        super().__init__(name=self.__class__.__name__)
        self.__local_paths = [local_path] if second_local_path is None else [local_path, second_local_path]
        self.__base_paths = [os.path.join(path, file_name) for path in self.__local_paths]
        self.__file_name = file_name
        self.__relative_paths = relative_paths

    def run_once(self):
        for local_path, base_path in zip(self.__local_paths, self.__base_paths, strict=True):
            if not is_contained(local_path, base_path):
                self.logger.error(f"Path traversal blocked: {base_path} escapes {local_path}")
                raise RuntimeError(f"Failed to clean up {self.__file_name}: escapes {local_path}")
        self.logger.debug(f"Cleaning up local-only contents of {self.__file_name}")
        failures: list[str] = []
        for relative_path in self.__relative_paths:
            targets: list[str] = []
            escaped = False
            for base_path in self.__base_paths:
                file_path = _resolve_child_path(base_path, relative_path)
                if file_path is None:
                    self.logger.error(f"Path traversal blocked: {relative_path} escapes {base_path}")
                    escaped = True
                    continue
                # lexists, not exists: a dangling symlink is still ours to remove.
                if os.path.lexists(file_path):
                    targets.append(file_path)
                targets += _lftp_partial_files(file_path)
            if escaped:
                failures.append(f"{relative_path}: escapes base path")
            elif not targets:
                self.logger.error(f"Failed to delete non-existing file: {relative_path} in {self.__base_paths}")
                failures.append(f"{relative_path}: does not exist")
            for target in targets:
                try:
                    self.__remove(target)
                except OSError as exc:
                    self.logger.error(f"Failed to delete {target}: {exc!s}")
                    failures.append(f"{relative_path}: {exc!s}")
        if failures:
            raise RuntimeError(f"Failed to clean up {len(failures)} path(s): {'; '.join(failures)}")

    @staticmethod
    def __remove(path: str) -> None:
        # islink first, so a symlink to a directory is unlinked rather
        # than handed to rmtree (which refuses it).
        if os.path.islink(path) or os.path.isfile(path):
            os.unlink(path)
        else:
            shutil.rmtree(path)


class DeleteRemoteProcess(AppOneShotProcess):
    def __init__(
        self,
        remote_address: str,
        remote_username: str,
        remote_password: str | None,
        remote_port: int,
        remote_path: str,
        file_name: str,
    ):
        super().__init__(name=self.__class__.__name__)
        self.__remote_path = remote_path
        self.__file_name = file_name
        self.__ssh = Sshcp(host=remote_address, port=remote_port, user=remote_username, password=remote_password)

    def run_once(self):
        self.__ssh.set_base_logger(self.logger)
        # Reject path traversal in filename (defense-in-depth)
        normalized = os.path.normpath(self.__file_name)
        if (
            not normalized
            or normalized == os.curdir
            or normalized == os.pardir
            or normalized.startswith(".." + os.sep)
            or os.path.isabs(normalized)
        ):
            self.logger.error(f"Path traversal blocked in remote delete: {self.__file_name}")
            raise RuntimeError(f"Failed to delete {self.__file_name}: invalid remote path")
        file_path = os.path.join(self.__remote_path, self.__file_name)
        self.logger.info(f"Deleting remote file: {self.__file_name}")
        if file_path.startswith("~"):
            escaped_path = escape_remote_path_double(file_path)
        else:
            escaped_path = escape_remote_path_single(file_path)
        out = self.__ssh.shell(f"rm -rf {escaped_path}")
        self.logger.debug(f"Remote delete output: {out.decode()}")
        self.logger.info(f"Successfully deleted remote file: {self.__file_name}")
