"""Who may send next: the one queue that grants every place. Internal to
engines.

Every request of an engine (a run's, a preview's, the key check's, the
catalog's, the boundary service's) needs a :class:`Grant` before it is sent.
One :class:`Grants` per register (:attr:`cendat.engine.supervisor.Supervisor.grants`)
gives them all, so an engine and its catalog take turns in one queue. It has
no thread.

**What a grant needs, in one decision**: a place under the engine's limit on
sends in flight; no pause pending for the request's host, and fewer sends of
this engine to it than its limit, as the transport reports both now; and room
for the reply, in the engine's bytes and in the run's.

**Waiting.** A :class:`Waiter` is ``waiting`` until it is ``granted`` (by
whichever thread makes the pass), ``refused`` (the register is closing) or
``withdrawn`` (by its owner: a cancel, a deadline, an unwinding). Each change
is made once, under the register's lock, and sets the owner's event. A grant
its owner has not taken holds its place; an owner that stops gives it back
(:meth:`Grants.withdraw`).

**Turns.** They are the requesters', not the waiters'. Each :class:`Requester`
has a turn, a number from one counter, set when it is granted and when it
begins to wait with nothing else waiting. The lowest goes first, and within one
requester the oldest waiter that can go. So while a requester's oldest waiter
can go but for a place, each other requester is granted at most one before it,
and a requester that begins to wait later none. A waiter with ``k`` of its own
requester's ahead of it, among ``R`` requesters that all go on asking, sees at
most ``(k + 1) * R - 1`` grants before its own, some of them perhaps to
requesters that came after it.

That bounds grants, not time, and only while the waiter could go but for a
place. A waiter whose host is paused or at its limit, or whose run's own bytes
are taken, is passed by any number until that ends; and nobody goes while sends
that do not return hold every place. A waiter that only the engine's bytes stop
is passed at most :data:`PASSED_OVER` times: then nothing behind it is granted
until it has gone, but for a send inside a promise, which is never held back.

**A grant that meets a pause.** A host may ask for a pause after a pass has
read it and before the send goes out. So the pause is looked at once more just
before a send is dispatched (:meth:`Grant.paused`): a grant that meets one is
given back, and its owner asks again with the grant's :attr:`Grant.place`, the
turn and the age it had.

**An entry that changes hands** (:meth:`Grants.replace`). A requester that wants
another send in the place of one that still waits gives it the entry, in one
step: the requester's turn, the entry's age and how often it was passed stay, no
pass can grant both, and nobody else goes in between. Asking anew and then
withdrawing would not do: the asking may itself grant the older entry, which
turns the requester to the back.

**The engine's bytes** (:class:`~cendat.engine.budget.Promises`). A send
reserves, until its reply is in, the most the transport may read for it, so
the limit bounds what the process holds whatever each run's own limit is.
Then only the body counts, until nobody holds it. (Of a reply read as it arrives,
a window counts from its first byte, and nothing from its last:
:meth:`Grant.window`.) A body kept until other
sends have answered (a chunk of a join) belongs to a *group*. A group's first
send is granted only when the group's whole worst case fits beside what is
held and what is promised to the others: so a promised group can always go
on, and no two runs can each hold what the other waits for.

**The run's bytes** are its own account's ``bytes_in_flight``. With another
send of the run out, the whole ceiling must fit. With none, only the run
itself could give anything back, so a send reserves what is left, and a body
that turns out larger is refused as it arrives
(:meth:`~cendat.engine.budget.Account.hold_body`).

**A pass** (:meth:`Grants.look`) is made when something may have changed. It
reads each host's throttle outside every lock, for it is the transport's code,
then decides under the register's lock. A host that was heard from in between
(a send to it answered), or of which a later state has been read since
(``HostThrottle.version``), is not granted to on that reading: it is read again.
One thread makes passes at a time; whoever else asks for one has it made by
that thread, and never waits. While a pass is due or under way it is counted
on every virtual clock of the register, so time cannot move past a grant that
is about to be made; whoever ends a send or raises a limit is counted there
from before the place is free (:meth:`Grants.counted`).

**All or nothing.** Whatever interrupts the giving of a place, nothing of it
stays reserved, registered or counted, and the waiter still waits.

**Under the register's lock** only flags and numbers are read and written, and
the accounts' own locks are taken. No event is set, no clock read and nothing
of a transport called there.

**News.** A run or preview that has asked for a host is told when the host's
limit changes or a pause begins, and, once an episode, when nothing can be
sent because sends that were given up on have not returned. The pass notes
it and wakes the owner, which emits it on its own thread
(:meth:`Requester.flush`).
"""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import Any, Iterable, Iterator, NamedTuple, Optional

from cendat.contracts import Issue, Notice, ThrottleChanged
from cendat.contracts.errors import clipped
from cendat.contracts.settings import DEFAULT_REPLY_BYTES
from cendat.contracts.transport import HOSTS, MAX_RETRY_WAIT

from .budget import Promises, Refused, engine_refusal, offer_body
from .permit import aside, crossing
from .supervisor import OPEN, SupervisorClosing
from .work import _Cancelled

__all__ = ["Grant", "Grants", "PASSED_OVER", "Pause", "Requester", "Waiter", "Want", "choose", "host_of"]

logger = logging.getLogger("cendat.engine")

