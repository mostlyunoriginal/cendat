"""When a request may no longer be sent: its host asked for a pause, or its
time is over.

Both can come at any moment between the decision to send and the send. A
grant that meets a pause goes back to waiting in the place it had; a deadline
is one instant, fixed when the caller asked, whatever the wait went to. And
while a place is about to be given back, a virtual clock stands still."""

import threading

import pytest

from cendat.contracts import EngineSettings, FailureInfo, Reply, Request, RunState
from cendat.contracts.transport import HOSTS, UNTHROTTLED, HostThrottle
from cendat.engine import CancelToken, Credential, create_engine
from cendat.engine import http as H
from cendat.engine import inflight as I
from cendat.engine import scheduler as S
from cendat.engine.boundaries import BoundaryService, _Job
from cendat.engine.budget import Account
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.core import _KeyCheckCall
from cendat.engine.supervisor import Supervisor
from cendat.testing import (
    TEST_KEY,
    FakeCensusAPI,
    HttpResponse,
    ReferenceEngine,
    Scenario,
    ThrottlingScenarioTransport,
    World,
    county_case,
)
from cendat.testing.http import http_transport
from cendat.testing.world import case_query

from .catalog_support import Caller, until
from .test_grants import Kit

WAIT = 15
API = HOSTS[0]
BODY = b'[["NAME", "state"], ["Rhode Island", "44"]]'


class Service:
    """An engine over the HTTP transport. ``calls`` are the requests that
    reached the adapter: when, and until when the host had asked for a pause
    at that moment. With ``wait`` the first is held there, and then refused
    with an HTTP 429 asking for that many seconds."""

    def __init__(self, clock, wait=None, then=None, **settings):
        self.clock, self.wait, self.then = clock, wait, then
        self.calls, self.first, self.answer = [], threading.Event(), threading.Event()
        self.transport, _ = http_transport(self.service, clock=clock)
        self.engine = create_engine(Credential(TEST_KEY), clock=clock, transport=self.transport,
                                    settings=EngineSettings(**settings))

    def service(self, request):
        self.calls.append((self.clock.monotonic(), self.transport.throttle(API).pause_until))
        if len(self.calls) == 1 and self.wait is not None:
            self.first.set()
            assert self.answer.wait(WAIT)
            return HttpResponse(429, (("Retry-After", str(self.wait)),), b"")
        return self.then(request) if self.then else HttpResponse(200, (), BODY)

    def pause(self, seconds):
        failure = FailureInfo(kind="server_error", reason="429", retryable=True)
        self.transport._throttle.note(API, Reply(outcome="retryable", status=429, failure=failure), wait=seconds,
                                      now=self.clock.monotonic())

    def check(self, **kw):
        caller = Caller(lambda: self.engine.check_credential(**kw))
        caller.start()
        return caller


@pytest.fixture
def serve():
    made = []

    def build(*args, **kw):
        made.append(Service(*args, **kw))
        return made[-1]

    yield build
    for one in made:
        one.answer.set()
        one.engine.close(WAIT)
        one.transport.close()


# --------------------------------------------------------------------------
# A pause
# --------------------------------------------------------------------------


def _noted_and_held(monkeypatch):
    """The first reply that slows a host is held as the transport has noted
    it: published, and told to nobody."""
    note, noted, tell = H.HttpTransport._noted, threading.Event(), threading.Event()

    def held(self, *args, **kw):
        reply = note(self, *args, **kw)
        if not noted.is_set():
            noted.set()
            assert tell.wait(WAIT)
        return reply

    monkeypatch.setattr(H.HttpTransport, "_noted", held)
    return noted, tell


def _hold_first_reading(transport, monkeypatch, wanted):
    """Hold the first pass made on a thread ``wanted`` names, once it has read
    the host."""
    throttle, read, go = transport.throttle, threading.Event(), threading.Event()

    def reading(host):
        said = throttle(host)
        if wanted() and not read.is_set():
            read.set()
            assert go.wait(WAIT)
        return said

    monkeypatch.setattr(transport, "throttle", reading)
    return read, go


