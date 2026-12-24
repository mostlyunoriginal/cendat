"""Time, as the engine sees it: the clock, the one timer queue, and who may
let a virtual clock move. Internal to engines (and to tests that drive one).

**No thread of the engine sleeps.** A wait is an :class:`Entry` of a
:class:`Timers` queue, and whoever waits parks on an event that the entry,
or a cancel, sets. An engine and its catalog share one queue
(:meth:`cendat.engine.supervisor.Supervisor.timers`). An entry is either

* a **backoff**: due once the clock reaches its time; or
* a **deadline** (``after=True``): due at the first instant *after* its
  time, so what completes exactly at a deadline is in time.

The rules of the queue:

* Whoever armed an entry drops it: one by one, or with its mailbox.
  :meth:`Timers.close` drops every one. A dropped entry never fires. It does
  not end its owner's wait: the owner's cancel does, and every closer sets
  that. What is armed after the close is dropped from the start.
* The queue never decides anything. It marks an entry due and wakes its
  owner, who looks.
* Its thread, ``cendat-timer``, is a registered ``timer`` activity, started
  by the first entry armed. It ends when nothing has been armed for
  :attr:`Timers.IDLE` seconds, and at once at the close, whatever was armed.
  It waits on a condition until the earliest entry, never in a poll, reads
  the clock outside every lock, and is started again by the next entry when
  it could not start or its clock raised. An owner also looks at its own
  entries now and then (:attr:`Timers.NET`), so that such a failure delays a
  wait and never loses it.
* Each wait is told to the clock as it is registered (:meth:`Clock.asked`),
  outside every lock; a deadline is not.

**The real clock** passes by itself. **A virtual clock** moves when a test
calls :meth:`VirtualClock.advance`, or by itself when nothing can happen
without time passing. It knows that from a register of
:class:`Participant` records: the owners of the engine's waits and sends, of
every engine on that clock. A participant holds time back

* while it is *running*;
* while it is *parked* and what it waits for has happened (``stirred``)
  though it has not run yet. An entry's mark counts, not only its event: the
  event is set after the lock is released, and an owner that looked before
  the mark may park before the set;
* in any state, while an attempt it issued is *out*
  (:class:`Outstanding`): from before the attempt's thread is started until
  its owner has taken the outcome **and** that thread has given its place
  back, or until its owner has given it up. A send a test holds at a gate is
  therefore counted, and one that lingers after its owner gave it up is not.

Any other thread (a test's, an application's) is not on the register.

**The move.** When a change leaves nobody holding time back and an entry of
a participant is live, the clock goes once to the earliest one; everything
due at that instant is marked together, in a stable order, and its owners
are made running in the same step. Two waits of 2 and 7 seconds, asked
together, end at 7. With no live entry the clock stands still: it is a pause
that the test, a returning send, a cancel or a close ends.

**One lock.** The register and the entries of every queue on a virtual clock
are guarded by the clock's one condition. It is a leaf: under it only flags
and numbers are read. No callback, no event's ``set``, no logging, no clock
method a subclass may override and no other lock is used under it. In every
handoff the taker is counted before the giver stops being counted.
"""

from __future__ import annotations

import contextlib
import logging
import math
import threading
import time
from bisect import insort
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Optional

from .supervisor import Handoff

__all__ = ["Clock", "Entry", "Outstanding", "Participant", "Timers", "VirtualClock"]

logger = logging.getLogger("cendat.engine")


class Clock:
    """The real clock: monotonic seconds for durations, UTC for timestamps."""

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def asked(self, seconds: float, cancel: Optional[Any] = None) -> None:
        """Told of each wait of the engine (its length and the token that
        ends it early) just before it is registered, on the thread that will
        wait. Nothing here; a test's clock may note it."""

    def sleep(self, seconds: float, cancel: Optional[Any] = None) -> bool:
        """Wait ``seconds``, or until ``cancel`` is cancelled. Returns True when
        the wait ended because of the cancel token. For tests and tools: the
        engine waits through :class:`Timers`."""
        if seconds <= 0:
            return bool(cancel is not None and cancel.cancelled)
        if cancel is None:
            time.sleep(seconds)
            return False
        return cancel.wait(seconds)


