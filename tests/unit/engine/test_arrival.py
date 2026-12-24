"""When a reply arrived, what that decides, and what a cancel in flight costs.

The deadline is held against the moment the reply had been read to its end:
whatever comes after it on this side (its connection given back, a wait for
the interpreter's permit, its decoding) cannot make it late. A send that was
handed to the network stays counted however it ended."""

import json
import threading

import pytest
import requests

from cendat.contracts import Budgets, Reply, Request, RunSettings
from cendat.contracts.transport import (
    CANCELLED_REASON,
    IN_FLIGHT_REASON,
    SendContext,
    SendTrace,
    cancelled_in_flight_reply,
)
from cendat.engine import CancelToken, Credential, HttpTransport
from cendat.engine import attempts as A
from cendat.engine import http as http_module
from cendat.engine import inflight as I
from cendat.engine import permit as P
from cendat.engine.budget import Account
from cendat.engine.clock import VirtualClock
from cendat.engine.supervisor import Supervisor
from cendat.testing import TEST_KEY, FakeCensusAPI, Gate, HttpResponse, ReferenceEngine, Scenario, Stall, World, county_case
from cendat.testing.http import FakeCensusAdapter, HttpFakeTransport
from cendat.testing.scenario_transport import ABANDONED, ScenarioTransport
from cendat.testing.tigerweb_kit import FakeTigerWeb, TigerWebTransport

from .catalog_support import Caller as _Caller
from .catalog_support import until
from .test_http_transport import data

WAIT = 15
DEADLINE = 5.0
BODY = json.dumps([["NAME", "state"], ["Rhode Island", "44"]]).encode()


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    monkeypatch.setattr(I, "_RECHECK", 3600.0)
    monkeypatch.setattr(P, "NET", 3600.0)
    monkeypatch.setattr(P, "SLICE", 0.0)


class Caller(_Caller):
    """A call begun at once on a thread of its own."""

    def __init__(self, call):
        super().__init__(call)
        self.start()

    def result(self):
        value, error = self.outcome(WAIT)
        if error is not None:
            raise error
        return value


class Bench:
    """One owner, its account and one transport: sends as a run makes them."""

    def __init__(self, transport, clock, *, limit=None):
        self.transport, self.clock = transport, clock
        self.supervisor = Supervisor(4)
        self.timers = self.supervisor.timers(clock)
        self.permit = P.permit_of(self.timers)
        self.account = Account({"attempts": limit, "planned_sends": limit})
        self.cancel = CancelToken()
        self.checked = []

    def send(self, request=None, check=True):
        """The verdict of one attempt, or the refusal of the account."""
        held = self.account.reserve({"attempts": 1, "planned_sends": 1})
        if not held:
            return held
        context = SendContext(deadline=DEADLINE, timeout=DEADLINE, trace=SendTrace(run="r1", work="w1"))

        def look(reply):
            self.checked.append(P.held())
            return reply

        call = A._Call(self.transport, request or data(), context, None, (), held, "a send", look if check else None)
        activity = self.supervisor.admit_send("cendat-send-r1-w1-1", run_id="r1", cancel=None)
        try:
            return I.send_one(activity, call, cancel=self.cancel, timers=self.timers,
                              deadline=self.clock.monotonic() + DEADLINE)
        finally:
            held.close()

    def used(self):
        assert until(lambda: self.supervisor.count("send") == 0)
        assert self.account.used("attempts") == self.account.used("planned_sends")
        return self.account.used("attempts")

    def close(self):
        self.supervisor.begin_close()
        self.timers.close()


@pytest.fixture
def bench():
    made = []

    def build(transport, clock, **kw):
        made.append(Bench(transport, clock, **kw))
        return made[-1]

    yield build
    for b in made:
        b.close()
        b.transport.close()


def over_http(clock, *, status=200, headers=(), body=BODY, service=None):
    """The real transport over an adapter that answers with one response."""
    adapter = FakeCensusAdapter(service or (lambda request: HttpResponse(status, tuple(headers), body)))
    return HttpTransport(clock=clock, adapter=lambda origin: adapter)


