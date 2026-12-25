"""Runs, previews, key checks and fetches that share the places to send: joins
that share the engine's bytes, a host that throttles, what stops while it
waits, and what is told."""

import dataclasses
import threading

import pytest

from cendat.contracts import (
    AttemptFinished,
    Budgets,
    CendatError,
    EngineSettings,
    Notice,
    PlanLimitError,
    PlanReady,
    QueryError,
    RetryScheduled,
    RunFinished,
    RunSettings,
    RunState,
    RunStateError,
    ThrottleChanged,
)
from cendat.contracts.events import event_problems
from cendat.contracts.transport import HOSTS
from cendat.engine import Credential, create_engine
from cendat.engine import attempts as A
from cendat.engine import clock as clock_module
from cendat.engine import inflight
from cendat.engine.clock import VirtualClock
from cendat.engine.scheduler import PASSED_OVER, Want
from cendat.testing import (
    TEST_KEY,
    Gate,
    ReferenceEngine,
    Retryable,
    Scenario,
    Stall,
    ThrottlingScenarioTransport,
    ThrottlingTransport,
    TooLong,
    county_case,
    tract_case,
    wide_case,
)
from cendat.testing.fake_api import FakeCensusAPI
from cendat.testing.world import World, case_query

from .arrivals import reads_whole
from .catalog_support import Caller, until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

pytestmark = pytest.mark.usefixtures("delayed_threads")

WAIT = 15
KIB, MIB = 1024, 1024 * 1024
API, TIGER = HOSTS
ONE = {"10": ["001"]}


@pytest.fixture(autouse=True)
def no_net(monkeypatch):
    """Every periodic look an hour away: what completes was woken."""
    monkeypatch.setattr(inflight, "_RECHECK", 3600.0)
    monkeypatch.setattr(clock_module.Timers, "NET", 3600.0)


@pytest.fixture
def make():
    """An engine over scenario cases whose transport can throttle; closed at
    the end."""
    made = []

    def build(*cases, **settings):
        clock = VirtualClock()
        e = ReferenceEngine(Scenario(*cases), Credential(TEST_KEY), clock=clock, transport=ThrottlingScenarioTransport(clock=clock),
                            settings=EngineSettings(**settings))
        made.append(e)
        return e

    yield build
    for e in made:
        e.close()


def _ended(run, e):
    assert run.wait(WAIT), f"{e.clock.held_back()}; waiting: {e.supervisor.grants.waiting()}"
    return run


def _budgets(reply, flight):
    return RunSettings(budgets=Budgets(reply_bytes=reply, bytes_in_flight=flight))


def _nothing_held(e):
    """No place, no byte and no waiter of the engine is left."""
    grants = e.supervisor.grants
    assert e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
    assert grants.bytes.total == grants.bytes.held == 0 and grants.waiting() == () and not grants._out and not grants._refused


def _asks(e):
    """Every ask of the engine from here: ``(name, group, held and promised
    then)``."""
    seen, grants = [], e.supervisor.grants
    real = grants.ask

    def ask(requester, want, wake):
        seen.append((want.name, want.keep and want.keep[0], grants.bytes.held, want.keep and grants.bytes.promised(want.keep[0])))
        return real(requester, want, wake)

    grants.ask = ask
    return seen