class Entry:
    """One time in a :class:`Timers` queue. ``state`` is ``armed``, ``due``
    or ``dropped``; it changes once, under the queue's lock. ``item`` is its
    owner's."""

    __slots__ = ("due", "after", "seq", "item", "wake", "state", "participant", "timers")

    def __init__(self, timers: "Timers", due: float, after: bool, wake: threading.Event, item: Any,
                 participant: Optional["Participant"]) -> None:
        self.timers = timers
        self.due = due
        self.after = after
        self.seq = 0
        self.item = item
        self.wake = wake
        self.state = "armed"
        self.participant = participant

    def __repr__(self) -> str:
        return f"Entry(due={self.due}, after={self.after}, {self.state})"

    def _order(self) -> tuple:
        return self.due, self.after, self.seq

    def reached(self, now: float) -> bool:
        """Whether it is due when the clock says ``now``."""
        return now > self.due if self.after else now >= self.due

    def drop(self) -> None:
        """It never fires. Safe to repeat, and once it is due."""
        self.timers.drop(self)


class _Entries:
    """The live entries of one or more queues, in the order they fall due.
    Every method is called with ``cond`` held."""

    __slots__ = ("cond", "live", "_next")

    def __init__(self, cond: threading.Condition) -> None:
        self.cond = cond
        self.live: list = []
        self._next = 0

    def add(self, entry: Entry) -> None:
        entry.seq = self._next
        self._next += 1
        insort(self.live, entry, key=Entry._order)

    def of(self, timers: "Timers") -> list:
        return [e for e in self.live if e.timers is timers]

    def drop(self, entries: list) -> None:
        for entry in entries:
            if entry.state == "armed":
                entry.state = "dropped"
                entry.item = None  # whoever still knows the entry keeps nothing alive by it
                self.live.remove(entry)
        self._gone(entries)

    def _gone(self, entries: list) -> None:
        """A queue's thread asleep towards entries that have all gone is
        woken, to go idle."""
        for entry in entries:
            if entry.timers._asleep == "entry" and not self.of(entry.timers):
                entry.timers._emptied = True
                self.cond.notify_all()
                return  # it wakes every thread that waits here

    def fall_due(self, now: float, timers: Optional["Timers"] = None) -> list:
        """Mark what is due at ``now`` (of ``timers`` only, when given) and
        make its participants running, in one step; the events to set once
        the lock is released, in order."""
        due = [e for e in self.live if e.reached(now) and (timers is None or e.timers is timers)]
        for entry in due:
            entry.state = "due"
            self.live.remove(entry)
            if entry.participant is not None:
                entry.participant._made_running()
        self._gone(due)
        return [e.wake for e in due]


class Participant:
    """An owner of waits or sends, as a virtual clock's register sees it
    (see the module docstring). On the real clock it is only a name."""

    __slots__ = ("name", "clock", "state", "out", "stirred", "waits_for", "thread")

    def __init__(self, name: str, clock: Optional["VirtualClock"]) -> None:
        self.name = name
        self.clock = clock
        self.state = "running"
        self.out = 0
        self.stirred: Callable[[], bool] = _never
        self.waits_for = ""
        self.thread: Optional[threading.Thread] = None

    def __repr__(self) -> str:
        waits = f", waiting for {self.waits_for}" if self.state == "parked" else ""
        return f"Participant({self.name!r}, {self.state}, {self.out} out{waits})"

    def _holds(self) -> bool:
        return self.out > 0 or self.state == "running" or (self.state == "parked" and self.stirred())

    def _made_running(self) -> None:
        if self.state == "parked":
            self.state = "running"

    def bind(self) -> None:
        """The calling thread is the one this participant stands for."""
        if self.clock is not None:
            self.clock._bind(self)

    def leave(self) -> None:
        """It has nothing more to do. Safe to repeat. An attempt of it that
        is still out (its thread is giving its place back) stays counted."""
        if self.clock is not None:
            self.clock._leave(self)

    def issue(self) -> "Outstanding":
        """Count one attempt out, before its thread is started."""
        if self.clock is None:
            return _UNCOUNTED
        self.clock._count(self, 1)
        return Outstanding(self)