def _arrivals(monkeypatch):
    """The moment and the size each attempt recorded of its arrival."""
    seen = []
    arrive = I._Attempt.arrive

    def noted(self, *a):
        out = arrive(self, *a)
        seen.append((self.arrived_at, self.arrived_bytes))
        return out

    monkeypatch.setattr(I._Attempt, "arrive", noted)
    return seen


# -- the moment --------------------------------------------------------------------


@pytest.mark.parametrize("at, verdict", [(DEADLINE - 1, "reply"), (DEADLINE, "reply"), (DEADLINE + 0.5, "deadline")])
def test_the_deadline_is_held_against_the_arrival(bench, monkeypatch, at, verdict):
    """A release of the connection that takes its time, past the deadline,
    changes nothing. (The transport's own look at the deadline is left out:
    the engine's is what is tested.)"""
    clock = VirtualClock()
    transport = over_http(clock)
    read, release = HttpTransport._read, HttpTransport._release

    def slowly(self, response, context, started):
        got = read(self, response, context, started)
        clock.advance(at)
        return got

    def blocked(response, whole):
        release(response, whole)
        clock.advance(100.0)

    monkeypatch.setattr(HttpTransport, "_read", slowly)
    monkeypatch.setattr(HttpTransport, "_release", staticmethod(blocked))
    arrivals = _arrivals(monkeypatch)
    b = bench(transport, clock)
    got, value = b.send()
    assert got == verdict and b.used() == 1
    assert arrivals == [(at, len(BODY))]
    if verdict == "reply":
        assert value.reply.bytes == len(BODY)
        assert value.ended == at and value.reply.seconds == at and value.state == "passed"
        assert b.checked == [True], "the check runs under the permit"
    assert P.permit_of(b.timers)._holder is None


def test_a_reply_in_time_that_waited_for_the_permit_is_not_a_timeout(bench):
    clock = VirtualClock()
    b = bench(over_http(clock), clock)
    with b.permit.turn():
        sender = Caller(b.send)
        assert until(lambda: b.permit.waiting == 1)
        # The attempt is out: nothing makes the clock move by itself, and its
        # deadline passing does not give it up.
        clock.advance(100.0)
        assert sender.is_alive() and b.permit.waiting == 1
    verdict, value = sender.result()
    assert verdict == "reply" and value.ended == 0.0 and value.reply.outcome == "table"


@pytest.mark.parametrize("later", ["readable", "unreadable"])
def test_an_unreadable_clock_at_the_arrival_leaves_the_moment_to_the_completion(bench, monkeypatch, later):
    clock = VirtualClock()
    b = bench(over_http(clock), clock)
    real, arrive, complete = clock.monotonic, I._Attempt.arrive, I._Attempt.complete

    def broken():
        raise OSError("no clock")

    def without_a_clock(method):
        def call(self, *a):
            self.clock = type("Broken", (), {"monotonic": staticmethod(broken)})()
            try:
                return method(self, *a)
            finally:
                self.clock = clock
        return call

    monkeypatch.setattr(I._Attempt, "arrive", without_a_clock(arrive))
    if later == "unreadable":
        monkeypatch.setattr(I._Attempt, "complete", without_a_clock(complete))
    verdict, value = b.send()
    assert verdict == "reply" and value.state == "passed" and real() == 0.0


def test_a_cancel_between_the_arrival_and_the_completion_withdraws_the_attempt(bench):
    """And the send, which was made, stays counted."""
    clock = VirtualClock()
    b = bench(over_http(clock), clock)
    with b.permit.turn():
        sender = Caller(b.send)
        assert until(lambda: b.permit.waiting == 1)
        b.cancel.cancel()
        assert sender.result() == ("cancelled", None)  # it waits for no permit
        assert b.used() == 1 and b.permit.waiting == 0
    assert b.checked == []