# --------------------------------------------------------------------------
# Joins and the engine's bytes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("n,measures,chunks,flight,engine", [(3, 60, 2, MIB, 1536 * KIB), (2, 180, 4, 2 * MIB, 2560 * KIB)])
def test_runs_that_each_hold_a_chunk_never_wait_for_each_other(make, n, measures, chunks, flight, engine):
    """If each run kept what it could be granted, none could go on: the
    bodies kept (some 350 KiB each) would leave no room for one more reply of
    512 KiB. The engine has room for one join's worst case, so a join starts
    when the one before it is done, and every run completes."""
    counties = [f"{k:03d}" for k in range(1, 751)]
    cases = [wide_case(measures, {state: counties}, name=state) for state in ("10", "44", "01")[:n]]
    gate = Gate("the first chunk")
    cases[0].on("data", Stall(gate), chunk=1)
    e = make(*cases, bytes_in_flight=engine)
    reads_whole(e.transport)  # chunks read as they arrive keep no bodies
    settings, sent = _budgets(512 * KIB, flight), []
    real = e.transport.send

    def send(request, context):
        if request.endpoint == "data":
            sent.append(context.trace.run)
        return real(request, context)

    e.transport.send = send
    runs = [e.start(cases[0].query, settings=settings)]
    try:
        assert gate.wait_entered(WAIT)
        for case in cases[1:]:
            runs.append(e.start(case.query, settings=settings))
            assert until(lambda: any(runs[-1].id in name for name in e.supervisor.grants.waiting()), WAIT), e.clock.held_back()
        assert sent == [runs[0].id]
        gate.release()
        for run in runs:
            assert _ended(run, e).state == RunState.COMPLETED and run.result().complete
    finally:
        gate.release()
    assert sent == [run.id for run in runs for _ in range(chunks)]
    chunk = next(w for w in runs[0].result().coverage.work if w.work.kind == "data")
    assert 320 * KIB < chunk.attempts[0].bytes < 512 * KIB
    assert e.clock.monotonic() == 0.0 and e.supervisor.grants.bytes.peak <= engine
    _nothing_held(e)


def test_two_joins_overlap_when_the_engine_can_hold_both(make):
    a, b = wide_case(60, name="a"), wide_case(60, {"44": ["001"]}, name="b")
    gates = Gate("a"), Gate("b")
    for case, gate in zip((a, b), gates):
        case.on("data", Stall(gate), chunk=1)
    e = make(a, b)
    runs = [e.start(c.query) for c in (a, b)]
    try:
        assert all(g.wait_entered(WAIT) for g in gates)  # both first chunks are out at once
    finally:
        for g in gates:
            g.release()
    assert all(_ended(r, e).state == RunState.COMPLETED for r in runs)
    _nothing_held(e)


def test_the_engines_limit_holds_though_each_run_reserves_less_than_a_reply_may_be(make):
    a, b = county_case(ONE, name="a"), county_case({"44": ["001"]}, name="b")
    gate = Gate("a")
    a.on("data", Stall(gate))
    e = make(a, b, bytes_in_flight=MIB)
    settings = _budgets(768 * KIB, 128 * KIB)
    first = e.start(a.query, settings=settings)
    try:
        assert gate.wait_entered(WAIT)
        second = e.start(b.query, settings=settings)
        # Either reply may be read up to 768 KiB, whatever the runs' own limits.
        assert until(lambda: len(e.supervisor.grants.waiting()) == 1, WAIT)
        assert e.supervisor.grants.bytes.held == 768 * KIB
    finally:
        gate.release()
    assert all(_ended(r, e).state == RunState.COMPLETED for r in (first, second))
    assert e.supervisor.grants.bytes.peak <= MIB
    _nothing_held(e)


def test_a_join_too_large_for_its_run_names_the_limit_and_the_other_run_completes(make):
    a, b = wide_case(60, {"10": ["001", "003", "005"]}, name="a"), wide_case(60, {"44": ["001"]}, name="b")
    e = make(a, b, bytes_in_flight=MIB)
    small = e.start(a.query, settings=_budgets(512 * KIB, 1000))
    other = e.start(b.query, settings=_budgets(512 * KIB, 512 * KIB))
    assert _ended(small, e).state == RunState.INCOMPLETE and _ended(other, e).state == RunState.COMPLETED
    assert {w.failure.limit for w in small.result().coverage.work if w.state == "limit_exceeded"} == {"bytes_in_flight"}
    _nothing_held(e)


def test_a_run_the_engine_could_never_hold_is_refused_by_name_before_anything_is_registered(make):
    case = county_case(ONE)
    e = make(case, bytes_in_flight=MIB)
    fits = e.start(case.query, settings=_budgets(512 * KIB, 512 * KIB))
    result = _ended(fits, e).result()
    for call in (e.start, e.plan):
        with pytest.raises(PlanLimitError) as info:
            call(case.query, settings=_budgets(512 * KIB, 512 * KIB + 1))
        assert info.value.issues[0].path == ("engine", "bytes_in_flight") and "1,048,576" in str(info.value)
    with pytest.raises(PlanLimitError):
        e.retry(result, settings=_budgets(MIB, MIB))
    assert len(e.runs()) == 1
    assert e.start(case.query).result(WAIT).complete  # limits nobody gave are lowered to what there is


