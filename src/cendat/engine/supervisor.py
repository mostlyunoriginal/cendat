"""The engine's supervisor: one register of everything the engine owns
while it works. Internal to engines.

One :class:`Supervisor` per engine. It is in one of three states:

* ``open``: work is admitted;
* ``closing``: ``close()`` has begun; nothing new is admitted, and what is
  registered is ending;
* ``closed``: ``close()`` has begun, the register is empty and every
  thread the engine started has returned. Final: the state never changes
  again, and nothing is registered into it.

**Threads are tracked until they return.** An activity ends as the last act
of its thread, and the thread then returns; a thread whose activity its
starter took back (its start failed or was interrupted after the thread
came up) is the engine's too, and does nothing but return. Every thread the
engine starts is tracked from the call of its ``start()`` until it has
marked itself returned (:class:`ThreadLife`; a start that raises an
ordinary exception made no thread and is forgotten), and a thread that
ended its activity but was started otherwise is tracked while it is alive
(:meth:`Supervisor.ended_threads`): while one is alive the state stays
``closing``, and ``close()`` joins it within its time and names it if it is
still alive. An empty report therefore means that nothing of the engine is
running.

**The register.** Every activity the engine owns is an :class:`Activity` on
the register, with a kind (:data:`KINDS`), a name a person can read (the
name ``close()`` reports, and the name of the thread that carries it), the
run it belongs to (if any) and a state:

* ``registered``: admitted, and whatever carries it has not begun (a thread
  not started yet, or whose start is slow);
* ``running``: its thread, or its caller, is at work;
* ``ended``: it has ended and is no longer on the register.

The kinds:

* ``run``: the thread that carries a run from its start to its terminal
  state;
* ``events``: the thread that delivers one run's (or one preview's) events;
  running from the moment it begins delivering;
* ``preview``: a ``plan()`` call in progress, on its caller's thread, from
  before its first act (reading the metadata) until it returns or raises;
* ``send``: one send, from its reservation (before ``Transport.send`` is
  entered) until its thread has ended it: it returned or raised, or it was
  given up before it was dispatched and so never became a request. A send
  whose run stopped waiting for it (the run was cancelled, or the send
  passed its deadline) stays on the register, *lingering*, until it really
  returns; it keeps its place under the engine's limit on sends in flight
  meanwhile. Only a grant (:attr:`Supervisor.grants`), or
  :meth:`Supervisor.admit_send`, registers one;
* ``timer``: the engine's one timer, ``cendat-timer``, which wakes whoever
  waits for a time on the engine's clock, a send's deadline or a backoff
  (:class:`~cendat.engine.clock.Timers`);
* ``helper``: a thread the engine starts for cancel callbacks.
* ``fetch``: one metadata fetch of the catalog, carried by a thread of its
  own and shared by every caller who asks for that endpoint
  (:class:`~cendat.engine.catalog.MetadataCatalog`); a caller that stops
  waiting does not end it.

An activity is registered before whatever carries it is started, and it
ends itself when it truly ends (the last act of its thread, the return of
its send, the return of its ``plan()`` call), never when someone stops
waiting for it. **The hand-over** (:class:`Handoff`): from the moment an
activity is registered until its thread has taken it over, the starter owns
it; a start that fails, or is interrupted, before the thread has taken it
over is taken back by the starter, which ends it (the thread, if it comes
up after all, then does nothing); once the thread has taken it over, only
the thread ends it.

**Admission is one decision.** :meth:`Supervisor.admit` registers an
activity and admits it in one step while the supervisor is open, and
refuses (``RunStateError``, ``run.bad_state``) once it is closing or closed.
A preview's plan is returned only if :meth:`Supervisor.commit` finds the
supervisor still open: a ``close()`` that began first wins.

**It never blocks.** Under its lock it only reads and writes the register:
it never starts or joins a thread, calls a callback, a caller's predicate or
a clock, or waits on a gate while holding it. Its waits
(:meth:`Supervisor.wait_empty`, :meth:`Supervisor.wait_changed` and
:meth:`Supervisor.wait_until`) wait on its condition, which releases the
lock while waiting, and evaluate whatever they are given outside it.

**Registration is all or nothing.** An activity becomes visible on the
register, and a send is counted, in one step that either completes or
leaves nothing behind; whoever registers an activity is given it and owns
it from that moment until its thread has taken it over (:class:`Handoff`).

**Closers do not wait for each other.** A thread inside ``close()`` is a
closer (:meth:`Supervisor.closer`); another closer does not wait for the
activity that thread carries (a delivery thread whose callback is closing
the engine), and names it.

**Places to send.** The register's :attr:`Supervisor.grants`
(:class:`~cendat.engine.scheduler.Grants`) gives every place under the limit,
in turn, in one decision with the register's own state. Closing refuses at
once whoever waits there.

**The timers.** Whoever shares a register and a clock shares one queue of
timed waits (:meth:`Supervisor.timers`, :class:`~cendat.engine.clock.Timers`).
Closing drops every entry of it and ends its thread; what waited there is
ended by its cancel, which the closer sets.
"""

