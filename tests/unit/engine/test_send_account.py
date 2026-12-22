"""The attempt budget follows the dispatch claim, even during an interrupted start."""

import threading

import pytest

from cendat.contracts import Budgets, RunSettings
from cendat.engine import inflight
from cendat.testing import Drop, Fatal, ReferenceEngine, Scenario, county_case, wide_case
from cendat.testing.scenario_transport import ScenarioTransport

WAIT = 15


def _confirmation():
    states = {"10": ["001", "003", "005", "007"]}
    case = county_case(states, codes=states)
    case.on("data", Drop(("005", "007")))
    return case


@pytest.mark.parametrize("interrupt", [False, True], ids=["cancel-before", "interrupt-after"])
def test_expansion_send_charge_follows_dispatch_even_when_start_is_interrupted(key, monkeypatch, interrupt):
    class Interrupted(BaseException):
        pass

    case = _confirmation()
    waiting, resume = threading.Event(), threading.Event()
    calls = []
    dispatch = inflight._Attempt.dispatch
    send = ScenarioTransport.send

    def before_claim(self):
        if not interrupt and threading.current_thread().name.endswith("-w000002-1"):
            waiting.set()
            assert resume.wait(WAIT)
        return dispatch(self)

    def entered(self, request, context):
        calls.append(context.trace.work)
        if interrupt and context.trace.work == "w000002":
            waiting.set()
            assert resume.wait(WAIT)
        return send(self, request, context)

    class InterruptedStart(threading.Thread):
        def start(self):
            super().start()
            if interrupt and self.name.endswith("-w000002-1"):
                assert waiting.wait(WAIT)
                raise Interrupted()

    with ReferenceEngine(Scenario(case), key) as engine:
        plan = engine.plan(case.query)
        monkeypatch.setattr(inflight._Attempt, "dispatch", before_claim)
        monkeypatch.setattr(ScenarioTransport, "send", entered)
        monkeypatch.setattr(threading, "Thread", InterruptedStart)
        run = engine.start(plan, settings=RunSettings(retries=0))
        try:
            assert waiting.wait(WAIT)
            if not interrupt:
                run.cancel()
            with run.result(timeout=WAIT) as result:
                assert not result.complete
                account = result._account
                assert account.outstanding() == {}
                assert account.used("attempts") == account.used("planned_sends") == len(calls)
        finally:
            resume.set()
    assert calls == (["w000001", "w000002"] if interrupt else ["w000001"])


@pytest.mark.parametrize("kind", ["data", "confirm", "chunk", "geometry"])
def test_transport_ceiling_names_the_limit_and_never_retries(key, kind):
    if kind == "confirm":
        case = _confirmation()
        case.on("confirm", Fatal("reply_too_large"), codes=("005",))
    elif kind == "geometry":
        case = county_case({"10": ["001"]}, geometry=True)
        case.on("geometry", Fatal("reply_too_large"))
    elif kind == "chunk":
        case = wide_case(60, {"10": ["001"]})
    else:
        case = county_case({"10": ["001"]})
    budgets = Budgets(reply_bytes=1) if kind in ("chunk", "data") else Budgets()
    settings = RunSettings(retries=2, budgets=budgets)
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query, settings=settings).result(timeout=WAIT) as result:
            assert not result.complete
            refused = [r for r in result.coverage.work if any(a.kind == "reply_too_large" for a in r.attempts)]
            assert len(refused) == (2 if kind == "chunk" else 1)
            for record in refused:
                assert len(record.attempts) == 1
                assert record.state == record.failure.kind == "limit_exceeded"
                assert record.failure.limit == "reply_bytes"
            assert [n.path for n in result.notices if n.code == "plan.too_large"] == [("budgets", "reply_bytes")]
