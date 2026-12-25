"""The queue that grants places to send, by itself: turns, hosts, pauses, the
passes that decide, the limit, closing. No run here; every interleaving is
set up with events, and every wait has its own limit."""

import ast
import inspect
import threading
from pathlib import Path

import pytest

import cendat.engine
from cendat.contracts import Notice, PlanLimitError, Request, ThrottleChanged
from cendat.contracts.transport import HOSTS, HostThrottle
from cendat.engine import CancelToken
from cendat.engine import budget as B
from cendat.engine import clock as clock_module
from cendat.engine import scheduler
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.scheduler import PASSED_OVER, Pause, Want, host_of
from cendat.engine.supervisor import Supervisor, SupervisorClosing
from cendat.engine.work import _Cancelled

from .catalog_support import Caller, until

WAIT = 15
API, TIGER = HOSTS
CATALOG, SHAPES = Request(endpoint="catalog"), Request(endpoint="tiger_root")


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    """Every periodic look an hour away: what completes was woken."""
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


class Hosts:
    """The part of a transport the queue reads."""

    def __init__(self, clock=None):
        self.said = {API: HostThrottle(), TIGER: HostThrottle()}
        self.reads = []
        self.on_read = None

    def throttle(self, host):
        said = self.said[host]
        self.reads.append(host)
        if self.on_read is not None:
            self.on_read(host)
        return said


class Kit:
    """A register, its queue and one clock."""

    def __init__(self, limit=1, room=1000, clock=None):
        self.s = Supervisor(limit, room)
        self.g = self.s.grants
        self.clock = clock if clock is not None else VirtualClock()
        self.timers = self.s.timers(self.clock)
        self.hosts = Hosts()
        self.names = 0

    def want(self, name=None, *, request=CATALOG, ceiling=1, cancel=None, keep=None):
        self.names += 1
        return Want(name or f"send-{self.names}", cancel=cancel, ceiling=ceiling, keep=keep,
                    host=self.g.host(self.hosts, request, self.clock))

    def ask(self, requester, **kw):
        return self.g.ask(requester, self.want(**kw), threading.Event())

    def requester(self, name="r", **kw):
        return self.g.requester(name, clock=self.clock, **kw)


@pytest.fixture
def kit():
    made = []

    def make(*args, **kw):
        made.append(Kit(*args, **kw))
        return made[-1]

    yield make
    for k in made:
        for token in k.s.begin_close():
            token.cancel()


def _end(kit, waiter):
    kit.g.take(waiter).abandon()


# --------------------------------------------------------------------------
# Turns, waiting and giving back
# --------------------------------------------------------------------------


def test_a_free_place_is_granted_at_once_and_the_others_in_turn(kit):
    k = kit(1)
    a, b, c = (k.requester(n) for n in "abc")
    first = k.ask(a, name="a1")
    assert first.state == "granted" and k.s.count("send") == 1
    rest = [k.ask(a, name="a2"), k.ask(b, name="b1"), k.ask(b, name="b2"), k.ask(c, name="c1"), k.ask(a, name="a3")]
    assert k.g.waiting() == ("a2", "b1", "b2", "c1", "a3")
    order, now = [], first
    while now is not None:
        _end(k, now)
        now = next((w for w in rest if w.state == "granted"), None)
        if now is not None:
            order.append(now.want.name)
    assert order == ["a2", "b1", "c1", "a3", "b2"]
    assert k.s.count("send") == 0 and k.g.bytes.total == 0 and k.g.waiting() == ()


def test_a_grant_given_at_once_wakes_nobody_and_a_later_one_its_owner(kit):
    k = kit(1)
    a = k.requester("a")
    first, second = k.ask(a), k.ask(a)
    assert not first.wake.is_set() and not second.wake.is_set()
    _end(k, first)
    assert second.state == "granted" and second.wake.is_set()


def test_a_waiter_withdrawn_or_granted_and_never_taken_gives_everything_back(kit):
    k = kit(1)
    a, b = k.requester("a"), k.requester("b")
    held, waits, last = k.ask(a, ceiling=5), k.ask(b), k.ask(a)
    k.g.withdraw(waits)
    k.g.withdraw(waits)
    assert waits.state == "withdrawn" and b.waiting == 0
    k.g.withdraw(held)  # granted, never taken: the next has the place
    assert held.state == "withdrawn" and last.state == "granted" and k.g.bytes.total == 1
    grant = k.g.take(last)
    with pytest.raises(RuntimeError, match="no grant to take"):
        k.g.take(last)
    k.g.withdraw(last)  # taken: it is no longer the queue's
    assert k.s.count("send") == 1
    grant.abandon()
    grant.abandon()
    assert k.s.count("send") == 0 and a.live == b.live == 0 and k.g.bytes.total == 0


