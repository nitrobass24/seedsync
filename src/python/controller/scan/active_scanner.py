# Copyright 2017, Inderpreet Singh, All rights reserved.
from __future__ import annotations

import errno
import logging
import multiprocessing
import os
import queue
from typing import override

from system import SystemFile, SystemScanner, SystemScannerError

from .scanner_process import IScanner, ScannerError

# What a stat fails with when a path can be there but can't be examined
_UNREADABLE_ERRNOS = (errno.EACCES, errno.EPERM, errno.EIO, errno.ESTALE)


class ActiveScanner(IScanner):
    """
    Scanner implementation to scan the active files only
    A caller sets the names of the active files that need to be scanned.
    A multiprocessing.Queue is used to store the names because the set and scan
    methods are called by different processes.
    """

    def __init__(self, local_path: str, lftp_temp_suffix: str | None = None, initial_files: list[str] | None = None):
        """initial_files are scanned from the first scan on. Unlike set_active_files,
        which goes through a queue the first scan may read before it's delivered,
        they're set before the scanning process starts."""
        self.__local_path = local_path
        self.__lftp_temp_suffix = lftp_temp_suffix
        self.__scanner = SystemScanner(local_path)
        if lftp_temp_suffix:
            self.__scanner.set_lftp_temp_suffix(lftp_temp_suffix)
        self.__active_files_queue: multiprocessing.Queue[list[str]] = multiprocessing.Queue()
        self.__active_files: list[str] = list(initial_files or [])
        self.logger = logging.getLogger(self.__class__.__name__)

    @override
    def set_base_logger(self, base_logger: logging.Logger):
        self.logger = base_logger.getChild(self.__class__.__name__)

    def set_active_files(self, file_names: list[str]):
        """
        Set the list of active file names. Only these files will be scanned.
        :param file_names:
        :return:
        """
        self.__active_files_queue.put(file_names)

    def close(self):
        """Close multiprocessing resources."""
        self.__active_files_queue.close()
        self.__active_files_queue.join_thread()

    @override
    def scan(self) -> list[SystemFile]:
        # Grab the latest list of active files, if any
        try:
            while True:
                self.__active_files = self.__active_files_queue.get(block=False)
        except queue.Empty:
            pass

        # Do the scan
        # self.logger.debug("Scanning files: {}".format(str(self.__active_files)))
        result: list[SystemFile] = []
        for file_name in self.__active_files:
            try:
                result.append(self.__scanner.scan_single(file_name))
            except SystemScannerError as ex:
                error_str = str(ex)
                if "does not exist" in error_str:
                    self.__check_missing(file_name)
                    self.logger.debug(error_str)
                else:
                    self.logger.warning(f"Unexpected scan error for '{file_name}': {error_str}")
            except OSError as ex:
                # Recoverable, and never a partial result: what is left out could look
                # deleted, or hide behind an older copy that looks complete (#981)
                raise ScannerError(f"Can't scan '{file_name}': {ex}", recoverable=True) from ex
        return result

    def __check_missing(self, file_name: str):
        """Fail the scan if file_name only looks missing: SystemScanner's os.path.exists is
        also False for a path that can't be examined."""
        path = os.path.join(self.__local_path, file_name)
        for candidate in (path, path + (self.__lftp_temp_suffix or "")):
            try:
                os.stat(candidate)
            except OSError as ex:
                if ex.errno in _UNREADABLE_ERRNOS:
                    raise ScannerError(f"Can't scan '{file_name}': {ex}", recoverable=True) from ex
            except ValueError:
                pass  # not a name a file can have