@pytest.mark.parametrize("engine", [MIB, 64 * MIB])
def test_a_catalog_never_asks_for_more_than_its_engine_can_hold(engine):
    clock = VirtualClock()
    transport = ThrottlingTransport(FakeCensusAPI(World()), clock=clock)
    ceilings, real = [], transport.send

    def send(request, context):
        ceilings.append(context.max_reply_bytes)
        return real(request, context)

    transport.send = send
    e = create_engine(Credential(TEST_KEY), transport=transport, clock=clock, settings=EngineSettings(bytes_in_flight=engine))
    try:
        assert e.supervisor.grants.bytes.limit == engine
        caller = Caller(e.catalog.products)
        caller.start()
        assert caller.outcome()[1] is None and set(ceilings) == {engine}
        _nothing_held(e)
    finally:
        assert e.close(WAIT) == ()


@pytest.mark.parametrize("lingers", [False, True], ids=["", "an earlier attempt of it returns late"])
@pytest.mark.parametrize("then", ["tried again", "divided"])
def test_a_promise_lasts_through_a_chunks_retries_and_ends_before_its_leaf_is_asked_for_again(make, then, lingers):
    case = county_case({"10": ["001", "003"]}, codes={"10": ["001", "003"]}, names=False,
                       variables=[f"B{k:05d}_001E" for k in range(60)])
    gate = Gate("late")
    outcomes = ([Stall(gate, ignore_cancel=True)] if lingers else []) + [TooLong() if then == "divided" else Retryable()]
    case.on("data", *outcomes, chunk=2)
    e = make(case, bytes_in_flight=4 * MIB)
    reads_whole(e.transport)
    asks = _asks(e)
    run = e.start(case.query, settings=dataclasses.replace(_budgets(512 * KIB, 512 * KIB), timeout=1.0, deadline=1.0))
    try:
        if lingers:
            assert gate.wait_entered(WAIT)
            e.clock.advance(1.5)
        assert _ended(run, e).state == RunState.COMPLETED, run.result().failures
    finally:
        gate.release()
    kept = [x for x in asks if x[1] is not None]
    late = 512 * KIB if lingers else 0
    # The first chunk opens the group; every later ask finds it promised, its body held.
    assert kept[0][3] is False and kept[0][2] == 0
    again = 3 if lingers else 2  # the last ask for the second chunk, in the first group
    assert all(x[1] == kept[0][1] and x[3] for x in kept[1:again]) and kept[1][2] > 0
    if then == "divided":
        # What was kept went before the first of the new leaves was asked for.
        new = kept[again]
        assert new[1] != kept[0][1] and new[2] <= late and new[3] is False
        assert len({x[1] for x in kept}) == 3
    else:
        assert len(kept) == again + 1 and late < kept[again][2] < late + 512 * KIB
    _nothing_held(e)


# --------------------------------------------------------------------------
# An owner that stops while it waits, is granted, or has just been
# --------------------------------------------------------------------------


