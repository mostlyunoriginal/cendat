"""The transport the acceptance exercise injects: the fake services behind
the production decoder, faults scripted against what the service can
observe, and a trace that records every send."""

from __future__ import annotations

import threading

import pytest

from cendat.contracts import ALL, Request, TigerQuery
from cendat.contracts.transport import SendContext, SendTrace
from cendat.engine import CancelToken, Credential
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY, FakeCensusAPI, FakeTransport, Fault, Wire, World
from cendat.testing.world import ACS5_2022, ACS5_2023, MICRO

KEY = Credential(TEST_KEY)
OTHER = Credential("fedcba9876543210fedcba9876543210")


@pytest.fixture
def t():
    transport = FakeTransport(FakeCensusAPI(World()), wire=Wire(), clock=VirtualClock())
    yield transport
    transport.lift_all()


def counties(state="44", codes=ALL, product=ACS5_2023, get=("NAME", "B01001_001E")):
    return Request(endpoint="data", product=product, get=get, for_=("county", codes), in_=(("state", (state,)),))


def lookup(state="44"):
    return Request(endpoint="data", product=ACS5_2023, get=("NAME",), for_=("county", ALL), in_=(("state", (state,)),))


def boundaries(state="44", codes=None, vintage=2023, layer=82):
    filters = (("STATE", (state,)),) + ((("COUNTY", tuple(codes)),) if codes else ())
    return Request(endpoint="tiger_query", tiger=TigerQuery(service=f"tigerWMS_ACS{vintage}", layer=layer, filters=filters,
                                                            order_by="GEOID", page_size=1000))


def context(kind="data", work="w000001", attempt=1, credential=KEY, held=(), **kw):
    return SendContext(credential=credential, held=held, trace=SendTrace(run="r-1", work=work, attempt=attempt, kind=kind), **kw)


def test_a_send_is_answered_from_the_request_and_recorded_in_the_trace(t):
    reply = t.send(counties(), context())
    assert reply.outcome == "table" and reply.table.header == ("NAME", "B01001_001E", "state", "county")
    assert len(reply.table.rows) == 4
    sent = t.sends()[-1]
    assert (sent.kind, sent.product, sent.level, sent.path, sent.codes) == ("data", ACS5_2023, "county", (("state", "44"),), ALL)
    assert (sent.run, sent.work, sent.attempt, sent.status, sent.nbytes) == ("r-1", "w000001", 1, 200, reply.bytes)
    assert sent.keyed and TEST_KEY not in sent.url and sent.url.startswith("https://api.census.gov/data/2023/acs/acs5?get=")
    assert sent.reply[0] == reply.table.header and sent.sent_at == sent.answered_at == 0.0
    assert t.wire.in_flight() == 0 and t.wire.peak() == 1


def test_a_wrong_vintage_gets_that_vintages_answer(t):
    a = t.send(counties(product=ACS5_2023, get=("B01001_001E",)), context())
    b = t.send(counties(product=ACS5_2022, get=("B01001_001E",)), context())
    assert sorted(a.table.rows, key=repr) != sorted(b.table.rows, key=repr)
    assert t.send(counties(product=ACS5_2022, get=("B01001_003E",)), context()).failure.kind == "error_object"


def test_the_trace_tells_a_lookup_from_a_data_request_with_the_same_url(t):
    t.inject(Fault("lookup", "fail"))
    assert t.send(lookup(), context(kind="lookup")).outcome == "retryable"
    assert t.send(lookup(), context(kind="data")).outcome == "table"
    assert [s.kind for s in t.sends()] == ["lookup", "data"] and t.sends()[0].url == t.sends()[1].url