def test_a_withdrawn_overdue_waiter_lets_those_behind_it_go_without_another_event(kit):
    k = kit(4, 10)
    a, b = k.requester("a"), k.requester("b")
    held = k.ask(b, ceiling=4)
    large = k.ask(a, ceiling=8)
    large.passed = PASSED_OVER
    small = k.ask(b, ceiling=4)
    assert (held.state, large.state, small.state) == ("granted", "waiting", "waiting")
    k.g.withdraw(large)
    assert small.state == "granted"


def test_the_limit_changes_while_requests_wait(kit):
    k = kit(1)
    a = k.requester("a")
    asks = [k.ask(a) for _ in range(4)]
    assert [w.state for w in asks] == ["granted"] + ["waiting"] * 3
    k.s.set_send_limit(3)
    assert [w.state for w in asks] == ["granted"] * 3 + ["waiting"] and k.s.send_limit == 3
    k.s.set_send_limit(1)  # nothing is interrupted
    assert k.s.count("send") == 3
    _end(k, asks[0])
    _end(k, asks[1])
    assert asks[3].state == "waiting"
    _end(k, asks[2])
    assert asks[3].state == "granted"


def test_a_request_the_engine_could_never_hold_is_refused_not_queued(kit):
    k = kit(1, 10)
    with pytest.raises(PlanLimitError) as info:
        k.ask(k.requester(), ceiling=11)
    assert info.value.issues[0].path == ("engine", "bytes_in_flight") and k.g.waiting() == ()
    with pytest.raises(PlanLimitError):
        k.ask(k.requester(), ceiling=6, keep=("join", 2))


def test_a_send_that_cannot_be_registered_leaves_nothing_and_says_why(kit, monkeypatch):
    k = kit(2)
    a = k.requester("a")

    def broken(*args):
        raise MemoryError()

    monkeypatch.setattr(k.s, "_add", broken)
    with pytest.raises(MemoryError):
        k.g.wait(a, k.want(), k.timers)
    monkeypatch.undo()
    assert k.g.bytes.total == 0 and a.live == a.waiting == 0 and k.g.waiting() == ()
    assert k.ask(a).state == "granted"


# --------------------------------------------------------------------------
# Parked owners
# --------------------------------------------------------------------------


@pytest.mark.parametrize("by", ["grant", "cancel", "close", "its own end"])
def test_a_parked_owner_is_woken_by_what_it_waits_for(kit, by):
    k = kit(1)
    held, token = k.ask(k.requester("held")), CancelToken()
    caller = Caller(k.g.wait, k.requester("a"), k.want("it", cancel=token), k.timers,
                    ends_at=5.0 if by == "its own end" else None)
    busy = k.timers.join("busy")
    caller.start()
    assert until(lambda: k.g.waiting() == ("it",), WAIT)
    if by == "grant":
        _end(k, held)
    elif by == "cancel":
        token.cancel()
    elif by == "close":
        k.s.begin_close()
    busy.leave()
    value, error = caller.outcome()
    assert k.g.waiting() == () and k.timers.entries() == ()
    if by == "grant":
        assert error is None and value.activity.name == "it"
        value.abandon()
    elif by == "its own end":
        assert value is None and error is None and k.clock.monotonic() == 5.0
    else:
        assert type(error) is (_Cancelled if by == "cancel" else SupervisorClosing)
    with k.clock._cond:
        assert k.clock._register == []


def test_closing_refuses_every_waiter_at_once_and_names_one_nobody_has_seen(kit):
    k = kit(1)
    a = k.requester("a")
    held, waits = k.ask(a, name="held"), k.ask(a, name="waits")
    k.s.begin_close()
    assert waits.state == "refused" and waits.wake.is_set() and k.g.waiting() == ()
    with pytest.raises(SupervisorClosing):
        k.ask(a)
    assert k.s.wait_empty(lambda: 0.0) == ("held", "waits")
    _end(k, held)
    assert k.s.state == "closing" and k.s.wait_empty(lambda: 0.0) == ("waits",)
    k.g.withdraw(waits)
    assert k.s.state == "closed" and k.s.wait_empty(lambda: 0.0) == ()


