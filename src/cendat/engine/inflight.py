"""Sends in flight: how the engine carries one, notices its deadline, and
lets it linger. Internal to engines.

**The engine's account.** A send is an activity on the engine's
:class:`~cendat.engine.supervisor.Supervisor` register from before
``Transport.send`` is entered until it returns or raises; the register's
count of sends is the one the engine's limit
(``EngineSettings.max_in_flight``) is checked against. :func:`carry` runs
``Transport.send`` on a thread of its own (named after the send's activity)
while the run's thread waits for one of three things:

* the send returns or raises: its reply (or its exception) is the run's,
  unless the run was cancelled before it returned;
* the run is cancelled: the run stops waiting at once (``"cancelled"``),
  and a reply that comes after the cancel has no authority over the run,
  even when it is what the cancel made the transport return;
* the send has been on the wire for the run's ``RunSettings.deadline`` on
  the engine's clock: the run gives up on it (``"deadline"``), and the
  attempt is recorded as a timeout.

In the last two cases the send *lingers*: it stays on the register, holding
its place under the limit, until ``Transport.send`` really returns; what it
returns then is discarded and has no authority over the run. A transport
need not do anything for this: holding a send, or ignoring its cancel
token, is honest behaviour that the engine meets.

**The timer.** One :class:`Watch` per engine notices time passing while a
run waits on a send: each wait is armed with its deadline and its cancel
token, and the watch wakes the run when the engine's clock reaches the
deadline, or when the token is cancelled (also when a cancel callback ahead
of the run's own blocks). It runs on one thread, a registered ``timer``
activity, only while some wait is armed (and briefly after), and reads the
injected clock, so a test moves a send past its deadline by advancing a
:class:`~cendat.engine.clock.VirtualClock`; nothing sleeps for it.

**The transport's side.** What is left of the earlier account is for
transports: :class:`Wire`, a counter a transport may keep of its own sends
inside ``send`` (the test kit's transports do, and the acceptance harness
reads it as ``in_flight``), and :func:`hold`, how a transport holds a send
at a gate. The engine reads neither.
"""

from __future__ import annotations

import threading
from typing import Any, Callable

__all__ = ["Watch", "Wire", "carry", "hold"]