@pytest.mark.parametrize("second", ["a key check", "a run"])
def test_a_pass_that_read_the_host_before_it_asked_for_a_pause_sends_nothing_into_it(serve, monkeypatch, second):
    clock = VirtualClock()
    s = serve(clock, 7, FakeCensusAPI(World()) if second == "a run" else None, max_in_flight=4)
    first = s.check(timeout=60)
    assert s.first.wait(WAIT)
    reads = threading.Event()
    others = {first.ident}
    read, go = _hold_first_reading(s.transport, monkeypatch, lambda: reads.is_set() and threading.get_ident() not in others
                                   and not threading.current_thread().name.startswith("cendat-send"))
    noted, tell = _noted_and_held(monkeypatch)
    reads.set()
    asks = s.check(timeout=60) if second == "a key check" else s.engine.start(case_query("counties"))
    assert read.wait(WAIT)
    s.answer.set()
    assert noted.wait(WAIT)
    go.set()  # the pass decides now, on what it read
    # Whoever asked waits for the pause, or (wrongly) has reached the service.
    assert until(lambda: len(s.calls) > 1 or s.engine.supervisor.grants.waiting(), WAIT)
    assert len(s.calls) == 1, s.calls
    tell.set()
    if second == "a run":
        assert asks.wait(WAIT) and asks.state == RunState.COMPLETED
    else:
        assert asks.outcome()[0].accepted
    assert first.outcome()[0].status == 429
    assert min(at for at, _ in s.calls[1:]) == 7.0 and all(until_ is None for _, until_ in s.calls[1:])


def test_a_grant_given_before_the_pause_is_not_sent_into_it(serve, monkeypatch):
    clock = VirtualClock()
    s = serve(clock, 30, max_in_flight=4)
    lend, held, go, lent = _KeyCheckCall.lend, threading.Event(), threading.Event(), []

    def lending(self, decoding):
        lent.append(1)
        if len(lent) == 2:
            held.set()
            assert go.wait(WAIT)
        lend(self, decoding)

    monkeypatch.setattr(_KeyCheckCall, "lend", lending)
    first = s.check(timeout=60)
    assert s.first.wait(WAIT)
    second = s.check(timeout=60)
    assert held.wait(WAIT)  # its grant is given, and its thread is on its way
    s.answer.set()
    assert first.outcome()[0].status == 429
    go.set()
    assert second.outcome()[0].accepted
    assert [at for at, _ in s.calls] == [0.0, 30.0]
    assert s.engine.supervisor.grants.bytes.total == 0 and s.engine._key_checks.live == 0


def test_a_run_whose_grant_meets_a_pause_waits_in_its_place_and_is_charged_and_logged_once(monkeypatch):
    clock, case = VirtualClock(), county_case({"10": ["001"]})
    transport = ThrottlingScenarioTransport(clock=clock)
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY), clock=clock, transport=transport)
    from cendat.engine import attempts as A

    lend, contexts, paused = A._Call.lend, [], []

    def lending(self, decoding):
        if self.what[0] == "data" and not paused:
            paused.append(1)
            transport.slow(API, pause=9.0)
        lend(self, decoding)

    begin = A.begin

    def noted(ctx, sending):
        contexts.append(ctx)
        return begin(ctx, sending)

    monkeypatch.setattr(A._Call, "lend", lending)
    monkeypatch.setattr(A, "begin", noted)
    try:
        run = e.start(case.query)
        assert run.wait(WAIT) and run.state == RunState.COMPLETED and paused
        (work,) = run.result().coverage.work
        assert [(a.n, a.outcome, a.at) for a in work.attempts] == [(1, "ok", 9.0)]
        assert [at for _, at in transport.sent_at] == [0.0, 9.0] and len(e.sent) == 1
        assert contexts[-1].account.used("planned_sends") == 1 and contexts[-1].account.outstanding() == {}
    finally:
        assert e.close(WAIT) == ()


def test_a_place_met_by_a_pause_keeps_its_turn_and_its_age():
    """Two requesters wait out one pause. The one that had been granted and
    came back goes first, though the other asked before it came back."""
    k = Kit(1)
    a, b = k.requester("a"), k.requester("b")
    ends = []

    def owner(requester, name):
        with k.timers.joined(name):
            grant = k.g.wait(requester, k.want(name), k.timers)
            ends.append((name, k.clock.monotonic()))
            grant.abandon()

    k.hosts.on_read = lambda host: None
    reads = []

    def read(host):
        # The decision reads an open host; the look at the dispatch a paused one.
        reads.append(host)
        if len(reads) == 1:
            k.hosts.said[API] = HostThrottle(pause_until=5.0)
            second.start()
            assert until(lambda: "b" in k.g.waiting() or len(reads) > 1, WAIT)

    second = Caller(owner, b, "b")
    k.hosts.on_read = read
    first = Caller(owner, a, "a")
    first.start()
    assert first.outcome() == second.outcome() == (None, None)
    assert ends == [("a", 5.0), ("b", 5.0)]
    assert k.g.bytes.total == 0 and k.s.count("send") == 0
    k.s.begin_close()


