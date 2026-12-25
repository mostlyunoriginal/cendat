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
owner never blocks on a send, a wait or a place. It parks on its one
:class:`Mailbox`, which these wake: an outcome posted, a time it armed
falling due (:class:`~cendat.engine.clock.Timers`), a place granted or
refused (:mod:`cendat.engine.scheduler`), something to tell of a host, its
cancel, and close, which reaches it as its cancel. Nothing else wakes it but a net: every
:data:`_RECHECK` seconds it looks again by itself, which nothing depends on
(it lets Ctrl-C reach a caller on the main thread of some systems, and bounds
the cost of a timer that could not start).

**A place to send** is asked for through the mailbox (:meth:`Mailbox.ask`),
with what to do once it is granted. That is done on the owner's thread, by
the owner: at once when the grant is, else as it next parks. An owner that is
cancelled or stops withdraws what it asked for (:meth:`Mailbox.stop`), and
gives back what was granted and not taken.

**An owner with several works in hand** (:attr:`Mailbox.one_entry`) has at most
one entry in that queue, so whoever it wants first is never behind another of
its own. One work is the :attr:`~Mailbox.head`. When the head asks while another
of them waits, it takes the entry over in one step
(:meth:`cendat.engine.scheduler.Grants.replace`), and the other is *put off*: it
keeps all it was counted for, and waits for :meth:`Mailbox.resume`. Any other
that asks meanwhile, a retry that fell due included, is put off at once; so is
the head, when the entry it wanted was granted that very moment and is used
first. While :attr:`~Mailbox.frozen`, only the head may ask. Such an owner is
told of each place that was used (``("sent", item)``), since it may then ask for
the next.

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
  had no time left at that moment, or its host had asked for a pause since the
  place was granted: it never becomes a request;
* *arrived*, by its thread, inside ``Transport.send``: a transport that can
  say so (``SendContext.decoding``) told that the reply had been read to its
  end. The attempt is still out; what is left is to decode it;
* *completed*, by its thread, the moment ``Transport.send`` returned or
  raised: the wire's verdict, recorded once and final;
* *being examined*, by its thread: a reply in time whose call examines it
  (checks it and stages its rows, :meth:`cendat.engine.attempts._Call.examine`).
  It begins in the same step as the record, so nobody ever sees a reply that
  is still to be examined as one to take;
* *posted*, by its thread, when the mailbox accepted it (below);
* *given up*, by its owner only, while nothing is recorded.

**The wire's moment** is the reply's arrival, where the transport told it,
else the completion. The deadline is held against that moment alone: a reply
that arrived in time is not made late by what follows on this side (its
connection given back, a wait for the interpreter, its decoding). It protects
from the deadline only: a cancel withdraws the attempt until its completion is
recorded, and the send, which was made, stays counted.

**The time of a reply that is read as it comes.** Each read of its body is told to
the attempt before anything else is done with it (:meth:`_Attempt.came`). It is
held against the deadline there was until then; when nobody gave a deadline, it
renews it. Then the deadline stands still while the send's thread works on what
came, waits for the permit or for room, or flushes, and runs on with what was
left as it reads again (:meth:`_Attempt.go_on`): the engine's own work is not the
wire's. **Only the expiry stands still**: a cancel, a close and the owner's
unwinding give the attempt up as at any other moment, and what its thread holds
then goes when it returns. The owner's timer is left as it was armed: when it
fires, the owner looks where the deadline is now, and arms it for that, or, while
it stands still, is woken as it runs on (:meth:`_Attempt.due_again`).

**What a send's thread asks of its owner** (:meth:`Mailbox.call_owner`) is handed
over by the owner's next look, whatever else it waits for.

**The verdict** is what the wire came to, and is recorded when it happened:

* a completion whose moment is at or before the deadline, with the attempt not
  cancelled when it is recorded, is the reply (or the exception): equality goes
  to the reply, and a cancel that comes after it changes nothing;
* one whose moment is after the deadline is a timeout, whatever the owner saw first;
* a completion recorded while the attempt was already cancelled is
  ``"cancelled"``;
* an attempt whose host asked for a pause between its grant and its dispatch
  is ``"paused"``: nothing was sent, and its owner asks for its place again
  (:attr:`cendat.engine.scheduler.Grant.place`);
* with nothing recorded, the owner gives the attempt up once it is cancelled
  or once the clock is past the deadline and no arrival in time was told. The
  timer only wakes it. Lateness is never a matter of when anyone looked: what has not completed at a moment
  past the deadline can only complete later.

The thread records its completion in one step: first whether the attempt was
cancelled, then the moment on the engine's clock (a reply that truly
completed before either reading is not made cancelled by a cancel that came
between them). A completion whose moment cannot be read is given a reading the
owner makes after it has seen the record, so a reply cannot pass as in time
after its deadline. A recorded outcome is never overridden.

**The examination.** It cannot change the wire's verdict: a deadline that
passes meanwhile is nothing to a reply that came before it. When the moment of
the reply could not be read, the owner's reading must stand in for it first:
the thread wakes its owner and waits, cancellably, until that is done. A
cancel, or the attempt being given up, stops the examination at its next
checkpoint. Whatever happens in it, it ends in one finding.