# --------------------------------------------------------------------------
# Hosts
# --------------------------------------------------------------------------


def test_a_request_goes_to_the_host_of_its_endpoint():
    assert host_of(CATALOG) == API and host_of(SHAPES) == TIGER and host_of(None) == API


def test_a_hosts_limit_counts_this_engines_sends_and_stops_no_other_host(kit):
    k = kit(9)
    a = k.requester("a")
    k.hosts.said[API] = HostThrottle(limit=1)
    one, two, shapes = k.ask(a), k.ask(a), k.ask(a, request=SHAPES)
    assert (one.state, two.state, shapes.state) == ("granted", "waiting", "granted")
    k.g.take(one).activity.linger()  # given up on: still out to the host
    assert two.state == "waiting"
    k.hosts.said[API] = HostThrottle(limit=2)
    k.g.look()
    assert two.state == "granted"
    k.hosts.said[API] = HostThrottle()  # back to no limit
    assert all(k.ask(a).state == "granted" for _ in range(3))


def test_a_pause_holds_every_requester_of_its_host_until_its_time(kit):
    k = kit(9)
    k.hosts.said[API] = HostThrottle(limit=4, pause_until=30.0)
    busy = k.timers.join("busy")
    callers = [Caller(k.g.wait, k.requester(n), k.want(n), k.timers) for n in "abc"]
    for c in callers:
        c.start()
    assert until(lambda: len(k.timers.entries()) == 3, WAIT), k.clock.held_back()
    assert k.ask(k.requester("d"), request=SHAPES).state == "granted"  # the other host goes on
    assert k.clock.monotonic() == 0.0 and k.s.count("send") == 1
    k.hosts.said[API] = HostThrottle(limit=4, pause_until=40.0)  # a longer one, the limit unchanged
    k.g.look()
    assert until(lambda: [e.due for e in k.timers.entries()] == [40.0] * 3, WAIT)
    k.hosts.said[API] = HostThrottle(limit=4)
    assert k.clock.monotonic() == 0.0
    busy.leave()
    grants = [c.outcome() for c in callers]
    assert all(error is None for _, error in grants) and k.clock.monotonic() == 40.0
    assert k.clock.slept == [30.0] * 3 + [40.0] * 3 or sorted(k.clock.slept) == [30.0] * 3 + [40.0] * 3
    for grant, _ in grants:
        grant.abandon()


class Noting(Clock):
    """The real clock, and the length of every wait asked of it."""

    def __init__(self):
        self.slept = []

    def asked(self, seconds, cancel=None):
        self.slept.append(seconds)


@pytest.mark.parametrize("clock", [VirtualClock, Noting])
def test_a_pause_that_is_over_is_not_waited_for_while_another_owner_reads_the_host(kit, clock):
    """Three owners meet the end of a pause together. One makes the pass, held
    here as it reads the host; the two others leave it to that one and park.
    Neither asks for a wait again: there is no time left to wait for, so the
    bound on the waits asked meanwhile is none at all."""
    k = kit(9, clock=clock())
    k.hosts.said[API] = HostThrottle(limit=4, pause_until=k.clock.monotonic() + 3600.0)
    busy = k.timers.join("busy")
    callers = [Caller(k.g.wait, k.requester(n), k.want(n), k.timers) for n in "abc"]
    for c in callers:
        c.start()
    assert until(lambda: len(k.timers.entries()) == 3, WAIT)
    end = k.clock.monotonic() + (0.05 if clock is Noting else 40.0)
    go, passer, left, parked = threading.Event(), [], set(), set()
    look, park = k.g.look, k.timers.parked

    def on_read(host):
        if k.clock.monotonic() >= end and not passer:
            passer.append(threading.current_thread())
            assert go.wait(WAIT)

    def looking(host=None):
        look(host)
        if k.clock.monotonic() >= end:
            left.add(threading.current_thread())  # it returned at once: left to the pass that is held

    def parking(*args):
        if threading.current_thread() in left:
            parked.add(threading.current_thread())
        return park(*args)

    k.hosts.on_read, k.g.look, k.timers.parked = on_read, looking, parking
    k.hosts.said[API] = HostThrottle(limit=4, pause_until=end)
    teller = Caller(k.g.look)  # a thread of its own: on the real clock it may be the one that is held
    teller.start()
    assert until(lambda: teller.ident is not None and (passer or not teller.is_alive()), WAIT)
    busy.leave()
    try:
        assert until(lambda: passer and parked >= set(callers) - set(passer), WAIT)
        meanwhile = [seconds for seconds in k.clock.slept if seconds <= 0]
        assert k.s.count("send") == 0
    finally:
        go.set()
    grants = [c.outcome() for c in callers]
    assert all(error is None for _, error in grants) and k.clock.monotonic() >= end
    assert teller.outcome()[1] is None
    assert meanwhile == [] and min(k.clock.slept) > 0
    for grant, _ in grants:
        grant.abandon()