#: How many grants may be given behind a waiter that only the engine's bytes
#: stop, before it holds back what is behind it.
PASSED_OVER = 8
#: What a new group leaves free while another is promised, so that a plain
#: request need not wait for a whole group to end.
SPARE = DEFAULT_REPLY_BYTES


def host_of(request: Any) -> str:
    """The host a request goes to (one of :data:`~cendat.contracts.transport.HOSTS`)."""
    return HOSTS[1] if str(getattr(request, "endpoint", "")).startswith("tiger_") else HOSTS[0]


def choose(waiters: Iterable, places: int, engine: Promises, spare: int = SPARE) -> tuple:
    """The decision: which of ``waiters`` goes next, or None; and those before
    it that only the engine's bytes stopped. Reads and never writes.

    Of a waiter it reads ``turn`` and ``seq`` (its order), ``cancelled``,
    ``open`` (its host lets it go), ``affordable`` (its run's bytes do),
    ``ceiling``, ``group`` and ``promise`` (None and 0 for a plain request)
    and ``passed``."""
    if places <= 0:
        return None, ()
    stopped: list = []
    held_back = False
    for w in sorted(waiters, key=_order):
        if w.cancelled or not w.open:
            continue
        inside = engine.promised(w.group)
        if (held_back and not inside) or not w.affordable:
            continue
        opening = w.group is not None and not inside
        if engine.fits(w.ceiling, w.group, w.promise, spare=spare if opening else 0):
            return w, () if inside else tuple(stopped)
        stopped.append(w)
        held_back = held_back or w.passed >= PASSED_OVER
    return None, tuple(stopped)


def _order(w: Any) -> tuple:
    return w.turn, w.seq


class _Host:
    """One host behind one transport: what the transport last said of it and
    how many sends of this engine are out to it. ``stamp`` changes when the
    host was heard from; ``known`` is the stamp ``limit`` and ``until`` were
    read at, ``version`` the transport's own number of the last state read, and
    ``fresh`` whether the pass under way may use them."""

    __slots__ = ("transport", "name", "clock", "out", "stamp", "known", "version", "fresh", "limit", "until", "highest",
                 "listeners", "moving")

    def __init__(self, transport: Any, name: str, clock: Any) -> None:
        self.transport, self.name, self.clock = transport, name, clock
        self.out = 0
        self.stamp = 0
        self.known = -1
        self.version = 0
        self.fresh = False
        self.limit: Optional[int] = None
        self.until: Optional[float] = None  # when the pause ends, on the clock; None: none pending
        self.highest: Any = 0  # the highest limit read; None: no limit
        self.listeners: list = []
        self.moving = False  # its full limit is being changed (Grants.refit)

    def read(self) -> tuple:
        """``(limit, until, version)`` now, or as last read when the transport
        cannot say. Called outside every lock; a caller's turn is aside
        meanwhile."""
        try:
            with aside(lazy=True):
                crossing("a reading of a host's throttle")
                said = self.transport.throttle(self.name)
            now = self.clock.monotonic()
            until = said.pause_until
            return said.limit, until if until is not None and until > now else None, getattr(said, "version", 0)
        except Exception:  # noqa: BLE001 - what was last read stands
            until = self.until if self.until is not None and self.until > self.clock.monotonic() else None
            return self.limit, until, self.version

    def note(self, reading: tuple, stamp: int) -> None:
        self.limit, self.until, self.version = reading
        self.known = stamp
        if self.highest is not None:
            self.highest = None if self.limit is None else max(self.highest, self.limit)

    @property
    def open(self) -> bool:
        return self.fresh and self.until is None and (self.limit is None or self.out < self.limit)


class Requester:
    """Who takes turns (see the module docstring). ``limit``: its run's limit
    on bytes in flight (None: no run). ``tell(cls, **fields)`` emits an event
    of it (None: it has none, and what there is to say is logged). ``wake``:
    its owner's event."""

    __slots__ = ("grants", "name", "turn", "waiting", "live", "bytes", "tell", "wake", "clock", "told", "news", "notices",
                 "stuck")

    def __init__(self, grants: "Grants", name: str, *, limit: Optional[int] = None, tell: Any = None,
                 wake: Optional[threading.Event] = None, clock: Any = None) -> None:
        self.grants = grants
        self.name = name
        self.turn = 0
        self.waiting = 0
        self.live = 0  # sends granted that its owner has not let go of
        self.bytes = Promises(limit)  # what the run's groups were promised of its own limit
        self.tell, self.wake, self.clock = tell, wake, clock
        self.told: dict = {}  # host asked for -> (limit, until) last told; None: nothing yet
        self.news: dict = {}  # host -> (limit, until, reason) to tell
        self.notices: list = []
        self.stuck: dict = {}  # scope -> the episode told

    @property
    def has_news(self) -> bool:
        return bool(self.news or self.notices)

    def flush(self) -> None:
        """The owner: emit what there is to tell."""
        if not self.has_news:
            return
        with self.grants._lock:
            news, self.news = self.news, {}
            notices, self.notices = self.notices, []
        for host, (limit, until, reason) in news.items():
            if self.tell is not None:
                left = None if until is None else until - self.clock.monotonic()
                self.tell(ThrottleChanged, host=host.name, limit=limit, reason=reason,
                          pause=left if left is not None and left > 0 else None)
        for issue in notices:
            if self.tell is not None:
                self.tell(Notice, issue=issue)
            else:
                logger.warning("cendat: %s waits to send. %s", self.name, issue.message)

    def catch_up(self) -> None:
        """The owner, holding no lock, as it takes an attempt's outcome: what
        its hosts said that no pass has read yet (another thread is in the
        middle of one) is read here, so that :meth:`flush` tells it, whatever
        event comes next."""
        for host in list(self.told):
            if host.known != host.stamp:
                stamp, reading = host.stamp, host.read()
                with self.grants._lock:
                    if stamp > host.known:
                        host.note(reading, stamp)
                    self._hear(host, *reading[:2])

    def _hear(self, host: _Host, limit: Optional[int], until: Optional[float]) -> bool:
        """Note what there is to tell of ``host``: whether there is anything.
        Called with the register's lock held."""
        # The first reading is measured against the highest limit ever read:
        # a host already slowed is news, one at its full limit is not.
        before, paused = self.told[host] or (host.highest, None)
        if limit == before and (until is None or until == paused):
            self.told[host] = before, paused
            return False
        lower = limit is not None and (before is None or limit < before)
        self.told[host] = limit, until
        if host.moving and (until is None or until == paused):
            return False  # the engine's own limit moved: the host said nothing
        self.news[host] = limit, until, "throttled" if lower or until is not None else "recovered"
        return True

    def leave(self) -> None:
        """It asks for nothing more, and has nobody to tell: whoever keeps it
        keeps nothing of its owner's alive."""
        with self.grants._lock:
            self.tell = None
            for host in self.told:
                host.listeners = [r for r in host.listeners if r is not self]
            self.told.clear()
            self.news.clear()
            self.notices.clear()


