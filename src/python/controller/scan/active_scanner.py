# Copyright 2017, Inderpreet Singh, All rights reserved.
from __future__ import annotations

import logging
import multiprocessing
import os
import queue
from pathlib import PurePath
from typing import override

from common import Localization
from model import is_nested_name
from system import SystemFile, SystemScanner, SystemScannerError

from .scanner_process import IScanner, ScannerError


class ActiveScanner(IScanner):
    """
    Scanner implementation to scan the active files only
    A caller sets the names of the active files that need to be scanned.
    A multiprocessing.Queue is used to store the names because the set and scan
    methods are called by different processes.

    What can't be read is listed as the last scan had it. Left out, its download could
    look deleted, or hide behind an older copy in local_path that looks complete (#981).
    A folder that was never read is listed as empty, so what the remote has in it still
    counts as missing.
    """

    def __init__(self, local_path: str, lftp_temp_suffix: str | None = None, initial_files: list[str] | None = None):
        """initial_files are scanned from the first scan on. Unlike set_active_files,
        which goes through a queue the first scan may read before it's delivered,
        they're set before the scanning process starts."""
        self.__local_path = local_path
        self.__scanner = SystemScanner(local_path, on_unreadable=self._last_children)
        if lftp_temp_suffix:
            self.__scanner.set_lftp_temp_suffix(lftp_temp_suffix)
        self.__active_files_queue: multiprocessing.Queue[list[str]] = multiprocessing.Queue()
        self.__active_files: list[str] = list(initial_files or [])
        self.__last_result: dict[str, SystemFile] = {}
        self.__scanning = ""  # the active file being scanned
        self.__unreadable: dict[str, OSError] = {}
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
        result: dict[str, SystemFile] = {}
        already_warned = self.__unreadable.keys()
        self.__unreadable = {}
        for file_name in self.__active_files:
            self.__scanning = file_name
            try:
                result[file_name] = self.__scanner.scan_single(file_name)
            except SystemScannerError as ex:
                error_str = str(ex)
                if "does not exist" in error_str:
                    self.logger.debug(error_str)
                else:
                    self.logger.warning(f"Unexpected scan error for '{file_name}': {error_str}")
            except OSError as ex:
                # Not even its type is known
                self.__unreadable[file_name] = ex
                if file_name in self.__last_result:
                    result[file_name] = self.__last_result[file_name]
            if file_name in self.__unreadable and file_name not in already_warned:
                self.logger.warning(
                    f"Can't read all of '{file_name}', using what the last scan found: {self.__unreadable[file_name]}"
                )
        # A nested one left out keeps waiting in staging, but a top-level one would look deleted
        if any(name not in result and not is_nested_name(name) for name in self.__unreadable):
            raise ScannerError(Localization.Error.LOCAL_SERVER_SCAN, recoverable=True)
        self.__last_result = result
        return list(result.values())

    def _last_children(self, path: str, error: OSError) -> list[SystemFile]:
        """What the last scan found in a folder of the file being scanned."""
        self.__unreadable.setdefault(self.__scanning, error)
        folder = self.__last_result.get(self.__scanning)
        for part in PurePath(path).relative_to(os.path.join(self.__local_path, self.__scanning)).parts:
            # Listed under the name SystemScanner gives it
            name = part.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
            folder = next((child for child in folder.children if child.name == name), None) if folder else None
        return list(folder.children) if folder else []