class Woken(threading.Event):
    """An owner's event that knows who set it."""

    def __init__(self):
        super().__init__()
        self.by = []

    def set(self):
        self.by.append(threading.current_thread())
        super().set()


@pytest.mark.parametrize("then", ["no place", "a later pause"])
def test_an_owner_that_left_its_look_to_a_pass_that_gives_it_nothing_is_woken_by_that_pass(kit, then):
    """The owner is this thread. Its pause ends while another thread's pass is
    under way, and that pass finds the host full, or paused anew. It wakes the
    owner all the same, for the pause it waited on is no more; and after that
    the owner has nothing to do until the place comes free or the new pause
    ends."""
    k = kit(9)
    here = threading.current_thread()
    out = k.g.take(k.ask(k.requester("busy"))) if then == "no place" else None  # the host's one place
    k.hosts.said[API] = HostThrottle(limit=1, pause_until=40.0)
    wake = Woken()
    waiter = k.g.ask(k.requester("a"), k.want("a"), wake)
    pause = Pause(k.timers, wake, None)
    pause.attend(waiter, None)
    assert k.clock.slept == [40.0]
    k.clock.advance(40.0)
    assert wake.is_set()
    k.hosts.said[API] = HostThrottle(limit=1, pause_until=None if then == "no place" else 70.0)
    held = Held(k.hosts)
    passer = Caller(k.g.look)
    passer.start()
    assert held.inside.wait(WAIT)
    wake.clear()
    wake.by.clear()
    pause.attend(waiter, None)
    try:
        # It would park now: nothing armed, nothing to do, nobody woke it.
        assert k.clock.slept == [40.0] and k.timers.entries() == ()
        assert waiter.state == "waiting" and not pause.stirred(waiter) and not wake.is_set()
    finally:
        held.go.set()
    assert passer.outcome()[1] is None
    assert wake.is_set() and set(wake.by) == {passer} and waiter.state == "waiting"
    wake.clear()
    wake.by.clear()
    pause.attend(waiter, None)
    reads = len(k.hosts.reads)
    pause.attend(waiter, None)  # looked at again, it does nothing more: it does not spin
    assert len(k.hosts.reads) == reads and not pause.stirred(waiter) and not wake.is_set()
    if then == "no place":
        assert k.clock.slept == [40.0] and k.timers.entries() == ()
        out.abandon()  # whoever gives the place back makes the pass that grants it
    else:
        assert k.clock.slept == [40.0, 30.0] and [e.due for e in k.timers.entries()] == [70.0]
        k.hosts.said[API] = HostThrottle(limit=1)
        k.clock.advance(30.0)
        assert wake.is_set() and wake.by == [here]
        pause.attend(waiter, None)
    assert waiter.state == "granted" and wake.is_set()
    k.g.take(waiter).abandon()


def test_an_owner_that_first_attends_to_a_pause_already_over_has_the_host_read(kit):
    """Nobody else will look: no pass is under way and nothing is armed."""
    k = kit(9)
    k.hosts.said[API] = HostThrottle(limit=1, pause_until=40.0)
    wake = Woken()
    waiter = k.g.ask(k.requester("a"), k.want("a"), wake)
    k.clock.advance(40.0)
    assert waiter.until == 40.0 and k.timers.entries() == ()
    pause = Pause(k.timers, wake, None)
    pause.attend(waiter, None)
    assert waiter.state == "granted" and wake.is_set() and k.clock.slept == []
    k.g.take(waiter).abandon()


def test_a_transport_that_cannot_say_is_taken_as_it_last_was(kit):
    k = kit(9)
    a = k.requester("a")
    k.hosts.said[API] = HostThrottle(limit=1)
    k.ask(a)

    def broken(host):
        raise OSError("no")

    k.hosts.on_read = broken
    assert k.ask(a).state == "waiting"
    assert k.ask(a, request=SHAPES).state == "granted"  # never read: no limit


