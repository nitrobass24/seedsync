# Copyright 2017, Inderpreet Singh, All rights reserved.

import fnmatch
import json
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, cast, override

from common import Constants, Context, Persist, PersistError, Serializable
from model import IModelListener, ModelFile

from .controller import Controller
from .persist_keys import persist_key


class AutoQueuePattern(Serializable):
    # Keys
    __KEY_PATTERN = "pattern"

    def __init__(self, pattern: str):
        self.__pattern = pattern

    @property
    def pattern(self) -> str:
        return self.__pattern

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, AutoQueuePattern):
            return NotImplemented
        return self.__pattern == other.__pattern

    def __hash__(self) -> int:
        return hash(self.__pattern)

    def to_str(self) -> str:
        dct: dict[str, str] = {}
        dct[AutoQueuePattern.__KEY_PATTERN] = self.__pattern
        return json.dumps(dct)

    @classmethod
    def from_str(cls, content: str) -> "AutoQueuePattern":
        dct: dict[str, str] = json.loads(content)
        return AutoQueuePattern(pattern=dct[AutoQueuePattern.__KEY_PATTERN])


# (filename, pair_id, matched_pattern)
_Candidate = tuple[str, str | None, AutoQueuePattern | None]


class IAutoQueuePersistListener(ABC):
    """Listener for receiving AutoQueuePersist events"""

    @abstractmethod
    def pattern_added(self, pattern: AutoQueuePattern):
        pass

    @abstractmethod
    def pattern_removed(self, pattern: AutoQueuePattern):
        pass


class AutoQueuePersist(Persist):
    """
    Persisting state for auto-queue
    """

    # Keys
    __KEY_PATTERNS = "patterns"

    def __init__(self):
        # Guards __patterns and __listeners. add/remove run on the web thread
        # while patterns/to_str are read on the controller thread, so the list
        # must be lock-guarded (mirrors common/path_pairs_config.py). RLock is
        # reentrant so from_str -> add_pattern does not self-deadlock.
        self.__lock = threading.RLock()
        self.__patterns: list[AutoQueuePattern] = []
        self.__listeners: list[IAutoQueuePersistListener] = []

    @property
    def patterns(self) -> set[AutoQueuePattern]:
        with self.__lock:
            return set(self.__patterns)

    def add_pattern(self, pattern: AutoQueuePattern):
        # Check values
        if not pattern.pattern.strip():
            raise ValueError("Cannot add blank pattern")

        with self.__lock:
            if pattern in self.__patterns:
                return
            self.__patterns.append(pattern)
            listeners = list(self.__listeners)
        # Notify outside the lock so the persist lock and any listener lock are
        # never held simultaneously.
        for listener in listeners:
            listener.pattern_added(pattern)

    def remove_pattern(self, pattern: AutoQueuePattern):
        with self.__lock:
            if pattern not in self.__patterns:
                return
            self.__patterns.remove(pattern)
            listeners = list(self.__listeners)
        # Notify outside the lock (see add_pattern).
        for listener in listeners:
            listener.pattern_removed(pattern)

    def add_listener(self, listener: IAutoQueuePersistListener):
        with self.__lock:
            self.__listeners.append(listener)

    @classmethod
    @override
    def from_str(cls: type["AutoQueuePersist"], content: str) -> "AutoQueuePersist":
        persist = cls()
        try:
            dct: Any = json.loads(content)
            if not isinstance(dct, dict):
                raise PersistError("Expected JSON object in AutoQueuePersist")
            pattern_list = cast(dict[str, Any], dct)[AutoQueuePersist.__KEY_PATTERNS]
        except (json.decoder.JSONDecodeError, KeyError) as e:
            raise PersistError(f"Error parsing AutoQueuePersist - {type(e).__name__}: {e!s}") from e
        if not isinstance(pattern_list, list):
            raise PersistError(f"Expected '{AutoQueuePersist.__KEY_PATTERNS}' to be a list")
        for i, pattern in enumerate(cast(list[Any], pattern_list), start=1):
            try:
                persist.add_pattern(AutoQueuePattern.from_str(pattern))
            except (AttributeError, KeyError, TypeError, ValueError):
                raise PersistError(f"Malformed auto-queue pattern: entry {i}") from None
        return persist

    @override
    def to_str(self) -> str:
        dct: dict[str, list[str]] = {}
        with self.__lock:
            dct[AutoQueuePersist.__KEY_PATTERNS] = [p.to_str() for p in self.__patterns]
        return json.dumps(dct, indent=Constants.JSON_PRETTY_PRINT_INDENT)