def test_a_boundary_request_is_read_by_its_layer_and_filters(t):
    reply = t.send(boundaries(codes=("001", "003")), context(kind="geometry_page"))
    features = reply.document["features"]
    assert [f["properties"]["GEOID"] for f in features] == ["44001", "44003"]
    sent = t.sends()[-1]
    assert (sent.kind, sent.product, sent.vintage, sent.level, sent.path, sent.codes) == (
        "geometry", None, 2023, "county", (("state", "44"),), ("001", "003"))
    assert not sent.keyed and sent.document is not None
    assert t.send(boundaries(layer=9999), context(kind="geometry_page")).failure.kind == "error_object"
    assert t.sends()[-1].level is None


@pytest.mark.parametrize(
    "behavior, outcome, kind",
    [
        ("fail", "retryable", "server_error"),
        ("fail_final", "final", "error_object"),
        ("malformed", "retryable", "malformed_reply"),
        ("html", "retryable", "malformed_reply"),
        ("refuse_key", "key_refused", "invalid_key"),
        ("too_long", "final", "unexpected_status"),
        ("empty", "empty", None),
        ("echo_key", "final", "credential_echo"),
    ],
)
def test_each_fault_is_what_a_service_could_send(t, behavior, outcome, kind):
    control = t.inject(Fault("data", behavior))
    reply = t.send(counties(), context())
    assert reply.outcome == outcome and (reply.failure.kind if reply.failure else None) == kind
    assert control.hits == 1 and t.sends()[-1].fault == behavior


def test_table_faults_change_the_table_as_a_service_would(t):
    truth = t.send(counties(), context()).table
    t.inject(Fault("data", "wrong_columns", times=1))
    assert "BOGUS_COLUMN" in t.send(counties(), context()).table.header
    t.inject(Fault("data", "short_header", times=1))
    assert t.send(counties(), context()).table.header == truth.header[1:]
    t.inject(Fault("data", "bare_header", times=1))
    bare = t.send(counties(), context()).table
    assert bare.header == truth.header[1:] and bare.rows == ()
    t.inject(Fault("data", "repeat_row", times=1))
    assert len(t.send(counties(), context()).table.rows) == len(truth.rows) + 1
    t.inject(Fault("data", "truncate", times=1))
    assert len(t.send(counties(), context()).table.rows) == len(truth.rows) - 1
    t.inject(Fault("data", "withhold", withhold=("003",), times=1))
    assert {r[-1] for r in t.send(counties(), context()).table.rows} == {"001", "005", "007"}
    t.inject(Fault("lookup", "bare_header", times=1))
    assert t.send(lookup(), context(kind="lookup")).table.header == ("county",)
    t.inject(Fault("lookup", "echo_key", times=1))
    assert t.send(lookup(), context(kind="lookup")).failure.kind == "credential_echo"


def test_a_withheld_code_never_leaves_a_reply_empty(t):
    control = t.inject(Fault("data", "withhold", withhold=("001", "003", "005", "007")))
    assert len(t.send(counties(), context()).table.rows) == 4 and control.hits == 0
    assert t.sends()[-1].fault is None


def test_a_fault_matches_which_occurrence_of_a_request_and_how_many_times(t):
    control = t.inject(Fault("data", "fail", path={"state": "44"}, skip=1, times=2))
    outcomes = [t.send(counties(), context()).outcome for _ in range(4)]
    assert outcomes == ["table", "retryable", "retryable", "table"] and control.hits == 2
    assert t.send(counties(state="10"), context()).outcome == "table"


def test_an_oversized_reply_is_refused_at_a_small_ceiling(t):
    t.inject(Fault("data", "oversized", size=2048))
    small = t.send(counties(), context(max_reply_bytes=1024))
    assert small.outcome == "final" and small.failure.kind == "reply_too_large" and small.bytes == 1024
    assert t.send(counties(), context(max_reply_bytes=4096)).failure.kind == "malformed_reply"
    with pytest.raises(ValueError):
        Fault("data", "oversized", size=10)


