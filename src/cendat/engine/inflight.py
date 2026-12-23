"""Sends in flight: how an attempt is issued, how its outcome reaches its
owner, and how it lingers. Internal to engines.

**The engine's account.** A send is an activity on the engine's
:class:`~cendat.engine.supervisor.Supervisor` register from before
``Transport.send`` is entered until it returns or raises; the register's
count of sends is the one the engine's limit
(``EngineSettings.max_in_flight``) is checked against. ``Transport.send``
runs on a thread of its own, named after the send's activity.

**The owner.** Each attempt has one owner: the thread that issues it and
decides it (a run's thread, or the caller of a preview or a key check). The
owner never blocks on a send or a wait. It parks on its one
:class:`Mailbox`, which four things wake: an outcome posted, a time it armed
falling due (:class:`~cendat.engine.clock.Timers`), its cancel, and close,
which reaches it as its cancel. Nothing else wakes it but a net: every
:data:`_RECHECK` seconds it looks again by itself, which nothing depends on
(it lets Ctrl-C reach a caller on the main thread of some systems, and bounds
the cost of a timer that could not start).

**One wait is outside the mailbox**: the wait for a place under the engine's
limit (``CoreEngine._take_place``), on the owner's thread. That is right only
while an owner has at most one attempt out: it then has nothing out and no
time armed when it waits there, so a place, its cancel and close are all
that can concern it. An owner with several out would leave their outcomes
unread; that wait must be replaced before any owner has more than one.

**An attempt's life.** Its states, who changes them, and what each owns. Each
change is made under the attempt's one lock, so which came first is decided
once.

* *reserved*, by its owner (:meth:`Mailbox.launch`), which holds the send
  reservation, the place and the credential, counts the attempt out, files
  it under a new generation, arms its deadline, then starts its thread;
* *taken*, by its thread, as its first act: from here the thread gives back
  the credential and the place, last;
* *withdrawn*, by its owner, when the start failed before that: the owner
  gives everything back, and nothing was sent;
* *dispatched*, by its thread, immediately before it enters
  ``Transport.send``: it reads the cancel and the time left once, and commits
  the send reservation in the same step;
* *abandoned*, by its thread, when it had been given up, was cancelled, or
  had no time left at that moment: it never becomes a request;
* *completed*, by its thread, the moment ``Transport.send`` returned or
  raised;
* *given up*, by its owner only, while nothing is recorded.

**The verdict** is what the wire came to, and is recorded when it happened:

* a completion recorded at or before the deadline, with the attempt not
  cancelled at that moment, is the reply (or the exception): equality goes
  to the reply, and a cancel that comes after it changes nothing;
* one recorded after the deadline is a timeout, whatever the owner saw first;
* a completion recorded while the attempt was already cancelled is
  ``"cancelled"``;
* with nothing recorded, the owner gives the attempt up once it is cancelled
  or once the clock is past the deadline. The timer only wakes it. Lateness
  is never a matter of when anyone looked: what has not completed at a moment
  past the deadline can only complete later.

The thread records its completion in one step: first whether the attempt was
cancelled, then the moment on the engine's clock (a reply that truly
completed before either reading is not made cancelled by a cancel that came
between them). A completion whose moment cannot be read is given the owner's
own reading of the clock when it decides, so a reply cannot pass as in time
after its deadline. A recorded outcome is never overridden.

**The post.** Having recorded, the thread posts the attempt's *generation*, a
number its mailbox never uses twice. The mailbox takes a post only for a
generation that is out. The owner then takes the finished record whole, once;
no code of the send's thread runs for it. A post of an attempt that was given
up, or replaced by another, finds its generation gone and changes nothing:
the thread drops what it received, says once how the send ended (``late``),
gives back the credential and the place, and can reach nothing of the
replacement.

**What an owner looks at, in order**, each time it wakes: outcomes posted, in
the order posted; its cancel (what was recorded before it is still handed
over, everything else out is given up); attempts past their deadline; waits
that fell due, in the order they did. Then it parks. An owner with nothing
out and nothing armed could never be woken: the mailbox refuses that park and
raises. A wait dropped by a close that has not set the owner's cancel yet is
still the owner's: it parks, and the cancel ends it.

**Each attempt has its own cancel** (:class:`AttemptCancel`): set when the
run's is, and when the attempt is given up (its deadline passed, the run
stopped waiting for it, the engine is closing). It is what the transport is
given (``SendContext.cancel``), with the time that is *left* of the
attempt's deadline (its absolute deadline less the clock when its thread
dispatches it) as the send's deadline, never the full duration again. The
engine's observer of sends runs before the claim. **Where dispatch becomes
irrevocable:** at the transport's last look at its cancel before it puts the
request on the wire (a transport looks when ``send`` is entered; the HTTP
transport looks again just before the adapter sends). An attempt given up
before that look never becomes a request, even when its thread had already
claimed it; after it, the send is on the wire and lingers if it is given up.

A send given up while it was on the wire *lingers*: it stays on the
register, holding its place under the limit, until ``Transport.send``
really returns; what it returns then is discarded and has no authority over
the run. A transport need not do anything for this: holding a send, or
ignoring its cancel token, is honest behaviour that the engine meets.

**The transport's side.** What is left of the earlier account is for
transports: :class:`Wire`, a counter a transport may keep of its own sends
inside ``send`` (the test kit's transports do, and the acceptance harness
reads it as ``in_flight``), and :func:`hold`, how a transport holds a send
at a gate. The engine reads neither.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from .clock import Entry, Outstanding, Timers
from .credential import CancelToken
from .work import _Cancelled

__all__ = ["AttemptCancel", "Mailbox", "SendNotHandedOver", "Wire", "hold", "send_one"]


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


#: How long, in real seconds, a parked owner waits before it looks again by
#: itself (see the module docstring).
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

    #: How often, in real seconds, :meth:`wait` looks at the run's token.
    TICK = 0.01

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
        run's token every :attr:`TICK` seconds). Returns whether it is."""
        end = None if timeout is None else _now() + max(0.0, float(timeout))
        while not self.cancelled:
            step = self.TICK if end is None else min(self.TICK, end - _now())
            if step <= 0:
                break
            self._own.wait(step)
        return self.cancelled


