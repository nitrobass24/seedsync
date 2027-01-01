# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import os
import queue
import re
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum

from common import AppError

from .extract import Extract, ExtractError
from .extract_request import ExtractRequest


class ExtractDispatchError(AppError):
    pass


class ExtractListener(ABC):
    @abstractmethod
    def extract_completed(self, name: str, is_dir: bool, pair_id: str | None = None):
        pass

    @abstractmethod
    def extract_failed(self, name: str, is_dir: bool, pair_id: str | None = None):
        pass


@dataclass(frozen=True)
class ExtractStatus:
    """
    Represents the status of a single extraction request
    """

    class State(Enum):
        EXTRACTING = 0

    name: str
    is_dir: bool
    state: State
    pair_id: str | None = None


class ExtractDispatch:
    __WORKER_SLEEP_INTERVAL_IN_SECS = 0.5

    @dataclass
    class _Task:
        root_name: str
        root_is_dir: bool
        pair_id: str | None = None
        archive_paths: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

        def add_archive(self, archive_path: str, out_dir_path: str):
            self.archive_paths.append((archive_path, out_dir_path))

    def __init__(self):
        self.__task_queue: queue.Queue[ExtractDispatch._Task] = queue.Queue()
        self.__worker_thread: threading.Thread = threading.Thread(name="ExtractWorker", target=self.__worker)
        self.__worker_shutdown = threading.Event()

        self.__listeners: list[ExtractListener] = []
        self.__listeners_lock = threading.Lock()

        self.logger = logging.getLogger(self.__class__.__name__)

    def set_base_logger(self, base_logger: logging.Logger):
        self.logger = base_logger.getChild(self.__class__.__name__)

    def start(self):
        self.__worker_thread.start()

    def stop(self):
        self.__worker_shutdown.set()
        self.__worker_thread.join()

    def add_listener(self, listener: ExtractListener):
        self.__listeners_lock.acquire()
        self.__listeners.append(listener)
        self.__listeners_lock.release()

    def status(self) -> list[ExtractStatus]:
        with self.__task_queue.mutex:
            tasks = list(self.__task_queue.queue)
        statuses: list[ExtractStatus] = []
        for task in tasks:
            status = ExtractStatus(
                name=task.root_name, is_dir=task.root_is_dir, state=ExtractStatus.State.EXTRACTING, pair_id=task.pair_id
            )
            statuses.append(status)
        return statuses

    @staticmethod
    def __resolve_archive_path(relative_path: str, local_path: str, local_path_fallback: str | None = None):
        """
        Find an archive file, checking primary local_path then fallback.
        Returns (absolute_path, is_fallback) or (None, False).
        """
        primary = os.path.join(local_path, relative_path)
        if Extract.is_archive(primary):
            return primary, False
        if local_path_fallback:
            fallback = os.path.join(local_path_fallback, relative_path)
            if Extract.is_archive(fallback):
                return fallback, True
        return None, False

    def extract(self, req: ExtractRequest):
        model_file = req.model_file
        self.logger.debug(f"Received extract for {model_file.name}")

        with self.__task_queue.mutex:
            for task in self.__task_queue.queue:
                if task.root_name == model_file.name and task.pair_id == req.pair_id:
                    self.logger.info(f"Ignoring extract for {model_file.name}, already exists")
                    return

        # noinspection PyProtectedMember
        task = ExtractDispatch._Task(model_file.name, model_file.is_dir, req.pair_id)

        if model_file.is_dir:
            # For a directory, try and find all archives
            # Loop through all directories using BFS
            frontier = [model_file]
            while frontier:
                curr_file = frontier.pop(0)
                if curr_file.full_path in req.skip_paths:
                    continue
                if curr_file.is_dir:
                    frontier += curr_file.get_children()
                else:
                    if curr_file.local_size is not None and curr_file.local_size > 0:
                        archive_full_path, is_fallback = self.__resolve_archive_path(
                            curr_file.full_path, req.local_path, req.local_path_fallback
                        )
                        if archive_full_path:
                            fallback_out = req.out_dir_path_fallback or req.out_dir_path
                            base_out = fallback_out if is_fallback else req.out_dir_path
                            out_dir_path = os.path.join(base_out, os.path.dirname(curr_file.full_path))
                            task.add_archive(archive_path=archive_full_path, out_dir_path=out_dir_path)

            # Coalesce extractions
            ExtractDispatch.__coalesce_extractions(task)

            # Verify that there was at least one archive file
            if len(task.archive_paths) > 0:
                self.__task_queue.put(task)
            else:
                raise ExtractDispatchError(f"Directory does not contain any archives: {model_file.name}")
        else:
            # For a single file, it must exist locally and must be an archive
            if model_file.local_size in (None, 0):
                raise ExtractDispatchError(f"File does not exist locally: {model_file.name}")
            archive_full_path, is_fallback = self.__resolve_archive_path(
                model_file.name, req.local_path, req.local_path_fallback
            )
            if not archive_full_path:
                raise ExtractDispatchError(f"File is not an archive: {model_file.name}")
            base_out = (req.out_dir_path_fallback or req.out_dir_path) if is_fallback else req.out_dir_path
            task.add_archive(archive_path=archive_full_path, out_dir_path=base_out)
            self.__task_queue.put(task)

    def __worker(self):
        self.logger.debug("Started worker thread")

        while not self.__worker_shutdown.is_set():
            # Try to grab next task
            # Do another check for shutdown
            with self.__task_queue.mutex:
                has_tasks = len(self.__task_queue.queue) > 0
            while has_tasks and not self.__worker_shutdown.is_set():
                with self.__task_queue.mutex:
                    task = self.__task_queue.queue[0]

                # We have a task, extract archives one by one
                completed = True

                try:
                    for archive_path, out_dir_path in task.archive_paths:
                        if self.__worker_shutdown.is_set():
                            # exit early
                            self.logger.warning("Extraction failed, shutdown requested")
                            completed = False
                            break

                        self.logger.debug(f"Extracting {archive_path}")
                        try:
                            Extract.extract_archive(archive_path=archive_path, out_dir_path=out_dir_path)
                        except ExtractError:
                            # The item has failed, but its other archives can still be extracted
                            self.logger.exception("Caught an extraction error")
                            completed = False
                finally:
                    # pop the task
                    self.__task_queue.get(block=False)

                # Send notification to listeners
                self.__listeners_lock.acquire()
                for listener in self.__listeners:
                    if completed:
                        listener.extract_completed(task.root_name, task.root_is_dir, task.pair_id)
                    else:
                        listener.extract_failed(task.root_name, task.root_is_dir, task.pair_id)
                self.__listeners_lock.release()

                with self.__task_queue.mutex:
                    has_tasks = len(self.__task_queue.queue) > 0

            time.sleep(ExtractDispatch.__WORKER_SLEEP_INTERVAL_IN_SECS)

        self.logger.debug("Stopped worker thread")

    @staticmethod
    def __coalesce_extractions(task: _Task):
        """
        Remove duplicate extractions due to split files
        :param task:
        :return:
        """
        # In a set named x.part1.rar, x.part2.rar, ... 7z reads the other parts itself: keep only the lowest one
        part_name = re.compile(r"\.part(\d+)\.rar$", re.IGNORECASE)
        lowest_part: dict[str, int] = {}
        for archive_path, _ in task.archive_paths:
            if match := part_name.search(archive_path):
                rar_set, part = archive_path[: match.start()], int(match[1])
                lowest_part[rar_set] = min(part, lowest_part.get(rar_set, part))

        # Filter out any rxx files for a split rar
        filtered_paths: list[tuple[str, str]] = []
        for archive_path, out_path in task.archive_paths:
            match = part_name.search(archive_path)
            if match and int(match[1]) > lowest_part[archive_path[: match.start()]]:
                continue
            file_ext = os.path.splitext(os.path.basename(archive_path))[1]
            if not re.match(r"^\.r\d{2,}$", file_ext, re.IGNORECASE):
                filtered_paths.append((archive_path, out_path))
        task.archive_paths = filtered_paths