from __future__ import annotations

import contextlib
import threading
import time
from typing import Any, Callable, Iterator, Optional

from cendat.contracts import RunStateError
from cendat.contracts.settings import DEFAULT_BYTES_IN_FLIGHT

from .work import _issue

__all__ = ["Activity", "Handoff", "KINDS", "STATES", "Supervisor", "SupervisorClosing", "ThreadLife"]

OPEN, CLOSING, CLOSED = "open", "closing", "closed"
_monotonic = time.monotonic
#: What an activity is.
KINDS = ("run", "events", "preview", "send", "timer", "helper", "fetch")
#: Where an activity is in its life.
STATES = ("registered", "running", "ended")


class SupervisorClosing(Exception):
    """A send was not admitted: the supervisor is closing or closed."""


def _closed_engine() -> RunStateError:
    return RunStateError(_issue("run.bad_state", "This engine has been closed."))


class Handoff:
    """Who ends an activity whose thread is being started (see the module
    docstring). The thread calls :meth:`take` as its first act; a starter
    whose ``Thread`` could not be made or started, or whose start was
    interrupted, calls :meth:`take_back`. Exactly one of them wins, under
    one lock: the winner of ``take`` runs the activity and ends it; the
    winner of ``take_back`` ends it, and the thread, if it comes up after
    all, returns at once without touching it."""

    __slots__ = ("_lock", "_state")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = "offered"

    def take(self) -> bool:
        """The thread's first act: whether it now owns the activity."""
        with self._lock:
            if self._state == "offered":
                self._state = "taken"
                return True
            return False

    def take_back(self) -> bool:
        """The starter's, after a failed or interrupted start: whether the
        starter owns the activity again (the thread had not taken it)."""
        with self._lock:
            if self._state == "offered":
                self._state = "withdrawn"
                return True
            return False