class AutoQueueModelListener(IModelListener):
    """Keeps track of added and modified files"""

    def __init__(self):
        self.new_files: list[ModelFile] = []
        self.modified_files: list[tuple[ModelFile, ModelFile]] = []

    @override
    def file_added(self, file: ModelFile):
        self.new_files.append(file)

    @override
    def file_updated(self, old_file: ModelFile, new_file: ModelFile):
        self.modified_files.append((old_file, new_file))

    @override
    def file_removed(self, file: ModelFile):
        pass


class AutoQueuePersistListener(IAutoQueuePersistListener):
    """Keeps track of newly added patterns.

    pattern_added/pattern_removed run on the web thread while the controller
    thread drains (drain_new_patterns) the set. The lock keeps the
    controller-thread read from racing a web-thread mutation, which would
    otherwise raise 'RuntimeError: Set changed size during iteration'.
    """

    def __init__(self):
        self.__lock = threading.RLock()
        self.new_patterns: set[AutoQueuePattern] = set()

    @override
    def pattern_added(self, pattern: AutoQueuePattern):
        with self.__lock:
            self.new_patterns.add(pattern)

    @override
    def pattern_removed(self, pattern: AutoQueuePattern):
        with self.__lock:
            self.new_patterns.discard(pattern)

    def drain_new_patterns(self) -> set[AutoQueuePattern]:
        """Atomically return a copy of new_patterns and clear it in one locked
        step.

        Draining (snapshot + clear together) closes a race that a separate
        snapshot-then-clear leaves open: a pattern added by a concurrent
        pattern_added() between the snapshot and the clear would be wiped
        without ever being processed. With an atomic drain, such a pattern
        simply stays in the set for the next cycle.
        """
        with self.__lock:
            drained = set(self.new_patterns)
            self.new_patterns.clear()
            return drained