def _now() -> float:
    return time.monotonic()


class _Attempt:
    """One attempt's decision (see the module docstring): its phase
    (``reserved``, ``dispatched``, ``completed``, ``abandoned`` or
    ``withdrawn``), the ``generation`` its mailbox knows it by, whether its thread has taken it over, the outcome its
    thread recorded, when, and whether the attempt was cancelled then, and
    whether the run gave it up. Every change is made under :attr:`lock`; the
    clock is read under it by the send's own thread at the claim and when
    it records its completion."""

    __slots__ = ("lock", "phase", "taken", "given_up", "outcome", "completed_at", "cancelled_then", "deadline",
                 "token", "clock", "send_reservation", "generation")

    def __init__(self, token: AttemptCancel, clock: Any, deadline: float, send_reservation: Any = None,
                 generation: int = 0) -> None:
        self.lock = threading.Lock()
        self.generation = generation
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

    def dispatch(self) -> Optional[float]:
        """Claim the send and return the remaining time, or abandon it.
        The run may not yet have observed cancellation or expiry."""
        with self.lock:
            if self.given_up is not None:
                self.phase = "abandoned"
                return None
            now = self.clock.monotonic()
            left = self.deadline - now
            cancelled = self.cancelled()
            if cancelled or left <= 0:
                self.cancelled_then = cancelled
                self.outcome = ("cancelled" if cancelled else "deadline", None)
                self.completed_at = now
                self.phase = "abandoned"
                return None
            # Account for the send in the same decision as the claim.
            # The starter cannot give it up and release the reservation
            # between the two, even when thread.start() was interrupted.
            if self.send_reservation is not None:
                self.send_reservation.commit()
            self.phase = "dispatched"
            return left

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

    def clear(self) -> None:
        """The owner has taken the record: the attempt no longer keeps the
        reply alive."""
        with self.lock:
            if self.given_up is None and self.outcome is not None:
                self.outcome = ("taken", None)

    @property
    def live(self) -> bool:
        """Given up and not completed: the send lingers (or is abandoned
        and about to end)."""
        with self.lock:
            return self.given_up is not None and self.outcome is None


