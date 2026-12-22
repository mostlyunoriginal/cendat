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

**One decision.** An attempt is *reserved* (its activity admitted, its
thread not yet in the transport), then *dispatched* (its thread claimed the
right to enter ``Transport.send``, immediately before entering it) and
*completed* (it returned or raised, at a moment its thread records on the
engine's clock); or it is *abandoned*: the run gave it up while it was
reserved, or nothing of its time was left when its thread came to send it,
and it never becomes a request. The thread's claim, its record of
completion, and the run's decision to give it up are each taken under the
attempt's one lock, so which came first is decided once:

* a completion recorded at or before the deadline, with the attempt not
  cancelled at that moment, is the reply (or the exception): equality goes
  to the reply, and a cancel that comes after it changes nothing;
* one recorded after the deadline is a timeout, whatever the run saw first;
* a completion recorded while the attempt was already cancelled is
  ``"cancelled"``;
* with nothing recorded, the run gives the attempt up once it is cancelled
  or once the clock is past the deadline.

The thread records its completion in one step under the attempt's lock:
first whether the attempt was cancelled, then the moment on the engine's
clock (a reply that truly completed before either reading is not made
cancelled by a cancel that came between them). A completion whose moment
cannot be read is given the run's own reading of the clock when it decides,
so a reply cannot pass as in time after its deadline. A recorded outcome is
never overridden.

**Each attempt has its own cancel** (:class:`AttemptCancel`): set when the
run's is, and when the attempt is given up (its deadline passed, the run
stopped waiting for it, the engine is closing). It is what the transport is
given (``SendContext.cancel``), with the time that is *left* of the
attempt's deadline (its absolute deadline less the clock when its thread
dispatches it) as the send's deadline, never the full duration again. The
engine's observer of sends runs before the claim, so nothing but the entry
into ``Transport.send`` stands between the claim and the send. **Where
dispatch becomes irrevocable:** at the transport's last look at its cancel
before it puts the request on the wire (a transport looks when ``send`` is
entered; the HTTP transport looks again just before the adapter sends). An
attempt given up before that look never becomes a request, even when its
thread had already claimed it; after it, the send is on the wire and
lingers if it is given up.

A send given up while it was on the wire *lingers*: it stays on the
register, holding its place under the limit, until ``Transport.send``
really returns; what it returns then is discarded and has no authority over
the run, and how it ended is told (``late``) once, with certainty. A
transport need not do anything for this: holding a send, or ignoring its
cancel token, is honest behaviour that the engine meets.