def test_a_reading_says_which_state_of_the_throttle_it_is():
    clock = VirtualClock()
    transport, _ = http_transport(lambda request: HttpResponse(204, (), b""), clock=clock, max_in_flight=4)
    fake = ThrottlingScenarioTransport(clock=clock)
    try:
        assert UNTHROTTLED.version == 0
        first = transport.throttle(API)
        assert transport.throttle(API).version == first.version
        failure = FailureInfo(kind="server_error", reason="429", retryable=True)
        refused = Reply(outcome="retryable", status=429, failure=failure)
        transport._throttle.note(API, refused, wait=3.0, now=0.0)
        slowed = transport.throttle(API)
        assert slowed.version > first.version
        clock.advance(4.0)  # the end of a pause is no change: the reading said when it would be
        assert transport.throttle(API).version == slowed.version
        transport.set_max_in_flight(1)
        assert transport.throttle(API).version > slowed.version
        before = fake.throttle(API).version
        fake.slow(API, limit=2)
        assert fake.throttle(API).version > before
        assert HostThrottle(limit=2, version=5) == HostThrottle(limit=2)  # the version says when, not what
    finally:
        transport.close()


def test_a_pass_never_decides_on_a_reading_older_than_one_already_made():
    k = Kit(2)
    a = k.requester("a")
    k.hosts.said[API] = HostThrottle(version=1)
    k.ask(a)
    host = k.g.host(k.hosts, Request(endpoint="catalog"), k.clock)
    inside, go = threading.Event(), threading.Event()
    passer = Caller(lambda: k.ask(a))

    def read(name):
        if threading.current_thread() is passer and not inside.is_set():
            inside.set()
            assert go.wait(WAIT)

    k.hosts.on_read = read
    passer.start()
    assert inside.wait(WAIT)  # it holds version 1
    k.hosts.said[API] = HostThrottle(limit=1, pause_until=30.0, version=2)
    k.g.paused(host)  # a grant that looked at its dispatch read version 2, and told nobody of an answer
    go.set()
    waiter, error = passer.outcome()
    assert error is None and (waiter.state, waiter.until) == ("waiting", 30.0)
    for token in k.s.begin_close():
        token.cancel()


# --------------------------------------------------------------------------
# A deadline
# --------------------------------------------------------------------------


@pytest.mark.parametrize("clock,pause,timeout", [(VirtualClock, 60.0, 15.0), (Clock, 3600.0, 0.02)], ids=["virtual", "real"])
def test_a_key_check_ends_at_its_time_when_its_host_is_paused(serve, clock, pause, timeout):
    clock = clock()
    s = serve(clock)
    s.pause(pause)
    start = clock.monotonic()
    said, error = s.check(timeout=timeout).outcome()
    assert error is None and said.outcome == "unchecked" and "timed out" in said.reason and s.calls == []
    assert timeout <= clock.monotonic() - start < pause
    assert s.engine.supervisor.grants.bytes.total == 0 and s.engine._key_checks.live == 0
    assert s.engine.supervisor.count("send") == 0


def test_a_key_check_ends_at_its_time_when_every_place_is_taken(serve):
    s = serve(VirtualClock(), max_in_flight=1)
    busy = s.engine.supervisor.admit_send("busy", run_id=None, cancel=None)
    said, error = s.check(timeout=2).outcome()
    assert error is None and said.outcome == "unchecked" and "timed out" in said.reason
    assert s.clock.monotonic() == 2.0 and s.calls == []
    busy.end()


