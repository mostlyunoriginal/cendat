"""What every transport does alike: the HTTP transport and each transport
double of the test kit.

* A send whose cancellation is already set when it enters is never sent:
  nothing is recorded as sent, nothing is served, and the reply is the
  same "cancelled" failure everywhere.
* The throttle of a host is read from the transport (``throttle(host)``);
  a double that never throttles says "no limit, no pause".
* The ceiling on reply bytes refuses a data reply past it in every
  transport.
"""

from __future__ import annotations

import pytest

import cendat.engine.http as http_module
from cendat.contracts import ALL, ProductRef, Request, TigerQuery, signature_problems
from cendat.contracts.transport import UNTHROTTLED, HostThrottle, SendContext, Transport, cancelled_reply
from cendat.engine import CancelToken, Credential
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY, FakeCensusAPI, FakeTransport, ScenarioTransport, Wire, World, county_case
from cendat.testing.http import HttpFakeTransport, http_transport

from .big_tables import BodyTransport
from .test_engine_seam import Transport as SeamTransport

KEY = Credential(TEST_KEY)
ACS = ProductRef(dataset="acs/acs5", vintage=2023)
KINDS = ["http", "fake", "http-fake", "scenario"]


def counties():
    return Request(endpoint="data", product=ACS, get=("NAME", "B01001_001E"), for_=("county", ALL), in_=(("state", ("44",)),))


def geography():
    return Request(endpoint="geography", product=ACS)


class NeverAsked:
    """A scenario case that fails the test if a send asks it for anything."""

    def next_outcome(self, *args, **kwargs):
        raise AssertionError("a cancelled send was served")


class Double:
    """One transport, how to say what a send is for, and what it recorded
    as sent."""

    def __init__(self, kind):
        self.kind = kind
        self.case = county_case({"44": ["001", "003", "005", "007", "009"]})
        if kind == "http":
            self.transport, self.adapter = http_transport()
        elif kind == "fake":
            self.transport = FakeTransport(FakeCensusAPI(World()), wire=Wire(), clock=VirtualClock())
        elif kind == "http-fake":
            self.transport = HttpFakeTransport(FakeCensusAPI(World()), wire=Wire(), clock=VirtualClock())
        else:
            self.transport = ScenarioTransport(wire=Wire(), clock=VirtualClock())

    def send(self, request, context, case=None):
        if self.kind == "scenario":
            kind = "metadata" if request.endpoint != "data" else "data"
            self.transport.note(case or self.case, kind, 0, (("state", "44"),), ALL)
        return self.transport.send(request, context)

    def sent(self):
        if self.kind == "http":
            return self.adapter.seen()
        if self.kind == "scenario":
            return ()
        return self.transport.sends()

    def wire_peak(self):
        return 0 if self.kind == "http" else self.transport.wire.peak()

    def close(self):
        self.transport.close()


@pytest.fixture(params=KINDS)
def double(request):
    d = Double(request.param)
    yield d
    d.close()


def _same(reply):
    return (reply.outcome, reply.status, reply.failure.kind if reply.failure else None,
            reply.failure.reason if reply.failure else None, reply.table, reply.document, reply.retry_after)


def test_a_send_cancelled_before_it_enters_is_never_sent(double):
    token = CancelToken()
    token.cancel()
    reply = double.send(counties(), SendContext(credential=KEY, cancel=token), case=NeverAsked())
    assert _same(reply) == _same(cancelled_reply())
    assert double.sent() == () and double.wire_peak() == 0
    if double.kind == "scenario":  # the note was for this send: the next send needs its own
        with pytest.raises(RuntimeError):
            double.transport.send(counties(), SendContext(credential=KEY))


def test_every_transport_conforms_and_says_what_it_throttles(double):
    assert signature_problems(double.transport, Transport) == []
    observed = double.transport.throttle("api.census.gov")
    assert isinstance(observed, HostThrottle)
    if double.kind in ("fake", "scenario"):
        assert observed == UNTHROTTLED == HostThrottle(limit=None, pause_until=None)
    else:
        assert observed.limit >= 1 and observed.pause_until is None


@pytest.mark.parametrize("make", [SeamTransport, BodyTransport], ids=["engine-seam", "big-tables"])
def test_the_transports_the_tests_define_conform_too(make):
    """The small transports written for single tests are held to the same
    protocol, so none can fall behind it unnoticed."""
    transport = make()
    assert signature_problems(transport, Transport) == []
    assert transport.throttle("api.census.gov") == UNTHROTTLED


def wide():
    return Request(endpoint="data", product=ACS, get=("NAME", "B01001_001E", "B01001_002E"), for_=("county", ALL),
                   in_=(("state", ("44",)),))


@pytest.mark.parametrize("ceiling", [1, 40, 1 << 20])
def test_one_scenario_meets_the_reply_ceiling_alike_in_every_transport(ceiling):
    """The same data requests, through every transport, under a one-byte
    ceiling, one shorter than any of their replies and an ample one: the
    outcomes agree."""
    outcomes = {}
    for kind in KINDS:
        d = Double(kind)
        try:
            context = SendContext(credential=KEY, max_reply_bytes=ceiling)
            replies = (d.send(counties(), context), d.send(wide(), context))
            outcomes[kind] = tuple((r.outcome, r.failure.kind if r.failure else None) for r in replies)
            if ceiling < 1 << 20:
                assert all(r.bytes <= ceiling + http_module.CHUNK for r in replies)
        finally:
            d.close()
    expected = (("final", "reply_too_large"),) * 2 if ceiling < 1 << 20 else (("table", None),) * 2
    assert outcomes == {kind: expected for kind in KINDS}, outcomes


def test_a_lookup_and_a_boundary_reply_past_the_ceiling_are_refused_by_the_scenario_transport():
    case = county_case({"10": ["001", "003"]}, geometry=True)
    t = ScenarioTransport(wire=Wire(), clock=VirtualClock())
    lookup = Request(endpoint="data", product=case.query.targets[0].product, get=("NAME",), for_=("county", ALL),
                     in_=(("state", ("10",)),))
    tiger = Request(endpoint="tiger_query", tiger=TigerQuery(service="TIGERweb", layer=0, filters=(("STATE", ("10",)),)))
    for kind, request in (("lookup", lookup), ("geometry", tiger)):
        for ceiling, outcome in ((1, "final"), (1 << 20, "table" if kind == "lookup" else "document")):
            t.note(case, kind, 0, (("state", "10"),), ALL)
            reply = t.send(request, SendContext(credential=KEY, max_reply_bytes=ceiling))
            assert reply.outcome == outcome, (kind, ceiling, reply)
            if outcome == "final":
                assert reply.failure.kind == "reply_too_large" and reply.bytes == ceiling