class Want:
    """What a send needs: its register ``name``, ``run_id`` and ``cancel``;
    ``host`` (:meth:`Grants.host`, or None); ``ceiling``, the most the
    transport may read for it; the run's ``account`` (None: no run's);
    ``keep``, ``(group, sends)`` when its body is kept until that many sends
    of the group have answered; and ``place``, the :class:`Place` an earlier
    grant of it had, when that met a pause and was given back."""

    __slots__ = ("name", "run_id", "cancel", "host", "ceiling", "account", "keep", "place")

    def __init__(self, name: str, *, cancel: Any, ceiling: int, run_id: Optional[str] = None, host: Optional[_Host] = None,
                 account: Any = None, keep: Optional[tuple] = None, place: Optional["Place"] = None) -> None:
        self.name, self.run_id, self.cancel, self.host = name, run_id, cancel, host
        self.ceiling, self.account, self.keep, self.place = ceiling, account, keep, place

    def but(self, keep: Optional[tuple]) -> "Want":
        """The same, kept with another group's bodies, or with none."""
        return Want(self.name, cancel=self.cancel, ceiling=self.ceiling, run_id=self.run_id, host=self.host,
                    account=self.account, keep=keep)


class Waiter:
    """One entry of the queue (see the module docstring). ``until`` is the
    end of the pause that stops it, on the clock, for its owner to wait
    for. ``asking``: its owner is still in :meth:`Grants.ask`, and looks at it
    as that returns: there is nobody to wake."""

    __slots__ = ("requester", "want", "seq", "wake", "state", "until", "passed", "grant", "error", "group", "promise",
                 "run_promise", "asking")

    def __init__(self, requester: Requester, want: Want, wake: threading.Event) -> None:
        self.requester, self.want, self.wake = requester, want, wake
        self.seq = 0
        self.state = "waiting"
        self.until: Optional[float] = None
        self.passed = 0
        self.asking = True
        self.grant: Optional[Grant] = None
        self.error: Optional[BaseException] = None
        self.group = None
        self.promise = self.run_promise = 0
        if want.keep is not None:
            # The bodies the group keeps are bounded by its run's limit; one
            # more is read beside them, whatever that limit is.
            self.group, sends = want.keep
            limit = requester.bytes.limit
            kept, whole = (sends - 1) * want.ceiling, sends * want.ceiling
            self.promise = (kept if limit is None else min(kept, limit)) + want.ceiling
            self.run_promise = whole if limit is None else min(whole, limit)

    @property
    def turn(self) -> int:
        return self.requester.turn

    @property
    def cancelled(self) -> bool:
        return self.want.cancel is not None and self.want.cancel.cancelled

    @property
    def open(self) -> bool:
        return self.want.host is None or self.want.host.open

    @property
    def ceiling(self) -> int:
        return self.want.ceiling

    @property
    def affordable(self) -> bool:
        account = self.want.account
        if account is None or not self.requester.live:
            return True
        left = account.left("bytes_in_flight")
        return ((left is None or left >= self.ceiling)
                and self.requester.bytes.fits(self.ceiling, self.group, self.run_promise))


class Place(NamedTuple):
    """Where a waiter stood in the queue: its requester's turn, its own age,
    and how often it had been passed over."""

    turn: int
    seq: int
    passed: int


class _NoRoom(Refused):
    """What refuses a body the engine has no room for. It holds nothing."""

    __slots__ = ()

    def release(self) -> None:
        """Nothing to give back."""