# --------------------------------------------------------------------------
# A pass: what it read, and who holds time back meanwhile
# --------------------------------------------------------------------------


class Held:
    """Holds the first reading of a host, once it is made."""

    def __init__(self, hosts):
        self.inside, self.go = threading.Event(), threading.Event()
        hosts.on_read = self

    def __call__(self, host):
        if not self.inside.is_set():
            self.inside.set()
            assert self.go.wait(WAIT)


def test_a_pass_never_grants_to_a_host_on_a_reading_older_than_its_last_answer(kit):
    k = kit(1)
    a = k.requester("a")
    busy = k.requester("busy")
    out = k.g.take(k.ask(busy, request=SHAPES))  # holds the one place
    asked = [k.ask(a), k.ask(a)]
    k.s.set_send_limit(3)
    # Both went: they are out to the host. Two more wait for a place.
    assert [w.state for w in asked] == ["granted"] * 2
    waits = [k.ask(a), k.ask(a)]
    held = Held(k.hosts)
    passer = Caller(k.g.look)
    passer.start()
    assert held.inside.wait(WAIT)  # it has read "no limit, no pause"
    k.hosts.said[API] = HostThrottle(limit=1, pause_until=30.0)  # published by a 429 ...
    first = k.g.take(asked[0])
    first.answered(0)  # ... which is in,
    out.abandon()  # and a place comes free
    first.abandon()
    held.go.set()
    assert passer.outcome()[1] is None
    assert [w.state for w in waits] == ["waiting"] * 2 and [w.until for w in waits] == [30.0] * 2
    assert not k.g._passing and k.s.count("send") == 1


def test_a_host_asked_for_during_a_pass_is_read_before_it_is_granted_to(kit):
    k = kit(5)
    k.hosts.said[TIGER] = HostThrottle(limit=1, pause_until=30.0)
    held = Held(k.hosts)
    first = Caller(k.ask, k.requester("a"))
    first.start()
    assert held.inside.wait(WAIT)
    shapes = k.ask(k.requester("b"), request=SHAPES)  # left to the pass under way
    assert shapes.state == "waiting"
    held.go.set()
    assert first.outcome()[0].state == "granted"
    assert until(lambda: shapes.until == 30.0, WAIT) and shapes.state == "waiting"


def test_a_look_left_to_another_thread_holds_time_back_until_it_is_made(kit):
    """The giver leaves its look to a thread no clock counts, and stops being
    counted; another engine on the same clock waits for a time."""
    clock = VirtualClock()
    k, other = kit(1, clock=clock), kit(1, clock=clock)
    giver = k.timers.join("the giver")
    count = giver.issue()
    place = k.g.take(k.ask(k.requester("giver"), request=SHAPES))
    waiting = Caller(k.g.wait, k.requester("a"), k.want("it"), k.timers)
    waiting.start()
    sleeper = Caller(other.timers.wait, 5.0)
    sleeper.start()
    parked = lambda: sum(p.state == "parked" for p in clock._register) == 2  # noqa: E731
    assert until(parked, WAIT), clock.held_back()
    held = Held(k.hosts)
    passer = Caller(k.g.look)
    passer.start()
    assert held.inside.wait(WAIT)
    place.abandon()  # its look is left to the thread held in the pass
    count.taken()
    count.ended()
    giver.leave()  # the giver is counted no more
    assert clock.monotonic() == 0.0, clock.held_back()
    held.go.set()
    grant, error = waiting.outcome()
    assert error is None and grant.activity.name == "it"
    assert sleeper.outcome() == (False, None) and clock.monotonic() == 5.0
    grant.abandon()


def test_an_interrupted_pass_is_made_after_all(kit):
    k = kit(1)
    a = k.requester("a")
    held = k.g.take(k.ask(a))
    waits = k.ask(a)

    def interrupted(host):
        k.hosts.on_read = None
        raise KeyboardInterrupt()

    k.hosts.on_read = interrupted
    with pytest.raises(KeyboardInterrupt):
        held.abandon()
    assert waits.state == "granted" and not k.g._passing


# --------------------------------------------------------------------------
# What there is to tell
# --------------------------------------------------------------------------


def _told(k, name="r"):
    events = []

    def tell(cls, **fields):
        events.append((cls, fields))

    return k.requester(name, tell=tell, wake=threading.Event()), events