**The post, and who owns what was found.** Last, the thread posts the
attempt's *generation*, a number its mailbox never uses twice. The mailbox
accepts it only for a generation that is out, in one step under its lock.
**An accepted post is the only thing that gives the finding to the owner**: a
recorded attempt that is not posted is not taken, whatever else wakes the
owner, a deadline, a look or a cancel. Then the owner takes it whole, once; no
code of the send's thread runs for it. A refused post (the attempt was given
up or replaced, or its owner has stopped) leaves the finding with the thread,
which discards it (all but its plain facts), says once how a send given up on
the wire ended (``late``), gives back the credential and the place, and can
reach nothing of a replacement. A post that *fails* (there is no memory to queue
it) is accepted without its place in the order of posts, so the owner always
learns how the attempt ended. Whatever happened, the thread's last acts, the
credential, the place and its count on the clock, are done one after another,
each whatever the one before raised.

**A finding always has an owner.** The owner takes an attempt off its file and
gives the finding to the attempt's ``item`` in one step (``item.hold(verdict,
value)``, when it has one: :class:`cendat.engine.attempts.Sending`), so
whatever is raised between that and the settling of it, whoever holds the item
can give it back.

**An owner that stops** (:meth:`Mailbox.stop`), or whose start of a thread
failed after the thread took over, takes each generation off in one step under
the same lock. What was posted is its own to discard. What was not is the
thread's: the owner has only the wire's facts, tells the thread to stop, and
**waits until it has given back what its examination held** before it goes on,
outside every lock. So whatever it does next, sealing storage or keeping what
arrived, finds the account as if the examination had never been.

**What an owner looks at, in order**, each time it wakes: outcomes posted, in
the order posted; its cancel (what is on the wire is given up; what was
recorded before it is waited for until it is posted, and handed over);
attempts past their deadline; places granted, in the order asked; waits that
fell due, in the order they did. Then it checks for host news and parks.
An outcome already recorded, even one posted, is owed until the owner
takes it. With one request out at a time the owner tells the attempt's
end and any retry before the throttle change the request caused. With
several out, either order can occur. An owner with nothing out, nothing
asked for and nothing armed could never be woken: the mailbox refuses
that park and raises. A wait dropped by a close that has not set the owner's cancel yet is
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

import dataclasses
import math
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

from cendat.contracts import Reply, ReplyTable

from .clock import Entry, Outstanding, Timers
from .credential import CancelToken
from .permit import Decoding, crossing, permit_of
from .scheduler import Pause
from .supervisor import SupervisorClosing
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


def bare(value: Any) -> Any:
    """A reply's plain facts, for whoever does not need what it holds: the
    reply itself without its rows or its document (a table keeps its header),
    so that nobody keeps a body alive that nobody counts. Of a finding, its
    reply's; anything else is given back as it is."""
    value = getattr(value, "reply", value)
    if not isinstance(value, Reply):
        return value
    if value.table is not None:
        kept = value.table.n_rows or value.table.body_backed
        return dataclasses.replace(value, table=ReplyTable(header=value.table.header, rows=())) if kept else value
    return dataclasses.replace(value, document=()) if value.document is not None else value


