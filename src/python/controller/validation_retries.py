# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Which roots are owed an auto-validation, and when each may be requested next."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass


@dataclass
class _Owed:
    failures: int = 0
    not_before: float = 0.0
    worker_died: bool = False
    seen_downloaded: bool = False


class ValidationRetries:
    """Spaces out the retries of validations that ended in an error.

    There is no cap on the number of tries: a seedbox reboot fails every waiting
    root within seconds, and a cap would strand them all. In memory only, so a
    restart starts over. Keyed by persist key.
    """

    FIRST_DELAY_IN_SECS = 60
    MAX_DELAY_IN_SECS = 30 * 60

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._owed: dict[str, _Owed] = {}
        self._queued: set[str] = set()

    def is_due(self, key: str, *, downloaded: bool) -> bool:
        """True if the root may be requested now.

        A Downloaded root becomes owed here. One that is already Extracted counts
        only if it was owed before: files extracted in an earlier session are left alone.
        """
        if downloaded:
            self._owed.setdefault(key, _Owed()).seen_downloaded = True
        owed = self._owed.get(key)
        return owed is not None and self._clock() >= owed.not_before

    def is_owed(self, key: str) -> bool:
        return key in self._owed

    def has_waited(self, key: str) -> bool:
        """True for an owed root that was Downloaded while waiting, not queued since."""
        return key in self._owed and self._owed[key].seen_downloaded

    def not_before(self, key: str) -> float:
        """When an owed root is due; 0 if it was never tried."""
        return self._owed[key].not_before

    def queued(self, key: str) -> None:
        """The root, or something in it, is being downloaded."""
        self._queued.add(key)
        self.reset(key)

    def was_queued(self, key: str) -> bool:
        """True for a root downloaded in this session and not checked since."""
        return key in self._queued

    def failed(self, key: str) -> None:
        """The check ended in an error: wait, twice as long each time."""
        owed = self._owed.setdefault(key, _Owed())
        delay = min(self.FIRST_DELAY_IN_SECS * 2**owed.failures, self.MAX_DELAY_IN_SECS)
        owed.failures += 1
        owed.not_before = self._clock() + delay

    def worker_died(self, key: str) -> None:
        """The request was lost, not failed: due at once. A second loss waits like an
        error, so a file that kills the worker can't restart it every cycle."""
        owed = self._owed.setdefault(key, _Owed())
        if owed.worker_died:
            self.failed(key)
        owed.worker_died = True

    def reset(self, key: str) -> None:
        """The user acted on the root: forget its past errors. It stays owed."""
        if key in self._owed:
            self._owed[key] = _Owed()

    def settled(self, key: str) -> None:
        """The check passed or found a mismatch: nothing is owed."""
        self._owed.pop(key, None)
        self._queued.discard(key)

    def unsettled(self, key: str) -> None:
        """The pass no longer counts: owed again, also if Extracted by now."""
        self._owed.setdefault(key, _Owed())
