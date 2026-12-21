"""The scripted transport of a scenario: a scripted outcome becomes the
reply a transport would return for it, and an unscripted answer comes from
what the request asks."""

from __future__ import annotations

import threading

import pytest

from cendat.contracts import ALL, Request, TigerQuery
from cendat.contracts.transport import SendContext
from cendat.engine import CancelToken, Credential
from cendat.engine.clock import VirtualClock
from cendat.testing import (
    TEST_KEY,
    ACS5_2022,
    Empty,
    EmptyTable,
    Fatal,
    Features,
    Gate,
    InjectedInternalError,
    InternalError,
    Retryable,
    Rows,
    ScenarioTransport,
    Stall,
    TooLong,
    Wire,
    county_case,
    tract_case,
)

KEY = Credential(TEST_KEY)


@pytest.fixture
def t():
    return ScenarioTransport(wire=Wire(), clock=VirtualClock())


def data(case, product=None, codes=ALL, state="10"):
    target = case.query.targets[0]
    return Request(endpoint="data", product=product or target.product, get=("B01001_001E",), for_=("county", codes),
                   in_=(("state", (state,)),))


def send(t, case, kind, request, *, context=None, target=0):
    t.note(case, kind, target, (("state", "10"),), ALL)
    return t.send(request, context or SendContext(credential=KEY))


def test_a_send_must_be_described_first(t):
    with pytest.raises(RuntimeError):
        t.send(data(county_case()), SendContext())
    assert t.on_throttle(lambda *a: None)() is None and t.close() is None


def test_scripted_failures_become_failed_replies(t):
    case = county_case()
    case.on("data", Retryable(retry_after=500), Fatal(kind="server_error", status=500), TooLong(), Fatal(kind="invalid_key", status=302))
    first = send(t, case, "data", data(case))
    assert (first.outcome, first.status, first.retry_after) == ("retryable", 503, 120.0)
    second = send(t, case, "data", data(case))
    assert (second.outcome, second.status, second.failure.kind) == ("final", 500, "server_error")
    assert send(t, case, "data", data(case)).outcome == "too_long"
    assert send(t, case, "data", data(case)).outcome == "key_refused"


def test_an_answer_comes_from_the_request(t):
    case = county_case()
    reply = send(t, case, "data", data(case, codes=("001", "999")))
    assert [r[-1] for r in reply.table.rows] == ["001"]
    assert send(t, case, "data", data(case, codes=("999",))).outcome == "empty"
    wrong = send(t, case, "data", data(case, product=ACS5_2022))
    assert (wrong.outcome, wrong.status) == ("final", 404)


def test_scripted_tables_and_empty_answers(t):
    case = county_case()
    case.on("data", Rows(("NAME",), (("a", "b"),)), EmptyTable(), Empty())
    assert send(t, case, "data", data(case)).failure.kind == "malformed_reply"
    header_only = send(t, case, "data", data(case))
    assert header_only.outcome == "table" and header_only.table.rows == ()
    assert send(t, case, "data", data(case)).outcome == "empty"
    case.on("metadata", Empty())
    meta = Request(endpoint="geography", product=case.query.targets[0].product)
    assert send(t, case, "metadata", meta).outcome == "empty"
    assert send(t, case, "metadata", meta).outcome == "document"


def test_lookups_answer_the_codes_asked_for(t):
    case = tract_case()
    lookup = Request(endpoint="data", product=case.query.targets[0].product, get=("NAME",), for_=("county", ALL),
                     in_=(("state", ("44",)),))
    case.on("lookup", Empty(), EmptyTable(), Rows(("NAME", "state", "county"), (("x", "44", "001"),)))
    assert send(t, case, "lookup", lookup).outcome == "empty"
    assert send(t, case, "lookup", lookup).table.rows == ()
    assert send(t, case, "lookup", lookup).table.rows == (("x", "44", "001"),)
    found = send(t, case, "lookup", lookup)
    assert sorted({r[-1] for r in found.table.rows}) == ["001", "003", "005"]
    nowhere = Request(endpoint="data", product=case.query.targets[0].product, get=("NAME",), for_=("county", ALL),
                      in_=(("state", ("99",)),))
    assert send(t, case, "lookup", nowhere).outcome == "empty"
    odd = Request(endpoint="data", product=case.query.targets[0].product, get=("NAME",), for_=("place", ALL))
    assert send(t, case, "lookup", odd).outcome == "empty"