class Outstanding:
    """One attempt that is out, as its owner's participant counts it: until
    it was :meth:`taken` and has :meth:`ended`, or was :meth:`given_up`."""

    __slots__ = ("_participant", "_open", "_lock")

    def __init__(self, participant: Participant) -> None:
        self._participant = participant
        self._open = {"taken", "ended"}
        self._lock = threading.Lock()

    def _done(self, *what: str) -> None:
        with self._lock:
            if not self._open:
                return
            self._open.difference_update(what)
            if self._open:
                return
        self._participant.clock._count(self._participant, -1)

    def taken(self) -> None:
        """Its owner has the outcome."""
        self._done("taken")

    def ended(self) -> None:
        """Its thread has given back everything it held."""
        self._done("ended")

    def given_up(self) -> None:
        """Its owner stopped waiting for it, or it was never started."""
        self._done("taken", "ended")


class _Uncounted(Outstanding):
    """What the real clock counts: nothing."""

    __slots__ = ()

    def __init__(self) -> None:
        pass

    def _done(self, *what: str) -> None:
        pass


_UNCOUNTED = _Uncounted()
_NOT_PARKED: Any = contextlib.nullcontext()


def _never() -> bool:
    return False


def _set(wakes: list) -> None:
    for wake in wakes:
        wake.set()