**The timer.** One :class:`Watch` per engine notices time passing while a
run waits on a send: each wait is armed with its deadline and its cancel
token, and the watch wakes the run when the engine's clock reaches the
deadline, or when the token is cancelled (also when a cancel callback ahead
of the run's own blocks). It runs on one thread, a registered ``timer``
activity named ``cendat-timer``, only while some wait is armed (and briefly
after), and reads the injected clock, outside its lock, so a test moves a
send past its deadline by advancing a
:class:`~cendat.engine.clock.VirtualClock`; nothing sleeps for it. A wait
armed while the timer sleeps with nothing armed, or (on the real clock)
sleeps towards a later deadline, wakes it. A timer whose clock raises ends,
and the next wait armed starts it again.

**The transport's side.** What is left of the earlier account is for
transports: :class:`Wire`, a counter a transport may keep of its own sends
inside ``send`` (the test kit's transports do, and the acceptance harness
reads it as ``in_flight``), and :func:`hold`, how a transport holds a send
at a gate. The engine reads neither.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

from .credential import CancelToken
from .supervisor import Handoff

__all__ = ["AttemptCancel", "SendNotHandedOver", "Watch", "Wire", "carry", "hold"]

logger = logging.getLogger("cendat.engine")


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
    #: The name of the timer's activity and thread.
    NAME = "cendat-timer"

    def __init__(self, clock: Any, supervisor: Any) -> None:
        self._clock = clock
        self._supervisor = supervisor
        self._real = _real_clock(clock)
        self._cond = threading.Condition(threading.Lock())
        self._waits: dict = {}  # key -> (deadline, cancel, wake)
        self._next = 0
        self._running = False
        self._stopping = False
        #: What the timer's thread is sleeping for, read by arm(): None (not
        #: asleep), "idle" (nothing armed), "tick" (an injected clock's next
        #: look) or a real-clock deadline.
        self._asleep: Any = None
        self._armed = 0  # how many waits were ever armed (a change counter)

    @property
    def running(self) -> bool:
        return self._running

    def arm(self, deadline: float, cancel: Any, wake: threading.Event) -> Callable[[], None]:
        """Set ``wake`` when the clock is past ``deadline`` or ``cancel`` is
        cancelled. Returns the function that disarms it."""
        with self._cond:
            key = self._next
            self._next += 1
            self._waits[key] = (deadline, cancel, wake)
            self._armed += 1
            start = not self._running
            if start:
                self._running = True
            else:
                asleep = self._asleep
                # Woken only when it sleeps with nothing armed, or towards a
                # later real deadline: a timer looking every TICK at an
                # injected clock, or towards an earlier deadline, is not.
                if asleep == "idle" or (isinstance(asleep, float) and deadline < asleep):
                    self._cond.notify()
        if start:
            self._start()

        def disarm() -> None:
            with self._cond:
                self._waits.pop(key, None)

        return disarm

    def forget(self, wake: threading.Event) -> None:
        """Disarm every wait armed with ``wake``: how an arming is undone
        when the function :meth:`arm` returned was never received."""
        with self._cond:
            for key in [k for k, (_, _, w) in self._waits.items() if w is wake]:
                del self._waits[key]

    def stop_when_idle(self) -> None:
        """End the timer's thread as soon as nothing is armed (the engine is
        closing). Never waits for the clock: the timer reads it outside its
        lock."""
        with self._cond:
            self._stopping = True
            self._cond.notify()

    def _start(self) -> None:
        # Registered before its thread starts; started outside every lock.
        # Until the thread has taken the activity over, a failure here
        # (making the hand-over included) ends it and marks the timer not
        # running (each wait then checks its own deadline), and a timer can
        # be started again by the next wait armed. Once the thread has taken
        # it over, only the thread ends it and marks the timer stopped.
        handoff = None
        activity = None
        try:
            handoff = Handoff()
            activity = self._supervisor.register("timer", self.NAME)
            life = self._supervisor.life()
            thread = threading.Thread(target=life.wrap(self._loop), args=(activity, handoff), name=self.NAME, daemon=True)
            activity.thread = thread
            life.start(thread)
        except BaseException:  # noqa: BLE001 - a wait then checks its own deadline
            if handoff is None or handoff.take_back():
                with self._cond:
                    self._running = False
                    self._asleep = None
                if activity is not None:
                    activity.end()

    def _loop(self, activity: Any, handoff: Handoff) -> None:
        if not handoff.take():
            return
        try:
            activity.running()
            self._watch()  # marks the timer stopped, under its lock, as it ends
        except BaseException as exc:  # noqa: BLE001 - the timer ends; the next wait armed starts it again
            with self._cond:
                self._running = False
                self._asleep = None
            if not isinstance(exc, Exception):
                raise
            try:
                logger.warning("cendat: the engine's timer stopped (%s); it starts again with the next send",
                               type(exc).__name__)
            except BaseException:  # noqa: BLE001 - logging never stops the timer's end
                pass
        finally:
            activity.end()  # the thread's last act

    def _watch(self) -> None:
        """The timer's work, until nothing is armed (or it is stopping).
        The decision to end and the mark that the timer is not running are
        one step under its lock: a wait armed after it starts a new
        timer."""
        while True:
            with self._cond:
                if not self._waits:
                    if not self._stopping:
                        self._asleep = "idle"
                        self._cond.wait(self.IDLE)
                        self._asleep = None
                    if not self._waits:
                        self._running = False
                        return
                    continue
                armed = self._armed
            now = self._clock.monotonic()  # outside the lock: a clock may be slow
            with self._cond:
                due = [k for k, (deadline, cancel, _) in self._waits.items()
                       if now > deadline or (cancel is not None and cancel.cancelled)]
                wakes = [self._waits.pop(k)[2] for k in due]
            for wake in wakes:  # outside the lock
                wake.set()
            with self._cond:
                if not self._waits or self._armed != armed:
                    continue  # nothing to wait for, or a new wait to look at first
                if self._real:
                    # The next deadline, or a tick for the cancel flags.
                    earliest = min(d for d, _, _ in self._waits.values())
                    pause = max(0.0, min(self.TICK * 5, earliest - now))
                    self._asleep = float(now + pause)
                else:
                    pause = self.TICK
                    self._asleep = "tick"
                self._cond.wait(pause)
                self._asleep = None


#: How long, in real seconds, a run waiting on a send looks again by itself
#: when nothing woke it: a guard in case the timer could not start.
_RECHECK = 0.25


class AttemptCancel:
    """The cancel of one attempt (see the module docstring): cancelled when
    the run's token ``run`` is, or when the attempt is given up
    (:meth:`abandon`, or ``close()`` cancelling the send's activity). It is
    what the transport is given as ``SendContext.cancel``. Subscribing
    (:meth:`on_cancel`) is for the engine's and the transport's own waits,
    whose callbacks only wake a waiter: such a callback is subscribed to
    both the run's token and the attempt's own flag, so it runs when either
    is set (possibly once for each), or at once if one already is."""

    __slots__ = ("_run", "_own")

    def __init__(self, run: Any) -> None:
        self._run = run
        self._own = CancelToken()

    def __repr__(self) -> str:
        return f"AttemptCancel(cancelled={self.cancelled})"

    @property
    def cancelled(self) -> bool:
        return self._own.cancelled or (self._run is not None and bool(self._run.cancelled))

    @property
    def abandoned(self) -> bool:
        """Whether the attempt itself was given up (not only its run
        cancelled)."""
        return self._own.cancelled

    def abandon(self) -> None:
        """Give the attempt up: set its own flag and wake what waits on it.
        Safe to repeat."""
        self._own.cancel()

    def cancel(self) -> None:
        self._own.cancel()

    def cancel_deferred(self) -> Callable[[], None]:
        return self._own.cancel_deferred()

    def cancel_and_wake(self) -> Optional[Callable[[], None]]:
        return self._own.cancel_and_wake()

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        if self.cancelled:
            try:
                callback()
            except Exception:  # noqa: BLE001 - as a token's own callbacks
                pass
            return lambda: None
        own = self._own.on_cancel(callback)
        subscribe = getattr(self._run, "on_cancel", None)
        run = subscribe(callback) if subscribe is not None else (lambda: None)

        def remove() -> None:
            try:
                own()
            finally:
                run()

        return remove

    def off(self, callback: Callable[[], None]) -> None:
        self._own.off(callback)
        off = getattr(self._run, "off", None)
        if off is not None:
            off(callback)

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until cancelled or ``timeout`` seconds pass (looking at the
        run's token every :attr:`Watch.TICK`). Returns whether it is."""
        end = None if timeout is None else _now() + max(0.0, float(timeout))
        while not self.cancelled:
            step = Watch.TICK if end is None else min(Watch.TICK, end - _now())
            if step <= 0:
                break
            self._own.wait(step)
        return self.cancelled


def _now() -> float:
    return time.monotonic()


class _Attempt:
    """One attempt's decision (see the module docstring): its phase
    (``reserved``, ``dispatched``, ``completed``, ``abandoned`` or
    ``withdrawn``), whether its thread has taken it over, the outcome its
    thread recorded, when, and whether the attempt was cancelled then, and
    whether the run gave it up. Every change is made under :attr:`lock`; the
    clock is read under it only by the send's own thread, when it records
    its completion."""

    __slots__ = ("lock", "phase", "taken", "given_up", "outcome", "completed_at", "cancelled_then", "deadline",
                 "token", "clock", "send_reservation")

    def __init__(self, token: AttemptCancel, clock: Any, deadline: float, send_reservation: Any = None) -> None:
        self.lock = threading.Lock()
        self.send_reservation = send_reservation
        self.phase = "reserved"
        self.taken = False
        self.given_up: Any = None
        self.outcome: Any = None
        self.completed_at: Any = None
        self.cancelled_then = False
        self.deadline = deadline
        self.token = token
        self.clock = clock

    def cancelled(self) -> bool:
        return self.token.cancelled

    def take(self) -> bool:
        """The send's thread, first: whether it owns the attempt (the
        starter has not taken it back)."""
        with self.lock:
            if self.phase == "withdrawn":
                return False
            self.taken = True
            return True

    def take_back(self) -> bool:
        """The starter, after a failed or interrupted start: whether it
        owns the attempt again (the thread had not taken it); the attempt
        is then withdrawn and never sent."""
        with self.lock:
            if self.taken:
                return False
            self.phase = "withdrawn"
            return True

    def dispatch(self) -> bool:
        """The send's thread, immediately before ``Transport.send``: whether
        it may enter it (the run has not given the attempt up). An attempt
        given up first is abandoned: it never becomes a request."""
        with self.lock:
            if self.given_up is not None:
                self.phase = "abandoned"
                return False
            # Account for the send in the same decision as the claim.
            # The starter cannot give it up and release the reservation
            # between the two, even when thread.start() was interrupted.
            if self.send_reservation is not None:
                self.send_reservation.commit()
            self.phase = "dispatched"
            return True

    def expire(self, now: Any) -> None:
        """The send's thread, when nothing of the attempt's time was left
        to send it in: abandoned, never sent; a timeout, unless the run gave
        it up first."""
        with self.lock:
            if self.given_up is None and self.outcome is None:
                self.outcome = ("deadline", None)
                self.completed_at = now
            self.phase = "abandoned"

    def complete(self, outcome: tuple) -> bool:
        """The send's thread, once ``Transport.send`` returned or raised
        (or the send could not be prepared): record, in one step, whether
        the attempt was cancelled, then the moment on the engine's clock,
        and the outcome. Returns whether the run had given the attempt up
        (its end is then told)."""
        with self.lock:
            cancelled = self.cancelled()
            try:
                at: Any = float(self.clock.monotonic())
            except BaseException:  # noqa: BLE001 - the run's own reading stands in for it
                at = None
            self.cancelled_then = cancelled
            self.completed_at = at
            self.outcome = outcome
            self.phase = "completed"
            return self.given_up is not None

    def decide(self, now: float) -> Any:
        """The run's decision, with ``now`` read from the clock just before:
        the verdict, or None to go on waiting. A recorded outcome is the
        verdict as it was recorded (cancelled then, late, or the outcome);
        with nothing recorded, the attempt is given up when it is cancelled
        or past its deadline."""
        with self.lock:
            if self.given_up is not None:
                return self.given_up, None
            if self.outcome is not None:
                if self.cancelled_then:
                    return "cancelled", None
                if self.completed_at is None:
                    self.completed_at = now  # unreadable: the run's reading stands in
                if self.outcome[0] != "deadline" and self.completed_at > self.deadline:
                    return "deadline", None  # completed, but after its deadline
                return self.outcome
            if self.cancelled():
                self.given_up = "cancelled"
            elif now > self.deadline:
                self.given_up = "deadline"
            else:
                return None
            return self.given_up, None

    def give_up(self) -> None:
        """The run stops waiting without a verdict (its start was
        interrupted after the thread had taken the attempt over, or it left
        its wait exceptionally)."""
        with self.lock:
            if self.given_up is None and self.outcome is None:
                self.given_up = "withdrawn"

    @property
    def live(self) -> bool:
        """Given up and not completed: the send lingers (or is abandoned
        and about to end)."""
        with self.lock:
            return self.given_up is not None and self.outcome is None


class SendNotHandedOver(RuntimeError):
    """:func:`carry` could not hand a send to its thread. ``may_be_sent``
    tells the two cases apart: False, nothing was sent (the thread could not
    be made or started, or its cancel subscription or deadline could not be
    set up; the send has ended and given its place back); True, the start
    was interrupted after the thread had taken the send over, so it may be
    on the wire: it lingers, holding its place, until it returns."""

    def __init__(self, may_be_sent: bool) -> None:
        self.may_be_sent = may_be_sent
        if may_be_sent:
            text = ("the send's start was interrupted after its thread had taken it over: it may be on the wire, "
                    "and it keeps its place until it returns")
        else:
            text = "the send's thread could not be started: nothing was sent"
        super().__init__(text)


def _quietly(fn: Callable[[], Any]) -> None:
    try:
        fn()
    except BaseException:  # noqa: BLE001 - cleanup never replaces the verdict
        pass


def _unsubscribe(cancel: Any, wake: threading.Event, unlink: Optional[Callable[[], Any]]) -> None:
    """Undo a subscription of ``wake`` to ``cancel``, whether or not the
    function that undoes it was received."""
    if unlink is not None:
        _quietly(unlink)
    off = getattr(cancel, "off", None)
    if off is not None:
        _quietly(lambda: off(wake.set))


def carry(activity: Any, call: Callable[[], Any], *, cancel: Any, clock: Any, deadline: float, watch: Watch,
          release: Callable[[], None] = lambda: None, late: Any = None, token: Optional[AttemptCancel] = None) -> tuple:
    """Run ``call`` (one ``Transport.send``) on a thread of its own, named
    after the send's ``activity``, and wait for it (see the module
    docstring). Returns ``("reply", value)``, ``("raised", exception)``,
    ``("cancelled", None)`` or ``("deadline", None)``, decided once: a reply
    completed at or before ``deadline`` (absolute, on ``clock``) while the
    attempt was not cancelled is the reply (equality goes to the reply), one
    completed after it is ``"deadline"``, and one completed once the attempt
    was cancelled is ``"cancelled"``. When the run gives a send up while it
    is on the wire, it lingers on the register until ``call`` returns; one
    given up before its thread entered ``call`` is abandoned and ``call`` is
    never made, as is one whose thread finds nothing of its time left.

    ``call`` is a function of no arguments, or an object whose
    ``prepare(cancel, left)`` is called on the send's thread before the
    claim and returns that function (it is given the attempt's own cancel
    and the seconds left of its deadline); its ``observe()``, when it has
    one, is called before the time left is read. If the call carries a
    ``send_reservation``, claiming dispatch commits it. ``token`` is the attempt's
    cancel (:class:`AttemptCancel` over ``cancel``, the run's token, by
    default): given up with the attempt.

    ``release`` (the send's hold on its credential) and then the activity's
    end are the last acts of the send's thread. ``late(exception or None)``,
    when given, is told how a send that was given up on the wire ended (it
    raised, or it returned), on the send's thread, just before those;
    always, once.

    From its entry, ``carry`` owns ``activity`` until the send's thread has
    taken it over: a failure or an interruption before that (making the
    attempt, subscribing to ``cancel``, arming the timer, making or starting
    the thread) undoes what was set up, releases, ends the activity, and
    raises :class:`SendNotHandedOver` (a ``RuntimeError``): nothing was sent.
    If the start was interrupted after the thread had taken the send over,
    the thread ends it (and the send, if it was dispatched, lingers until it
    returns), and :class:`SendNotHandedOver` says it may be on the wire. Once
    the run is waiting, leaving the wait by any exception (an interruption,
    a clock that raises) gives the attempt up first (it is never sent if it
    was not dispatched; if it was, it lingers and how it ended is told),
    then the exception is raised."""
    wake: Any = None
    attempt: Any = None
    unlink: Optional[Callable[[], Any]] = None
    disarm: Optional[Callable[[], Any]] = None
    try:
        wake = threading.Event()
        attempt = _Attempt(token if token is not None else AttemptCancel(cancel), clock, deadline,
                           getattr(call, "send_reservation", None))

        def work() -> None:
            if not attempt.take():
                return  # the starter took it back and ended it: nothing to do
            failure = None
            tell = False
            try:
                activity.running()
                tell = _send(attempt, call)
            except BaseException as exc:  # noqa: BLE001 - recorded for the run (or discarded if it lingers)
                failure = exc
                tell = attempt.complete(("raised", exc))
            finally:
                wake.set()
                if tell and late is not None:
                    try:
                        late(failure if failure is not None else _late_failure(attempt))
                    except BaseException:  # noqa: BLE001 - telling never stops the send's end
                        pass
                failure = None
                try:
                    release()
                finally:
                    activity.end()

        life = activity.life()
        thread = threading.Thread(target=life.wrap(work), name=activity.name, daemon=True)
        activity.thread = thread
        if cancel is not None and hasattr(cancel, "on_cancel"):
            unlink = cancel.on_cancel(wake.set)
        disarm = watch.arm(deadline, cancel, wake)
        life.start(thread)
    except BaseException:  # noqa: BLE001 - the library's error, after the send is accounted for
        if wake is not None:
            if disarm is not None:
                _quietly(disarm)
            _quietly(lambda: watch.forget(wake))
            _unsubscribe(cancel, wake, unlink)
        if attempt is None or attempt.take_back():
            try:
                release()
            finally:
                activity.end()
            raise SendNotHandedOver(False) from None
        # The thread has it: it ends it. The run stops waiting.
        attempt.give_up()
        _quietly(attempt.token.abandon)
        activity.linger()
        raise SendNotHandedOver(True) from None
    decided = False
    try:
        while True:
            wake.clear()
            now = clock.monotonic()
            verdict = attempt.decide(now)
            if verdict is not None:
                decided = True
                if attempt.given_up is not None:
                    _quietly(attempt.token.abandon)  # the transport's last look refuses it
                if attempt.live:
                    activity.linger()
                return verdict
            wake.wait(watch.TICK if not watch.running else _RECHECK)
    finally:
        if not decided:
            # The run left its wait by an exception: the attempt is given
            # up first, so an attempt not yet dispatched is never sent, and
            # one on the wire lingers and its end is told.
            attempt.give_up()
            _quietly(attempt.token.abandon)
            if attempt.live:
                _quietly(activity.linger)
        _quietly(disarm)  # set before the wait began
        _unsubscribe(cancel, wake, unlink)


def _late_failure(attempt: _Attempt) -> Any:
    outcome = attempt.outcome
    return outcome[1] if outcome is not None and outcome[0] == "raised" else None


def _send(attempt: _Attempt, call: Any) -> bool:
    """The send's thread, once it has taken the attempt over: observe, read
    the time left, prepare, claim, and enter the transport. Returns whether
    the run had given the attempt up when its completion was recorded."""
    observe = getattr(call, "observe", None)
    if observe is not None:
        observe()
    now = attempt.clock.monotonic()
    left = attempt.deadline - now
    if left <= 0:
        attempt.expire(now)  # nothing of its time is left: never sent
        return False
    prepare = getattr(call, "prepare", None)
    send = prepare(attempt.token, left) if prepare is not None else call
    if not attempt.dispatch():
        return False  # given up first: abandoned, never sent
    try:
        outcome: tuple = ("reply", send())
    except BaseException as exc:  # noqa: BLE001 - handed to the run, or discarded if it lingers
        outcome = ("raised", exc)
    told = attempt.complete(outcome)
    return told