def _changes(events):
    return [(f["host"], f["limit"], f["pause"], f["reason"]) for cls, f in events if cls is ThrottleChanged]


def test_a_requester_is_told_of_each_change_of_a_host_it_asked_for(kit):
    k = kit(9)
    a, events = _told(k)
    k.hosts.said[API] = HostThrottle(limit=8)
    grant = k.g.take(k.ask(a))
    a.flush()
    assert events == []  # the host is at its full limit: nothing is new
    for said in (HostThrottle(limit=4, pause_until=30.0), HostThrottle(limit=4, pause_until=30.0),
                 HostThrottle(limit=4, pause_until=45.0), HostThrottle(limit=4), HostThrottle(limit=5), HostThrottle()):
        k.hosts.said[API] = said
        k.g.look(grant.host)
        a.flush()
        k.clock.advance(1.0)
    k.hosts.said[TIGER] = HostThrottle(limit=1)
    k.g.look()
    assert _changes(events) == [(API, 4, 30.0, "throttled"), (API, 4, 43.0, "throttled"), (API, 5, None, "recovered"),
                                (API, None, None, "recovered")]
    a.leave()
    k.hosts.said[API] = HostThrottle(limit=1)
    k.g.look(grant.host)
    assert not a.has_news and grant.host.listeners == []


def test_a_requester_that_first_asks_a_slowed_host_is_told_so(kit):
    k = kit(9)
    k.hosts.said[API] = HostThrottle(limit=8)
    k.ask(k.requester("before"))
    k.hosts.said[API] = HostThrottle(limit=2)
    a, events = _told(k)
    k.ask(a)
    a.flush()
    assert _changes(events) == [(API, 2, None, "throttled")]


def test_what_a_last_answer_said_is_told_though_no_pass_has_read_it(kit):
    k = kit(9)
    a, events = _told(k)
    grant = k.g.take(k.ask(a))
    held = Held(k.hosts)
    passer = Caller(k.ask, k.requester("other"))
    passer.start()
    assert held.inside.wait(WAIT)
    k.hosts.said[API] = HostThrottle(limit=3, pause_until=9.0)
    grant.answered(0)  # left to the pass that is held
    a.flush()
    assert events == []
    a.catch_up()
    a.flush()
    assert _changes(events) == [(API, 3, 9.0, "throttled")]
    held.go.set()
    assert passer.outcome()[1] is None
    a.catch_up()
    a.flush()
    assert len(events) == 1


def test_an_answer_that_changes_nothing_costs_no_pass_and_one_that_does_is_told(kit, monkeypatch):
    k = kit(9)
    a, events = _told(k)
    grant = k.g.take(k.ask(a))
    passes, real = [], k.g._passes
    monkeypatch.setattr(k.g, "_passes", lambda: (passes.append(1), real()))
    grant.answered(0)
    assert passes == [] and grant.host.known == grant.host.stamp and not a.has_news
    k.hosts.said[API] = HostThrottle(limit=3)
    k.g.look(grant.host)
    a.flush()
    assert passes == [1] and _changes(events) == [(API, 3, None, "throttled")]


@pytest.mark.parametrize("scope", ["places", "host", "bytes"])
def test_a_requester_is_told_once_an_episode_that_lingering_sends_hold_everything(kit, scope, caplog):
    k = kit(1 if scope == "places" else 9, 10)
    if scope == "host":
        k.hosts.said[API] = HostThrottle(limit=1)
    size = 6 if scope == "bytes" else 1
    a, events = _told(k)
    fetches = k.requester("the catalog")
    held = k.g.take(k.ask(k.requester("gone"), ceiling=size))
    waits, fetch = k.ask(a, ceiling=size), k.ask(fetches, ceiling=size)
    a.flush()
    assert events == []  # the send is still wanted
    held.activity.linger()
    for _ in range(3):
        k.g.look()
        a.flush()
        fetches.flush()
    ((cls, fields),) = events
    assert cls is Notice and fields["issue"].code == "engine.sends_lingering"
    assert {"places": "Every place to send (1)", "host": f"to {API} (1)", "bytes": "memory"}[scope] in fields["issue"].message
    assert [r.getMessage() for r in caplog.records if "the catalog waits to send" in r.getMessage()].__len__() == 1
    held.abandon()  # it returned: the episode is over
    assert waits.state == "granted"
    again = k.g.take(waits)
    again.activity.linger()
    if fetch.state == "granted":  # room for both
        k.g.take(fetch).activity.linger()
    last = k.ask(a, ceiling=size)
    a.flush()
    assert last.state == "waiting" and len(events) == 2  # another episode


