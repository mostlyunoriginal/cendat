"""Delivering a run's events to its callback.

One :class:`EventDispatcher` per run, with one delivery thread that calls the
callback in order, never concurrently, and never from the thread that
produced the event. Producers call :meth:`EventDispatcher.emit`, which never
blocks on the callback: the queue is bounded, and what happens when it is
full depends on how each event class is delivered (its ``delivery``):

* ``"always"``: always queued. These events are few per run by design.
* ``"droppable"``: queued while the queue holds fewer than ``capacity``
  events; otherwise dropped and counted.
* ``"coalesced"``: only the latest of its class waits in the queue; a newer
  one replaces it in place. ``Progress`` is also paced to at most one
  delivery per ``progress_interval`` seconds, except that the latest is
  always delivered before ``RunFinished``. A coalesced event is never lost
  for want of room, so the last ``Progress`` delivered is exact.
* ``"capped"``: the first ``notice_cap`` are queued; the rest are counted.

Before the next event is delivered after any were dropped or counted, an
``EventsDropped`` event says how many. ``seq`` is assigned at delivery, so the
callback sees 1, 2, 3 ... without gaps.

``RunFinished`` is the last event delivered: anything emitted after it is
ignored, and the delivery thread ends once it has delivered it. A callback
that raises is logged (the first time with its traceback) and, after
``failure_limit`` failures, switched off for the run. No lock is held while
the callback runs.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from cendat.contracts import Event, EventsDropped, Progress, RunFinished

logger = logging.getLogger("cendat.engine")

CAPACITY = 10_000
NOTICE_CAP = 100
FAILURE_LIMIT = 10
PROGRESS_INTERVAL = 0.1


class EventDispatcher:
    """Queues a run's events and delivers them on one thread of its own."""

    def __init__(
        self,
        run_id: str,
        callback: Optional[Callable[[Event], None]],
        *,
        capacity: int = CAPACITY,
        notice_cap: int = NOTICE_CAP,
        failure_limit: int = FAILURE_LIMIT,
        progress_interval: float = PROGRESS_INTERVAL,
        pace_clock: Callable[[], float] = time.monotonic,
        name: Optional[str] = None,
    ) -> None:
        self.run_id = run_id
        self._callback = callback
        self._capacity = capacity
        self._notice_cap = notice_cap
        self._failure_limit = failure_limit
        self._interval = progress_interval
        self._pace = pace_clock
        self._cond = threading.Condition(threading.Lock())
        self._queue: deque = deque()
        self._latest: dict = {}  # coalesced class -> latest event waiting
        self._dropped = 0
        self._notices = 0
        self._finishing = False  # RunFinished (or close) has been queued
        self._closed = False  # nothing more will be queued
        self._seq = 0
        self._failures = 0
        self._disabled = callback is None
        self._next_progress = 0.0
        # Counters, readable at any time (approximate while the run goes on).
        self.emitted = 0
        self.delivered = 0
        self.dropped_total = 0
        self._thread: Optional[threading.Thread] = None
        if callback is not None:
            self._thread = threading.Thread(
                target=self._deliver_loop, name=name or f"cendat-events-{run_id}", daemon=True
            )
            self._thread.start()

    # -- producer side -----------------------------------------------------

    def emit(self, event: Event) -> None:
        """Queue ``event``. Never blocks on the callback."""
        if not isinstance(event, Event):
            raise TypeError("emit takes an Event")
        with self._cond:
            if self._closed:
                return
            self.emitted += 1
            if self._disabled:
                if isinstance(event, RunFinished):
                    self._closed = True
                return
            delivery = event.delivery
            if isinstance(event, RunFinished):
                self._queue.append(event)
                self._closed = self._finishing = True
            elif delivery == "always":
                self._queue.append(event)
            elif delivery == "coalesced":
                cls = type(event)
                if cls not in self._latest:
                    self._queue.append(cls)
                self._latest[cls] = event
            elif delivery == "capped":
                if self._notices < self._notice_cap:
                    self._notices += 1
                    self._queue.append(event)
                else:
                    self._dropped += 1
                    self.dropped_total += 1
            else:  # droppable
                if len(self._queue) < self._capacity:
                    self._queue.append(event)
                else:
                    self._dropped += 1
                    self.dropped_total += 1
            self._cond.notify()

    def close(self) -> None:
        """Queue nothing more; deliver what is queued, then end the thread.
        Used for event streams that do not end with ``RunFinished``."""
        with self._cond:
            self._closed = self._finishing = True
            self._cond.notify()

    def join(self, timeout: Optional[float] = None) -> bool:
        """Wait for the delivery thread to end. Returns whether it has."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()

    @property
    def thread(self) -> Optional[threading.Thread]:
        """The delivery thread, or None without a callback."""
        return self._thread

    @property
    def active(self) -> bool:
        """Whether the callback is still being called."""
        return not self._disabled

    @property
    def failures(self) -> int:
        return self._failures

    # -- delivery side -----------------------------------------------------

    def _next(self) -> Any:
        """The next event to deliver, or None when the stream has ended.
        Called with the lock held."""
        while True:
            if self._disabled:
                return None
            if self._queue:
                head = self._queue[0]
                if isinstance(head, type):
                    if head is Progress and not self._finishing:
                        wait = self._next_progress - self._pace()
                        if wait > 0:
                            self._cond.wait(wait)
                            continue
                    self._queue.popleft()
                    event = self._latest.pop(head)
                    if head is Progress:
                        self._next_progress = self._pace() + self._interval
                else:
                    self._queue.popleft()
                    event = head
                return event
            if self._closed:
                return None
            self._cond.wait()

    def _stamp(self, event: Event) -> Event:
        self._seq += 1
        return dataclasses.replace(event, seq=self._seq)

    def _deliver_loop(self) -> None:
        while True:
            with self._cond:
                event = self._next()
                if event is None:
                    self._disabled = True
                    self._closed = True
                    return
                batch = []
                if self._dropped:
                    batch.append(
                        self._stamp(EventsDropped(run_id=self.run_id, seq=1, at=event.at, count=self._dropped))
                    )
                    self._dropped = 0
                batch.append(self._stamp(event))
            last = False
            for item in batch:
                last = isinstance(item, RunFinished)
                if not self._call(item):
                    break
            if last:
                with self._cond:
                    self._disabled = True
                return

    def _call(self, event: Event) -> bool:
        """Call the callback outside any lock. Returns False once it has been
        switched off."""
        try:
            self._callback(event)
            self.delivered += 1
            return True
        except Exception:  # noqa: BLE001 - a callback can never break a run
            self._failures += 1
            if self._failures == 1:
                logger.exception("cendat: the event callback of run %s raised; the run goes on", self.run_id)
            if self._failures >= self._failure_limit:
                logger.warning(
                    "cendat: the event callback of run %s raised %d times and is switched off",
                    self.run_id,
                    self._failures,
                )
                with self._cond:
                    self._disabled = True
                    self._queue.clear()
                    self._latest.clear()
                return False
            return True