class AutoQueue:
    """
    Implements auto-queue functionality by sending commands to controller
    as matching files are discovered.
    AutoQueue runs on the Controller thread, but pattern add/remove happens on
    the web handler thread; shared state in AutoQueuePersist and
    AutoQueuePersistListener is therefore lock-guarded.
    """

    def __init__(self, context: Context, persist: AutoQueuePersist, controller: Controller):
        self.logger = context.logger.getChild("AutoQueue")
        self.__persist = persist
        self.__controller = controller
        self.__model_listener = AutoQueueModelListener()
        self.__persist_listener = AutoQueuePersistListener()
        self.__patterns_only = context.config.autoqueue.patterns_only
        self.__auto_extract_enabled = context.config.autoqueue.auto_extract
        self.__auto_delete_remote_enabled = context.config.autoqueue.auto_delete_remote
        # Read live, not copied: ModelUpdater does too, and these settings apply without a restart
        self.__validate_config = context.config.validate

        # Build per-pair auto_queue lookup.
        # When path pairs are active, per-pair auto_queue overrides the global setting.
        path_pairs_config = getattr(context, "path_pairs_config", None)
        enabled_pairs = [p for p in path_pairs_config.pairs if p.enabled] if path_pairs_config else []
        if enabled_pairs:
            self.__pair_auto_queue: dict[str, bool] = {p.id: p.auto_queue for p in enabled_pairs}
            self.__enabled = any(p.auto_queue for p in enabled_pairs)
        else:
            self.__pair_auto_queue = {}
            self.__enabled = context.config.autoqueue.enabled

        # Register listeners if ANY auto feature is active (auto-queue, auto-extract,
        # or auto-delete-remote). Previously, all features were gated behind __enabled,
        # meaning auto_delete_remote wouldn't fire when auto-queue was disabled.
        any_auto_feature = self.__enabled or self.__auto_extract_enabled or self.__auto_delete_remote_enabled
        if any_auto_feature:
            persist.add_listener(self.__persist_listener)

            initial_model_files = self.__controller.get_model_files_and_add_listener(self.__model_listener)
            # pass the initial model files through to our listener
            for file in initial_model_files:
                self.__model_listener.file_added(file)

            # Print the initial persist state
            self.logger.debug("Auto-Queue Patterns:")
            for pattern in self.__persist.patterns:
                self.logger.debug(f"    {pattern.pattern}")

    def process(self):
        """
        Advance the auto queue state
        :return:
        """
        # Skip entirely if no auto features are active
        any_auto_feature = self.__enabled or self.__auto_extract_enabled or self.__auto_delete_remote_enabled
        if not any_auto_feature:
            return

        # Drain the newly-added patterns once for this whole cycle. Draining
        # (snapshot + clear atomically) instead of snapshotting per-gather and
        # clearing separately at the end ensures a pattern added concurrently
        # mid-cycle is retained for the next cycle rather than cleared unprocessed.
        new_patterns = self.__persist_listener.drain_new_patterns()

        files_to_queue = self.__gather_queue_candidates(new_patterns) if self.__enabled else []
        files_to_extract = self.__gather_extract_candidates(new_patterns) if self.__auto_extract_enabled else []
        files_to_delete_remote = (
            self.__gather_delete_remote_candidates(new_patterns) if self.__auto_delete_remote_enabled else []
        )

        # Send commands (order matters: queue, extract, then delete remote)
        self.__send_commands(files_to_queue, Controller.Command.Action.QUEUE, "Auto queueing", recheck=self.__can_queue)
        self.__send_commands(files_to_extract, Controller.Command.Action.EXTRACT, "Auto extracting")
        self.__send_commands(
            files_to_delete_remote,
            Controller.Command.Action.DELETE_REMOTE,
            "Auto deleting remote",
            recheck=self.__can_delete_remote,
        )

        # Clear the processed files (new patterns were already drained above)
        self.__model_listener.new_files.clear()
        self.__model_listener.modified_files.clear()

    def __gather_queue_candidates(self, new_patterns: set[AutoQueuePattern]) -> list[_Candidate]:
        candidates: list[ModelFile] = list(self.__model_listener.new_files)
        for old_file, new_file in self.__model_listener.modified_files:
            if old_file.remote_size != new_file.remote_size:
                candidates.append(new_file)
        return self.__filter_candidates(
            candidates=candidates,
            accept=self.__can_queue,
            new_patterns=new_patterns,
        )

    def __can_queue(self, file: ModelFile) -> bool:
        """Checked again when the queue runs: it may be held until a local scan shows the
        file is complete (#916)."""
        return (
            file.remote_size is not None
            and file.state == ModelFile.State.DEFAULT
            and self._is_auto_queue_enabled_for_file(file)
        )

    def __gather_extract_candidates(self, new_patterns: set[AutoQueuePattern]) -> list[_Candidate]:
        candidates: list[ModelFile] = list(self.__model_listener.new_files)
        # Candidate modified files that just became DOWNLOADED
        # But not files that went EXTRACTING -> DOWNLOADED (failed extraction)
        for old_file, new_file in self.__model_listener.modified_files:
            if (
                old_file.state != ModelFile.State.DOWNLOADED
                and old_file.state != ModelFile.State.EXTRACTING
                and new_file.state == ModelFile.State.DOWNLOADED
            ):
                candidates.append(new_file)
        return self.__filter_candidates(
            candidates=candidates,
            accept=lambda f: (
                f.state == ModelFile.State.DOWNLOADED
                and f.local_size is not None
                and f.local_size > 0
                and f.is_extractable
            ),
            new_patterns=new_patterns,
        )

    def __gather_delete_remote_candidates(self, new_patterns: set[AutoQueuePattern]) -> list[_Candidate]:
        candidates: list[ModelFile] = list(self.__model_listener.new_files)
        for old_file, new_file in self.__model_listener.modified_files:
            done = old_file.state != new_file.state and new_file.state in (
                ModelFile.State.DOWNLOADED,
                ModelFile.State.EXTRACTED,
                ModelFile.State.VALIDATED,
            )
            # A local scan caught up with a finished download of a smaller version. Not when only
            # the remote changed, even at the same total: that version may never have been downloaded
            hold_ended = (
                old_file.local_size != new_file.local_size
                and old_file.remote_size == new_file.remote_size
                and self.__has_file_larger_than_remote(old_file)
                and not self.__has_file_larger_than_remote(new_file)
            )
            if done or hold_ended:
                candidates.append(new_file)
        return self.__filter_candidates(
            candidates=candidates,
            accept=self.__can_delete_remote,
            new_patterns=new_patterns,
        )

    def __is_auto_validate_enabled(self) -> bool:
        return bool(self.__validate_config.enabled and self.__validate_config.auto_validate)

    def __can_delete_remote(self, file: ModelFile) -> bool:
        """True if nothing that runs after the download still needs the remote copy.
        Checked again when the delete runs."""
        # Validation compares against the remote copy (#881)
        if file.remote_size is None:
            return False
        if persist_key(file.pair_id, file.name) in self.__controller.pending_validation_keys:
            return False
        if file.state != ModelFile.State.VALIDATED:
            if self.__is_auto_validate_enabled():
                return False
            if file.state != ModelFile.State.EXTRACTED and (
                file.state != ModelFile.State.DOWNLOADED or (self.__auto_extract_enabled and file.is_extractable)
            ):
                return False
        # The remote copy may be a newer version that was never downloaded, also for a
        # Validated file: its pass can be the previous version's (#911)
        if self.__has_file_larger_than_remote(file):
            self.logger.info(f"Not auto deleting remote '{file.name}': a local file is larger than its remote copy")
            return False
        return True

    @staticmethod
    def __has_file_larger_than_remote(file: ModelFile) -> bool:
        """Checks each file: a folder's own size also counts local-only files, such as extracted
        ones. An extracted file that replaced a downloaded one of the same name does count."""
        if file.is_dir:
            return any(AutoQueue.__has_file_larger_than_remote(child) for child in file.iter_children())
        return file.local_size is not None and file.remote_size is not None and file.local_size > file.remote_size

    def __send_commands(
        self,
        files: list[_Candidate],
        action: Controller.Command.Action,
        log_prefix: str,
        recheck: Callable[[ModelFile], bool] | None = None,
    ) -> None:
        for filename, pair_id, pattern in files:
            self.logger.info(f"{log_prefix} '{filename}'" + (f" for pattern '{pattern.pattern}'" if pattern else ""))
            command = Controller.Command(action, filename, pair_id=pair_id, auto=True, recheck=recheck)
            self.__controller.queue_command(command)

    def _is_auto_queue_enabled_for_file(self, file: ModelFile) -> bool:
        """Check if auto-queue is enabled for a specific file based on its pair_id.

        When per-pair overrides are active (__pair_auto_queue is non-empty),
        files with a None pair_id are treated as not auto-queued (the dict
        lookup returns False for None keys). This is intentional: files
        without a pair_id don't belong to any enabled pair.

        When no path pairs are active, returns True unconditionally — the
        caller (process()) already gates on the global __enabled flag.
        """
        if self.__pair_auto_queue:
            if file.pair_id is None:
                return False
            return self.__pair_auto_queue.get(file.pair_id, False)
        return True

    def __filter_candidates(
        self,
        candidates: list[ModelFile],
        accept: Callable[[ModelFile], bool],
        new_patterns: set[AutoQueuePattern],
    ) -> list[_Candidate]:
        """
        Given a list of candidate files, filter out those that match the accept criteria
        Also takes into consideration new patterns that were added
        The accept criteria is applied to candidates AND all existing files in case of
        new patterns
        :param candidates:
        :param accept:
        :param new_patterns: patterns added since the last cycle (drained once by
            the caller), matched retroactively against all existing model files
        :return: list of (filename, pair_id, pattern) tuples
        """
        # Files accepted and matched, (name, pair_id) -> pattern map
        # Composite key prevents a file from being accepted twice
        files_matched: dict[tuple[str, str | None], AutoQueuePattern | None] = {}

        # Step 1: run candidates through all the patterns if they are enabled
        #         otherwise accept all files
        # Match before accept: accepting a remote delete can log a refusal
        for file in candidates:
            pattern = None
            if self.__patterns_only:
                pattern = next((p for p in self.__persist.patterns if self.__match(p, file)), None)
                if pattern is None:
                    continue
            if accept(file):
                files_matched[(file.name, file.pair_id)] = pattern

        # Step 2: run new patterns (drained once by process() for this cycle)
        # through all the files
        if new_patterns:
            model_files = self.__controller.get_model_files()
            for new_pattern in new_patterns:
                for file in model_files:
                    if self.__match(new_pattern, file) and accept(file):
                        files_matched[(file.name, file.pair_id)] = new_pattern

        return [(name, pair_id, pattern) for (name, pair_id), pattern in files_matched.items()]

    @staticmethod
    def __match(pattern: AutoQueuePattern, file: ModelFile) -> bool:
        """
        Returns true is file matches the pattern
        :param pattern:
        :param file:
        :return:
        """
        # make the search case insensitive
        pattern_str = pattern.pattern.lower()
        filename = file.name.lower()
        # 1. pattern match
        # 2. wildcard match
        return pattern_str in filename or fnmatch.fnmatch(filename, pattern_str)