class Grant:
    """A place, and room for the reply. ``activity`` is the send on the
    register: whoever ends it gives the place back, and the engine's room with
    it, unless the body was taken over (:meth:`adopt`, :meth:`keep`).
    ``place``: where it stood when it was granted."""

    __slots__ = ("grants", "requester", "host", "activity", "place", "_lock", "_run", "_reserved", "_part", "_engine", "_live")

    def __init__(self, grants: "Grants", waiter: Waiter, reservation: Any, part: Any, engine: Any) -> None:
        self.grants = grants
        self.requester = waiter.requester
        self.host = waiter.want.host
        self.activity: Any = None
        self.place = Place(waiter.turn, waiter.seq, waiter.passed)
        self._lock = threading.Lock()
        self._run = reservation  # of the run's account, or None
        self._reserved = part.amount if part is not None else 0
        self._part = part  # the same, among the promises of the run
        self._engine = engine
        self._live = True

    def paused(self) -> bool:
        """Whether its host asks for a pause now. Looked at just before its
        send is dispatched, holding no lock: a send never goes out into a pause
        that was known by then."""
        return self.grants.paused(self.host)

    def shrink(self, nbytes: int) -> None:
        """The reply is in, ``nbytes`` long: only that counts from here. Said
        at its arrival and again at its completion; it only ever goes down.
        Grants nothing by itself: its host may not have said yet what the
        reply came to."""
        with self._lock:
            if self._engine is not None:
                self._engine.set(min(nbytes, self._engine.amount))
            if self._run is not None and nbytes < self._reserved:
                self._run.release({"bytes_in_flight": self._reserved - nbytes})
                self._part.set(nbytes)
                self._reserved = nbytes

    def window(self, nbytes: int) -> int:
        """The reply is read as it arrives: only a window of ``nbytes`` counts
        for it from here (or what was reserved, when that is less). How many
        bytes it may hold."""
        self.shrink(nbytes)
        with self._lock:
            return min(nbytes, self._reserved) if self._run is not None else nbytes

    def answered(self, nbytes: int) -> None:
        """The send's thread, once its reply is recorded: only the body
        counts from here, it is offered to whatever on this thread holds it
        (:func:`~cendat.engine.budget.offer_body`), and its host was heard
        from."""
        self.shrink(nbytes)
        offer_body(self)
        self.grants.look(self.host)

    def adopt(self, account: Any, nbytes: int) -> Any:
        """The body of ``nbytes`` is held from here by the caller, who
        releases the :class:`Body`; or the
        :class:`~cendat.engine.budget.Refused` of the run's limit, or of the
        engine's when its arrival had said less and the room was given to
        others since. None when there is nothing to take over (another
        account's, or let go)."""
        engine, bytes_ = self._engine, self.grants.bytes
        grows = engine is not None and nbytes > engine.amount
        # The queue's own lock when it grows: nobody is granted between the
        # look at what is left and the taking of it.
        with self.grants._lock if grows else contextlib.nullcontext(), self._lock:
            run = self._run
            if run is None or run._account is not account:
                return None
            if grows and not bytes_.fits(nbytes - engine.amount, engine._group):
                return _NoRoom("bytes_in_flight", nbytes, max(0, (bytes_.limit or 0) - bytes_.total + engine.amount))
            more = nbytes - self._reserved
            if more > 0:
                refused = run.add({"bytes_in_flight": more})
                if refused is not None:
                    return refused
                self._part.set(nbytes)
            if grows:
                engine.set(nbytes)
            body = Body(self.grants, run, self._part, self._engine)
            self._run = self._part = self._engine = None
            return body

    def keep(self, nbytes: int) -> "Body":
        """The reply of a request that is no run's is in: its body is held
        from here, and its host was heard from."""
        self.shrink(nbytes)
        with self._lock:
            body = Body(self.grants, None, None, self._engine)
            self._engine = None
        self.grants.look(self.host)
        return body

    def let_go(self) -> None:
        """The owner waits for it no more: what it reserved of the run's
        account is given back, unless the body was taken over. Safe to
        repeat."""
        with self._lock:
            run, part, self._run, self._part = self._run, self._part, None, None
            live, self._live = self._live, False
        if run is not None:
            run.close()
            part.close()
        if live:
            with self.grants._lock:
                self.requester.live -= 1
            self.grants.look()

    def left(self) -> None:
        """Its activity ended. Called with the register's lock held."""
        with self._lock:
            engine, self._engine = self._engine, None
        if engine is not None:
            engine.close()

    def linger(self) -> None:
        """The send was given up on, and is still on the wire. Called with
        the register's lock held."""
        with self._lock:
            if self._engine is not None:
                self._engine.linger()

    def abandon(self) -> None:
        """It is not used: everything is given back."""
        try:
            self.let_go()
        finally:
            self.activity.end()


class Body:
    """A reply's body that is held: what it counts for in the run's account
    and among the engine's bytes, until :meth:`release` (safe to repeat)."""

    __slots__ = ("_grants", "_run", "_part", "_engine")

    def __init__(self, grants: "Grants", run: Any, part: Any, engine: Any) -> None:
        self._grants, self._run, self._part, self._engine = grants, run, part, engine

    @property
    def left(self) -> dict:
        """What is still reserved of the run's account."""
        return self._run.left if self._run is not None else {}

    def count_as(self, quantity: str) -> bool:
        """What it counts for in the run's account counts under ``quantity``
        from here, ``bytes_in_flight`` as at first or ``retained_bytes``: the
        same bytes, held by the same owner (among the engine's they stay as
        they are). Whether there was room; if not, nothing changed."""
        run = self._run
        held = run.left if run is not None else {}
        if not held or quantity in held:
            return True
        kept = run._account.reserve({quantity: sum(held.values())})
        if not kept:
            return False
        self._run = kept
        run.close()
        self._part.close()
        self._grants.look()
        return True

    def release(self) -> None:
        run, part, engine = self._run, self._part, self._engine
        if run is not None:
            run.close()
            part.close()
        if engine is not None:
            engine.close()
        self._grants.look()


