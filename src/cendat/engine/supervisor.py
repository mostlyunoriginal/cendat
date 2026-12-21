"""The engine's supervisor: one register of everything the engine owns
while it works. Internal to engines.

One :class:`Supervisor` per engine. It is in one of three states:

* ``open``: work is admitted;
* ``closing``: ``close()`` has begun; nothing new is admitted, and what is
  registered is ending;
* ``closed``: ``close()`` has begun and the register is empty. Final: the
  state never changes again, and nothing is registered into it.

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
  meanwhile. Only :meth:`Supervisor.admit_send` registers one;
* ``timer``: the engine's one timer, ``cendat-timer``, which notices a
  send's deadline on the engine's clock
  (:class:`~cendat.engine.inflight.Watch`);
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
it never starts or joins a thread, calls a callback, or waits on a gate or
a clock while holding it. The two waits it offers
(:meth:`Supervisor.wait_empty` and :meth:`Supervisor.wait_changed`) wait on
its condition, which releases the lock while waiting.

**A known limit.** A send's deadline is measured on the engine's clock, and
a run's backoff between attempts is a sleep on that same clock: with one
virtual clock shared by several runs (as in tests), one run's backoff
advances time for another run's live send, which may then pass its
deadline sooner than real time would have it.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from cendat.contracts import RunStateError

from .work import _issue

__all__ = ["Activity", "Handoff", "KINDS", "STATES", "Supervisor", "SupervisorClosing"]

OPEN, CLOSING, CLOSED = "open", "closing", "closed"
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


class Activity:
    """One thing the engine owns, on its supervisor's register (see the
    module docstring). ``cancel`` is the cancel token ``close()`` cancels for
    it (a run's, a preview's, or a send's run's), or None. ``thread`` is the
    thread that carries it, when known: ``close()`` never waits for the
    caller's own activity."""

    __slots__ = ("kind", "name", "run_id", "cancel", "thread", "state", "lingering", "_supervisor")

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

    @property
    def ended(self) -> bool:
        return self.state == "ended"