def test_boundary_faults_change_the_features(t):
    full = t.send(boundaries(), context(kind="geometry_page")).document["features"]
    assert len(full) == 4
    t.inject(Fault("geometry", "withhold", withhold=("0500000US44003",), times=1))
    assert len(t.send(boundaries(), context(kind="geometry_page")).document["features"]) == 3
    t.inject(Fault("geometry", "short_page", times=1))
    page = t.send(boundaries(), context(kind="geometry_page")).document
    assert len(page["features"]) == 2 and page["exceededTransferLimit"] is True
    t.inject(Fault("geometry", "conflicting", times=1))
    doubled = t.send(boundaries(), context(kind="geometry_page")).document["features"]
    assert len(doubled) == 5 and doubled[0]["geometry"] != doubled[-1]["geometry"]
    t.inject(Fault("geometry", "wrong_columns", times=1))
    assert all("GEOID" not in f["properties"] for f in t.send(boundaries(), context(kind="geometry_page")).document["features"])
    t.inject(Fault("geometry", "fail_final", times=1))
    assert t.send(boundaries(), context(kind="geometry_page")).failure.kind == "error_object"
    t.inject(Fault("geometry", "echo_key", times=1))
    assert t.send(boundaries(), context(kind="geometry_page")).failure.kind == "credential_echo"
    t.inject(Fault("geometry", "malformed", product=ACS5_2022, times=1))
    assert t.send(boundaries(), context(kind="geometry_page")).outcome == "document"
    assert t.send(boundaries(vintage=2022), context(kind="geometry_page")).outcome == "document"


def test_every_key_held_when_the_reply_arrives_is_looked_for(t):
    held = []
    t.inject(Fault("data", "echo_key"))
    other = FakeTransport(FakeCensusAPI(World()), echo_text="fedcba9876543210fedcba9876543210")
    other.inject(Fault("data", "echo_key"))
    assert other.send(counties(), context(held=lambda: tuple(held))).outcome == "table"
    held.append(OTHER)
    assert other.send(counties(), context(held=lambda: tuple(held))).failure.kind == "credential_echo"
    assert t.send(counties(), context(credential=None, held=(KEY,))).failure.kind == "credential_echo"


def test_a_held_send_waits_on_the_wire_until_lifted(t):
    stall = t.inject(Fault("data", "stall", times=1))
    out = []
    thread = threading.Thread(target=lambda: out.append(t.send(counties(), context())))
    thread.start()
    try:
        assert stall.wait_entered(10) and t.wire.in_flight() == 1 and t.sends()[-1].status is None
    finally:
        stall.lift()
        thread.join(10)
    assert out[0].outcome == "table" and t.wire.in_flight() == 0 and t.sends()[-1].status == 200


def test_a_held_reply_cancelled_without_a_taker_stays_until_its_deadline(t):
    """A cancel token that cannot take the send over: the send waits, as on
    a real wire, until its deadline passes on the clock."""
    hold = t.inject(Fault("data", "hold_reply", times=1))
    token = CancelToken()
    out = []
    thread = threading.Thread(target=lambda: out.append(t.send(counties(), context(cancel=token, deadline=60.0))))
    thread.start()
    try:
        assert hold.wait_entered(10)
        token.cancel()
        assert not out and t.wire.in_flight() == 1
        t.clock.advance(61.0)
        thread.join(10)
    finally:
        hold.lift()
        thread.join(10)
    assert out[0].failure.kind == "connection_error" and t.wire.in_flight() == 0


def test_faults_are_checked_when_made(t):
    with pytest.raises(TypeError):
        t.inject("a fault")
    with pytest.raises(ValueError):
        Fault("data", "fail", skip=-1)
    f = Fault("geometry", "fail", product=MICRO)
    assert f.product == MICRO


