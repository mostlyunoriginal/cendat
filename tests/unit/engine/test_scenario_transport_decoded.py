"""The scripted transport's table replies pass the decoder's checks: a
scripted table the decoder would refuse is a malformed reply to the
engine, as it would be from a real service."""

from __future__ import annotations

import pytest

from cendat.contracts import ALL, Request, RunState
from cendat.contracts.transport import SendContext
from cendat.engine import Credential
from cendat.engine.clock import VirtualClock
from cendat.engine.replies import decode_reply
from cendat.testing import TEST_KEY, ReferenceEngine, Rows, Scenario, ScenarioTransport, Wire, county_case

KEY = Credential(TEST_KEY)
HEADER = ("B01001_001E", "state", "county")

REFUSED = {
    "lone surrogate": (("\ud800", "10", "001"),),
    "lone surrogate in the header": None,
    "not a number": ((float("nan"), "10", "001"),),
    "infinity": ((float("inf"), "10", "001"),),
    "not JSON at all": ((object(), "10", "001"),),
}


def _send(case, request):
    t = ScenarioTransport(wire=Wire(), clock=VirtualClock())
    t.note(case, "data", 0, (("state", "10"),), ALL)
    return t.send(request, SendContext(credential=KEY))


def _request(case):
    return Request(endpoint="data", product=case.query.targets[0].product, get=("B01001_001E",), for_=("county", ALL),
                   in_=(("state", ("10",)),))


@pytest.mark.parametrize("what", sorted(REFUSED))
def test_a_scripted_table_the_decoder_refuses_is_malformed(what):
    case = county_case({"10": ["001"]})
    if REFUSED[what] is None:
        case.on("data", Rows(("B01001_001E\udc00", "state", "county"), (("1", "10", "001"),)))
    else:
        case.on("data", Rows(HEADER, REFUSED[what]))
    reply = _send(case, _request(case))
    assert reply.outcome == "retryable" and reply.failure.kind == "malformed_reply"


def test_a_scripted_table_is_the_table_the_decoder_makes():
    case = county_case({"10": ["001"]})
    rows = (("12", "10", "001"), (None, "10", "003"), ("1.5", "10", "005"), ("é", "10", "007"))
    case.on("data", Rows(HEADER, rows))
    reply = _send(case, _request(case))
    import json

    body = json.dumps([list(HEADER)] + [list(r) for r in rows], separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    decoded = decode_reply(status=200, body=body, expects="table")
    assert reply.outcome == "table" and reply.table == decoded.table


def test_a_run_given_a_scripted_lone_surrogate_does_not_keep_it(key):
    case = county_case({"10": ["001"]}, variables=("B01001_001E",))
    bad = Rows(("B01001_001E", "NAME", "GEO_ID", "state", "county"), (("\ud800", "C1", "0500000US10001", "10", "001"),))
    case.on("data", *[bad] * 4)
    e = ReferenceEngine(Scenario(case), key)
    try:
        run = e.start(case.query)
        result = run.result(timeout=10)
        assert run.state == RunState.INCOMPLETE and result[0].n_rows == 0
        assert result.coverage.work[-1].failure.kind == "malformed_reply"
        result.close()
    finally:
        e.close()