class _Attempt:
    """One attempt's decision (see the module docstring): its phase
    (``reserved``, ``dispatched``, ``completed``, ``abandoned`` or
    ``withdrawn``), the ``generation`` its mailbox knows it by, whether its thread has taken it over, the outcome its
    thread recorded, when, and whether the attempt was cancelled then, and
    whether the run gave it up. Every change is made under :attr:`lock`; the
    clock is read under it by the send's own thread at the claim and when
    it records its completion.

    ``examines``: a reply in time is examined before it is posted.
    ``filed``: a mailbox has it, so a record is a verdict only once
    ``posted``. ``provisional``: there from the record of a reply to examine;
    set once its thread holds nothing of the examination any more.
    ``arrived_at`` and ``arrived_bytes``: the reply's arrival and the size of
    its body, when the transport told them.
    ``resolved``: there when the moment of the record could not be read; set
    once the owner's reading stands in for it. ``paused``: its thread, about to
    dispatch it, saw that its host asks for a pause.
    ``stretch``: the seconds that a piece of the reply's body renews the deadline
    to (None: nothing does); ``held_left``: what was left when the deadline was
    stood still; ``tell``: its owner is to be woken (``wake``) as it runs on."""

    __slots__ = ("lock", "phase", "taken", "given_up", "outcome", "completed_at", "cancelled_then", "deadline",
                 "token", "clock", "send_reservation", "generation", "examines", "filed", "posted", "provisional",
                 "resolved", "arrived_at", "arrived_bytes", "paused", "stretch", "held_left", "tell", "wake", "ours",
                 "_since")

    def __init__(self, token: AttemptCancel, clock: Any, deadline: float, send_reservation: Any = None,
                 generation: int = 0, *, examines: bool = False, filed: bool = False, stretch: Optional[float] = None,
                 wake: Optional[threading.Event] = None) -> None:
        self.lock = threading.Lock()
        self.examines = examines
        self.filed = filed
        self.posted = False
        self.provisional: Optional[threading.Event] = None
        self.resolved: Optional[threading.Event] = None
        self.generation = generation
        self.send_reservation = send_reservation
        self.phase = "reserved"
        self.taken = False
        self.paused = False
        self.given_up: Any = None
        self.outcome: Any = None
        self.completed_at: Any = None
        self.arrived_at: Optional[float] = None
        self.arrived_bytes: Optional[int] = None
        self.cancelled_then = False
        self.deadline = deadline
        self.stretch = stretch
        self.held_left: Optional[float] = None
        #: The seconds its deadline stood still in all: the engine's own work on
        #: what had come, which is no part of what the wire took.
        self.ours = 0.0
        self._since = 0.0
        self.tell = False
        self.wake = wake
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
            if cancelled or left <= 0 or self.paused:
                self.cancelled_then = cancelled
                self.outcome = ("cancelled" if cancelled else "deadline" if left <= 0 else "paused", None)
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

    def arrive(self, received: Optional[int] = None) -> bool:
        """The send's thread, inside the transport: the reply has been read
        to its end, now, ``received`` bytes of body. Whether it is still
        wanted (the run has not given the attempt up, and it is not
        cancelled). Nothing here waits, and only the attempt's lock is held. A
        clock that cannot be read leaves the moment to the completion's."""
        with self.lock:
            if self.given_up is not None:
                return False
            if self.arrived_at is None and self.outcome is None:
                try:
                    self.arrived_at = float(self.clock.monotonic())
                except BaseException:  # noqa: BLE001 - as when a completion's moment cannot be read
                    pass
                self.arrived_bytes = received
            return not self.cancelled()

    # -- the time of a reply that is read as it comes ------------------------------

    def came(self, nbytes: int, *, hold: bool) -> Optional[str]:
        """The send's thread: a read of the body returned, with ``nbytes`` of
        it. Why to stop, or None: ``"cancelled"``, or ``"deadline"`` when it
        came after the deadline there was until now, whatever it brought. Else, in
        the same step, the deadline is renewed by what came (when nobody gave
        one), and with ``hold`` it stands still: what follows is the engine's
        own work, or a wait for its turn, until :meth:`go_on`. Only
        the expiry stands still. A cancel, the owner's unwinding and a close
        give the attempt up as at any time."""
        with self.lock:
            if self.given_up is not None or self.cancelled():
                return "cancelled"
            now = self._now()
            if now is None:
                return None  # as when a completion's moment cannot be read
            if now > self.deadline:
                return "deadline"
            if nbytes > 0 and self.stretch is not None:
                self.deadline = now + self.stretch
            if hold:
                self.held_left, self._since = self.deadline - now, now
            return None

    def go_on(self) -> None:
        """The send's thread, about to read again: the time left when it was
        held is what is left now."""
        if self.held_left is None:
            return  # only this thread stands it still
        with self.lock:
            left, self.held_left = self.held_left, None
            if left is None:
                return
            now = self._now()
            if now is not None:
                self.deadline = now + left
                self.ours += max(0.0, now - self._since)
            tell, self.tell = self.tell, False
        if tell and self.wake is not None:
            self.wake.set()  # its owner armed nothing while the time stood still

    def left(self) -> float:
        """The send's thread: the seconds the send still has. No lock: only
        this thread moves the deadline or stands it still."""
        if self.held_left is not None:
            return self.held_left
        now = self._now()
        return math.inf if now is None else self.deadline - now

    def _now(self) -> Optional[float]:
        try:
            return float(self.clock.monotonic())
        except Exception:  # noqa: BLE001 - a clock that cannot be read decides nothing
            return None

    def due_again(self, was: float) -> Optional[float]:
        """The owner, whose timer for ``was`` fired without a verdict: when to
        look again. None: never, or not before :meth:`go_on` wakes it."""
        with self.lock:
            if self.given_up is not None or self.outcome is not None or self.arrived_at is not None:
                return None
            if self.held_left is not None:
                self.tell = True
                return None
            return self.deadline if self.deadline > was else None

    def complete(self, outcome: tuple) -> bool:
        """The send's thread, once ``Transport.send`` returned or raised
        (or the send could not be prepared): record, in one step, whether
        the attempt was cancelled, then the moment on the engine's clock (its
        arrival's, when the transport told it), and the outcome; and, for a
        reply that is to be examined, that it now is. Called once. Returns whether the run had given the attempt up
        (its end is then told)."""
        with self.lock:
            if self.outcome is not None:
                raise RuntimeError("an attempt's completion is recorded once")
            cancelled = self.cancelled()
            at: Any = self.arrived_at
            if at is None:
                try:
                    at = float(self.clock.monotonic())
                except BaseException:  # noqa: BLE001 - the run's own reading stands in for it
                    at = None
            if (self.examines and outcome[0] == "reply" and self.given_up is None and not cancelled
                    and (at is None or at <= self.deadline)):
                self.resolved = threading.Event() if at is None else None
                self.provisional = threading.Event()
            self.cancelled_then = cancelled
            self.completed_at = at
            self.outcome = outcome
            self.phase = "completed"
            return self.given_up is not None

    def decide(self, now: float) -> Any:
        """The run's decision, with ``now`` read from the clock just before:
        the verdict, or None to go on waiting. A recorded outcome is the
        verdict as it was recorded (cancelled then, late, or the outcome),
        once its mailbox has accepted it (one whose moment could not be read is
        given a reading made here, after it was seen); with nothing recorded, the attempt
        is given up when it is cancelled, or past its deadline without an
        arrival in time."""
        with self.lock:
            if self.given_up is not None:
                return self.given_up, None
            if self.outcome is not None:
                if self.completed_at is None:
                    # Unreadable: the owner's reading stands in. It is made
                    # here: ``now`` may be older than the record just seen.
                    self.completed_at = float(self.clock.monotonic())
                    if self.resolved is not None:
                        self.resolved.set()
                if self.filed and not self.posted:
                    return None  # its thread still has it
                if self.cancelled_then:
                    return "cancelled", None
                if self.outcome[0] != "deadline" and self.completed_at > self.deadline:
                    return "deadline", None  # completed, but after its deadline
                return self.outcome
            if self.cancelled():
                self.given_up = "cancelled"
            elif now > self.deadline and self.held_left is None and (
                    self.arrived_at is None or self.arrived_at > self.deadline):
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

    def may_begin(self, wake: threading.Event) -> bool:
        """The send's thread, before it examines a reply: whether the reply
        is known to be in time. When its moment could not be read, wait until
        the owner, woken by ``wake``, has put its own in its place, or the
        attempt is cancelled (then it may not)."""
        if self.resolved is None:
            return True
        unlink = self.token.on_cancel(self.resolved.set)
        try:
            wake.set()
            while not self.resolved.wait(_RECHECK) and not self.cancelled():
                pass
        finally:
            _quietly(unlink)
        with self.lock:
            return self.completed_at is not None and self.completed_at <= self.deadline and self.given_up is None

    @property
    def late(self) -> bool:
        """Whether the recorded moment is after the deadline."""
        return self.completed_at is not None and self.completed_at > self.deadline

    def found(self, outcome: tuple) -> None:
        """The send's thread: what the examination of the recorded reply came
        to stands in the reply's place."""
        with self.lock:
            self.outcome = outcome

    def broke(self, exc: BaseException) -> bool:
        """The send's thread met ``exc`` outside the transport: recorded as
        what the send raised, unless something is recorded. Whether the run
        had given the attempt up."""
        if self.outcome is None:
            try:
                return self.complete(("raised", exc))
            except BaseException:  # noqa: BLE001 - what follows cannot fail
                self.outcome = ("raised", exc)
        return self.given_up is not None

    def drop(self) -> None:
        """The send's thread, its post refused: nothing of a reply is kept
        but its plain facts (its owner may be about to ask for them), and what
        its examination held is given back."""
        with self.lock:
            value = None
            if self.outcome is not None and self.outcome[0] == "reply":
                value = self.outcome[1]
                self.outcome = "reply", bare(value)
        _discard(value)

    def end(self, accepted: bool) -> tuple:
        """The owner stops with the attempt off its file: the verdict, its
        value and the moment. Without an ``accepted`` post the value of a
        reply is the reply itself, for its facts alone."""
        with self.lock:
            if self.given_up is not None:
                return self.given_up, None, None
            if self.cancelled_then:
                return "cancelled", None, None
            if self.outcome[0] != "deadline" and self.late:
                return "deadline", None, None
            verdict, value = self.outcome
            if accepted:
                self.outcome = ("taken", None)
            elif verdict == "reply":
                value = bare(value)
            return verdict, value, self.completed_at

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