@pytest.mark.parametrize("moment", ["waiting", "granted", "taken"])
@pytest.mark.parametrize("how", ["cancel", "error", "close"])
def test_whatever_stops_an_owner_gives_back_what_it_asked_for(make, monkeypatch, how, moment):
    a, b, c = (county_case({s: ["001"]}, name=n) for s, n in (("10", "a"), ("44", "b"), ("01", "c")))
    gate = Gate("a")
    a.on("data", Stall(gate))
    e = make(a, b, c, max_in_flight=1)
    grants, contexts = e.supervisor.grants, {}
    here, go, stop = threading.Event(), threading.Event(), {}
    real_begin, real_look, real_go = A.begin, inflight.Mailbox._arrived, A._go

    def begin(ctx, sending):
        contexts[ctx.run_id] = ctx
        return real_begin(ctx, sending)

    def pause():
        here.set()
        assert go.wait(WAIT)
        if how == "error":
            stop.clear()
            raise ValueError("a defect")

    def arrived(self):
        if stop.get("moment") in ("waiting", "granted") and self.requester is not None and self.requester.name == stop["run"]:
            if any(x.waiter.state == ("granted" if stop["moment"] == "granted" else "waiting") for x in self._asked):
                pause()
                stop.clear()
        return real_look(self)

    def taken(ctx, *args):
        if stop.get("moment") == "taken" and ctx.run_id == stop["run"]:
            ctx.checkpoint = lambda real=ctx.checkpoint: (pause(), stop.clear(), real())
        return real_go(ctx, *args)

    monkeypatch.setattr(A, "begin", begin)
    monkeypatch.setattr(inflight.Mailbox, "_arrived", arrived)
    monkeypatch.setattr(A, "_go", taken)
    first = e.start(a.query)
    closer = None
    try:
        assert gate.wait_entered(WAIT)
        run = e.start(b.query)
        assert until(lambda: len(grants.waiting()) == 1 and _parked(e, run), WAIT), e.clock.held_back()
        stop.update(run=run.id, moment=moment)
        if moment == "waiting":
            contexts[run.id].mailbox.wake.set()
        else:
            gate.release()
        assert here.wait(WAIT), e.clock.held_back()
        if how == "cancel":
            run.cancel()
        elif how == "close":
            closer = Caller(e.close, WAIT)
            closer.start()
            assert e.supervisor.wait_until(lambda state, acts: state != "open", WAIT) and until(
                lambda: contexts[run.id].cancel.cancelled, WAIT)
        go.set()
        gate.release()
        ended = _ended(run, e)
    finally:
        gate.release()
        go.set()
    ctx = contexts[run.id]
    assert ended.state in ((RunState.CANCELLED,) if how != "error" else (RunState.INCOMPLETE, RunState.FAILED))
    if closer is not None:
        assert closer.outcome() == ((), None)
    else:
        third = e.start(c.query)  # the place can be used
        assert _ended(third, e).state == _ended(first, e).state == RunState.COMPLETED
    assert ctx.account.outstanding() == {} and until(lambda: ctx.mailbox.requester.live == 0, WAIT)
    # Nothing of it was sent but its metadata: an attempt that waited costs nothing.
    assert ctx.account.used("attempts") == sum(run.id == s.run_id for s in e.sent if s.kind == "metadata")
    _nothing_held(e)


def _parked(e, run):
    with e.clock._cond:
        return any(p.state == "parked" and run.id in p.name and "a place to send" in p.waits_for for p in e.clock._register)


# --------------------------------------------------------------------------
# A host that throttles
# --------------------------------------------------------------------------


def _data(request, context):
    return request.endpoint == "data"


def test_a_pause_asked_of_one_run_holds_every_request_to_that_host(make):
    a, b = county_case(ONE, name="a"), county_case({"44": ["001"]}, name="b")
    gate = Gate("b's metadata")
    b.on("metadata", Stall(gate))
    e = make(a, b)
    events: list = []
    second = e.start(b.query, on_event=events.append)
    try:
        assert gate.wait_entered(WAIT)
        e.transport.refuse(pause=30.0, limit=4, when=_data)
        first = e.start(a.query)
        assert until(lambda: any("the time 30" in p.waits_for for p in list(e.clock._register)), WAIT), e.clock.held_back()
        check = Caller(e.check_credential)
        check.start()
        assert until(lambda: "cendat-send-key-check-1" in e.supervisor.grants.waiting(), WAIT)
        gate.release()
        assert all(_ended(r, e).state == RunState.COMPLETED for r in (first, second))
        assert check.outcome()[1] is None
    finally:
        gate.release()
    times = sorted({at for host, at in e.transport.sent_at})
    assert times == [0.0, 30.0] and e.clock.monotonic() == 30.0
    # The other run was told, though none of its own requests was refused.
    e.close(WAIT)
    ((event),) = [x for x in events if isinstance(x, ThrottleChanged)]
    assert (event.host, event.limit, event.pause, event.reason) == (API, 4, 30.0, "throttled")
    assert event_problems(events, "run_query", result=second.result()) == []


def _names(events):
    return [type(e).__name__ for e in events]


def test_a_runs_own_refusal_is_told_after_its_attempt_and_its_retry(make):
    case = county_case(ONE)
    e = make(case)
    e.transport.refuse(pause=7.0, when=_data)
    events: list = []
    run = _ended(e.start(case.query, on_event=events.append), e)
    e.close(WAIT)
    names = _names(events)
    at = names.index("ThrottleChanged")
    assert names[at - 2:at] == ["AttemptFinished", "RetryScheduled"] and names.count("ThrottleChanged") == 1
    assert events[at].limit is None and events[at].pause == 7.0
    assert event_problems(events, "run_query", result=run.result()) == []