class Wire:
    """A transport's own count of its sends inside ``send``: entered and not
    yet returned. Shared by the transports that count together. The engine
    keeps its account on its register, not here."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 0
        self._peak = 0

    def enter(self) -> None:
        with self._lock:
            self._now += 1
            self._peak = max(self._peak, self._now)

    def exit(self) -> None:
        with self._lock:
            self._now -= 1

    def reap(self) -> None:
        """Nothing to do: a send leaves the count when it returns. Kept for
        callers written for the earlier account."""

    def in_flight(self) -> int:
        with self._lock:
            return self._now

    def peak(self, *, reset: bool = False) -> int:
        with self._lock:
            peak = self._peak
            if reset:
                self._peak = self._now
            return peak


def hold(gate: Any, context: Any, clock: Any, started: float, *, drop_on_cancel: bool = False) -> str:
    """Hold a send inside a transport at ``gate`` (an object with
    ``enter(cancel, until=...)`` and ``released``). Returns:

    * ``"released"``: the gate was released (or its safety net passed), and
      the send goes on;
    * ``"deadline"``: the send's own deadline (``context.deadline`` seconds
      after ``started``) passed on ``clock`` first, as a real transport's
      hard deadline ends a send;
    * ``"cancelled"``: with ``drop_on_cancel``, the send's run was cancelled
      first (``context.cancel``) and the transport drops the send.

    Without ``drop_on_cancel`` a cancel does not interrupt it: it is a send
    on the wire, and the engine must account for it until it returns."""
    cancel = getattr(context, "cancel", None) if drop_on_cancel else None
    until = None
    if clock is not None:
        deadline = started + float(getattr(context, "deadline", 300.0))

        def until() -> bool:
            return clock.monotonic() >= deadline
    if gate.enter(cancel, until=until) or gate.released:
        return "released"
    if cancel is not None and cancel.cancelled:
        return "cancelled"
    if until is not None and until():
        return "deadline"
    return "released"  # the gate's safety net: answer rather than hang


def _real_clock(clock: Any) -> bool:
    from .clock import Clock

    return type(clock).monotonic is Clock.monotonic


class Watch:
    """The engine's one timer (see the module docstring). ``clock`` is the
    engine's clock; ``supervisor`` registers the timer's thread while it
    runs."""

    #: How often, in real seconds, an armed wait is checked against an
    #: injected clock (and its cancel flag).
    TICK = 0.01
    #: How long, in real seconds, the timer's thread waits with nothing
    #: armed before it looks again, and ends if nothing is.
    IDLE = 0.2

    def __init__(self, clock: Any, supervisor: Any) -> None:
        self._clock = clock
        self._supervisor = supervisor
        self._real = _real_clock(clock)
        self._cond = threading.Condition(threading.Lock())
        self._waits: dict = {}  # key -> (deadline, cancel, wake)
        self._next = 0
        self._running = False
        self._stopping = False

    @property
    def running(self) -> bool:
        return self._running

    def arm(self, deadline: float, cancel: Any, wake: threading.Event) -> Callable[[], None]:
        """Set ``wake`` when the clock reaches ``deadline`` or ``cancel`` is
        cancelled. Returns the function that disarms it."""
        with self._cond:
            key = self._next
            self._next += 1
            self._waits[key] = (deadline, cancel, wake)
            start = not self._running
            if start:
                self._running = True
            # A running timer is not woken: it looks within IDLE seconds, and
            # a send's deadline is far longer (a wake per send would cost
            # every send a switch of threads).
        if start:
            self._start()

        def disarm() -> None:
            with self._cond:
                self._waits.pop(key, None)

        return disarm

    def stop_when_idle(self) -> None:
        """End the timer's thread as soon as nothing is armed (the engine is
        closing)."""
        with self._cond:
            self._stopping = True
            self._cond.notify()

    def _start(self) -> None:
        # Registered before its thread starts; started outside every lock.
        activity = self._supervisor.register("timer", "cendat-timer")
        thread = threading.Thread(target=self._loop, args=(activity,), name="cendat-timer", daemon=True)
        activity.thread = thread
        try:
            thread.start()
        except BaseException:  # noqa: BLE001 - a wait then checks its own deadline
            with self._cond:
                self._running = False
            activity.end()

    def _due(self) -> list:
        """The armed waits whose deadline passed or whose token is
        cancelled, taken off. Called with the lock held; reads the clock
        (never waits on it)."""
        now = self._clock.monotonic()
        due = [k for k, (deadline, cancel, _) in self._waits.items()
               if now >= deadline or (cancel is not None and cancel.cancelled)]
        return [self._waits.pop(k)[2] for k in due]

    def _pause(self) -> float:
        """How long to wait before looking again. Called with the lock held."""
        if not self._real:
            return self.TICK
        # A real clock: the next deadline, or a tick for the cancel flags.
        earliest = min(d for d, _, _ in self._waits.values())
        return max(0.0, min(self.TICK * 5, earliest - self._clock.monotonic()))

    def _loop(self, activity: Any) -> None:
        activity.running()
        try:
            with self._cond:
                while True:
                    if not self._waits:
                        if self._stopping:
                            break
                        self._cond.wait(self.IDLE)
                        if not self._waits:
                            break
                        continue
                    for wake in self._due():
                        wake.set()
                    if self._waits:
                        self._cond.wait(self._pause())
                self._running = False
        finally:
            activity.end()


#: How long, in real seconds, a run waiting on a send looks again by itself
#: when nothing woke it: a guard in case the timer could not start.
_RECHECK = 0.25


def carry(activity: Any, call: Callable[[], Any], *, cancel: Any, clock: Any, deadline: float, watch: Watch,
          release: Callable[[], None] = lambda: None, late: Any = None) -> tuple:
    """Run ``call`` (one ``Transport.send``) on a thread of its own, named
    after the send's ``activity``, and wait for it (see the module
    docstring). Returns ``("reply", value)``, ``("raised", exception)``,
    ``("cancelled", None)`` or ``("deadline", None)``; in the last two the
    send lingers on the register until ``call`` returns. ``release`` (the
    send's hold on its credential) and then the activity's end are the last
    acts of the send's thread. ``late(exception or None)``, when given, is
    told how a send that lingered ended (it raised, or it returned), on the
    send's thread, just before those. Raises ``RuntimeError`` when the
    thread cannot be started; the activity has then ended."""
    done = threading.Event()
    wake = threading.Event()
    box: list = []

    def cancelled() -> bool:
        return cancel is not None and bool(cancel.cancelled)

    def work() -> None:
        failure = None
        try:
            activity.running()
            value = call()
            box.append(("cancelled", None) if cancelled() else ("reply", value))
        except BaseException as exc:  # noqa: BLE001 - handed to the run, or discarded if it lingers
            failure = exc
            box.append(("cancelled", None) if cancelled() else ("raised", exc))
        finally:
            done.set()
            wake.set()
            if late is not None and activity.lingering:
                try:
                    late(failure)
                except BaseException:  # noqa: BLE001 - telling never stops the send's end
                    pass
            failure = None
            try:
                release()
            finally:
                activity.end()

    thread = threading.Thread(target=work, name=activity.name, daemon=True)
    activity.thread = thread
    unlink = cancel.on_cancel(wake.set) if cancel is not None and hasattr(cancel, "on_cancel") else (lambda: None)
    disarm = watch.arm(deadline, cancel, wake)
    try:
        try:
            thread.start()
        except BaseException:
            try:
                release()
            finally:
                activity.end()
            raise RuntimeError("the send's thread could not be started") from None
        while True:
            wake.clear()
            if done.is_set():
                return box[0]
            if cancelled():
                activity.linger()
                return "cancelled", None
            if clock.monotonic() >= deadline:
                activity.linger()
                return "deadline", None
            wake.wait(watch.TICK if not watch.running else _RECHECK)
    finally:
        disarm()
        unlink()
