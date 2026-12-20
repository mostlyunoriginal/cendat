"""Time, as the engine sees it. Internal to engines (and to tests that
drive one).

Everything in the engine that reads the time or waits goes through a
:class:`Clock`, so tests can substitute one that never sleeps. A wait is
always cancellable: :meth:`Clock.sleep` returns early, and says so, when its
cancel token is cancelled.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional


class Clock:
    """The real clock: monotonic seconds for durations, UTC for timestamps."""

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float, cancel: Optional[Any] = None) -> bool:
        """Wait ``seconds``, or until ``cancel`` is cancelled. Returns True when
        the wait ended because of the cancel token."""
        if seconds <= 0:
            return bool(cancel is not None and cancel.cancelled)
        if cancel is None:
            time.sleep(seconds)
            return False
        return cancel.wait(seconds)


class VirtualClock(Clock):
    """A clock that advances only when told to, or when something sleeps on
    it: :meth:`sleep` returns at once after moving the time forward. Safe to
    use from several threads."""

    def __init__(self, start: float = 0.0, *, epoch: Optional[datetime] = None) -> None:
        self._lock = threading.Lock()
        self._now = float(start)
        self._epoch = epoch or datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.slept: list = []

    def monotonic(self) -> float:
        with self._lock:
            return self._now

    def now(self) -> datetime:
        from datetime import timedelta

        with self._lock:
            return self._epoch + timedelta(seconds=self._now)

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += float(seconds)

    def sleep(self, seconds: float, cancel: Optional[Any] = None) -> bool:
        if cancel is not None and cancel.cancelled:
            return True
        with self._lock:
            self.slept.append(float(seconds))
            self._now += max(0.0, float(seconds))
        return bool(cancel is not None and cancel.cancelled)