def _nothing() -> None:
    pass


def _discard(value: Any) -> None:
    """Give back what a posted value holds, if it can hold anything."""
    discard = getattr(value, "discard", None)
    if discard is not None:
        discard()


def _hold(item: Any, verdict: str, value: Any) -> None:
    """``item`` (when it holds findings) owns what its attempt came to."""
    hold = getattr(item, "hold", None)
    if hold is not None:
        hold(verdict, value)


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


class _Asked:
    """A place asked for, as the mailbox files it: for whom (``item``), its
    waiter, what to do once it is granted, and its wait for a pause."""

    __slots__ = ("item", "waiter", "go", "pause")

    def __init__(self, item: Any, waiter: Any, go: Any, pause: Pause) -> None:
        self.item, self.waiter, self.go, self.pause = item, waiter, go, pause


class _PutOff:
    """A place an owner's work wants, not asked for now: for whom, what it
    needs, and what to do once it is granted."""

    __slots__ = ("item", "want", "go")

    def __init__(self, item: Any, want: Any, go: Any) -> None:
        self.item, self.want, self.go = item, want, go


class Mailbox:
    """What one owner parks on (see the module docstring): the attempts it
    has out, the outcomes posted to it, and the waits it asked for. Every
    method but :meth:`post` is for the owner's thread, on which the mailbox
    is made. ``cancel`` is the owner's token (or None)."""

    def __init__(self, timers: Timers, cancel: Any, name: str = "an owner of sends") -> None:
        self.timers = timers
        self.clock = timers.clock
        self.permit = permit_of(timers)
        self.cancel = cancel
        self.name = name
        self.wake = threading.Event()
        self._lock = threading.Lock()  # _out and _posted
        self._out: dict = {}  # generation -> _Out, in the order issued
        self._posted: deque = deque()
        self._waits: list = []
        self._asking: deque = deque()  # what sends' threads ask of the owner
        self._asked: list = []  # places asked for and not granted yet, in the order asked
        self._put_off: dict = {}  # id of an item -> its _PutOff
        #: Whether at most one place is asked for at a time (see the module
        #: docstring), the item that goes first, and whether it alone may ask.
        self.one_entry = False
        self.head: Any = None
        self.frozen = False
        #: Who the owner is in the queue for places
        #: (:class:`~cendat.engine.scheduler.Requester`), once it has asked.
        self.requester: Any = None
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

    def ask(self, item: Any, want: Any, go: Callable[[Any], None]) -> Any:
        """Ask for a place for ``item`` as :attr:`requester`. The grant when
        it is given at once: the caller's to use. Else None: :meth:`next`
        calls ``go(grant)`` once it is, and what that raises is handed over
        as what the attempt raised. ``go`` owns the grant from its entry.
        Raises ``_Cancelled`` once the register is closing. With
        :attr:`one_entry`, None also when it was put off."""
        grants = self.requester.grants
        other = self._asked[0] if self.one_entry and self._asked else None
        if self.one_entry and item is not self.head and (self.frozen or other is not None):
            self._put_off[id(item)] = _PutOff(item, want, go)
            return None
        if other is not None:
            waiter = grants.replace(other.waiter, want)
            if waiter is None:  # granted meanwhile: that is used first
                self._put_off[id(item)] = _PutOff(item, want, go)
                return None
        else:
            try:
                waiter = grants.ask(self.requester, want, self.wake)
            except SupervisorClosing:
                raise _Cancelled() from None
        try:
            if other is not None:
                self._asked.remove(other)
                self._put_off[id(other.item)] = _PutOff(other.item, other.waiter.want, other.go)
                other.pause.drop()
            if waiter.state == "granted":
                return grants.take(waiter)
            self._asked.append(_Asked(item, waiter, go, Pause(self.timers, self.wake, self._me)))
            return None
        except BaseException:
            grants.withdraw(waiter)  # nobody else knows of it yet
            raise

    def resume(self, item: Any) -> None:
        """Ask for the place ``item`` was put off from. It may be put off
        again. Raises what asking, or using a place granted at once, raised."""
        one = self._put_off.pop(id(item))
        grant = self.ask(one.item, one.want, one.go)
        if grant is not None:
            one.go(grant)

    def hold_back(self) -> None:
        """Whoever waits for a place is put off; what it was granted this
        moment is given back."""
        asked, self._asked = self._asked, []
        for one in asked:
            self._put_off[id(one.item)] = _PutOff(one.item, one.waiter.want, one.go)
            one.pause.drop()
            self.requester.grants.withdraw(one.waiter)

    def ask_as(self, item: Any, keep: Optional[tuple]) -> bool:
        """``item``, which waits for a place, asks for it as part of another
        group (:attr:`~cendat.engine.scheduler.Want.keep`), where it stands.
        False when it waits no more."""
        (one,) = (a for a in self._asked if a.item is item)
        want = one.waiter.want.but(keep)
        waiter = self.requester.grants.replace(one.waiter, want)
        if waiter is None:
            return False
        one.waiter = waiter
        return True

    def forget(self, item: Any) -> None:
        """``item``, which is not out, wants nothing any more: neither a
        place nor its next attempt."""
        self._put_off.pop(id(item), None)
        for one in [a for a in self._asked if a.item is item]:
            self._asked.remove(one)
            one.pause.drop()
            self.requester.grants.withdraw(one.waiter)
        for entry in [e for e in self._waits if e.item is item]:
            self._waits.remove(entry)
            entry.drop()

    def standing(self, item: Any) -> str:
        """Where ``item`` stands: ``"asked"``, ``"put off"`` or ``"out"``."""
        if id(item) in self._put_off:
            return "put off"
        return "asked" if any(a.item is item for a in self._asked) else "out"

    @property
    def asks(self) -> bool:
        """Whether a place is asked for."""
        return bool(self._asked)

    @property
    def yields(self) -> bool:
        """Whether the head may ask now: nobody else does, or whoever does
        still waits and gives its entry up."""
        return not self._asked or self._asked[0].waiter.state == "waiting"

    @property
    def busy(self) -> bool:
        """Whether anything of the owner's is out, asked for or armed."""
        return bool(self._out or self._asked or self._put_off or self._waits)

    @property
    def has_posted(self) -> bool:
        """Whether an outcome is there to be taken."""
        with self._lock:
            return any(out.attempt.posted for out in self._out.values())

    def _heard(self, asked: _Asked) -> Any:
        """What became of a place asked for: what :meth:`next` hands over,
        True when it was granted and used, None to go on waiting."""
        waiter = asked.waiter
        asked.pause.attend(waiter, self.cancel)
        if waiter.state == "waiting":
            return None
        grants = self.requester.grants
        try:
            self._asked.remove(asked)
            asked.pause.drop()
            if waiter.state != "granted":
                grants.withdraw(waiter)
                return "settled", asked.item, "raised", waiter.error if waiter.error is not None else _Cancelled()
            asked.go(grants.take(waiter))
        except BaseException as exc:  # noqa: BLE001 - raised where the owner's work waits for the attempt
            grants.withdraw(waiter)  # what was granted and not taken; nothing once it was
            return "settled", asked.item, "raised", exc
        return True

    def launch(self, item: Any, activity: Any, call: Any, deadline: float, *, token: Optional[AttemptCancel] = None,
               release: Callable[[], None] = lambda: None, late: Any = None,
               grant: Any = None) -> int:
        """Put ``call`` (one ``Transport.send``) on a thread of its own, named
        after the send's ``activity``, for ``item``; returns the attempt's
        generation. Never waits for it: :meth:`next` hands its outcome over.

        ``call`` is a function of no arguments, or an object whose
        ``prepare(cancel, left)`` is called on the send's thread at the
        claim and returns that function (it is given the attempt's own cancel
        and the seconds left of its deadline); its ``observe()``, when it has
        one, is called before the time left is read; and before that its
        ``lend(decoding)``, when it has one, is given the attempt's
        :class:`~cendat.engine.permit.Decoding`, for the transport and for
        its own examination. If the call carries a
        ``send_reservation``, claiming dispatch commits it. If it has
        ``examines`` set, its ``examine(reply, cancel, at)`` is called on the
        send's thread with a reply that came in time (``at`` that moment, or
        None and ``stopped`` true when there is no time to begin); it never
        raises, and what it returns is the reply verdict's value. ``deadline`` is
        absolute, on the engine's clock. ``token`` is the attempt's cancel
        (:class:`AttemptCancel` over the mailbox's by default).

        ``release`` (the send's hold on its credential), then the activity's
        end, are the last acts of the send's thread. ``late(exception or
        None)``, when given, is told how a send that was given up on the wire
        ended (it raised, or it returned), on the send's thread, just before
        those; always, once. ``grant``, when given, is the attempt's
        :class:`~cendat.engine.scheduler.Grant`: on the send's thread, holding
        no permit, it is told how long the reply's body is as the transport
        says the reply arrived (``shrink``), and again once the attempt is
        recorded, before anything is made of the reply (``answered``; 0: there
        is no body). Only the second looks who may send next: by then the
        transport has said what the reply means for its host.

        From its entry this owns ``activity`` until the send's thread has
        taken it over: a failure or an interruption before that undoes what
        was set up, releases, ends the activity, and raises
        :class:`SendNotHandedOver`: nothing was sent. If the start was
        interrupted after the thread had taken the send over, the thread ends
        it (and the send, if it was dispatched, lingers until it returns),
        and :class:`SendNotHandedOver` says it may be on the wire."""
        crossing("the start of a send")
        attempt: Optional[_Attempt] = None
        out: Optional[_Out] = None
        count: Optional[Outstanding] = None
        life: Any = None
        try:
            self._generation += 1
            generation = self._generation
            attempt = _Attempt(token if token is not None else AttemptCancel(self.cancel), self.clock, deadline,
                               getattr(call, "send_reservation", None), generation,
                               examines=bool(getattr(call, "examines", False)), filed=True,
                               stretch=getattr(call, "stretch", None), wake=self.wake)
            count = self._me.issue()
            life = activity.life()
            thread = threading.Thread(target=life.wrap(self._carry), args=(attempt, call, activity, count, release, late, grant),
                                      name=activity.name, daemon=True)
            activity.thread = thread
            out = _Out(item, attempt, activity, count)
            with self._lock:
                self._out[generation] = out
            out.entry = self.timers.arm(deadline, self.wake, after=True, item=out, participant=self._me)
            life.start(thread)
            return generation
        except BaseException:  # noqa: BLE001 - the library's error, after the send is accounted for
            if attempt is None or attempt.take_back():
                if out is not None:
                    self._unfile(out)
                try:
                    release()
                finally:
                    try:
                        activity.end()
                    finally:
                        try:
                            if count is not None:
                                count.given_up()
                        finally:
                            if life is not None:
                                life.withdrawn()
                raise SendNotHandedOver(False) from None
            # The thread has it, and may have posted already: it ends it.
            # Its owner stops waiting, as when it unwinds. What the service
            # had sent by then is the item's to record.
            verdict, value, _ = self._detach(out)
            self._await_release(out)
            _quietly(lambda: _hold(item, verdict, bare(value)))
            _quietly(lambda: _discard(value))
            raise SendNotHandedOver(True) from None

    def _carry(self, attempt: _Attempt, call: Any, activity: Any, count: Outstanding, release: Callable[[], None],
               late: Any, grant: Any = None) -> None:
        """The send's own thread."""
        if not attempt.take():
            return  # its owner took it back and ended it: nothing to do
        try:
            self._make(attempt, call, activity, late, grant)
        finally:
            try:
                release()
            finally:
                try:
                    activity.end()
                finally:
                    count.ended()  # the place is given back

    def _make(self, attempt: _Attempt, call: Any, activity: Any, late: Any, grant: Any) -> None:
        """The send's thread, but for what it gives back last: send, say what
        the host answered, examine, and post."""
        tell = False
        try:
            try:
                activity.running()
                lend = getattr(call, "lend", None)
                if lend is not None:
                    lend(Decoding(self.permit, attempt.token,
                                  attempt.arrive if grant is None else _arriving(attempt, grant), attempt=attempt, grant=grant))
                tell = _send(attempt, call, grant)
            except BaseException as exc:  # noqa: BLE001 - recorded for the owner (or discarded if it lingers)
                tell = attempt.broke(exc)
            if grant is not None:
                _quietly(lambda: grant.answered(0 if getattr(call, "streamed", False) else _body_bytes(attempt.outcome)))
            if attempt.provisional is not None:
                try:
                    self._examine(attempt, call)
                except BaseException as exc:  # noqa: BLE001 - as above
                    attempt.found(("raised", exc))
        finally:
            # One end, whatever happened. What the send still holds of its reply,
            # which nobody took over, goes first: whoever is told of the end
            # finds nothing left of it. Then it is posted to the owner, or, refused,
            # given back here. Only then may an owner that stopped go on.
            _quietly(getattr(call, "end", _nothing))
            try:
                self.post(attempt.generation)
            except BaseException:  # noqa: BLE001 - the owner is told all the same
                self._post_unordered(attempt)
            finally:
                if not attempt.posted:
                    _quietly(attempt.drop)
                if attempt.provisional is not None:
                    attempt.provisional.set()
            if tell and late is not None:
                _quietly(lambda: late(_late_failure(attempt)))  # telling never stops the send's end

    def _examine(self, attempt: _Attempt, call: Any) -> None:
        """The send's thread: examine the reply just recorded, once its moment
        is known to be in time."""
        reply = attempt.outcome[1]
        if attempt.may_begin(self.wake):
            attempt.found(("reply", call.examine(reply, attempt.token, attempt.completed_at)))
        elif not attempt.late:
            attempt.found(("reply", call.examine(reply, attempt.token, None, stopped=True)))

    def post(self, generation: int) -> bool:
        """The send's thread: the attempt is recorded, and examined. Whether
        it was still out: then, from this step on, it is the owner's; if not,
        nothing changes."""
        crossing("a post")
        with self._lock:
            out = self._out.get(generation)
            if out is None:
                return False
            self._posted.append(generation)  # what can fail comes first: nothing is accepted by halves
            out.attempt.posted = True
        self.wake.set()
        return True

    def _post_unordered(self, attempt: _Attempt) -> None:
        """The send's thread: its post failed. If the attempt is still out, it
        is the owner's from here all the same, without a place in the order of
        posts: the owner finds it as it looks through what is out. Nothing here
        needs memory."""
        with self._lock:
            if attempt.generation in self._out:
                attempt.posted = True
        self.wake.set()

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
        ``("due", item)`` for a wait that is over. Places granted meanwhile
        are used here (:meth:`ask`), and with :attr:`one_entry` handed over as
        ``("sent", item)``; and ``("room", what)`` for what a send's thread asked
        of its owner (:meth:`call_owner`). The verdicts:
        ``("reply", value)``, ``("raised", exception)``, ``("cancelled",
        None)``, ``("deadline", None)``, ``("paused", None)``. Raises ``_Cancelled`` when the owner
        is cancelled and nothing is out any more (a reply recorded before the
        cancel is waited for until its examination has stopped); what was
        asked for then stays filed, for :meth:`stop`. And ``RuntimeError``
        when nothing is out, asked for or armed."""
        crossing("a wait for a mailbox")
        while True:
            self.wake.clear()
            now = self.clock.monotonic()
            for out in self._arrived() or list(self._out.values()):
                verdict = self._decided(out, now)
                if verdict is not None:
                    if self.requester is not None:
                        self.requester.catch_up()  # what its reply said of its host is known before it is settled
                    return ("settled", out.item, *verdict)
                self._arm_again(out)
            cancelled = self._cancelled()
            if self._asking and not cancelled:
                return "room", self._asking.popleft()
            if cancelled and not self._out:
                raise _Cancelled()
            used = False
            for asked in list(self._asked) if self._asked and not cancelled else ():
                heard = self._heard(asked)
                if heard is True:
                    if self.one_entry:
                        return "sent", asked.item
                    used = True
                elif heard is not None:
                    return heard
            if used:
                continue
            for entry in sorted(self._waits, key=Entry._order) if self._waits and not cancelled else ():
                if self.timers.is_due(entry):
                    self._waits.remove(entry)
                    return "due", entry.item
            if not self._out and not self._waits and not self._asked:
                raise RuntimeError(f"{self.name} would wait for an outcome or a time to try again, but it has no attempt "
                                   "out and nothing armed: nothing could ever wake it")
            if self._may_tell():
                self.requester.flush()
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

    def _arm_again(self, out: _Out) -> None:
        """Its deadline moved since its timer was armed, and that has fired:
        arm it for the new one (:meth:`_Attempt.due_again`). One timer a
        stretch, however many pieces renew it."""
        entry = out.entry
        if entry is not None and self.timers.is_due(entry):
            due = out.attempt.due_again(entry.due)
            if due is not None:
                out.entry = self.timers.arm(due, self.wake, after=True, item=out, participant=self._me)

    def call_owner(self, what: Any) -> None:
        """A send's thread: hand ``what`` to the owner, whatever else it waits
        for (:meth:`next` returns it as ``("room", what)``). Never waits."""
        self._asking.append(what)
        self.wake.set()

    def _decided(self, out: _Out, now: float) -> Optional[tuple]:
        """The verdict on ``out``, taken once, or None to go on waiting."""
        attempt = out.attempt
        verdict = attempt.decide(now)
        if verdict is None:
            return None
        # The finding is the item's before the attempt is off the file: from
        # one moment to the next somebody can give it back.
        _hold(out.item, *verdict)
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

    def _may_tell(self) -> bool:
        """Whether there is host news and no recorded outcome still owed.
        A post after the scan wakes the owner for another scan. With one
        request out at a time its own events precede the throttle change
        it caused. With several out, either order can occur. Another send
        can change the host before recording its outcome or replace the
        news between this check and the owner's taking it."""
        return self.requester is not None and self.requester.has_news and not any(
            out.attempt.outcome is not None for out in self._out.values())

    def _stirred(self) -> bool:
        """Read under a virtual clock's lock, with the marks of the entries
        and of the places asked for: one marked since the owner looked has
        not set ``wake`` yet."""
        return (self.wake.is_set() or bool(self._asking) or self._cancelled() or any(e.state == "due" for e in self._waits)
                or any(a.pause.stirred(a.waiter) for a in self._asked) or self._may_tell())

    def _waiting_for(self) -> str:
        return ", ".join([out.activity.name for out in self._out.values()] + ["a place to send" for _ in self._asked]
                         + [f"the time {e.due:g}" for e in self._waits])

    # -- ending -------------------------------------------------------------------------

    def stop(self) -> list:
        """The owner unwinds: every wait is dropped and every attempt out is
        given up, or, when its outcome is recorded, ended: ``(item, verdict,
        value, moment)`` for each, in the order issued (the verdict of one
        given up is ``"withdrawn"``; of one that waited for its place, last,
        ``"raised"`` with nothing: it was never sent). A posted value is the caller's to
        discard; one not posted is given as the bare reply, for its facts.
        Returns once no thread holds anything of an examination."""
        for entry in self._waits:
            _quietly(entry.drop)
        self._waits = []
        self._asking.clear()
        asked, self._asked = self._asked, []
        put_off, self._put_off = list(self._put_off.values()), {}
        for one in asked:
            _quietly(one.pause.drop)
            _quietly(lambda one=one: self.requester.grants.withdraw(one.waiter))
        outs = list(self._out.values())
        ended = [(out.item, *self._detach(out)) for out in outs]  # every one told first
        for out in outs:
            self._await_release(out)
        return ended + [(one.item, "raised", None, None) for one in asked + put_off]

    def _detach(self, out: _Out) -> tuple:
        """Take ``out`` off the file for an owner that stops: its verdict,
        value and moment (:meth:`_Attempt.end`). Whose the value is was
        decided under the lock: the owner's when it had been posted."""
        attempt = out.attempt
        with self._lock:
            self._out.pop(attempt.generation, None)
            accepted = attempt.posted
        self._unfile(out)
        attempt.give_up()  # an attempt not yet dispatched is never sent
        _quietly(attempt.token.abandon)  # an examination stops, the transport's last look refuses it
        if attempt.live:
            _quietly(out.activity.linger)
        ended = attempt.end(accepted)
        if attempt.given_up is None:
            out.count.taken()
        else:
            out.count.given_up()
        return ended

    def _await_release(self, out: _Out) -> None:
        """Wait, outside every lock, until the send's thread has given back
        what its examination held; not for a finding it had posted, which is
        this thread's already."""
        crossing("a wait for an examination to stop")
        released = out.attempt.provisional if not out.attempt.posted else None
        while released is not None and not released.is_set():
            with self.timers.parked(released.is_set, f"the examination of {out.activity.name} to stop"):
                released.wait(_RECHECK)

    def close(self) -> None:
        """Nothing of the owner's stays out, armed or subscribed. Safe to
        repeat; what is posted afterwards is dropped."""
        self.stop()
        if self.requester is not None:
            self.requester.leave()
        _unsubscribe(self.cancel, self.wake, self._unlink)
        self._unlink = None
        if self._own is not None:
            self._own.leave()