class Supervisor:
    """The register of one engine and its admission (see the module
    docstring). ``send_limit`` is the most sends that may be on the register
    at once, lingering ones included (``EngineSettings.max_in_flight``)."""

    def __init__(self, send_limit: int) -> None:
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._state = OPEN
        self._register: dict = {}  # id(activity) -> activity, in the order registered
        self._send_limit = int(send_limit)
        self._sends = 0
        self._peak_sends = 0
        #: Threads the engine started whose activity has ended (its thread's
        #: last act) and that may not have returned yet.
        self._ending: list = []

    # -- reading ---------------------------------------------------------------

    @property
    def state(self) -> str:
        """``open``, ``closing`` or ``closed``."""
        return self._state

    @property
    def is_open(self) -> bool:
        return self._state == OPEN

    @property
    def send_limit(self) -> int:
        return self._send_limit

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

    # -- admission ---------------------------------------------------------------

    def _add(self, kind: str, name: str, run_id: Optional[str], cancel: Any, thread: Optional[threading.Thread]) -> Activity:
        """Put an activity on the register. Called with the lock held."""
        if kind not in KINDS:
            raise ValueError(f"an activity's kind is one of {KINDS}")
        activity = Activity(self, kind, name, run_id, cancel, thread)
        self._register[id(activity)] = activity
        if kind == "send":
            self._sends += 1
            self._peak_sends = max(self._peak_sends, self._sends)
        return activity

    def admit(self, *specs: tuple, run_id: Optional[str] = None) -> tuple:
        """Register and admit, in one step, every activity of ``specs``
        (``(kind, name, cancel, thread)`` each) while open; ``RunStateError``
        (``run.bad_state``), registering nothing, once closing or closed.
        Never a ``send`` (``ValueError``): only :meth:`admit_send` counts
        one against the limit."""
        if any(spec[0] == "send" for spec in specs):
            raise ValueError("a send is admitted by admit_send(), under the limit")
        with self._lock:
            if self._state != OPEN:
                raise _closed_engine()
            return tuple(self._add(kind, name, run_id, cancel, thread) for kind, name, cancel, thread in specs)

    def register(self, kind: str, name: str, *, run_id: Optional[str] = None, cancel: Any = None,
                 thread: Optional[threading.Thread] = None) -> Activity:
        """Register a helper of work already admitted (a timer) while open
        or closing; never a ``send`` (``ValueError``); ``RunStateError``
        (``run.bad_state``) once closed: closed is final."""
        if kind == "send":
            raise ValueError("a send is admitted by admit_send(), under the limit")
        with self._lock:
            if self._state == CLOSED:
                raise _closed_engine()
            return self._add(kind, name, run_id, cancel, thread)

    def admit_send(self, name: str, *, run_id: Optional[str], cancel: Any) -> Optional[Activity]:
        """Register a send while open and under the limit; None when the
        limit is reached (every place is held, lingering sends included);
        :class:`SupervisorClosing` once closing or closed."""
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

    def _mark_lingering(self, activity: Activity) -> None:
        with self._lock:
            if activity.state != "ended":
                activity.lingering = True

    def _end(self, activity: Activity) -> None:
        with self._changed:
            if self._register.pop(id(activity), None) is None:
                return
            activity.state = "ended"
            if activity.kind == "send":
                self._sends -= 1
            thread = activity.thread
            if activity.kind != "preview" and thread is not None and thread is threading.current_thread():
                self._ending = [t for t in self._ending if t.is_alive()]
                self._ending.append(thread)
            if self._state == CLOSING and not self._register:
                self._state = CLOSED
            self._changed.notify_all()

    # -- closing -----------------------------------------------------------------

    def begin_close(self) -> tuple:
        """Move to ``closing`` (``closed`` at once when nothing is
        registered): admission stops. Returns the cancel tokens of everything
        registered, each once."""
        return self.begin_close_with_helper(None)[0]

    def begin_close_with_helper(self, helper: Optional[str]) -> tuple:
        """:meth:`begin_close`, and in the same locked step, when ``helper``
        (a name) is given and some token returned is not cancelled yet, a
        ``helper`` activity registered for the closer's cancel callbacks:
        the supervisor cannot reach ``closed`` before the closer has ended
        it (started its thread, or found nothing to run). Returns
        ``(tokens, helper activity or None)``."""
        with self._changed:
            if self._state == OPEN:
                self._state = CLOSING if self._register else CLOSED
                self._changed.notify_all()
            tokens, seen = [], set()
            for activity in self._register.values():
                token = activity.cancel
                if token is not None and id(token) not in seen:
                    seen.add(id(token))
                    tokens.append(token)
            reserved = None
            if helper is not None and self._state == CLOSING and any(not t.cancelled for t in tokens):
                reserved = self._add("helper", helper, None, None, None)
            return tuple(tokens), reserved

    def _excluded(self, caller: threading.Thread) -> tuple:
        """What ``close()`` called on ``caller`` neither waits for nor
        reports (the caller's own activities), and what it does not wait for
        but still reports (a preview whose events the caller delivers: the
        preview waits for them). Called with the lock held."""
        own = {key for key, a in self._register.items() if a.thread is caller}
        runs = {self._register[key].run_id for key in own if self._register[key].kind == "events"}
        delivered = {key for key, a in self._register.items()
                     if a.kind == "preview" and a.run_id in runs and key not in own}
        return own, delivered

    def wait_empty(self, remaining: Callable[[], float], caller: Optional[threading.Thread] = None) -> tuple:
        """Wait until nothing is registered but what ``caller`` must not wait
        for (see :meth:`_excluded`), or until ``remaining()`` reaches zero;
        the lock is released while waiting. Returns the names of everything
        still registered then, but the caller's own, in the order
        registered: a preview whose events the caller delivers is not waited
        for, and is reported."""
        caller = caller or threading.current_thread()
        with self._changed:
            while True:
                own, delivered = self._excluded(caller)
                waited = [a for key, a in self._register.items() if key not in own and key not in delivered]
                if not waited:
                    return tuple(a.name for key, a in self._register.items() if key not in own)
                seconds = remaining()
                if seconds <= 0:
                    return tuple(a.name for key, a in self._register.items() if key not in own)
                self._changed.wait(seconds)

    def ended_threads(self) -> tuple:
        """The threads whose activity has ended as their last act and that
        may still be returning (``close()`` joins them, and reports by name
        any still alive at its deadline, so that an empty report means no
        thread of the engine is still alive)."""
        with self._lock:
            ending = list(self._ending)
        alive = [t for t in ending if t.is_alive()]  # outside the lock
        with self._lock:
            self._ending = [t for t in self._ending if t in alive or t not in ending]
        return tuple(alive)

    def wait_changed(self, timeout: float) -> None:
        """Wait until something ends or the state changes, or ``timeout``
        seconds; the lock is released while waiting."""
        with self._changed:
            self._changed.wait(timeout)

    def wait_until(self, predicate: Callable[[str, tuple], bool], timeout: float) -> bool:
        """Wait until ``predicate(state, activities)`` holds, or ``timeout``
        seconds: whether it holds. ``predicate`` is given the state and the
        activities on the register, and must not call the supervisor. For
        tests and diagnostics."""
        with self._changed:
            return self._changed.wait_for(lambda: predicate(self._state, tuple(self._register.values())), timeout)