@pytest.mark.parametrize("held", [False, True], ids=["", "another thread is making the pass"])
def test_what_the_last_reply_said_is_told_before_the_stream_ends(make, held):
    case = county_case(ONE)
    e = make(case)
    e.transport.refuse(pause=7.0, limit=2, when=_data)
    go = threading.Event()
    if held:
        real = e.transport.throttle
        passer = []

        def throttle(host):
            said = real(host)
            if passer and threading.current_thread() is passer[0]:
                assert go.wait(WAIT)
            return said

        e.transport.throttle = throttle
        send = e.transport.send

        def sending(request, context):
            if request.endpoint == "data":  # someone else is in the middle of a pass as the refusal comes
                other = e.supervisor.grants.requester("other", clock=e.clock, tell=lambda *a, **k: None)
                host = e.supervisor.grants.host(e.transport, request, e.clock)
                passer.append(Caller(e.supervisor.grants.ask, other, Want("other", cancel=None, ceiling=1, host=host),
                                     threading.Event()))
                passer[0].start()
                assert until(lambda: e.supervisor.grants._passing, WAIT)
            return send(request, context)

        e.transport.send = sending
    events: list = []
    run = _ended(e.start(case.query, settings=RunSettings(retries=0), on_event=events.append), e)
    go.set()
    if held:
        e.supervisor.grants.withdraw(passer[0].outcome()[0])
    e.close(WAIT)
    names = _names(events)
    assert run.state == RunState.INCOMPLETE and names.count("ThrottleChanged") == 1
    assert names.index("AttemptFinished") < names.index("ThrottleChanged") < names.index("RunFinished")
    event = events[names.index("ThrottleChanged")]
    assert (event.limit, event.pause) == (2, 7.0)


def test_a_preview_tells_what_its_last_listing_met_before_its_plan(make):
    case = tract_case()
    e = make(case)
    e.transport.refuse(pause=7.0, when=_data)
    events: list = []
    e.plan(case.query, settings=RunSettings(retries=0), on_event=events.append)
    names = _names(events)
    assert names[-1] == "PlanReady" and "ThrottleChanged" in names
    assert event_problems(events, "preview") == []


def test_a_catalog_fetch_waits_for_a_pause_and_takes_its_turn():
    clock = VirtualClock()
    transport = ThrottlingTransport(FakeCensusAPI(World()), clock=clock)
    e = create_engine(Credential(TEST_KEY), transport=transport, clock=clock, settings=EngineSettings(max_in_flight=1))
    try:
        transport.slow(API, limit=3, pause=12.0)
        run = e.start(case_query("counties"))
        assert run.wait(WAIT), clock.held_back()
        assert run.state == RunState.COMPLETED and min(at for _, at in transport.sent_at) == 12.0
    finally:
        assert e.close(WAIT) == ()


# --------------------------------------------------------------------------
# Turns among runs, a preview, a key check; the notice; the limit
# --------------------------------------------------------------------------


def test_every_kind_of_requester_takes_its_turn(make):
    """At a limit of one: whoever waits is passed at most once by each of the
    others, though each run has many sends to make."""
    cases = [county_case({f"{s:02d}": [f"{k + 1:03d}"] for s in range(10, 18)}, name=f"c{k}") for k in range(3)]
    look = tract_case()
    gate = Gate("first")
    cases[0].on("metadata", Stall(gate))
    e = make(*cases, look, max_in_flight=1)
    grants, order, since = e.supervisor.grants, [], {}
    real_ask, real_give = grants.ask, grants._give

    def ask(requester, want, wake):
        since.setdefault(want.name, len(order))
        return real_ask(requester, want, wake)

    def give(waiter):
        order.append((waiter.requester, waiter.want.name))
        return real_give(waiter)

    grants.ask, grants._give = ask, give
    runs = [e.start(c.query) for c in cases[:1]]
    assert gate.wait_entered(WAIT)
    runs += [e.start(c.query) for c in cases[1:]]
    callers = [Caller(e.plan, look.query), Caller(e.check_credential)]
    for c in callers:
        c.start()
    try:
        assert until(lambda: len(grants.waiting()) == 4, WAIT), e.clock.held_back()
    finally:
        gate.release()
    assert all(_ended(r, e).state == RunState.COMPLETED for r in runs)
    assert all(c.outcome()[1] is None for c in callers)
    assert len(order) > 25
    for at, (requester, name) in enumerate(order):
        passed = [r for r, _ in order[since[name]:at] if r is not requester]
        assert len(passed) == len(set(passed)), (name, len(passed))
    assert {r.name for r, _ in order[1:5]} >= {"a key check", runs[1].id, runs[2].id}
    _nothing_held(e)