@pytest.mark.parametrize("status, headers, body, outcome", [
    (204, (), b"", "empty"),
    (429, (("Retry-After", "7"),), b"a long body, never read", "retryable"),
    (503, (("Retry-After", "7"),), b"", "retryable"),
    (302, (("Location", "https://api.census.gov/data/invalid_key.html"),), b"", "key_refused"),
])
def test_a_reply_without_a_body_arrives_and_takes_no_turn(bench, monkeypatch, status, headers, body, outcome):
    clock = VirtualClock()
    transport = over_http(clock, status=status, headers=headers, body=body)
    release = HttpTransport._release
    monkeypatch.setattr(HttpTransport, "_release",
                        staticmethod(lambda response, whole: (release(response, whole), clock.advance(100.0))))
    arrivals = _arrivals(monkeypatch)
    b = bench(transport, clock)
    with b.permit.turn():  # held by another throughout
        verdict, value = Caller(lambda: b.send(check=False)).result()
    assert verdict == "reply" and value.outcome == outcome and value.seconds == 0.0
    assert arrivals == [(0.0, value.bytes)] == [(0.0, 0)]
    if status in (429, 503):
        assert transport.throttle("api.census.gov").pause_until == 107.0


def test_the_key_checks_reply_is_held_to_its_arrival_too(monkeypatch):
    clock = VirtualClock()
    release = HttpTransport._release
    monkeypatch.setattr(HttpTransport, "_release",
                        staticmethod(lambda response, whole: (release(response, whole), clock.advance(100.0))))
    transport = over_http(clock)
    with ReferenceEngine(Scenario(county_case({"10": ["001"]})), Credential(TEST_KEY), transport=transport, clock=clock) as e:
        assert e.check_credential(timeout=5.0).outcome == "accepted"
    transport.close()


def test_a_reply_nobody_wants_is_not_decoded(bench, monkeypatch):
    """Given up at its deadline while it was read: the permit is not spent on
    it, and the send stays counted."""
    clock = VirtualClock()
    decoded = []
    real = http_module.decode_reply
    monkeypatch.setattr(http_module, "decode_reply", lambda **kw: (decoded.append(1), real(**kw))[1])
    read = HttpTransport._read
    go = threading.Event()

    def slowly(self, response, context, started):
        got = read(self, response, context, started)
        clock.advance(DEADLINE + 1)
        assert go.wait(WAIT)
        return got

    monkeypatch.setattr(HttpTransport, "_read", slowly)
    b = bench(over_http(clock), clock)
    assert b.send() == ("deadline", None)
    go.set()
    assert b.used() == 1 and decoded == [] and b.permit._grants == 0


def test_the_field_is_checked():
    token = CancelToken()
    for bad in (1, object(), lambda: None):
        with pytest.raises(ValueError):
            SendContext(decoding=bad)
    given = P.Decoding(P.Permit(), token)
    assert SendContext(decoding=given).decoding is given and SendContext().decoding is None


# -- what a cancel in flight costs ----------------------------------------------------


class Held:
    """A place where a send is held on the wire."""

    def __init__(self):
        self.entered, self.go = threading.Event(), threading.Event()

    def __call__(self):
        self.entered.set()
        assert self.go.wait(WAIT)


def _on_the_wire(kind, clock):
    """``(transport, request, held)``: a send of it is held once it is on the
    wire, and its cancel is noticed there."""
    held = Held()
    if kind in ("an exception, nothing read", "between two reads"):
        class Adapter(FakeCensusAdapter):
            def send(self, request, **kw):
                response = super().send(request, **kw)
                held()
                if kind == "between two reads":
                    return response
                raise requests.ConnectionError("cut")

        adapter = Adapter(lambda request: HttpResponse(200, (), BODY))
        return HttpTransport(clock=clock, adapter=lambda origin: adapter), data(), held
    if kind == "the fake services over http":
        transport = HttpFakeTransport(FakeCensusAPI(World()), clock=clock)
        serve = transport.serve
        transport.serve = lambda http, context: (serve(http, context), held())[0]
        return transport, data(), held
    transport = TigerWebTransport(FakeTigerWeb())
    transport.gate, transport.entered, held.go = threading.Event(), held.entered, threading.Event()
    return transport, Request(endpoint="tiger_services"), held