@pytest.mark.parametrize("late,left", [(4.0, 1.0), (4.9, 5 - 4.9)])
def test_a_key_check_gives_the_transport_only_the_time_that_is_left(serve, monkeypatch, late, left):
    s = serve(VirtualClock())
    lend, seen = _KeyCheckCall.lend, []

    def slowly(self, decoding):
        s.clock.advance(late)
        lend(self, decoding)

    def send(request, context):
        seen.append((s.clock.monotonic(), context.deadline, context.timeout))
        return Reply(outcome="empty", status=204)

    monkeypatch.setattr(_KeyCheckCall, "lend", slowly)
    monkeypatch.setattr(s.transport, "send", send)
    assert s.engine.check_credential(timeout=5).accepted
    assert seen == [(late, pytest.approx(left), pytest.approx(left))]


def test_a_key_check_whose_time_is_over_at_its_dispatch_is_not_sent(serve, monkeypatch):
    s = serve(VirtualClock())
    lend = _KeyCheckCall.lend

    def slowly(self, decoding):
        s.clock.advance(5.0)  # exactly its time
        lend(self, decoding)

    monkeypatch.setattr(_KeyCheckCall, "lend", slowly)
    said = s.engine.check_credential(timeout=5)
    assert said.outcome == "unchecked" and "timed out" in said.reason and s.calls == []


class Counts:
    """A transport that notes each send and the deadline it was given."""

    def __init__(self, clock):
        self.clock, self.calls = clock, []

    def throttle(self, host):
        return UNTHROTTLED

    def send(self, request, context):
        self.calls.append((self.clock.monotonic(), context.deadline, context.timeout))
        return Reply(outcome="empty", status=204)


@pytest.mark.parametrize("ends,late", [(1.0, 1.0), (1.0, 2.0), (30.0, 120.0), (4.0, 3.0)])
def test_a_boundary_send_whose_place_comes_with_its_deadline_is_not_sent(monkeypatch, ends, late):
    """The place comes free and the deadline passes while the fetch is not
    looking: the deadline is one instant, and the grant does not move it."""
    clock, s = VirtualClock(), Supervisor(1)
    transport = Counts(clock)
    service = BoundaryService(transport, supervisor=s, clock=clock)
    grants, timers = s.grants, s.timers(clock)
    busy = grants.take(grants.ask(grants.requester("one"), S.Want("busy", cancel=None, ceiling=1), threading.Event()))
    job = _Job(None, clock=clock, deadline=ends, max_sends=5, max_features=100)
    job.spend_send()
    back = timers.join("holds time back")
    arm, armed, go = timers.arm, threading.Event(), threading.Event()

    def held(*args, **kw):
        entry = arm(*args, **kw)
        armed.set()
        assert go.wait(WAIT)
        return entry

    monkeypatch.setattr(timers, "arm", held)

    def fetch():
        with service._sent(job, Request(endpoint="catalog"), 1, "metadata") as reply:
            return reply.outcome

    caller = Caller(fetch)
    caller.start()
    try:
        assert armed.wait(WAIT)
        clock.advance(late)
        busy.abandon()
    finally:
        go.set()
    value, error = caller.outcome()
    if late < ends:
        assert (value, transport.calls, job.sends) == ("empty", [(late, ends - late, ends - late)], 1)
    else:
        assert "deadline passed" in getattr(error, "reason", "") and transport.calls == [] and job.sends == 0
    assert s.count("send") == 0 and grants.bytes.total == 0
    back.leave()
    s.begin_close()
    timers.close()


# --------------------------------------------------------------------------
# Time stands still while a place is about to be given back
# --------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["a send ends", "the limit is raised"])
def test_time_does_not_pass_between_a_free_place_and_the_look_for_who_takes_it(monkeypatch, how):
    clock, s = VirtualClock(), Supervisor(1)
    timers, grants = s.timers(clock), s.grants

    def want(name):
        return S.Want(name, cancel=None, ceiling=1)

    first = grants.take(grants.ask(grants.requester("first"), want("a"), threading.Event()))
    first.activity.linger()
    first.let_go()
    running, granted = timers.join("the last one running"), []

    def owner():
        with timers.joined("the owner"):
            grant = grants.wait(grants.requester("second"), want("b"), timers)
            granted.append(clock.monotonic())
            grant.abandon()

    waiting = Caller(owner)
    waiting.start()
    sleeper = Caller(timers.wait, 7.0)
    sleeper.start()
    assert until(lambda: "a place to send" in clock.held_back() and "its time" in clock.held_back(), WAIT)
    looking, go, join = threading.Event(), threading.Event(), timers.join

    def joining(name):
        if "look at who" in name and not looking.is_set():
            looking.set()
            assert go.wait(WAIT)
        return join(name)

    monkeypatch.setattr(timers, "join", joining)
    freeing = Caller(first.activity.end if how == "a send ends" else lambda: s.set_send_limit(2))
    freeing.start()
    try:
        assert looking.wait(WAIT)
        assert s.count("send") < s.send_limit  # the place is free, and nobody has looked
        running.leave()
        assert clock.monotonic() == 0.0, clock.held_back()
    finally:
        go.set()
    assert freeing.outcome()[1] is None and waiting.outcome()[1] is None and granted == [0.0]
    assert sleeper.outcome()[1] is None and clock.monotonic() == 7.0
    first.activity.end()
    s.begin_close()
    timers.close()