class VirtualClock(Clock):
    """A clock that moves only when told to (:meth:`advance`), or by itself
    to the earliest wait asked of it once nothing else can happen (see the
    module docstring). Safe to use from several threads and by several
    engines. ``slept`` holds the length of every wait asked of it, in the
    order asked."""

    def __init__(self, start: float = 0.0, *, epoch: Optional[datetime] = None) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._now = float(start)
        self._epoch = epoch or datetime(2027, 1, 1, tzinfo=timezone.utc)
        self._entries = _Entries(self._cond)
        self._register: list = []
        self._bound: dict = {}  # thread -> its participant
        self.slept: list = []

    def monotonic(self) -> float:
        with self._cond:
            return self._now

    def now(self) -> datetime:
        with self._cond:
            return self._epoch + timedelta(seconds=self._now)

    def advance(self, seconds: float) -> None:
        """Move the clock, whoever is running or held, and wake what falls
        due."""
        with self._cond:
            self._now += float(seconds)
            wakes = self._entries.fall_due(self._now)
        _set(wakes)

    def asked(self, seconds: float, cancel: Optional[Any] = None) -> None:
        with self._cond:
            self.slept.append(float(seconds))

    def sleep(self, seconds: float, cancel: Optional[Any] = None) -> bool:
        """A wait like any of the engine's: it returns at once when nothing
        on this clock holds time back."""
        return Timers(self, None).wait(seconds, cancel)

    # -- for tests ------------------------------------------------------------

    def held_back(self) -> str:
        """Who is on the register, what each waits for and what is armed: for
        the message of a wait that timed out."""
        with self._cond:
            who = [f"{p.name}: {p.state}, {p.out} out" + (f", waiting for {p.waits_for}" if p.state == "parked" else "")
                   + (" (holds time back)" if p._holds() else "") for p in self._register]
            armed = [f"{e.due:g}{' (deadline)' if e.after else ''}" for e in self._entries.live]
            now = self._now
        return f"at {now:g}; {'; '.join(who) or 'nobody on the register'}; armed: {', '.join(armed) or 'nothing'}"

    def idle(self, out: int) -> bool:
        """Whether every participant is parked with nothing to do yet, with
        exactly ``out`` attempts out: what happens next is up to one of these,
        to a time, or to somebody who is not on the register. Changes nothing.
        For a test's transport that chooses which of its sends ends next."""
        with self._cond:
            return (sum(p.out for p in self._register) == out
                    and all(p.state != "running" and not (p.state == "parked" and p.stirred()) for p in self._register))

    def settled(self, timeout: float) -> bool:
        """Wait, up to ``timeout`` real seconds, until nobody holds time back;
        whether nobody does."""
        end = time.monotonic() + timeout
        with self._cond:
            while any(p._holds() for p in self._register):
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(min(left, 0.01))  # a flag that stirs an owner notifies nobody here
            return True

    # -- the register: each change is one step under the condition ---------------

    def _join(self, participant: Participant) -> None:
        with self._cond:
            self._register.append(participant)

    def _bind(self, participant: Participant) -> None:
        with self._cond:
            participant.thread = threading.current_thread()
            self._bound[participant.thread] = participant

    def _current(self) -> Optional[Participant]:
        with self._cond:
            return self._bound.get(threading.current_thread())

    def _leave(self, participant: Participant) -> None:
        with self._cond:
            participant.state = "left"
            if self._bound.get(participant.thread) is participant:
                del self._bound[participant.thread]
            wakes = self._changed()
        _set(wakes)

    def _park(self, participant: Participant, stirred: Callable[[], bool], waits_for: str) -> None:
        with self._cond:
            participant.state, participant.stirred, participant.waits_for = "parked", stirred, waits_for
            wakes = self._changed()
        _set(wakes)

    def _resume(self, participant: Participant) -> None:
        with self._cond:
            participant.state, participant.stirred, participant.waits_for = "running", _never, ""

    def _count(self, participant: Participant, by: int) -> None:
        with self._cond:
            participant.out += by
            wakes = self._changed()
        _set(wakes)

    def _changed(self) -> list:
        """The move, if nobody holds time back now; the events to set."""
        self._register = [p for p in self._register if p.state != "left" or p.out]
        if any(p._holds() for p in self._register):
            return []
        first = next((e for e in self._entries.live if e.participant is not None), None)
        if first is None:
            return []
        self._now = max(self._now, math.nextafter(first.due, math.inf) if first.after else first.due)
        return self._entries.fall_due(self._now)