@pytest.mark.parametrize("why", ["given up at its deadline", "cancelled"])
@pytest.mark.parametrize("kind", ["an exception, nothing read", "between two reads", "the fake services over http",
                                  "the boundary service"])
def test_a_send_stopped_on_the_wire_stays_counted(bench, kind, why):
    clock = VirtualClock()
    transport, request, held = _on_the_wire(kind, clock)
    replies = []
    real = transport.send
    transport.send = lambda r, c: (replies.append(real(r, c)), replies[-1])[1]
    b = bench(transport, clock, limit=1)
    sender = Caller(lambda: b.send(request, check=False))
    assert held.entered.wait(WAIT)
    if why == "cancelled":
        b.cancel.cancel()
    else:
        clock.advance(DEADLINE + 1)
    assert sender.result() == ("cancelled" if why == "cancelled" else "deadline", None)
    held.go.set()
    assert b.used() == 1, "the send went out and is not counted"
    (reply,) = replies
    assert reply.failure.kind == "connection_error" and reply.failure.reason == IN_FLIGHT_REASON
    # The next admission at the limit: not one send too many.
    refused = b.send(request, check=False)
    assert not refused and refused.limit == "attempts"


def test_a_send_refused_before_it_went_out_costs_nothing(bench, monkeypatch):
    clock = VirtualClock()
    transport = over_http(clock)
    b = bench(transport, clock, limit=1)
    real = HttpTransport._session

    def last_look(self, origin):
        b.cancel.cancel()  # after the send entered, before the adapter has the request
        return real(self, origin)

    monkeypatch.setattr(HttpTransport, "_session", last_look)
    replies = []
    send = transport.send
    transport.send = lambda r, c: (replies.append(send(r, c)), replies[-1])[1]
    assert b.send(check=False) == ("cancelled", None)
    assert b.used() == 0 and replies[0].failure.reason == CANCELLED_REASON


def test_every_transport_says_the_same_of_a_send_cancelled_in_flight():
    assert ABANDONED == cancelled_in_flight_reply() and ABANDONED.failure.reason != CANCELLED_REASON
    gate_case = county_case({"10": ["001"]}).on("data", Stall(Gate()))
    transport = ScenarioTransport()
    token = CancelToken()
    request = data()
    sender = []

    def send():
        transport.note(gate_case, "data", 0, (("state", "10"),), None)
        sender.append(transport.send(request, SendContext(cancel=token)))

    t = threading.Thread(target=send, daemon=True)
    t.start()
    assert until(lambda: transport.wire.in_flight() == 1)
    token.cancel()
    t.join(WAIT)
    assert [r.failure.reason for r in sender] == [IN_FLIGHT_REASON]


def test_a_run_makes_no_more_sends_than_its_limit_when_they_time_out():
    """Each attempt is given up on the wire and answers only afterwards."""
    clock = VirtualClock()
    seen = []

    class Slow(FakeCensusAdapter):
        def send(self, request, **kw):
            seen.append(request.url)
            clock.advance(100.0)
            me = threading.current_thread()
            assert e.supervisor.wait_until(lambda state, acts: any(a.thread is me and a.lingering for a in acts), WAIT)
            raise requests.ConnectionError("too late")

    transport = HttpTransport(clock=clock, adapter=lambda origin: adapter)
    adapter = Slow()
    e = ReferenceEngine(Scenario(county_case({"10": ["001"]})), Credential(TEST_KEY), transport=transport, clock=clock)
    # The metadata read is a send like any other: it is answered as usual.
    real = transport.send
    def send(request, context):
        if request.endpoint != "data":
            return Reply(outcome="document", status=200, document={"fips": []})
        return real(request, context)

    transport.send = send
    with e:
        run = e.start(county_case({"10": ["001"]}).query, settings=RunSettings(retries=6, deadline=5.0, timeout=5.0,
                                                                          budgets=Budgets(attempts=3)))
        assert run.wait(WAIT), clock.held_back()
        result = run.result()
        assert until(lambda: e.sends_in_flight == 0)
        assert len(seen) + 1 == result._account.used("attempts") == 3
        assert not result.complete
    transport.close()