# --------------------------------------------------------------------------
# What a send says as it ends, and what a requester may expect
# --------------------------------------------------------------------------


class Held:
    """A send held on the wire; with ``says`` it tells of its arrival first."""

    def __init__(self, says=None):
        self.says, self.on_wire, self.go = says, threading.Event(), threading.Event()

    def lend(self, decoding):
        self.decoding = decoding

    def __call__(self):
        if self.says is not None:
            self.decoding.arrived(self.says)
        self.on_wire.set()
        assert self.go.wait(WAIT)
        return Reply(outcome="empty", status=204)


def _one_send(call):
    k = Kit(4, 1000)
    account = Account({"bytes_in_flight": 1000})
    other = k.requester("b", tell=lambda *a, **kw: None)
    k.g.take(k.ask(other)).abandon()  # it has asked for the host, and waits for nothing
    want = k.want("cendat-send-a", ceiling=100)
    want.account = account
    grant = k.g.take(k.g.ask(k.requester("a", limit=1000), want, threading.Event()))
    cancel = CancelToken()
    box = I.Mailbox(k.timers, cancel)
    box.launch("item", grant.activity, call, 100.0, grant=grant)
    assert call.on_wire.wait(WAIT)
    return k, account, other, grant, cancel, box


def test_a_send_that_was_given_up_still_says_what_its_host_answered():
    """Its owner waits for it no more, and another requester that asked for the
    host has nothing waiting: it is told of the pause all the same."""
    call = Held()
    k, account, other, grant, cancel, box = _one_send(call)
    host, stamp = grant.host, grant.host.stamp
    cancel.cancel()
    assert box.next()[2] == "cancelled"
    k.hosts.said[API] = HostThrottle(limit=2, pause_until=30.0)  # what its HTTP 429 published
    call.go.set()
    assert until(lambda: k.s.count("send") == 0, WAIT)
    assert host.stamp > stamp and other.has_news
    grant.let_go()
    box.close()
    k.s.begin_close()


def test_an_arrival_without_a_body_gives_back_the_room_for_one_at_once():
    call = Held(says=0)
    k, account, other, grant, cancel, box = _one_send(call)
    assert (k.g.bytes.held, account.outstanding(), k.s.count("send")) == (0, {}, 1)
    call.go.set()
    assert box.next()[2] == "reply"
    grant.let_go()
    box.close()
    k.s.begin_close()


@pytest.mark.parametrize("asked", ["B1 B2 A1 A2 C1", "A1 A2 A3 B1 C1 B2", "C1 A1 B1 B2 B3 A2 C2 A3"])
def test_turns_are_the_requesters_and_the_wait_of_each_waiter_is_bounded(asked):
    """Of ``R`` requesters, a waiter with ``k`` of its own requester's ahead
    sees at most ``(k + 1) * R - 1`` grants before its own."""
    k, names = Kit(1), asked.split()
    who = {name[0]: k.requester(name[0]) for name in names}
    held = k.g.take(k.ask(k.requester("busy")))
    waits, order = [k.ask(who[name[0]], name=name) for name in names], []
    held.abandon()
    while len(order) < len(names):
        (now,) = [w for w in waits if w.state == "granted"]
        order.append(now.want.name)
        k.g.take(now).abandon()
    for name in names:
        ahead = sum(1 for other in names[:names.index(name)] if other[0] == name[0])
        assert order.index(name) <= (ahead + 1) * len(who) - 1, order
    k.s.begin_close()