def send_one(activity: Any, call: Any, *, cancel: Any, timers: Timers, deadline: float,
             release: Callable[[], None] = lambda: None, late: Any = None, token: Optional[AttemptCancel] = None,
             grant: Any = None) -> tuple:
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
        box.launch(None, activity, call, deadline, token=token, release=release, late=late, grant=grant)
        _, _, verdict, value = box.next()
        return verdict, value


def _arriving(attempt: _Attempt, grant: Any) -> Callable[[Optional[int]], bool]:
    """The attempt's arrival, which leaves the grant only the body to count."""

    def arrive(received: Optional[int] = None) -> bool:
        wanted = attempt.arrive(received)
        if isinstance(received, int) and received >= 0:
            _quietly(lambda: grant.shrink(received))
        return wanted

    return arrive


def _body_bytes(outcome: Any) -> int:
    """How long the body of a recorded outcome's reply is."""
    n = getattr(outcome[1], "bytes", 0) if outcome is not None and outcome[0] == "reply" else 0
    return n if isinstance(n, int) and n > 0 else 0


def _late_failure(attempt: _Attempt) -> Any:
    outcome = attempt.outcome
    return outcome[1] if outcome is not None and outcome[0] == "raised" else None


def _send(attempt: _Attempt, call: Any, grant: Any = None) -> bool:
    """The send's thread, once it has taken the attempt over: look at its
    host's pause once more, observe, read the time left at the claim, prepare
    and enter the transport. Returns whether
    the run had given the attempt up when its completion was recorded."""
    attempt.paused = grant is not None and grant.paused()
    observe = getattr(call, "observe", None)
    if observe is not None and not attempt.paused:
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