def test_boundaries_from_the_case(t):
    case = county_case({"10": ["001", "003"]}, geometry=True)
    request = Request(endpoint="tiger_query", tiger=TigerQuery(service="TIGERweb", layer=0, filters=(("STATE", ("10",)),)))
    full = send(t, case, "geometry", request)
    assert sorted(f["properties"]["GEOID"] for f in full.document["features"]) == ["10001", "10003"]
    case.on("geometry", Rows(("a",), ()), Features((("0000000US00", "not a geometry"),)), Empty())
    assert send(t, case, "geometry", request).document["features"] == ()
    odd = send(t, case, "geometry", request).document["features"][0]
    assert odd["geometry"] == "not a geometry" and odd["properties"]["GEOID"] == "0000000US00"
    assert send(t, case, "geometry", request).outcome == "empty"


def test_an_injected_internal_error_is_raised(t):
    case = county_case()
    case.on("data", InternalError("boom"))
    with pytest.raises(InjectedInternalError):
        send(t, case, "data", data(case))
    assert t.wire.in_flight() == 0


def test_a_stall_cancelled_without_a_taker_waits_for_its_deadline(t):
    case = county_case()
    gate = Gate()
    case.on("data", Stall(gate))
    token = CancelToken()
    out = []
    context = SendContext(credential=KEY, cancel=token, deadline=60.0)

    def go():
        t.note(case, "data", 0, (), ALL)  # what a send is for is said on the thread that sends it
        out.append(t.send(data(case), context))

    thread = threading.Thread(target=go)
    thread.start()
    try:
        assert gate.wait_entered(10)
        token.cancel()
        t.clock.advance(61.0)
        thread.join(10)
    finally:
        gate.release()
        thread.join(10)
    assert out[0].failure.kind == "connection_error"


# --------------------------------------------------------------------------
# A synthetic universe visits only what a request selects
# --------------------------------------------------------------------------


def _walk_visiting_every_code(self, depth, codes, base, wanted):
    """The walk as it was: every code of every level visited, those not
    asked for skipped."""
    from cendat.contracts import ALL

    if depth == len(self.levels):
        i = base
        row = [self.value(i, m) for m in self.measures]
        if self.with_names:
            row.append(f"Area {'/'.join(codes)}")
        if self.geoid_prefix:
            row.append(self.geoid_prefix + "".join(codes))
        row.extend(codes)
        yield tuple(row)
        return
    name = self.levels[depth]
    allowed = wanted.get(name, ALL)
    for k in range(self.fanout[depth]):
        code = self.code(depth, k)
        if allowed is not ALL and code not in allowed:
            continue
        yield from _walk_visiting_every_code(self, depth + 1, codes + (code,), base * self.fanout[depth] + k, wanted)


def _universes():
    from cendat.testing import SyntheticUniverse, large_case

    yield large_case(600, n_measures=3, counties=12).universes[0]  # one state given as "top"
    yield SyntheticUniverse(("state", "county", "tract"), (3, 4, 5), ("A", "B"), geoid_prefix="1400000US")
    yield SyntheticUniverse(("state", "county"), (2, 1200), ("A",), names=False)


def _selections():
    from cendat.contracts import ALL

    return [
        [],
        [("state", ALL)],
        [("state", ("06",)), ("county", ALL)],
        [("state", ("06", "01", "02")), ("county", ("003", "001", "003", "999")), ("tract", ALL)],
        [("county", ("012", "002"))],
        [("county", ["005", "004"]), ("tract", ("000002", "000004"))],
        [("county", {"001", "011"})],
        [("county", ())],
        [("state", ("01",)), ("county", ("1000", "1199", "0001"))],
        [("county", "001002")],  # one text: the codes it contains
        [("NAME", ("x",)), ("state", ALL)],  # a name that is not a level
        [("tract", ("000001",)), ("county", ALL), ("state", ("03", "02"))],
    ]


def test_a_synthetic_universe_selects_the_rows_it_did_in_the_same_order():
    for universe in _universes():
        for where in _selections():
            got = list(universe.select(where))
            expected = list(_walk_visiting_every_code(universe, 0, (), 0, dict(where)))
            assert got == expected, (universe.levels, universe.fanout, where)


def test_a_synthetic_universe_visits_only_the_codes_asked_for(monkeypatch):
    from cendat.testing import SyntheticUniverse

    universe = SyntheticUniverse(("state", "county", "tract"), (1, 5000, 2), ("A",))
    calls = [0]
    code = SyntheticUniverse.code

    def counted(self, level, k):
        calls[0] += 1
        return code(self, level, k)

    list(universe.select([("county", ("0001",))]))  # the positions of the counties, found once
    monkeypatch.setattr(SyntheticUniverse, "code", counted)
    rows = list(universe.select([("state", ("01",)), ("county", ("004", "4999")), ("tract", ALL)]))
    assert len(rows) == 4 and calls[0] < 20, calls[0]