class ThreadLife:
    """The life of one thread the engine starts, from the call of its
    ``start()`` until the thread marks itself returned (see the module
    docstring). Made by :meth:`Supervisor.life`; the thread is made with
    :meth:`wrap` of its target, and started with :meth:`start`.

    ``Thread.is_alive()`` cannot tell a thread that has not announced itself
    yet from one that has finished, so the thread settles its own life: the
    wrapper around its target marks it returned in a ``finally``, as the
    last act of the target. The thread counts as alive from the call of
    :meth:`start` until it has marked itself returned (and, after that,
    while ``is_alive()`` still says so). A start that raises an ordinary
    exception made no thread (``RuntimeError: can't start new thread``):
    the life is forgotten. A start that is interrupted may or may not have
    made one: the life is kept until the thread, if there is one, marks
    itself returned. An interruption that arrives before the native thread
    was asked for (a few instructions at the top of ``Thread.start()``)
    therefore leaves a life no thread will settle. A starter whose thread
    does nothing once its start was taken back (a send's, the timer's, a
    delivery's, a helper's, a boundary fetch's) says so (:meth:`withdrawn`),
    and the life of a thread that shows no sign of having come up is dropped.
    Where a starter does not, the engine stays ``closing``, naming it."""

    __slots__ = ("_supervisor", "thread", "returned")

    def __init__(self, supervisor: "Supervisor") -> None:
        self._supervisor = supervisor
        self.thread: Optional[threading.Thread] = None
        self.returned = threading.Event()

    def __repr__(self) -> str:
        name = self.thread.name if self.thread is not None else None
        return f"ThreadLife({name!r}, {'returned' if self.returned.is_set() else 'alive'})"

    @property
    def name(self) -> str:
        return self.thread.name if self.thread is not None else ""

    def wrap(self, target: Callable[..., Any]) -> Callable[..., Any]:
        """``target``, marking the life returned as its last act."""

        def run(*args: Any, **kwargs: Any) -> Any:
            try:
                return target(*args, **kwargs)
            finally:
                self.mark_returned()

        return run

    def mark_returned(self) -> None:
        """The thread's last act: it has returned from its work."""
        self._supervisor._returned(self)

    def start(self, thread: threading.Thread) -> None:
        """Start ``thread``, tracked from this call. An ordinary exception
        from ``start()`` (no thread was made) forgets it and is raised; an
        interruption is raised and leaves it tracked."""
        self.thread = thread
        self._supervisor._track(self)
        try:
            thread.start()
        except Exception:
            self._supervisor._forget(self)
            raise

    def withdrawn(self) -> None:
        """The starter took the start back: the thread, if there is one, does
        nothing but return. One that came up is still waited for. One that
        shows no sign of it (no identity, not alive) is not: either there is
        none, and nothing would ever settle its life, or the system has yet to
        run its first instruction, and it returns as it does."""
        thread = self.thread
        if thread is not None and thread.ident is None and not thread.is_alive():
            self._supervisor._forget(self)

    def alive(self) -> bool:
        """Started (or being started) and not yet returned."""
        thread = self.thread
        return thread is not None and (not self.returned.is_set() or thread.is_alive())

    def join(self, timeout: float) -> None:
        """Wait up to ``timeout`` seconds for the thread to return."""
        end = _monotonic() + max(0.0, timeout)
        self.returned.wait(max(0.0, timeout))
        thread = self.thread
        if thread is not None and self.returned.is_set():
            thread.join(max(0.0, end - _monotonic()))


class Activity:
    """One thing the engine owns, on its supervisor's register (see the
    module docstring). ``cancel`` is the cancel token ``close()`` cancels for
    it (a run's, a preview's, or a send's run's), or None. ``thread`` is the
    thread that carries it, when known: ``close()`` never waits for the
    caller's own activity."""

    __slots__ = ("kind", "name", "run_id", "cancel", "thread", "state", "lingering", "grant", "_supervisor")

    def __init__(self, supervisor: "Supervisor", kind: str, name: str, run_id: Optional[str], cancel: Any,
                 thread: Optional[threading.Thread]) -> None:
        self._supervisor = supervisor
        self.kind = kind
        self.name = name
        self.run_id = run_id
        self.cancel = cancel
        self.thread = thread
        self.state = "registered"
        self.lingering = False
        self.grant: Any = None  # what a send was granted (cendat.engine.scheduler), given back as it ends

    def __repr__(self) -> str:
        extra = ", lingering" if self.lingering else ""
        return f"Activity({self.kind}, {self.name!r}, {self.state}{extra})"

    def running(self) -> None:
        """Its thread (or its caller) has begun."""
        self._supervisor._mark_running(self)

    def linger(self) -> None:
        """A send whose run stopped waiting for it: it stays on the register
        until it returns."""
        self._supervisor._mark_lingering(self)

    def end(self) -> None:
        """It has truly ended: off the register. Safe to repeat."""
        self._supervisor._end(self)

    def life(self) -> "ThreadLife":
        """A :class:`ThreadLife` on this activity's supervisor, for the
        thread that will carry it."""
        return self._supervisor.life()

    @property
    def ended(self) -> bool:
        return self.state == "ended"