def test_a_send_without_a_trace_is_read_from_its_url(t):
    assert t.send(counties(), SendContext(credential=KEY)).outcome == "table"
    assert t.send(boundaries(), SendContext()).outcome == "document"
    meta = Request(endpoint="geography", product=ACS5_2023)
    assert t.send(meta, SendContext()).outcome == "document"
    assert [s.kind for s in t.sends()] == ["data", "geometry", "metadata"] and t.sends()[0].run is None
    assert t.on_throttle(lambda *a: None)() is None and t.close() is None
    assert "FaultHandle" in repr(t.inject(Fault("data", "fail", times=1)))


def test_metadata_and_boundary_faults_of_every_kind(t):
    meta = Request(endpoint="geography", product=ACS5_2023)
    t.inject(Fault("metadata", "echo_key", times=1))
    assert t.send(meta, context(kind="metadata", work=None)).failure.kind == "credential_echo"
    t.inject(Fault("metadata", "malformed", times=1))
    assert t.send(meta, context(kind="metadata", work=None)).failure.kind == "malformed_reply"
    t.inject(Fault("metadata", "fail_final", times=1))
    assert t.send(meta, context(kind="metadata", work=None)).failure.kind == "error_object"
    nowhere = boundaries(state="99")
    t.inject(Fault("geometry", "echo_key", times=1))
    assert t.send(nowhere, context(kind="geometry_page")).failure.kind == "credential_echo"
    t.inject(Fault("geometry", "truncate", times=1))
    assert len(t.send(boundaries(), context(kind="geometry_page")).document["features"]) == 3
    t.inject(Fault("geometry", "repeat_row", times=1))
    assert len(t.send(boundaries(), context(kind="geometry_page")).document["features"]) == 5
    t.inject(Fault("geometry", "withhold", withhold=("x",), times=1))
    assert t.send(boundaries(layer=9999), context(kind="geometry_page")).failure.kind == "error_object"
    t.inject(Fault("data", "short_page", times=1))
    assert len(t.send(counties(), context()).table.rows) == 4
    t.inject(Fault("data", "wrong_columns", times=1))
    assert t.send(counties(state="99"), context()).table.rows == (("1", "1", "1", "1", "1"),)
    t.inject(Fault("data", "echo_key", times=1))
    assert t.send(counties(state="99"), context()).failure.kind == "credential_echo"


def test_a_stalled_send_cancelled_without_a_taker_waits_for_its_deadline(t):
    stall = t.inject(Fault("data", "stall", times=1))
    token = CancelToken()
    out = []
    thread = threading.Thread(target=lambda: out.append(t.send(counties(), context(cancel=token, deadline=60.0))))
    thread.start()
    try:
        assert stall.wait_entered(10)
        token.cancel()
        t.clock.advance(61.0)
        thread.join(10)
    finally:
        stall.lift()
        thread.join(10)
    assert out[0].failure.kind == "connection_error" and t.sends()[-1].status is None


def test_the_world_harness_offers_two_moments_to_hold_at():
    from cendat.testing import WorldHarness

    made = []
    h = WorldHarness(lambda transport, clock, settings, credential: made.append(transport) or _Closable())
    try:
        assert made == [h.transport] and h.key_text() == TEST_KEY
        assert h.barrier("delivered", "data").fault.behavior == "hold_reply"
        with pytest.raises(ValueError):
            h.barrier("settled", "data")
        with pytest.raises(ValueError):
            h.barrier("later", "data")
        # A catalog that reads through the transport is held there.
        hold = h.hold_catalog()
        assert (hold.fault.kind, hold.fault.behavior) == ("metadata", "stall")
        hold.lift()
        with pytest.raises(KeyError):
            h.query("nothing")
        h.add_case("mine", h.query("counties"))
        with pytest.raises(ValueError):
            h.add_case("mine", h.query("tracts"))
        assert h.expected("counties").targets and h.in_flight() == 0 and h.peak_in_flight() == 0
        h.advance_clock(1.0)
        assert h.clock.monotonic() >= 1.0
    finally:
        h.close()


class _Closable:
    def close(self):
        return ()