class Timers:
    """The timer queue of one register on one clock (see the module
    docstring), and how its owners join a virtual clock's register.
    ``supervisor`` registers the queue's thread; without one there is no
    thread, and each owner looks after its own entries."""

    #: How long, in real seconds, the thread waits with nothing armed before
    #: it ends.
    IDLE = 0.2
    #: How long, in real seconds, a wait goes on before it looks again by
    #: itself. Nothing depends on it for progress.
    NET = 0.25
    #: The least the thread waits for a time not reached yet: a clock may
    #: tick no faster, and a shorter wait would spin.
    LEAST = 0.001
    #: The name of the thread and of its activity.
    NAME = "cendat-timer"

    def __init__(self, clock: Any, supervisor: Any, *, closed: bool = False) -> None:
        self.clock = clock
        self._supervisor = supervisor
        self._virtual: Optional[VirtualClock] = clock if isinstance(clock, VirtualClock) else None
        self._entries = _Entries(threading.Condition(threading.Lock())) if self._virtual is None else clock._entries
        self._cond = self._entries.cond
        self._closed = closed
        self._running = False
        #: What the thread is asleep for: None (it is not), ``"idle"`` or
        #: ``"entry"``; and until when, on the real clock.
        self._asleep: Optional[str] = None
        self._until = 0.0
        #: It was woken because what it slept towards had all gone.
        self._emptied = False

    @property
    def running(self) -> bool:
        return self._running

    # -- entries ----------------------------------------------------------------

    def arm(self, due: float, wake: threading.Event, *, after: bool = False, item: Any = None,
            participant: Optional[Participant] = None) -> Entry:
        """Set ``wake`` once the clock reaches ``due`` (once it is past it,
        with ``after``). On a virtual clock only an entry with a
        ``participant`` makes the clock move by itself."""
        entry = Entry(self, float(due), after, wake, item, participant)
        wakes: list = []
        with self._cond:
            if self._closed:
                entry.state = "dropped"
                return entry
            self._entries.add(entry)
            if self._virtual is not None:
                wakes = self._entries.fall_due(self._virtual._now, self)
            elif self._asleep is not None and entry.due < self._until:
                self._cond.notify_all()
            start = not self._running and self._supervisor is not None
            if start:
                self._running = True
        _set(wakes)
        if start:
            self._start()
        return entry

    def drop(self, *entries: Entry) -> None:
        """Those entries never fire."""
        with self._cond:
            self._entries.drop(list(entries))
            wakes = self._virtual._changed() if self._virtual is not None else []
        _set(wakes)

    def forget(self, item: Any) -> None:
        """Drop every entry armed for ``item`` (the object itself): how an
        arming is undone whose entry was never received."""
        with self._cond:
            self._entries.drop([e for e in self._entries.of(self) if e.item is item])
            wakes = self._virtual._changed() if self._virtual is not None else []
        _set(wakes)

    def close(self) -> None:
        """Drop every entry and end the thread. Never waits for the clock."""
        with self._cond:
            self._closed = True
            self._entries.drop(self._entries.of(self))
            self._cond.notify_all()
            wakes = self._virtual._changed() if self._virtual is not None else []
        _set(wakes)

    def entries(self) -> tuple:
        """The live entries of this queue."""
        with self._cond:
            return tuple(self._entries.of(self))

    def is_due(self, entry: Entry) -> bool:
        """Whether ``entry`` fell due. Its owner asks: on the real clock it
        reads the clock itself, so a queue without a thread still ends its
        waits."""
        if entry.state == "armed" and self._virtual is None and entry.reached(self.clock.monotonic()):
            with self._cond:
                if entry.state == "armed":
                    entry.state = "due"
                    self._entries.live.remove(entry)
        return entry.state == "due"

    # -- waiting --------------------------------------------------------------------

    def asked(self, seconds: float, cancel: Any = None) -> None:
        """Tell the clock of a wait about to be registered."""
        told = getattr(self.clock, "asked", None)
        if told is not None:
            told(float(seconds), cancel)

    def wait(self, seconds: float, cancel: Any = None) -> bool:
        """Wait ``seconds`` on the clock, parked, or until ``cancel`` is
        cancelled; whether it is (then nothing is registered if it already
        was)."""
        if cancel is not None and cancel.cancelled:
            return True
        self.asked(seconds, cancel)
        if seconds <= 0:
            return bool(cancel is not None and cancel.cancelled)
        wake = threading.Event()
        subscribe = getattr(cancel, "on_cancel", None)
        with self.joined("a wait") as me:
            unlink = subscribe(wake.set) if subscribe is not None else None
            entry = None
            try:
                entry = self.arm(self.clock.monotonic() + seconds, wake, item=wake, participant=me)
                while True:
                    wake.clear()
                    if cancel is not None and cancel.cancelled:
                        return True
                    if self.is_due(entry):
                        return False
                    if entry.state == "dropped" and cancel is None:
                        return True  # the queue was closed, and nothing else would end this
                    with self.parked(lambda: wake.is_set() or entry.state == "due" or (
                            cancel is not None and cancel.cancelled), "its time"):
                        wake.wait(self.NET)
            finally:
                if entry is not None:
                    entry.drop()
                else:
                    self.forget(wake)
                if unlink is not None:
                    unlink()

    # -- the register ------------------------------------------------------------------

    def join(self, name: str) -> Participant:
        """A new participant, running, not bound to a thread yet: for whoever
        starts the thread it will stand for."""
        participant = Participant(name, self._virtual)
        if self._virtual is not None:
            self._virtual._join(participant)
        return participant

    def current(self) -> Optional[Participant]:
        """The calling thread's participant, if it has one."""
        return self._virtual._current() if self._virtual is not None else None

    @contextlib.contextmanager
    def joined(self, name: str) -> Iterator[Participant]:
        """The calling thread's participant; one made for the length of the
        block when it has none."""
        mine = self.current()
        if mine is not None:
            yield mine
            return
        mine = self.join(name)
        try:
            mine.bind()
            yield mine
        finally:
            mine.leave()

    def parked(self, stirred: Callable[[], bool], waits_for: Any) -> Any:
        """While inside, the calling thread's participant (if it has one) is
        parked. ``stirred`` says whether what it waits for has happened; it
        is called under the clock's lock and only reads flags. ``waits_for``
        says what that is: a text, or a function that gives one."""
        mine = self.current()
        if mine is None:
            return _NOT_PARKED
        return self._parked(mine, stirred, waits_for if isinstance(waits_for, str) else waits_for())

    @contextlib.contextmanager
    def _parked(self, mine: Participant, stirred: Callable[[], bool], waits_for: str) -> Iterator[None]:
        self._virtual._park(mine, stirred, waits_for)
        try:
            yield
        finally:
            self._virtual._resume(mine)

    # -- the thread -----------------------------------------------------------------------

    def _start(self) -> None:
        # Registered before its thread starts; started outside every lock.
        # Until the thread has taken the activity over, a failure here
        # (making the hand-over included) ends it and marks the queue's
        # thread not running, so that the next entry armed starts one. Once
        # the thread has taken it over, only the thread ends it.
        handoff = None
        activity = None
        life = None
        try:
            handoff = Handoff()
            activity = self._supervisor.register("timer", self.NAME)
            life = self._supervisor.life()
            thread = threading.Thread(target=life.wrap(self._loop), args=(activity, handoff), name=self.NAME, daemon=True)
            activity.thread = thread
            life.start(thread)
        except BaseException:  # noqa: BLE001 - each owner then looks after its own entries
            if handoff is None or handoff.take_back():
                self._stopped()
                if activity is not None:
                    activity.end()
                if life is not None:
                    life.withdrawn()

    def _stopped(self) -> None:
        with self._cond:
            self._running = False
            self._asleep = None

    def _loop(self, activity: Any, handoff: Any) -> None:
        if not handoff.take():
            return
        try:
            activity.running()
            self._watch()  # marks the thread stopped, under the lock, as it ends
        except BaseException as exc:  # noqa: BLE001 - the thread ends; the next entry armed starts another
            self._stopped()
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
        """The thread's work. The decision to end and the mark that it is
        not running are one step: an entry armed after it starts another."""
        idled = False
        while True:
            now = self.clock.monotonic()  # outside the lock: a clock may be slow
            with self._cond:
                wakes = self._entries.fall_due(now, self)
                if not wakes:
                    # The earliest, by its time alone: a sleeping thread
                    # keeps no entry, nor what it was for, alive.
                    nearest = next((e.due for e in self._entries.live if e.timers is self), None)
                    if self._closed or (idled and nearest is None):
                        self._running = False
                        return
                    # Work that sends one request after another arms and drops
                    # a deadline for each. Woken by such a drop, the thread
                    # idles before it sleeps towards an entry again, so it is
                    # not woken once a request; a nearer entry still wakes it.
                    idle = nearest is None or (
                        self._emptied and (self._virtual is not None or nearest > now + self.IDLE))
                    self._emptied = False
                    self._asleep = "idle" if idle else "entry"
                    if idle:
                        self._until = now + self.IDLE
                        idled = not self._cond.wait(self.IDLE)
                    elif self._virtual is not None:
                        idled = False
                        self._cond.wait()  # the clock's own move marks what is due
                    else:
                        idled = False
                        self._until = nearest
                        self._cond.wait(min(max(self.LEAST, nearest - now), threading.TIMEOUT_MAX))
                    self._asleep = None
            _set(wakes)