class Supervisor:
    """The register of one engine and its admission (see the module
    docstring). ``send_limit`` is the most sends that may be on the register
    at once, lingering ones included (``EngineSettings.max_in_flight``);
    ``bytes_in_flight`` the engine's limit on bytes for replies
    (``EngineSettings.bytes_in_flight``)."""

    #: How often, in real seconds, a wait looks again by itself: a thread's
    #: return, and what a predicate reads beyond the register, announce
    #: nothing.
    TICK = 0.01

    def __init__(self, send_limit: int, bytes_in_flight: int = DEFAULT_BYTES_IN_FLIGHT) -> None:
        from .scheduler import Grants

        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._state = OPEN
        self._register: dict = {}  # id(activity) -> activity, in the order registered
        self._send_limit = int(send_limit)
        self._sends = 0
        self._peak_sends = 0
        #: Threads the engine started whose activity has ended (as their
        #: last act, or taken back by their starter) and that may not have
        #: returned yet.
        self._ending: list = []
        #: The lives of the threads the engine started (ThreadLife), from
        #: the call of their start() until they have returned.
        self._lives: list = []
        #: Threads inside close() now, and how many times.
        self._closers: dict = {}
        #: Events set at every change, for waits that also wake on
        #: something else (a cancel).
        self._wakes: set = set()
        #: Changes with every change a wait may be waiting for.
        self._version = 0
        #: The queues of timed waits, one for each clock.
        self._timers: list = []
        #: The one queue that gives every place to send
        #: (:class:`~cendat.engine.scheduler.Grants`), under this lock.
        self.grants = Grants(self, bytes_in_flight)

    # -- reading ---------------------------------------------------------------

    @property
    def state(self) -> str:
        """``open``, ``closing`` or ``closed``."""
        with self._lock:
            self._settle()
            return self._state

    @property
    def is_open(self) -> bool:
        return self._state == OPEN

    @property
    def send_limit(self) -> int:
        return self._send_limit

    def set_send_limit(self, limit: int) -> None:
        """Change the limit: whoever waits for a place is granted it at once
        when it is raised; no send is interrupted when it is lowered."""
        with self.grants.counted():
            with self._lock:
                self._send_limit = int(limit)
                self._changed_now()
            self.grants.look()

    def snapshot(self) -> tuple:
        """Every activity on the register now, in the order registered."""
        with self._lock:
            return tuple(self._register.values())

    def names(self) -> tuple:
        """The names of every activity on the register now."""
        with self._lock:
            return tuple(a.name for a in self._register.values())

    def count(self, kind: Optional[str] = None) -> int:
        """How many activities (of ``kind``) are on the register now."""
        with self._lock:
            if kind == "send":
                return self._sends
            return sum(1 for a in self._register.values() if kind is None or a.kind == kind)

    def peak_sends(self, *, reset: bool = False) -> int:
        """The most sends on the register at once (since the last reset)."""
        with self._lock:
            peak = self._peak_sends
            if reset:
                self._peak_sends = self._sends
            return peak

    # -- under the lock ------------------------------------------------------------

    def _changed_now(self) -> None:
        """Something a wait may be waiting for has changed. Called with the
        lock held."""
        self._version += 1
        self._changed.notify_all()
        for wake in self._wakes:
            wake.set()

    def _settle(self) -> None:
        """Forget the tracked threads that have returned, and move from
        ``closing`` to ``closed`` once the register is empty and none is
        alive. Called with the lock held; it only reads each thread's
        flag, never waits."""
        if self._ending:
            self._ending = [t for t in self._ending if t.is_alive()]
        if self._lives:
            self._lives = [life for life in self._lives if life.alive()]
        if (self._state == CLOSING and not self._register and not self._ending and not self._lives
                and not self.grants._refused):
            self._state = CLOSED
            self._changed_now()

    # -- the timers ----------------------------------------------------------------

    def timers(self, clock: Any) -> Any:
        """The one queue of timed waits on ``clock``
        (:class:`~cendat.engine.clock.Timers`) of everything on this
        register: made when first asked for."""
        from .clock import Timers

        with self._lock:
            for timers in self._timers:
                if timers.clock is clock:
                    return timers
            timers = Timers(clock, self, closed=self._state != OPEN)
            self._timers.append(timers)
            return timers

    def _virtual_timers(self) -> list:
        """One queue of each virtual clock. Called with the lock held."""
        return [t for t in self._timers if t._virtual is not None]

    # -- the threads' lives ------------------------------------------------------

    def life(self) -> ThreadLife:
        """A new :class:`ThreadLife`, not tracked until its ``start()``."""
        return ThreadLife(self)

    def _track(self, life: ThreadLife) -> None:
        with self._changed:
            self._lives.append(life)
            self._changed_now()

    def _forget(self, life: ThreadLife) -> None:
        with self._changed:
            self._lives = [x for x in self._lives if x is not life]
            self._changed_now()
            self._settle()

    def _returned(self, life: ThreadLife) -> None:
        with self._changed:
            life.returned.set()
            self._changed_now()
            self._settle()

    def lives(self) -> tuple:
        """The lives of the engine's threads that may not have returned
        yet (:class:`ThreadLife`)."""
        with self._lock:
            self._settle()
            return tuple(self._lives)

    # -- admission ---------------------------------------------------------------

    def _add(self, kind: str, name: str, run_id: Optional[str], cancel: Any, thread: Optional[threading.Thread]) -> Activity:
        """Put an activity on the register, all or nothing: what can fail
        is done before anything is visible, and a failure while it is made
        visible takes it off again. Called with the lock held."""
        if kind not in KINDS:
            raise ValueError(f"an activity's kind is one of {KINDS}")
        activity = Activity(self, kind, name, run_id, cancel, thread)
        key = id(activity)
        sends, peak = self._sends, self._peak_sends
        new_sends = sends + 1 if kind == "send" else sends
        new_peak = max(peak, new_sends)
        try:
            self._register[key] = activity
            self._sends = new_sends
            self._peak_sends = new_peak
        except BaseException:
            if self._register.get(key) is activity:
                del self._register[key]
            self._sends, self._peak_sends = sends, peak
            raise
        self._changed_now()
        return activity

    def _take_off(self, activities: list) -> None:
        """Undo :meth:`_add` for ``activities`` that :meth:`admit` added in
        the same locked step and never handed to anyone (or the queue for
        places, which counts its own send). Called with the lock held."""
        for activity in activities:
            del self._register[id(activity)]
            activity.state = "ended"
        self._changed_now()

    def admit(self, *specs: tuple, run_id: Optional[str] = None) -> tuple:
        """Register and admit, in one step, every activity of ``specs``
        (``(kind, name, cancel, thread)`` each) while open; ``RunStateError``
        (``run.bad_state``), registering nothing, once closing or closed.
        Never a ``send`` (``ValueError``): only :meth:`admit_send` counts
        one against the limit. All or nothing: a failure registers none."""
        if any(spec[0] == "send" for spec in specs):
            raise ValueError("a send is admitted by admit_send(), under the limit")
        with self._lock:
            if self._state != OPEN:
                raise _closed_engine()
            added: list = []
            try:
                for kind, name, cancel, thread in specs:
                    added.append(self._add(kind, name, run_id, cancel, thread))
                return tuple(added)
            except BaseException:
                self._take_off(added)
                raise

    def register(self, kind: str, name: str, *, run_id: Optional[str] = None, cancel: Any = None,
                 thread: Optional[threading.Thread] = None) -> Activity:
        """Register a helper of work already admitted (a timer) while open
        or closing; never a ``send`` (``ValueError``); ``RunStateError``
        (``run.bad_state``) once closed: closed is final."""
        if kind == "send":
            raise ValueError("a send is admitted by admit_send(), under the limit")
        with self._lock:
            self._settle()
            if self._state == CLOSED:
                raise _closed_engine()
            return self._add(kind, name, run_id, cancel, thread)

    def admit_send(self, name: str, *, run_id: Optional[str], cancel: Any) -> Optional[Activity]:
        """Register a send while open and under the limit; None when the
        limit is reached (every place is held, lingering sends included);
        :class:`SupervisorClosing` once closing or closed. For tests and
        tools that take a place directly: it stands in no queue, and counts
        for no host and no bytes. The engine's own requests ask
        :attr:`grants`."""
        with self._lock:
            if self._state != OPEN:
                raise SupervisorClosing()
            if self._sends >= self._send_limit:
                return None
            return self._add("send", name, run_id, cancel, None)

    def commit(self, activity: Activity) -> bool:
        """The decision that publishes a preview's plan: True while open (the
        plan is returned), False once ``close()`` has begun (close wins)."""
        with self._lock:
            return self._state == OPEN and id(activity) in self._register

    # -- changing an activity ---------------------------------------------------

    def _mark_running(self, activity: Activity) -> None:
        with self._lock:
            if activity.state == "registered":
                activity.state = "running"
                if activity.thread is None:
                    activity.thread = threading.current_thread()
                self._changed_now()

    def _mark_lingering(self, activity: Activity) -> None:
        with self._lock:
            if activity.state != "ended":
                activity.lingering = True
                if activity.grant is not None:
                    activity.grant.linger()
                self._changed_now()
        self.grants.look()

    def _end(self, activity: Activity) -> None:
        if activity.kind != "send":
            self._ended(activity)
            return
        with self.grants.counted():  # before its place is free, until who takes it is decided
            if self._ended(activity):
                self.grants.look()

    def _ended(self, activity: Activity) -> bool:
        """Take ``activity`` off the register: whether it was there."""
        with self._changed:
            if self._register.pop(id(activity), None) is None:
                return False
            activity.state = "ended"
            if activity.kind == "send":
                self._sends -= 1
                self.grants._ended(activity)
            thread = activity.thread
            # The thread is the engine's until it returns: tracked whether
            # it ends its own activity (its last act) or its starter took
            # the activity back while the thread was coming up. The engine
            # starts its threads as daemon threads; a preview's thread, and
            # any other caller's thread, is the caller's.
            if (activity.kind != "preview" and thread is not None and thread.daemon and thread not in self._ending
                    and (thread is threading.current_thread() or thread.is_alive())):
                self._ending.append(thread)
            self._changed_now()
            self._settle()
            return True

    # -- closing -----------------------------------------------------------------

    def begin_close(self) -> tuple:
        """Move to ``closing`` (``closed`` at once when nothing is
        registered and no thread of the engine is alive): admission stops.
        Returns the cancel tokens of everything registered, each once."""
        return self.begin_close_with_helper(None)[0]

    def begin_close_with_helper(self, helper: Optional[str]) -> tuple:
        """:meth:`begin_close`, and in the same locked step, when ``helper``
        (a name) is given and some token returned is not cancelled yet, a
        ``helper`` activity registered for the closer's cancel callbacks:
        the supervisor cannot reach ``closed`` before the closer has ended
        it (started its thread, or found nothing to run). Whoever waits for a
        place to send is refused in that step too. Every timed wait
        is then dropped. Returns ``(tokens, helper activity or None)``."""
        wakes: list = []
        with self._changed:
            if self._state == OPEN:
                self._state = CLOSING
                wakes = self.grants._close()
                self._changed_now()
                self._settle()
            tokens, seen = [], set()
            for activity in self._register.values():
                token = activity.cancel
                if token is not None and id(token) not in seen:
                    seen.add(id(token))
                    tokens.append(token)
            reserved = None
            if helper is not None and self._state == CLOSING and any(not t.cancelled for t in tokens):
                reserved = self._add("helper", helper, None, None, None)
            queues = tuple(self._timers)
        for wake in wakes:  # outside the lock
            wake.set()
        for timers in queues:
            timers.close()
        return tuple(tokens), reserved

    @contextlib.contextmanager
    def closer(self, thread: Optional[threading.Thread] = None) -> Iterator[None]:
        """While inside, ``thread`` (the calling thread by default) is
        closing the engine: another closer does not wait for the activity it
        carries (see :meth:`wait_empty`)."""
        thread = thread or threading.current_thread()
        with self._changed:
            self._closers[thread] = self._closers.get(thread, 0) + 1
            self._changed_now()
        try:
            yield
        finally:
            with self._changed:
                left = self._closers.get(thread, 1) - 1
                if left:
                    self._closers[thread] = left
                else:
                    self._closers.pop(thread, None)
                self._changed_now()

    def _excluded(self, caller: threading.Thread) -> tuple:
        """What ``close()`` called on ``caller`` neither waits for nor
        reports (the caller's own activities), and what it does not wait for
        but still reports (the activity of another thread that is itself
        closing the engine, and a preview whose events the caller, or such a
        closer, delivers: the preview waits for them). Called with the lock
        held."""
        own = {key for key, a in self._register.items() if a.thread is caller}
        closing = {key for key, a in self._register.items()
                   if key not in own and a.thread is not None and a.thread in self._closers}
        runs = {self._register[key].run_id for key in own | closing if self._register[key].kind == "events"}
        delivered = {key for key, a in self._register.items()
                     if a.kind == "preview" and a.run_id in runs and key not in own}
        return own, closing | delivered

    def wait_empty(self, remaining: Callable[[], float], caller: Optional[threading.Thread] = None) -> tuple:
        """Wait until nothing is registered but what ``caller`` must not wait
        for (see :meth:`_excluded`), or until ``remaining()`` reaches zero;
        the lock is released while waiting, and ``remaining`` is called
        outside it. Returns the names of everything still registered then,
        but the caller's own, in the order registered: the activity of
        another closer, and a preview whose events the caller (or another
        closer) delivers, are not waited for, and are reported. A send that
        waited for its place and was refused is waited for, and named last,
        until whoever asked for it has seen that."""
        caller = caller or threading.current_thread()
        while True:
            with self._changed:
                own, unwaited = self._excluded(caller)
                refused = tuple(w.want.name for w in self.grants._refused)
                waited = bool(refused) or any(key not in own and key not in unwaited for key in self._register)
                names = tuple(a.name for key, a in self._register.items() if key not in own) + refused
                version = self._version
            if not waited:
                return names
            seconds = remaining()
            if seconds <= 0:
                return names
            with self._changed:
                if self._version == version:
                    self._changed.wait(seconds)

    def ended_threads(self) -> tuple:
        """The threads of the engine that may still be returning: their
        activity has ended (as their last act, or taken back by their
        starter) and they are alive. ``close()`` joins them, and reports by
        name any still alive at its deadline, so that an empty report means
        no thread of the engine is still alive."""
        with self._lock:
            self._settle()
            return tuple(self._ending)

    def wait_changed(self, timeout: float) -> None:
        """Wait until something ends or the state changes, or ``timeout``
        seconds; the lock is released while waiting."""
        with self._changed:
            self._changed.wait(timeout)

    @property
    def version(self) -> int:
        """Changes with every change a wait may be waiting for: read it
        before looking, and give it to :meth:`wait_for_change`, so that a
        change made in between is not missed."""
        with self._lock:
            return self._version

    def changed_since(self, since: int) -> bool:
        """Whether something has changed since :attr:`version` was ``since``:
        a flag read, without the lock, for a virtual clock to look at."""
        return self._version != since

    def wait_for_change(self, since: int, cancel: Any = None, timeout: Optional[float] = None, *,
                        wake: Optional[threading.Event] = None) -> None:
        """Wait until something has changed since :attr:`version` was
        ``since`` (at once if it already has), or ``cancel`` (a token with
        ``on_cancel``, or None) is cancelled, or ``timeout`` seconds (by
        default :attr:`TICK`: a net only; the change and the cancel each
        wake the wait themselves). ``wake``: the event to wait on, for a
        caller that something else can wake too."""
        wake = wake if wake is not None else threading.Event()
        with self._lock:
            if self._version != since:
                return
            self._wakes.add(wake)
        unlink: Any = None
        try:
            subscribe = getattr(cancel, "on_cancel", None)
            if subscribe is not None:
                unlink = subscribe(wake.set)
            if not (cancel is not None and cancel.cancelled):
                wake.wait(self.TICK if timeout is None else timeout)
        finally:
            with self._lock:
                self._wakes.discard(wake)
            if unlink is not None:
                try:
                    unlink()
                except Exception:  # noqa: BLE001 - an unsubscribe never stops the wait's end
                    pass

    def wait_until(self, predicate: Callable[[str, tuple], bool], timeout: float) -> bool:
        """Wait until ``predicate(state, activities)`` holds, or ``timeout``
        seconds: whether it holds. ``predicate`` is given the state and the
        activities on the register, and is called outside the supervisor's
        lock (it may take its time, and must not hold up the engine); it is
        called again at every change, and every :attr:`TICK` seconds. For
        tests and diagnostics."""
        end = _monotonic() + max(0.0, float(timeout))
        while True:
            with self._changed:
                self._settle()
                state, activities, version = self._state, tuple(self._register.values()), self._version
            if predicate(state, activities):
                return True
            left = end - _monotonic()
            if left <= 0:
                return False
            with self._changed:
                if self._version == version:
                    self._changed.wait(min(left, self.TICK))