class SendNotHandedOver(RuntimeError):
    """A send could not be handed to its thread. ``may_be_sent``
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


class _Out:
    """An attempt that is out, as its mailbox files it: whose it is
    (``item``), its decision, its activity, its deadline's entry and its
    count on the owner's participant."""

    __slots__ = ("item", "attempt", "activity", "entry", "count")

    def __init__(self, item: Any, attempt: _Attempt, activity: Any, count: Outstanding) -> None:
        self.item = item
        self.attempt = attempt
        self.activity = activity
        self.entry: Optional[Entry] = None
        self.count = count


class Mailbox:
    """What one owner parks on (see the module docstring): the attempts it
    has out, the outcomes posted to it, and the waits it asked for. Every
    method but :meth:`post` is for the owner's thread, on which the mailbox
    is made. ``cancel`` is the owner's token (or None)."""

    def __init__(self, timers: Timers, cancel: Any, name: str = "an owner of sends") -> None:
        self.timers = timers
        self.clock = timers.clock
        self.cancel = cancel
        self.name = name
        self.wake = threading.Event()
        self._lock = threading.Lock()  # _out and _posted
        self._out: dict = {}  # generation -> _Out, in the order issued
        self._posted: deque = deque()
        self._waits: list = []
        self._generation = 0
        self._own: Any = None  # the participant made here, to leave
        self._unlink: Optional[Callable[[], Any]] = None
        try:
            subscribe = getattr(cancel, "on_cancel", None)
            if subscribe is not None:
                self._unlink = subscribe(self.wake.set)
            self._me = timers.current()
            if self._me is None:
                self._me = self._own = timers.join(name)
                self._own.bind()
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> "Mailbox":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- issuing ------------------------------------------------------------------

    def launch(self, item: Any, activity: Any, call: Any, deadline: float, *, token: Optional[AttemptCancel] = None,
               release: Callable[[], None] = lambda: None, late: Any = None) -> int:
        """Put ``call`` (one ``Transport.send``) on a thread of its own, named
        after the send's ``activity``, for ``item``; returns the attempt's
        generation. Never waits for it: :meth:`next` hands its outcome over.

        ``call`` is a function of no arguments, or an object whose
        ``prepare(cancel, left)`` is called on the send's thread at the
        claim and returns that function (it is given the attempt's own cancel
        and the seconds left of its deadline); its ``observe()``, when it has
        one, is called before the time left is read. If the call carries a
        ``send_reservation``, claiming dispatch commits it. ``deadline`` is
        absolute, on the engine's clock. ``token`` is the attempt's cancel
        (:class:`AttemptCancel` over the mailbox's by default).

        ``release`` (the send's hold on its credential), then the activity's
        end, are the last acts of the send's thread. ``late(exception or
        None)``, when given, is told how a send that was given up on the wire
        ended (it raised, or it returned), on the send's thread, just before
        those; always, once.

        From its entry this owns ``activity`` until the send's thread has
        taken it over: a failure or an interruption before that undoes what
        was set up, releases, ends the activity, and raises
        :class:`SendNotHandedOver`: nothing was sent. If the start was
        interrupted after the thread had taken the send over, the thread ends
        it (and the send, if it was dispatched, lingers until it returns),
        and :class:`SendNotHandedOver` says it may be on the wire."""
        attempt: Optional[_Attempt] = None
        out: Optional[_Out] = None
        count: Optional[Outstanding] = None
        try:
            self._generation += 1
            generation = self._generation
            attempt = _Attempt(token if token is not None else AttemptCancel(self.cancel), self.clock, deadline,
                               getattr(call, "send_reservation", None), generation)
            count = self._me.issue()
            life = activity.life()
            thread = threading.Thread(target=life.wrap(self._carry), args=(attempt, call, activity, count, release, late),
                                      name=activity.name, daemon=True)
            activity.thread = thread
            out = _Out(item, attempt, activity, count)
            with self._lock:
                self._out[generation] = out
            out.entry = self.timers.arm(deadline, self.wake, after=True, item=out, participant=self._me)
            life.start(thread)
            return generation
        except BaseException:  # noqa: BLE001 - the library's error, after the send is accounted for
            if out is not None:
                self._unfile(out)
            if attempt is None or attempt.take_back():
                try:
                    release()
                finally:
                    try:
                        activity.end()
                    finally:
                        if count is not None:
                            count.given_up()
                raise SendNotHandedOver(False) from None
            # The thread has it: it ends it. Its owner stops waiting.
            attempt.give_up()
            _quietly(attempt.token.abandon)
            activity.linger()
            count.given_up()
            raise SendNotHandedOver(True) from None

    def _carry(self, attempt: _Attempt, call: Any, activity: Any, count: Outstanding, release: Callable[[], None],
               late: Any) -> None:
        """The send's own thread."""
        if not attempt.take():
            return  # its owner took it back and ended it: nothing to do
        failure = None
        tell = False
        try:
            activity.running()
            tell = _send(attempt, call)
        except BaseException as exc:  # noqa: BLE001 - recorded for the owner (or discarded if it lingers)
            failure = exc
            tell = attempt.complete(("raised", exc))
        finally:
            self.post(attempt.generation)
            if tell and late is not None:
                try:
                    late(failure if failure is not None else _late_failure(attempt))
                except BaseException:  # noqa: BLE001 - telling never stops the send's end
                    pass
            failure = None
            try:
                release()
            finally:
                try:
                    activity.end()
                finally:
                    count.ended()  # the place is given back

    def post(self, generation: int) -> bool:
        """The send's thread: the attempt's record is made. Whether the
        attempt was still out; if not, nothing changes."""
        with self._lock:
            if generation not in self._out:
                return False
            self._posted.append(generation)
        self.wake.set()
        return True

    def later(self, item: Any, seconds: float) -> None:
        """Hand ``item`` back once ``seconds`` have passed on the clock."""
        if self._cancelled():
            raise _Cancelled()
        self.timers.asked(seconds, self.cancel)
        try:
            self._waits.append(self.timers.arm(self.clock.monotonic() + max(0.0, seconds), self.wake, item=item,
                                               participant=self._me))
        except BaseException:
            self.timers.forget(item)
            raise

    # -- waiting ----------------------------------------------------------------------

    def next(self) -> tuple:
        """Park until something happened, and hand it over: ``("settled",
        item, verdict, value)`` for an attempt that is no longer out, or
        ``("due", item)`` for a wait that is over. The verdicts:
        ``("reply", value)``, ``("raised", exception)``, ``("cancelled",
        None)``, ``("deadline", None)``. Raises ``_Cancelled`` when the owner
        is cancelled with nothing out, and ``RuntimeError`` when nothing is
        out and nothing is armed."""
        while True:
            self.wake.clear()
            now = self.clock.monotonic()
            for out in self._arrived() or list(self._out.values()):
                verdict = self._decided(out, now)
                if verdict is not None:
                    return ("settled", out.item, *verdict)
            if self._cancelled():
                raise _Cancelled()
            for entry in sorted(self._waits, key=Entry._order) if self._waits else ():
                if self.timers.is_due(entry):
                    self._waits.remove(entry)
                    return "due", entry.item
            if not self._out and not self._waits:
                raise RuntimeError(f"{self.name} would wait for an outcome or a time to try again, but it has no attempt "
                                   "out and nothing armed: nothing could ever wake it")
            with self.timers.parked(self._stirred, self._waiting_for):
                self.wake.wait(_RECHECK)

    def _arrived(self) -> list:
        """The attempts posted and still out, in the order posted."""
        with self._lock:
            posted, arrived = self._posted, []
            while posted:
                out = self._out.get(posted[0])
                if out is not None:
                    arrived.append(out)
                    break  # one at a time: the rest stay posted
                posted.popleft()
            return arrived

    def _decided(self, out: _Out, now: float) -> Optional[tuple]:
        """The verdict on ``out``, taken once, or None to go on waiting."""
        attempt = out.attempt
        verdict = attempt.decide(now)
        if verdict is None:
            return None
        self._let_go(out)
        attempt.clear()
        return verdict

    def _let_go(self, out: _Out) -> None:
        """``out`` was decided: file and entry go, and it no longer counts
        (one that was given up at once; one that ended once its place is
        back)."""
        self._unfile(out)
        if out.attempt.given_up is None:
            out.count.taken()
            return
        _quietly(out.attempt.token.abandon)  # the transport's last look refuses it
        if out.attempt.live:
            _quietly(out.activity.linger)
        out.count.given_up()

    def _unfile(self, out: _Out) -> None:
        with self._lock:
            self._out.pop(out.attempt.generation, None)
        try:
            entry, out.entry = out.entry, None  # no cycle is left to the collector
            if entry is not None:
                entry.drop()
            else:
                self.timers.forget(out)
        except BaseException:  # noqa: BLE001 - cleanup never replaces the verdict
            pass

    def _cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.cancelled

    def _stirred(self) -> bool:
        """Read under a virtual clock's lock, with the marks of the entries:
        one marked due since the owner looked has not set ``wake`` yet."""
        return self.wake.is_set() or self._cancelled() or any(e.state == "due" for e in self._waits)

    def _waiting_for(self) -> str:
        return ", ".join([out.activity.name for out in self._out.values()] + [f"the time {e.due:g}" for e in self._waits])

    # -- ending -------------------------------------------------------------------------

    def stop(self) -> list:
        """The owner unwinds: every wait is dropped and every attempt out is
        given up, or, when its outcome is recorded, taken: ``(item, verdict,
        value)`` for each, in the order issued (the verdict of one given up
        is ``"withdrawn"``)."""
        for entry in self._waits:
            _quietly(entry.drop)
        self._waits = []
        ended = []
        for out in list(self._out.values()):
            attempt = out.attempt
            attempt.give_up()  # an attempt not yet dispatched is never sent
            verdict = attempt.decide(attempt.deadline)
            self._let_go(out)
            attempt.clear()
            ended.append((out.item, *verdict))
        return ended

    def close(self) -> None:
        """Nothing of the owner's stays out, armed or subscribed. Safe to
        repeat; what is posted afterwards is dropped."""
        self.stop()
        _unsubscribe(self.cancel, self.wake, self._unlink)
        self._unlink = None
        if self._own is not None:
            self._own.leave()