class Pause:
    """A waiter's wait for the end of its host's pause: an entry of the
    owner's own timer queue, on the owner's event. Every method is the
    owner's."""

    __slots__ = ("timers", "wake", "participant", "entry", "until")

    def __init__(self, timers: Any, wake: threading.Event, participant: Any) -> None:
        self.timers, self.wake, self.participant = timers, wake, participant
        self.entry: Any = None
        self.until: Optional[float] = None

    def attend(self, waiter: Waiter, cancel: Any) -> None:
        """Arm or drop what the waiter's host asks for; once the pause is
        over, look."""
        if self.entry is not None and self.timers.is_due(self.entry):
            self.drop()
            waiter.requester.grants.look()
        until = waiter.until
        if waiter.state == "waiting" and until != self.until:
            self.drop()
            if until is not None:
                now = self.timers.clock.monotonic()
                if until <= now:
                    # It is over, and no pass has said so yet: there is no
                    # time to wait for. The pass asked for here reads the host
                    # after ``now``, so it finds no pause or a later one;
                    # either is a change (or a grant), which wakes the owner,
                    # whichever thread makes the pass.
                    self.until = until
                    waiter.requester.grants.look()
                    return
                due = min(until, now + MAX_RETRY_WAIT)
                self.timers.asked(max(0.0, due - now), cancel)
                self.entry = self.timers.arm(due, self.wake, item=self, participant=self.participant)
                self.until = until

    def stirred(self, waiter: Waiter) -> bool:
        """Whether the owner has something to do. Reads flags only."""
        return waiter.state != "waiting" or waiter.until != self.until or (
            self.entry is not None and self.entry.state == "due")

    def drop(self) -> None:
        entry, self.entry, self.until = self.entry, None, None
        if entry is not None:
            entry.drop()
        else:
            self.timers.forget(self)


