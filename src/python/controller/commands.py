# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Command types shared between Controller and CommandPipeline.

Extracted from controller.py to break the bidirectional Controller <->
CommandPipeline coupling. Both modules import these symbols directly from
here; Controller additionally re-exports them as class attributes so that
existing `Controller.Command`, `Controller.CommandProcessWrapper`, and
`Controller.MAX_CONCURRENT_COMMAND_PROCESSES` references keep resolving to
the same objects (identity preserved).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from enum import Enum

from common import AppOneShotProcess
from model import ModelFile

from .pair_context import PairContext


class Command:
    """
    Class by which clients of Controller can request Actions to be executed
    Supports callbacks by which clients can be notified of action success/failure
    Note: callbacks will be executed in Controller thread, so any heavy computation
          should be moved out of the callback
    """

    class Action(Enum):
        QUEUE = 0
        STOP = 1
        EXTRACT = 2
        DELETE_LOCAL = 3
        DELETE_REMOTE = 4
        VALIDATE = 5
        CLEANUP_LOCAL = 6

    class ICallback(ABC):
        """Command callback interface"""

        @abstractmethod
        def on_success(self):
            """Called on successful completion of action"""
            pass

        @abstractmethod
        def on_failure(self, error: str):
            """Called on action failure"""
            pass

    def __init__(
        self,
        action: Action,
        filename: str,
        pair_id: str | None = None,
        auto: bool = False,
        recheck: Callable[[ModelFile], bool] | None = None,
    ):
        self.action = action
        self.filename = filename
        self.pair_id = pair_id
        # Sent by AutoQueue: nobody waits for the answer, and it isn't sent again
        self.auto = auto
        # Must still hold for the file when the command runs, which can be cycles later
        self.recheck = recheck
        # How often lftp failed on it, not counting when it wasn't sent because an earlier
        # command was still unanswered
        self.lftp_errors = 0
        # Its process could not be started: how long it waits, and until when (time.monotonic)
        self.retry_delay = 0
        self.not_before = 0.0
        self.callbacks: list[Command.ICallback] = []

    def add_callback(self, callback: ICallback):
        self.callbacks.append(callback)


class CommandProcessWrapper:
    """
    Wraps any one-shot command processes launched by the controller

    ``deletes_local_of`` is the pair whose local copy of ``filename`` the process
    deletes from, None when it deletes nothing locally. ``deletes_all`` tells a
    Delete Local, which removes all of ``filename``, from a Cleanup Local.
    """

    def __init__(
        self,
        process: AppOneShotProcess,
        post_callback: Callable[[], None],
        filename: str,
        deletes_local_of: PairContext | None = None,
        deletes_all: bool = False,
    ):
        self.process = process
        self.post_callback = post_callback
        self.filename = filename
        self.deletes_local_of = deletes_local_of
        self.deletes_all = deletes_all


MAX_CONCURRENT_COMMAND_PROCESSES = 8