def send_one(activity: Any, call: Any, *, cancel: Any, timers: Timers, deadline: float,
             release: Callable[[], None] = lambda: None, late: Any = None, token: Optional[AttemptCancel] = None) -> tuple:
    """Make one attempt and wait for it, on a mailbox of its own: what a
    caller with a single request does (a key check). Returns the verdict as
    :meth:`Mailbox.next` gives it, ``(verdict, value)``. The arguments, and
    who owns ``activity``, are :meth:`Mailbox.launch`'s. Leaving the wait by
    an exception gives the attempt up first."""
    try:
        box = Mailbox(timers, token if token is not None else cancel, activity.name)
    except BaseException:  # noqa: BLE001 - the library's error, after the send is accounted for
        try:
            release()
        finally:
            activity.end()
        raise SendNotHandedOver(False) from None
    with box:
        box.launch(None, activity, call, deadline, token=token, release=release, late=late)
        _, _, verdict, value = box.next()
        return verdict, value


def _late_failure(attempt: _Attempt) -> Any:
    outcome = attempt.outcome
    return outcome[1] if outcome is not None and outcome[0] == "raised" else None


def _send(attempt: _Attempt, call: Any) -> bool:
    """The send's thread, once it has taken the attempt over: observe, read
    the time left at the claim, prepare and enter the transport. Returns whether
    the run had given the attempt up when its completion was recorded."""
    observe = getattr(call, "observe", None)
    if observe is not None:
        observe()
    prepare = getattr(call, "prepare", None)
    left = attempt.dispatch()
    if left is None:
        return False
    try:
        send = prepare(attempt.token, left) if prepare is not None else call
    except BaseException:
        if attempt.send_reservation is not None:
            attempt.send_reservation.refund_send()
        raise
    try:
        outcome: tuple = ("reply", send())
    except BaseException as exc:  # noqa: BLE001 - handed to the run, or discarded if it lingers
        outcome = ("raised", exc)
    told = attempt.complete(outcome)
    return told
