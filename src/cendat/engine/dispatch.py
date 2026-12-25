"""Delivering a run's events to its callback. Internal to engines: front
ends receive events through ``on_event`` and never use this module.

One :class:`EventDispatcher` per run, with one delivery thread that calls the
callback in order, never concurrently, and never from the thread that
produced the event. Producers call :meth:`EventDispatcher.emit`, which never
blocks on the callback. What happens to an event depends on how its class
is delivered (its ``delivery``):

* ``"always"``: always queued. These events are few per run by design.
* ``"droppable"``: queued while fewer than ``capacity`` events are waiting;
  otherwise dropped and counted.
* ``"coalesced"``: at most one event of the class waits (for
  ``ThrottleChanged``, one of each host). A newer one
  replaces it, and takes the place in the order of its own emission (the
  end of the queue): a coalesced event is always delivered after every event
  emitted before it, with the latest content. ``Progress`` is also paced to
  at most one delivery per ``progress_interval`` seconds: one that is not
  due yet is set aside while later events are delivered past it, then
  delivered as soon as it is due, once nothing else is waiting, or before
  ``RunFinished``, whichever comes first. A coalesced event is never lost for
  want of room, so the last ``Progress`` delivered is exact.
* ``"capped"``: the first ``notice_cap`` are queued; the rest are counted.

**What ``capacity`` bounds.** Only droppable events: one is queued only
while fewer than ``capacity`` events are waiting. Events delivered always,
the one waiting event of each coalesced class (and host) and the capped notices are
queued regardless, so at most ``capacity`` + ``notice_cap`` + (one per
coalesced class and host) + (the always-delivered events of the run, which an engine
keeps few) events wait at once.

**Order and time.** Events are delivered in the order they were queued,
except as stated above for coalesced and paced events. Dropped and counted
events are reported as :mod:`cendat.contracts.events` states under
**Dropped events**: an ``EventsDropped`` event says how many, delivered
just before the next event after any were dropped, but never before the
first event of the run (``RunStarted``): a count that is pending then waits
for the next delivery after it, and so always comes before ``RunFinished``.
``RunStarted`` and ``RunFinished`` are delivered always, never dropped or
coalesced.
``seq`` is assigned at delivery, so the callback sees 1, 2, 3 ... without
gaps; ``at`` never decreases across delivered events (an event whose own
``at`` is earlier than one already delivered is delivered with the later
time).

**The end.** ``RunFinished`` is the last event delivered: anything emitted
after it is ignored, and the delivery thread ends once it has delivered it.
A callback that raises anything, ``BaseException`` included, is logged (the
first time with its traceback, redacted against the credentials in use)
and, after ``failure_limit`` failures, switched off for the run; a failure
inside logging itself is ignored. Whatever happens, the delivery thread ends
with :attr:`stopped` set and :attr:`stop_reason` saying why, so a caller can
tell that delivery has stopped. No lock is held while the callback runs.

**Redaction.** Every event passes through ``redact`` when it is emitted,
before it is queued: every text field, at any depth (an issue's message,
value, path, product and level; a plan's warnings; a run's issues), by
:func:`cendat.engine.credential.redact_record`. A run id that holds a key
is refused when the dispatcher is made, so every event can be rebuilt once
redacted.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
import time
import traceback
from collections import deque
from typing import Any, Callable, Optional

from cendat.contracts import Event, EventsDropped, PlanReady, Progress, RunFinished, ThrottleChanged

from . import credential as _credential

logger = logging.getLogger("cendat.engine")

CAPACITY = 10_000
NOTICE_CAP = 100
FAILURE_LIMIT = 10
PROGRESS_INTERVAL = 0.1
#: Superseded coalesced slots are swept out of the queue once there are this
#: many and more of them than live entries.
_SWEEP = 64

#: Why delivery stopped.
STOP_REASONS = ("finished", "closed", "switched_off", "error", "no_callback")


def _identity(text: Any) -> Any:
    return text


#: The exit hook has run.
_EXITED: Any = object()


def _quietly(fn: Callable[[], None]) -> None:
    try:
        fn()
    except BaseException:  # noqa: BLE001 - a stop callback never breaks delivery
        pass


class _Slot:
    """The place of a coalesced event in the queue: of the latest with its
    ``key``, its class (and host)."""

    __slots__ = ("cls", "key", "live")

    def __init__(self, cls: type, key: Any) -> None:
        self.cls = cls
        self.key = key
        self.live = True


class EventDispatcher:
    """Queues a run's events and delivers them on one thread of its own.

    With ``start=False`` the delivery thread is started by :meth:`start`
    (events emitted before are queued); one that is never started delivers
    nothing, and :meth:`join` returns at once. ``redact`` rewrites every
    event emitted (see the module docstring) and what is logged about a
    failing callback."""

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
        redact: Optional[Callable[[Any], Any]] = None,
        start: bool = True,
        on_exit: Optional[Callable[[], None]] = None,
    ) -> None:
        if (redact or _identity)(run_id) != run_id:
            raise ValueError("a run id never holds an API key")
        self.run_id = run_id
        self._callback = callback
        self._capacity = capacity
        self._notice_cap = notice_cap
        self._failure_limit = failure_limit
        self._interval = progress_interval
        self._pace = pace_clock
        self._redact = redact or _identity
        self._cond = threading.Condition(threading.Lock())
        self._queue: deque = deque()
        self._waiting = 0  # live entries in the queue
        self._stale = 0  # superseded coalesced slots still in the queue
        self._latest: dict = {}  # key of a coalesced event -> (slot, latest event)
        self._before_last: Optional[Callable[[], None]] = None
        self._held: Optional[Event] = None  # a Progress set aside until due
        self._dropped = 0
        self._notices = 0
        self._finishing = False  # RunFinished (or close) has been queued
        self._closed = False  # nothing more will be queued
        self._seq = 0
        self._last_at = 0.0
        self._failures = 0
        self._disabled = callback is None
        self._next_progress = 0.0
        self._stopped = threading.Event()
        self._stop_reason: Optional[str] = None
        self._on_stop: list = []
        self._on_exit = on_exit
        self._on_enter: Optional[Callable[[], None]] = None
        #: The life its engine tracks the delivery thread by, or None.
        self._life: Any = None
        self._started = False
        #: The delivery thread has taken delivery over (its first act).
        self._entered = False
        #: A start that failed, or was interrupted, before the thread took
        #: delivery over: the thread, if it comes up after all, does nothing.
        self._withdrawn = False
        # Counters, readable at any time (approximate while the run goes on).
        self.emitted = 0
        self.delivered = 0
        self.dropped_total = 0
        self._thread: Optional[threading.Thread] = None
        if callback is None:
            self._stop_reason = "no_callback"
            self._stopped.set()
        else:
            self._thread = threading.Thread(
                target=self._thread_main, name=name or f"cendat-events-{run_id}", daemon=True
            )
            if start:
                self.start()

    # -- producer side -----------------------------------------------------

    def start(self) -> None:
        """Start the delivery thread. Safe to repeat; nothing without a
        callback, or once delivery has been stopped. A thread that cannot be
        started stops delivery (``error``: the stop callbacks and the exit
        hook run), and the error is raised. A start interrupted after the
        thread has taken delivery over raises the interruption and leaves
        delivery to the thread, which ends it as usual."""
        marked = False
        life: Any = None
        try:
            # Marking delivery started and starting its thread are covered
            # by one cleanup: a failure between them cannot leave delivery
            # marked started with no thread.
            with self._cond:
                if self._thread is None or self._started or self._stopped.is_set():
                    return
                self._started = marked = True
                life = self._life
            if life is not None:
                life.start(self._thread)  # tracked from here until the thread has returned
            else:
                self._thread.start()
        except BaseException:
            if not marked:
                raise
            with self._cond:
                mine = not self._entered
                if mine:
                    self._withdrawn = True
                    self._started = False
            if mine:
                self._stop("error")
                self._exit()
                if life is not None:
                    life.withdrawn()
            raise

    def on_enter(self, fn: Callable[[], None]) -> None:
        """Call ``fn`` once, on the delivery thread, as its first act once it
        has taken delivery over (before any callback). For an engine that
        marks its delivery activity running. Set before :meth:`start`."""
        with self._cond:
            self._on_enter = fn

    def track(self, life: Any) -> None:
        """Have the delivery thread tracked by ``life`` (a
        :class:`~cendat.engine.supervisor.ThreadLife`): started through it,
        and marked returned as the thread's very last act. For an engine
        that must know when the thread has truly returned. Set before
        :meth:`start`."""
        with self._cond:
            self._life = life

    def before_last(self, fn: Callable[[], None]) -> None:
        """Call ``fn`` on the producer's thread just before a ``PlanReady``
        or a ``RunFinished`` is queued: what it emits comes before that. The
        producer may hold its run's lock: ``fn`` waits for nothing and calls
        nothing of a transport's or a caller's. It is let go once
        ``RunFinished`` is queued or delivery has stopped: whoever keeps the
        dispatcher (a finished run's handle does) keeps nothing alive by it."""
        self._before_last = fn

    def on_exit(self, fn: Callable[[], None]) -> None:
        """Call ``fn`` once, as the last act of the delivery thread, or when
        delivery stops without a thread ever having run (never started, or a
        start that failed); at once if that has already happened. For an
        engine that registers the delivery thread and must know when it
        truly ends."""
        with self._cond:
            if self._on_exit is not _EXITED:
                self._on_exit = fn
                return
        _quietly(fn)

    def _exit(self) -> None:
        with self._cond:
            fn, self._on_exit = self._on_exit, _EXITED
        if fn is not None and fn is not _EXITED:
            _quietly(fn)

    def _redacted(self, event: Event) -> Event:
        """``event`` with every text field redacted. It can always be
        rebuilt: its only checked texts are its run id (refused when made
        if it holds a key; an engine's run ids are 16 hexadecimal digits,
        shorter than any key), work ids, a digest's prefix and issues, and
        an issue drops a part that cannot be rebuilt."""
        if self._redact is _identity:
            return event
        return _credential.redact_record(event, self._redact)

    def emit(self, event: Event) -> None:
        """Queue ``event``. Never blocks on the callback."""
        if not isinstance(event, Event):
            raise TypeError("emit takes an Event")
        before_last = self._before_last
        if before_last is not None and isinstance(event, (PlanReady, RunFinished)):
            _quietly(before_last)
        event = self._redacted(event)
        with self._cond:
            if self._closed:
                return
            self.emitted += 1
            if self._disabled:
                if isinstance(event, RunFinished):
                    self._closed = True
                    self._before_last = None
                return
            delivery = event.delivery
            if isinstance(event, RunFinished):
                self._append(event)
                self._closed = self._finishing = True
                self._before_last = None
            elif delivery == "always":
                self._append(event)
            elif delivery == "coalesced":
                self._coalesce(event)
            elif delivery == "capped":
                if self._notices < self._notice_cap:
                    self._notices += 1
                    self._append(event)
                else:
                    self._dropped += 1
                    self.dropped_total += 1
            else:  # droppable
                if self._waiting < self._capacity:
                    self._append(event)
                else:
                    self._dropped += 1
                    self.dropped_total += 1
            self._cond.notify()

    def _append(self, item: Any) -> None:
        self._queue.append(item)
        self._waiting += 1

    def _coalesce(self, event: Event) -> None:
        cls = type(event)
        if cls is Progress and self._held is not None:
            self._held = event  # still set aside; only its content changes
            return
        key = (cls, event.host) if cls is ThrottleChanged else cls  # one host's news never hides another's
        previous = self._latest.get(key)
        if previous is not None:
            previous[0].live = False
            self._waiting -= 1
            self._stale += 1
        slot = _Slot(cls, key)
        self._latest[key] = (slot, event)
        self._append(slot)
        if self._stale >= _SWEEP and self._stale > self._waiting:
            self._queue = deque(x for x in self._queue if not isinstance(x, _Slot) or x.live)
            self._stale = 0

    def close(self) -> None:
        """Queue nothing more; deliver what is queued, then end the thread.
        Used for event streams that do not end with ``RunFinished``."""
        with self._cond:
            self._closed = self._finishing = True
            self._before_last = None
            self._cond.notify()
            unstarted = not self._started
        if unstarted:
            self._stop("closed")
            self._exit()

    def shutdown(self, reason: str = "closed") -> None:
        """Stop delivering at once and discard queued events. The first
        reason recorded under the dispatcher's lock wins. A worker that
        has chosen a reason but has yet to record it can still lose to
        this call."""
        with self._cond:
            self._disabled = self._closed = self._finishing = True
            self._before_last = None
            self._clear()
            # The worker may stop with "closed" as soon as it wakes.
            if self._stop_reason is None:
                self._stop_reason = reason
            self._cond.notify()
            unstarted = not self._started
        self._stop(reason, force=unstarted)
        if unstarted:
            self._exit()

    def _stop(self, reason: str, *, force: bool = True) -> None:
        # Taking the stop callbacks and marking delivery stopped are one
        # decision under the lock, so a callback registered at any moment
        # is either taken here or called at once by when_stopped().
        with self._cond:
            if self._stop_reason is None:
                self._stop_reason = reason
            if not force:
                return
            self._disabled = self._closed = True
            self._clear()
            callbacks, self._on_stop = self._on_stop, []
            self._stopped.set()
        for fn in callbacks:
            _quietly(fn)

    def when_stopped(self, fn: Callable[[], None]) -> None:
        """Call ``fn`` exactly once, once delivery has stopped (at once if it
        has): for what must outlive every event delivered, such as the
        credentials the log of a failing callback is redacted against.
        Registration and the stop are one decision: a callback registered
        before delivery stops is called by the stop, one registered after
        is called here."""
        with self._cond:
            if not self._stopped.is_set():
                self._on_stop.append(fn)
                return
        _quietly(fn)

    def _clear(self) -> None:
        self._queue.clear()
        self._latest.clear()
        self._held = None
        self._waiting = self._stale = 0

    def join(self, timeout: Optional[float] = None) -> bool:
        """Wait for the delivery thread to end. Returns whether it has (at
        once when it was never started)."""
        thread = self._thread
        if thread is None or not self._started:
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
    def stopped(self) -> bool:
        """Whether delivery has ended: nothing more will reach the callback."""
        return self._stopped.is_set()

    @property
    def stop_reason(self) -> Optional[str]:
        """The first reason recorded under the dispatcher's lock (one of
        :data:`STOP_REASONS`), or None until one is recorded. Shutdown can
        record it before the delivery thread has stopped."""
        return self._stop_reason

    @property
    def failures(self) -> int:
        return self._failures

    # -- delivery side -----------------------------------------------------

    def _due(self) -> bool:
        return self._finishing or self._pace() >= self._next_progress

    def _released(self) -> Event:
        event, self._held = self._held, None
        self._next_progress = self._pace() + self._interval
        return event

    def _next(self) -> Any:
        """The next event to deliver, or None when the stream has ended.
        Called with the lock held."""
        while True:
            if self._disabled:
                return None
            if self._held is not None and self._due():
                return self._released()
            if self._queue:
                item = self._queue.popleft()
                if isinstance(item, _Slot):
                    if not item.live:
                        self._stale -= 1
                        continue
                    self._waiting -= 1
                    _, event = self._latest.pop(item.key)
                    if item.cls is Progress:
                        if not self._due():
                            self._held = event  # later events go past it
                            continue
                        self._next_progress = self._pace() + self._interval
                    return event
                self._waiting -= 1
                return item
            if self._held is not None:
                if self._closed:
                    return self._released()
                self._cond.wait(max(0.0, self._next_progress - self._pace()))
                continue
            if self._closed:
                return None
            self._cond.wait()

    def _stamp(self, event: Event) -> Event:
        self._seq += 1
        at = max(event.at, self._last_at)
        self._last_at = at
        return dataclasses.replace(event, seq=self._seq, at=at)

    def _thread_main(self) -> None:
        try:
            self._deliver_loop()
        finally:
            life = self._life
            if life is not None:
                life.mark_returned()  # the thread's very last act

    def _deliver_loop(self) -> None:
        with self._cond:
            if self._withdrawn:
                return  # the starter took delivery back and stopped it
            self._entered = True
            enter, self._on_enter = self._on_enter, None
        reason = "error"
        if enter is not None:
            _quietly(enter)
        try:
            reason = self._loop()
        except BaseException:  # noqa: BLE001 - delivery ends; the run goes on
            reason = "error"
        finally:
            try:
                self._stop(reason)
            finally:
                self._exit()  # the thread's last act

    def _loop(self) -> str:
        while True:
            with self._cond:
                event = self._next()
                if event is None:
                    return self._stop_reason or ("switched_off" if self._failures >= self._failure_limit else "closed")
                batch = []
                # Never before the run's first event: a pending count waits.
                if self._dropped and self._seq:
                    batch.append(
                        self._stamp(EventsDropped(run_id=self.run_id, seq=1, at=event.at, count=self._dropped))
                    )
                    self._dropped = 0
                batch.append(self._stamp(event))
            for item in batch:
                if not self._call(item):
                    return "switched_off"
                if isinstance(item, RunFinished):
                    return "finished"

    def _call(self, event: Event) -> bool:
        """Call the callback outside any lock. Returns False once it has been
        switched off."""
        try:
            self._callback(event)
            self.delivered += 1
            return True
        except BaseException as exc:  # noqa: BLE001 - a callback can never break a run
            self._failures += 1
            first = self._failures == 1
            off = self._failures >= self._failure_limit
            self._report(exc, first, off)
            del exc
            if off:
                with self._cond:
                    self._disabled = True
                    self._clear()
                return False
            return True

    def _report(self, exc: BaseException, first: bool, off: bool) -> None:
        """Log a callback's failure, redacted; a failure to log is ignored."""
        try:
            if first:
                try:
                    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
                except BaseException:  # noqa: BLE001 - an exception that cannot be shown
                    text = type(exc).__name__
                logger.error(
                    "cendat: the event callback of run %s raised; the run goes on\n%s",
                    self.run_id,
                    self._redact(text),
                )
            if off:
                logger.warning(
                    "cendat: the event callback of run %s raised %d times and is switched off",
                    self.run_id,
                    self._failures,
                )
        except BaseException:  # noqa: BLE001 - logging can never break delivery
            pass