# --------------------------------------------------------------------------
# The reply's bytes
# --------------------------------------------------------------------------


def test_a_body_counts_from_its_grant_to_whoever_lets_it_go(kit):
    k = kit(9, 100)
    account = B.Account({"bytes_in_flight": 40})
    run = k.requester("run", limit=40)
    want = Want("w", cancel=None, ceiling=60, account=account)
    grant = k.g.take(k.g.ask(run, want, threading.Event()))
    # All the transport may read, of the engine; what is left, of the run.
    assert k.g.bytes.total == 60 and account.outstanding() == {"bytes_in_flight": 40}
    out = []

    def send():
        grant.answered(25)
        out.append((k.g.bytes.total, account.outstanding()))
        body = account.hold_body(25)
        out.append(body)
        with pytest.raises(RuntimeError, match="held once"):
            account.hold_body(25)

    caller = Caller(send)
    caller.start()
    assert caller.outcome()[1] is None and out[0] == (25, {"bytes_in_flight": 25})
    grant.abandon()  # the send is over, and let go of: the body is still held
    assert k.g.bytes.total == 25 and out[1].left == {"bytes_in_flight": 25}
    out[1].release()
    out[1].release()
    assert k.g.bytes.total == 0 and account.outstanding() == {} and run.live == 0


def test_a_body_larger_than_what_was_left_is_refused_as_it_arrives(kit):
    k = kit(9, 100)
    account = B.Account({"bytes_in_flight": 40})
    kept = account.reserve({"bytes_in_flight": 20})
    grant = k.g.take(k.g.ask(k.requester("run", limit=40), Want("w", cancel=None, ceiling=60, account=account), threading.Event()))

    def send():
        grant.answered(30)
        refused = account.hold_body(30)
        assert not refused and refused.limit == "bytes_in_flight"
        kept.release()
        return account.hold_body(30)

    caller = Caller(send)
    caller.start()
    body, error = caller.outcome()
    assert error is None and body.left == {"bytes_in_flight": 30}
    body.release()
    grant.abandon()
    assert account.outstanding() == {} and k.g.bytes.total == 0


def test_a_run_with_a_send_out_waits_for_a_whole_ceiling_of_its_own_limit(kit):
    k = kit(9, 1000)
    account = B.Account({"bytes_in_flight": 10})
    run = k.requester("run", limit=10)

    def ask(ceiling=6):
        return k.g.ask(run, Want("w", cancel=None, ceiling=ceiling, account=account), threading.Event())

    first, second = ask(), ask()
    assert (first.state, second.state) == ("granted", "waiting")
    k.g.take(first).let_go()  # with none out, what is left is all there will be
    assert second.state == "granted" and account.outstanding() == {"bytes_in_flight": 6}
    k.g.take(second).abandon()


# --------------------------------------------------------------------------
# Nothing looks again on a timer
# --------------------------------------------------------------------------


def test_nothing_waits_for_a_place_by_looking_again():
    """The engine's requests ask the queue: none takes a place directly, and
    none waits for a change of the register in place of a grant."""
    folder = Path(cendat.engine.__file__).parent
    for name in ("core.py", "catalog.py", "boundaries.py", "attempts.py", "inflight.py", "scheduler.py"):
        tree = ast.parse((folder / name).read_text(encoding="utf-8"))
        used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not used & {"admit_send", "wait_changed", "wait_for_change", "changed_since", "sleep"}, name
    waits = [n for n in ast.walk(ast.parse(inspect.getsource(scheduler))) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "wait"]
    assert [ast.unparse(w) for w in waits] == ["wake.wait(timers.NET)"]  # the net every parked owner has


def test_a_real_clocks_pause_is_over_by_itself(kit):
    clock = Clock()
    k = kit(1, clock=clock)
    end = clock.monotonic() + 0.05

    class Paused(Hosts):
        def throttle(self, host):
            return HostThrottle(pause_until=end if clock.monotonic() < end else None)

    k.hosts = Paused()
    caller = Caller(k.g.wait, k.requester(), k.want(), k.timers)
    caller.start()
    grant, error = caller.outcome()
    assert error is None and clock.monotonic() >= end
    grant.abandon()