def test_a_run_is_told_once_that_requests_given_up_on_hold_every_place(make):
    a, b = county_case(ONE, name="a"), county_case({"44": ["001"]}, name="b")
    gate = Gate("a")
    a.on("data", Stall(gate, ignore_cancel=True))
    e = make(a, b, max_in_flight=1)
    events: list = []
    told = threading.Event()

    def on_event(event):
        events.append(event)
        if isinstance(event, Notice):
            told.set()

    first = e.start(a.query)
    try:
        assert gate.wait_entered(WAIT)
        second = e.start(b.query, on_event=on_event)
        assert until(lambda: len(e.supervisor.grants.waiting()) == 1, WAIT)
        assert not told.is_set()
        first.cancel()
        assert _ended(first, e).state == RunState.CANCELLED
        assert told.wait(WAIT)
        for _ in range(3):
            e.supervisor.grants.look()
        assert not second.wait(0)
        # Raising the limit while it runs lets the run go on.
        e.set_sends_limit(2)
        assert e.sends_limit == 2 and _ended(second, e).state == RunState.COMPLETED
    finally:
        gate.release()
    result = second.result()
    e.close(WAIT)
    (notice,) = [x for x in events if isinstance(x, Notice)]
    assert notice.issue.code == "engine.sends_lingering" and "Every place to send (1)" in notice.issue.message
    assert result.notices == () and event_problems(events, "run_query", result=result) == []


def test_the_limit_is_checked_as_the_setting_is_and_a_closed_engine_has_none(make):
    e = make(county_case(ONE))
    for bad in (0, 257, True, "4", None):
        with pytest.raises(QueryError) as info:
            e.set_sends_limit(bad)
        assert info.value.codes == ("settings.out_of_range",)
    e.close(WAIT)
    with pytest.raises(RunStateError):
        e.set_sends_limit(4)


def test_cancelling_an_overdue_run_lets_the_others_go(make):
    """A run whose large request held smaller ones back is cancelled: they go
    without waiting for anything else."""
    a, b, c = (county_case({s: ["001"]}, name=n) for s, n in (("10", "a"), ("44", "b"), ("01", "c")))
    gate = Gate("a")
    a.on("data", Stall(gate))
    e = make(a, b, c, bytes_in_flight=MIB)
    grants = e.supervisor.grants
    small = _budgets(256 * KIB, 128 * KIB)
    first = e.start(a.query, settings=small)
    try:
        assert gate.wait_entered(WAIT)
        large = e.start(b.query, settings=_budgets(900 * KIB, 64 * KIB))
        assert until(lambda: len(grants.waiting()) == 1 and _parked(e, large), WAIT)
        grants._waiters[0].passed = PASSED_OVER
        third = e.start(c.query, settings=small)
        assert until(lambda: len(grants.waiting()) == 2, WAIT)
        large.cancel()
        assert _ended(large, e).state == RunState.CANCELLED and _ended(third, e).state == RunState.COMPLETED
        assert not first.wait(0)
    finally:
        gate.release()
    assert _ended(first, e).state == RunState.COMPLETED
    _nothing_held(e)


def test_an_error_of_the_queue_ends_a_run_as_any_error_does(make, monkeypatch):
    case = county_case(ONE)
    e = make(case)
    monkeypatch.setattr(e.supervisor.grants, "host", lambda *a: (_ for _ in ()).throw(ValueError("a defect")))
    run = _ended(e.start(case.query), e)
    with pytest.raises(CendatError):
        run.result()
    _nothing_held(e)
