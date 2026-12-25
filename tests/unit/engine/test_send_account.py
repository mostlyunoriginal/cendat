"""The attempt budget follows the dispatch claim, even during an interrupted start."""

import threading

import pytest

from cendat.contracts import Budgets, RunSettings
from cendat.engine import inflight
from cendat.testing import Drop, Fatal, ReferenceEngine, Scenario, county_case, wide_case
from cendat.testing.scenario_transport import ScenarioTransport

from .arrivals import OnlyWhole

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
        run = engine.start(plan, settings=RunSettings(max_workers=1, retries=0))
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


@pytest.mark.parametrize("at_claim", ["cancel", "expired", "elapsed"])
def test_dispatch_reads_cancellation_and_time_at_the_claim(monkeypatch, at_claim):
    from cendat.engine.budget import Account
    from cendat.engine.clock import VirtualClock

    clock = VirtualClock()
    account = Account()
    held = account.reserve({"attempts": 1, "planned_sends": 1})
    token = inflight.AttemptCancel(None)
    attempt = inflight._Attempt(token, clock, 12, held)
    assert attempt.take()
    dispatch = inflight._Attempt.dispatch
    entered = []

    def last_instant(self):
        if at_claim == "cancel":
            token.cancel()
        else:
            clock.advance(13 if at_claim == "expired" else 5)
        return dispatch(self)

    class Call:
        def prepare(self, cancel, left):
            return lambda: entered.append(left)

    monkeypatch.setattr(inflight._Attempt, "dispatch", last_instant)
    with held:
        inflight._send(attempt, Call())
    assert entered == ([7] if at_claim == "elapsed" else [])
    assert account.used("attempts") == account.used("planned_sends") == len(entered)
    assert not account.outstanding()
    assert attempt.decide(clock.monotonic())[0] == {
        "cancel": "cancelled", "expired": "deadline", "elapsed": "reply"
    }[at_claim]


def test_transport_refusing_a_first_send_as_cancelled_costs_nothing(key, monkeypatch):
    from cendat.contracts.transport import cancelled_reply

    case = _confirmation()
    original = ScenarioTransport.send
    refused = []

    def send(self, request, context):
        if context.trace.work == "w000002":
            refused.append(context.trace.work)
            return cancelled_reply(seconds=0.01)
        return original(self, request, context)

    with ReferenceEngine(Scenario(case), key) as engine:
        plan = engine.plan(case.query)
        monkeypatch.setattr(ScenarioTransport, "send", send)
        with engine.start(plan, settings=RunSettings(max_workers=1, retries=0)).result(timeout=WAIT) as result:
            assert refused == ["w000002"]
            assert result._account.used("attempts") == result._account.used("planned_sends") == 1
            assert not result._account.outstanding()


def test_interrupted_first_send_transfer_leaves_no_double_release(key, monkeypatch):
    from cendat.engine.budget import Reservation

    class Partial(set):
        def update(self, children):
            self.add(children[0])
            raise MemoryError("interrupted transfer")

    assign = Reservation.assign_first_sends
    observed = []

    def interrupt(self, children):
        account = self._account
        account._first_sends = Partial(account._first_sends)
        before = account.outstanding()
        try:
            assign(self, children)
        finally:
            observed.append((account.outstanding() == before, set(account._first_sends)))

    monkeypatch.setattr(Reservation, "assign_first_sends", interrupt)
    case = _confirmation()
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=WAIT) as result:
            assert not result.complete and result.coverage.work
            assert result._account.outstanding() == {}
            assert observed == [(True, set())]


@pytest.mark.parametrize("kind", ["data", "chunk", "confirm", "geometry", "header", "retryable", "failed"])
def test_planned_ceiling_precedes_retry_and_decoding_even_with_a_custom_transport(key, monkeypatch, kind):
    from dataclasses import replace

    from cendat.testing import EmptyTable, Retryable

    case = wide_case(65) if kind == "chunk" else county_case({"10": ["001"]}, geometry=kind == "geometry")
    if kind == "confirm":
        case = _confirmation()
    if kind == "header":
        case.on("data", EmptyTable())
    if kind in ("retryable", "failed"):
        case.on("data", Retryable("reply_too_large" if kind == "retryable" else "server_error"))
    original = ScenarioTransport.send
    injected = []

    def send(self, request, context):
        if context.decoding is not None:  # a reply that is read whole: its size is what the transport says
            context = replace(context, decoding=OnlyWhole(context.decoding))
        reply = original(self, request, context)
        wanted = {"confirm": "confirm", "geometry": "geometry_page"}.get(kind, "data")
        if context.trace.kind == wanted and not injected:
            injected.append(context.trace.work)
            if kind != "retryable":
                reply = replace(reply, bytes=context.max_reply_bytes + 1)
        return reply

    with ReferenceEngine(Scenario(case), key) as engine:
        plan = engine.plan(case.query)
        monkeypatch.setattr(ScenarioTransport, "send", send)
        with engine.start(plan, settings=RunSettings(retries=2)).result(timeout=WAIT) as result:
            assert len(injected) == 1
            record = next(r for r in result.coverage.work if r.work.id == injected[0])
            assert record.state == "limit_exceeded" and record.failure.limit == "reply_bytes"
            assert len(record.attempts) == 1 and record.attempts[0].kind == "reply_too_large"
            assert not result.complete and not result._account.outstanding()
            assert all(f.work_id != injected[0] for f in result[0].fragments)
            if kind == "geometry":
                assert not result[0].geometry.n_features
            elif kind != "confirm":
                assert not result[0].n_rows


def test_preparation_failure_after_claim_refunds_the_unsent_request(key, monkeypatch):
    from cendat.engine import attempts

    case = county_case({"10": ["001"]})

    def fail(self, cancel, left):
        raise MemoryError("could not prepare context")

    with ReferenceEngine(Scenario(case), key) as engine:
        plan = engine.plan(case.query)
        monkeypatch.setattr(attempts._Call, "prepare", fail)
        with engine.start(plan).result(timeout=WAIT) as result:
            assert not result.complete and result.failures[0].kind == "exception"
            assert result._account.used("attempts") == result._account.used("planned_sends") == 0
            assert not result._account.outstanding()