class Grants:
    """The queue of one register (see the module docstring). ``limit``: the
    engine's bytes for replies (``EngineSettings.bytes_in_flight``)."""

    def __init__(self, supervisor: Any, limit: int) -> None:
        self._supervisor = supervisor
        self._lock = supervisor._lock  # one decision with the register's own
        self.bytes = Promises(limit)
        self._waiters: list = []
        self._refused: list = []  # refused, and their owners have not seen it yet
        self._hosts: dict = {}  # (id of the transport, name) -> _Host
        self._out: set = set()  # the grants whose sends are on the register
        self._counter = 0
        self._passing = False
        self._again = False
        self._episodes = 0
        self._stuck: dict = {}  # scope -> its episode, while nothing can be sent there

    # -- who and what ---------------------------------------------------------------

    def requester(self, name: str, **options: Any) -> Requester:
        return Requester(self, name, **options)

    def host(self, transport: Any, request: Any, clock: Any) -> _Host:
        """The host ``request`` goes to, behind ``transport``."""
        name = host_of(request)
        key = id(transport), name
        with self._lock:
            host = self._hosts.get(key)
            if host is None:
                host = self._hosts[key] = _Host(transport, name, clock)
            return host

    def waiting(self) -> tuple:
        """The names of the sends that wait for a grant, in the order they
        asked."""
        with self._lock:
            return tuple(w.want.name for w in self._waiters)

    @contextlib.contextmanager
    def counted(self) -> Iterator[None]:
        """While inside, the calling thread is counted on every virtual clock
        of the register: for whoever is about to make room for a send, from
        before the room is there until who takes it is decided."""
        with self._lock:
            clocks = self._supervisor._virtual_timers()
        counted: list = []
        try:
            for timers in clocks:
                counted.append(timers.join("room about to be made for a send"))
            yield
        finally:
            for participant in counted:
                participant.leave()

    def paused(self, host: Optional[_Host]) -> bool:
        """Whether ``host`` asks for a pause now, read outside every lock. A
        state later than the last one read is noted: no pass decides on an
        older reading, and the next one tells of it."""
        if host is None:
            return False
        _, until, version = host.read()
        if version > host.version:
            with self._lock:
                if version > host.version:
                    host.version = version
                    host.stamp += 1
        return until is not None

    def refit(self, transport: Any, move: Any, limit: int) -> None:
        """Move the full limit ``transport`` keeps for each host:
        ``move(limit)``, the transport's code and its callbacks', called
        with no permit held and outside the queue's lock. What that changes is
        no news of a host."""
        crossing("a change of a transport's limit")
        with self._lock:
            hosts = [h for h in self._hosts.values() if h.transport is transport]
            for host in hosts:
                host.moving = True
        try:
            move(limit)
        finally:
            readings = [(host, host.stamp, host.read()) for host in hosts]
            with self._lock:
                for host, stamp, reading in readings:
                    current = host.stamp == stamp
                    host.stamp += 1  # a pass that read it before the move reads it again
                    host.note(reading, host.stamp if current else stamp)
                    if host.highest is not None:
                        host.highest = limit
                    for requester in host.listeners:
                        requester._hear(host, *reading[:2])
                    host.moving = False

    # -- the owner's side --------------------------------------------------------------

    def ask(self, requester: Requester, want: Want, wake: threading.Event) -> Waiter:
        """File a waiter and look: it may be granted already. ``wake`` is set
        when its state or its host's pause changes. The caller takes its
        grant (:meth:`take`) or withdraws it. Raises
        :class:`~cendat.engine.supervisor.SupervisorClosing` once the
        register is closing, and ``PlanLimitError`` when the engine could
        never hold its reply."""
        waiter = self._waiter(requester, want, wake)
        try:
            with self._lock:
                if self._supervisor._state != OPEN:
                    raise SupervisorClosing()
                self._counter += 1
                waiter.seq = self._counter
                if not requester.waiting:
                    requester.turn = self._counter
                if want.place is not None:
                    turn, waiter.seq, waiter.passed = want.place
                    requester.turn = min(turn, requester.turn)
                self._waiters.append(waiter)
                requester.waiting += 1
                host = want.host
                if host is not None and requester.tell is not None and host not in requester.told:
                    requester.told[host] = None
                    host.listeners.append(requester)
            self.look()
            with self._lock:
                waiter.asking = False
        except BaseException:
            self.withdraw(waiter)
            raise
        return waiter

    def _waiter(self, requester: Requester, want: Want, wake: threading.Event) -> Waiter:
        """A waiter not filed yet, for what the engine could hold."""
        waiter = Waiter(requester, want, wake)
        need = max(want.ceiling, waiter.promise)
        if self.bytes.limit is not None and need > self.bytes.limit:
            raise engine_refusal(need, self.bytes.limit, what=f"The request {want.name}")
        return waiter

    def replace(self, waiter: Waiter, want: Want) -> Optional[Waiter]:
        """The owner of ``waiter`` wants something else from its place in the
        queue: a waiter for ``want`` where it stood (see the module
        docstring), filed and looked at as :meth:`ask` does; ``waiter`` is
        withdrawn. None when ``waiter`` waits no more (granted, refused,
        failed): nothing changed, and what it was granted is still its
        owner's, once. A ``want`` with a :attr:`Want.place` of its own keeps
        the better of the two. Raises ``PlanLimitError`` when the engine could
        never hold its reply. Whatever is raised, ``waiter`` has its entry."""
        new = self._waiter(waiter.requester, want, waiter.wake)
        requester, turn, at = waiter.requester, waiter.requester.turn, -1
        try:
            with self._lock:
                if waiter.state != "waiting" or waiter not in self._waiters:
                    return None
                new.seq, new.passed = waiter.seq, waiter.passed
                if want.place is not None:
                    new.seq, new.passed = min(new.seq, want.place.seq), max(new.passed, want.place.passed)
                at = self._waiters.index(waiter)
                self._waiters[at] = new
                waiter.state = "withdrawn"
                if want.place is not None:
                    requester.turn = min(turn, want.place.turn)
            self.look()
            with self._lock:
                new.asking = False
        except BaseException:
            with self._lock:
                if at >= 0 and waiter not in self._waiters and self._supervisor._state == OPEN:
                    if new in self._waiters:
                        self._waiters[self._waiters.index(new)] = waiter
                        new.state = "withdrawn"
                    else:
                        self._waiters.append(waiter)
                        requester.waiting += 1
                    requester.turn = min(turn, requester.turn)
                    waiter.state = "waiting"
            self.withdraw(new)
            raise
        return new

    def take(self, waiter: Waiter) -> Grant:
        """The grant of a waiter that is ``granted``: the owner's from
        here."""
        with self._lock:
            if waiter.state != "granted":
                raise RuntimeError(f"{waiter.want.name} has no grant to take: it is {waiter.state}")
            waiter.state = "taken"
            grant, waiter.grant = waiter.grant, None
        return grant

    def withdraw(self, waiter: Waiter) -> None:
        """The owner stops waiting: the waiter leaves the queue, or what it
        was granted and never took is given back. Safe to repeat."""
        with self._lock:
            state, grant = waiter.state, waiter.grant
            waiter.grant = None
            if state == "waiting":
                if waiter not in self._waiters:
                    return  # it was never filed
                self._waiters.remove(waiter)
                waiter.requester.waiting -= 1
            elif state == "refused":
                self._refused.remove(waiter)
                self._supervisor._changed_now()
                self._supervisor._settle()
            elif state != "granted":
                return
            waiter.state = "withdrawn"
        if grant is not None:
            grant.abandon()
        elif state == "waiting":
            self.look()  # it may have held others back

    def wait(self, requester: Requester, want: Want, timers: Any, *, ends_at: Optional[float] = None) -> Optional[Grant]:
        """Wait for a grant, parked: for an owner that has nothing else to
        hear of meanwhile. None once ``ends_at`` is reached on the clock, a
        grant that came with it given back. A grant whose host asks for a pause
        by the time it is taken is given back too, and waited for again in its
        place. Raises ``_Cancelled``, or
        :class:`~cendat.engine.supervisor.SupervisorClosing`."""
        crossing("a wait for a place")
        if want.cancel is not None and want.cancel.cancelled:
            raise _Cancelled()
        with timers.joined("a wait for a place") as me:
            while True:
                grant = self._waited(requester, want, timers, me, ends_at)
                if grant is None:
                    return None
                try:
                    over = ends_at is not None and timers.clock.monotonic() >= ends_at
                    if not over and not grant.paused():
                        return grant
                    want.place = grant.place
                except BaseException:
                    grant.abandon()
                    raise
                grant.abandon()
                if over:
                    return None

    def _waited(self, requester: Requester, want: Want, timers: Any, me: Any, ends_at: Optional[float]) -> Optional[Grant]:
        """One wait of :meth:`wait`: what it was granted, None at
        ``ends_at``. Left by an exception, nothing of it stays: no grant, no
        waiter, no time armed."""
        cancel, wake, grant = want.cancel, threading.Event(), None
        waiter = self.ask(requester, want, wake)
        try:
            pause = Pause(timers, wake, me)
            unlink = end = None
            try:
                subscribe = getattr(cancel, "on_cancel", None)
                unlink = subscribe(wake.set) if subscribe is not None and waiter.state == "waiting" else None
                if ends_at is not None and waiter.state == "waiting":
                    end = timers.arm(ends_at, wake, item=waiter, participant=me)
                while True:
                    wake.clear()
                    if cancel is not None and cancel.cancelled:
                        raise _Cancelled()
                    if waiter.state == "granted":
                        grant = self.take(waiter)
                        return grant
                    if waiter.state == "refused":
                        raise SupervisorClosing()
                    if waiter.error is not None:
                        raise waiter.error
                    if end is not None and timers.is_due(end):
                        return None
                    pause.attend(waiter, cancel)
                    requester.flush()
                    with timers.parked(lambda: wake.is_set() or pause.stirred(waiter) or (
                            end is not None and end.state == "due") or (cancel is not None and cancel.cancelled),
                            "a place to send"):
                        wake.wait(timers.NET)
            finally:
                self.withdraw(waiter)
                pause.drop()
                if end is not None:
                    end.drop()
                elif ends_at is not None:
                    timers.forget(waiter)  # armed, perhaps, and never received
                if unlink is not None:
                    unlink()
        except BaseException:
            self.withdraw(waiter)
            if grant is not None:
                grant.abandon()
            raise

    # -- a pass ---------------------------------------------------------------------------

    def look(self, host: Optional[_Host] = None) -> None:
        """Something may have changed: grant what can go. ``host`` was just
        heard from. Never waits for another thread's pass."""
        if host is None:
            if not self._waiters:
                return  # whoever files a waiter from here looks itself
        elif self._unchanged(host):
            return
        with self._lock:
            if not self._waiters and not any(h.listeners and h.known != h.stamp for h in self._hosts.values()):
                return
            if self._passing:
                self._again = True
                return
            clocks = self._supervisor._virtual_timers()
            if not clocks:
                self._passing = True
        # Counted on a virtual clock before anyone can leave a look to this
        # thread, and until its last pass has found that nobody can go.
        counted = [timers.join("a look at who may send") for timers in clocks]
        try:
            if clocks:
                with self._lock:
                    if self._passing:
                        self._again = True
                        return
                    self._passing = True
            try:
                self._passes()
            except BaseException:
                with self._lock:
                    self._passing = False
                self.look()  # interrupted: what it was asked for is still due
                raise
        finally:
            for participant in counted:
                participant.leave()

    def _unchanged(self, host: _Host) -> bool:
        """Note that ``host`` was heard from: whether that is all there is to
        do, nobody waiting and the host saying what it said."""
        with self._lock:
            host.stamp = stamp = host.stamp + 1
            if self._waiters or self._passing or host.known < 0:
                return False
            if not host.listeners:
                return True
        if host.read()[:2] != (host.limit, host.until):
            return False
        with self._lock:
            if host.stamp == stamp:
                host.known = stamp
            return not self._waiters

    def _passes(self) -> None:
        while True:
            with self._lock:
                self._again = False
                hosts = {h: (h.stamp, h.version) for h in self._hosts.values()
                         if (h.listeners and h.known != h.stamp) or any(w.want.host is h for w in self._waiters)}
            readings = [(h, *seen, h.read()) for h, seen in hosts.items()]
            wakes: list = []
            try:
                with self._lock:
                    self._decide(readings, wakes)
                    done = not self._again
                    if done:
                        self._passing = False
            finally:  # an interruption takes back no grant already given
                for wake in wakes:
                    wake.set()
            if done:
                return

    def _decide(self, readings: list, wakes: list) -> None:
        """The decision on what was read, each reading with the stamp and the
        version known before it; the events to set go to ``wakes``. Called
        with the register's lock held."""
        for host in self._hosts.values():
            host.fresh = False
        for host, stamp, version, reading in readings:
            # Heard from since, or a later state was read since: it is read
            # again first.
            if host.stamp != stamp or (host.version != version and reading[2] < host.version):
                self._again = True
                continue
            host.note(reading, stamp)
            host.fresh = True
            for requester in host.listeners:
                if requester._hear(host, host.limit, host.until) and requester.wake is not None:
                    wakes.append(requester.wake)
        put_off: set = set()
        supervisor = self._supervisor
        while self._waiters:
            chosen, stopped = choose([w for w in self._waiters if w not in put_off], supervisor._send_limit - supervisor._sends,
                                     self.bytes)
            if chosen is None:
                break
            if not self._give(chosen):
                put_off.add(chosen)
                continue
            for waiter in stopped:
                waiter.passed += 1
            if not chosen.asking:
                wakes.append(chosen.wake)
        for waiter in self._waiters:
            host = waiter.want.host
            if host is None:
                continue
            if not host.fresh:
                self._again = True
            elif waiter.until != host.until:
                waiter.until = host.until
                if not waiter.asking:
                    wakes.append(waiter.wake)
        if self._waiters:
            wakes.extend(self._note_stuck())

    def _give(self, waiter: Waiter) -> bool:
        """Reserve, register and grant, all or nothing: whether it was
        done (another thread may have used the run's room meanwhile). A
        failure is the waiter's, whose owner raises it; an interruption is
        raised here, and the waiter still waits."""
        want, requester, host = waiter.want, waiter.requester, waiter.want.host
        run = part = engine = grant = None
        at = self._waiters.index(waiter)
        before = requester.waiting, requester.live, requester.turn
        out = host.out if host is not None else 0
        try:
            if want.account is not None:
                run = (want.account.reserve({"bytes_in_flight": want.ceiling}) if requester.live
                       else want.account.reserve_up_to("bytes_in_flight", want.ceiling))
                if not run:
                    return False
                part = requester.bytes.take(run.left.get("bytes_in_flight", 0), waiter.group, waiter.run_promise)
            engine = self.bytes.take(want.ceiling, waiter.group, waiter.promise)
            grant = Grant(self, waiter, run, part, engine)
            grant.activity = self._supervisor._add("send", want.name, want.run_id, want.cancel, None)
            grant.activity.grant = grant
            self._waiters.remove(waiter)
            self._counter += 1
            requester.waiting -= 1
            requester.live += 1
            requester.turn = self._counter
            self._out.add(grant)
            if host is not None:
                host.out += 1
            waiter.grant, waiter.state = grant, "granted"
            return True
        except BaseException as exc:
            waiter.grant, waiter.state = None, "waiting"
            requester.waiting, requester.live, requester.turn = before
            if host is not None:
                host.out = out
            if waiter not in self._waiters:
                self._waiters.insert(at, waiter)
            if grant is not None:
                self._out.discard(grant)
                if grant.activity is not None:
                    grant.activity.grant = None
                    self._supervisor._sends -= 1
                    self._supervisor._take_off([grant.activity])
            for reserved in (run, part, engine):
                if reserved:
                    reserved.close()
            if not isinstance(exc, Exception):
                raise
            waiter.error, waiter.state = exc, "failed"
            self._waiters.remove(waiter)
            requester.waiting -= 1
            return True

    def _ended(self, activity: Any) -> None:
        """A send left the register. Called with its lock held."""
        grant, activity.grant = activity.grant, None  # no cycle is left to the collector
        host = grant.host if grant is not None else None
        for scope in ("places", "bytes", host):
            self._stuck.pop(scope, None)
        if grant is None:
            return
        grant.left()
        self._out.discard(grant)
        if host is not None:
            host.out -= 1

    # -- nothing can be sent ------------------------------------------------------------------

    def _note_stuck(self) -> list:
        """What stops a waiter is held by sends that linger, and by nothing
        else: say so to its requester, once an episode."""
        sends = [a for a in self._supervisor._register.values() if a.kind == "send"]
        if not any(a.lingering for a in sends):
            return []
        wakes = []
        all_linger = all(a.lingering for a in sends)
        full = len(sends) >= self._supervisor._send_limit
        for waiter in self._waiters:
            host = waiter.want.host
            scope: Any = None
            what, held = "places", len(sends)
            if waiter.cancelled:
                continue
            if full:
                scope = "places" if all_linger else None
            elif host is not None and host.fresh and host.limit is not None and host.out >= host.limit:
                if all(g.activity.lingering for g in self._out if g.host is host):
                    scope, held = host, host.out
            elif all_linger and waiter.open:
                scope = what = "bytes"
            if scope is None:
                continue
            episode = self._stuck.get(scope)
            if episode is None:
                self._episodes += 1
                episode = self._stuck[scope] = self._episodes
            requester = waiter.requester
            if requester.stuck.get(scope) != episode:
                requester.stuck[scope] = episode
                requester.notices.append(_lingering(what, host.name if scope is host else None, held))
                wakes.append(waiter.wake)
        return wakes

    # -- closing -----------------------------------------------------------------------------------

    def _close(self) -> list:
        """The register is closing: every waiter is refused. The events to
        set. Called with its lock held."""
        refused, self._waiters = self._waiters, []
        for waiter in refused:
            waiter.state = "refused"
            waiter.requester.waiting -= 1
        self._refused.extend(refused)
        return [w.wake for w in refused]


def _lingering(what: str, host: Optional[str], held: int) -> Issue:
    """The notice that sends given up on hold every place (of ``host``, when
    given), or the bytes for replies."""
    there = "" if host is None else f" to {clipped(host)}"
    holds = f"Every place to send{clipped(there)} ({held:,d}) is held" if what == "places" else "The memory for replies is held"
    return Issue(code="engine.sends_lingering",
                 message=f"{clipped(holds)} by requests that were given up on and have not returned; nothing more is sent"
                         f"{clipped(there)} until one does.")
