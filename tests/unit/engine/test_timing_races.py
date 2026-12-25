"""Both orders at a post, close, dispatcher shutdown and the last look before sending."""

import threading

import pytest

from cendat.contracts import RunSettings, RunState, ThrottleChanged
from cendat.contracts import transport as contract
from cendat.contracts.events import event_problems
from cendat.engine import CancelToken, HttpTransport
from cendat.engine import inflight as I
from cendat.engine.clock import VirtualClock
from cendat.engine.execute import _Execution
from cendat.engine.scheduler import Want
from cendat.testing import HttpResponse, county_case
from cendat.testing.world import case_query

from .catalog_support import Caller, until
from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name
from .test_arrival import BODY, DEADLINE, bench, over_http  # noqa: F401 - the fixture, by name
from .test_attempt_lifecycle import _engine, _is_first_data_send
from .test_attempt_lifecycle import make as lifecycle_engine  # noqa: F401 - the fixture, by name
from .test_coordinator import _close_held_before_it_cancels
from .test_dispatch import RUN, EventDispatcher, attempt, finished
from .test_grants_runs import ONE, WAIT, _data, _ended, _names, _nothing_held, make, no_net  # noqa: F401 - fixtures
from .test_http_transport import data
from .test_reply_facts import world_engine
from .test_run import control, drive_to

pytestmark = pytest.mark.usefixtures("delayed_threads")


def _hold_pass(patch, engine, release, callers):
    """Start another pass and keep it from taking the host's reading until
    after the run ends. The owner has to catch up on its own."""
    grants = engine.supervisor.grants
    passes, armed, entered = grants._passes, threading.Event(), threading.Event()

    def passing():
        # The metadata send can be the one to look after the helper
        # queues its request. Hold whichever thread makes the pass.
        if armed.is_set() and not entered.is_set():
            entered.set()
            assert release.wait(WAIT)
        passes()

    def arm():
        with grants._lock:
            if grants._passing:
                return False
            armed.set()
            return True

    patch.setattr(grants, "_passes", passing)

    def start(request):
        host = grants.host(engine.transport, request, engine.clock)
        other = grants.requester("other", clock=engine.clock, tell=lambda *a, **k: None)
        want = Want("other", cancel=None, ceiling=1, host=host)
        assert until(arm, WAIT)
        callers.append(Caller(grants.ask, other, want, threading.Event()))
        callers[0].start()
        assert entered.wait(WAIT)

    return start


@pytest.mark.parametrize("post", ["before the scan", "between scan and news"])
@pytest.mark.parametrize("refusal", ["retry", "last", "last with a pass held"])
def test_the_send_is_settled_before_its_host_news(make, monkeypatch, refusal, post):
    case = county_case(ONE)
    engine = make(case)
    retry = refusal == "retry"
    engine.transport.refuse(pause=7.0, when=_data, **({} if retry else {"limit": 2}))
    allow, posted, release = (threading.Event() for _ in range(3))
    target, events, callers = [], [], []
    launch, decide, publish = I.Mailbox.launch, I.Mailbox._decided, I.Mailbox.post
    send = engine.transport.send

    def launching(box, item, activity, call, *args, **kw):
        first = not target and call.request.endpoint == "data"
        if first:
            target.append((box, box._generation + 1))
            if post == "before the scan":
                allow.set()
        result = launch(box, item, activity, call, *args, **kw)
        if first and post == "before the scan":
            assert posted.wait(WAIT)
        return result

    def sending(request, context):
        if request.endpoint == "data":
            assert allow.wait(WAIT)
            if refusal == "last with a pass held":
                hold(request)
        return send(request, context)

    def deciding(box, out, now):
        verdict = decide(box, out, now)
        if target == [(box, out.attempt.generation)] and not allow.is_set():
            assert verdict is None
            allow.set()
            assert posted.wait(WAIT)
        return verdict

    def posting(box, generation):
        ok = publish(box, generation)
        if ok and target == [(box, generation)]:
            posted.set()
        return ok

    with monkeypatch.context() as patch:
        hold = _hold_pass(patch, engine, release, callers)
        patch.setattr(engine.transport, "send", sending)
        patch.setattr(I.Mailbox, "launch", launching)
        patch.setattr(I.Mailbox, "_decided", deciding)
        patch.setattr(I.Mailbox, "post", posting)
        try:
            settings = RunSettings(retries=1 if retry else 0)
            run = _ended(engine.start(case.query, settings=settings, on_event=events.append), engine)
        finally:
            allow.set()
            release.set()
            if callers:
                waiter, error = callers[0].outcome(WAIT)
                assert error is None
                engine.supervisor.grants.withdraw(waiter)
            assert engine.close(WAIT) == ()

    assert posted.is_set() and bool(callers) == (refusal == "last with a pass held")
    assert run.state == (RunState.COMPLETED if retry else RunState.INCOMPLETE)
    assert event_problems(events, "run_query", result=run.result()) == []
    names = ("AttemptFinished", "RetryScheduled", "ThrottleChanged", "RunFinished")
    expected = ["AttemptFinished", "RetryScheduled"] if retry else ["AttemptFinished"]
    expected += ["ThrottleChanged"] + (["AttemptFinished"] if retry else []) + ["RunFinished"]
    assert [name for name in _names(events) if name in names] == expected


@pytest.mark.parametrize("when", ["before the record", "after the post"])
def test_host_news_with_two_requests_out_can_come_on_either_side_of_the_attempt(make, monkeypatch, when):
    """Another grant can see a change before its send returns. A second
    refusal can also replace news the owner has just decided to tell."""
    case = county_case({state: ["001"] for state in ("01", "10", "44")})
    engine = make(case)
    early = when == "before the record"
    first, second = "w000002", "w000003"
    engine.transport.refuse(limit=4, when=lambda r, c: c.trace.work == first)
    if not early:
        engine.transport.refuse(limit=2, pause=7.0, when=lambda r, c: c.trace.work == second)
    ready, go, posted = (threading.Event() for _ in range(3))
    events, target = [], []
    send = engine.transport.send
    launch, may_tell, post = I.Mailbox.launch, I.Mailbox._may_tell, I.Mailbox.post

    def sending(request, context):
        work = context.trace.work
        if work == first and early:
            reply = send(request, context)
            ready.set()  # the host changed, the send has yet to return
            assert go.wait(WAIT)
            return reply
        if work == first:
            assert ready.wait(WAIT)
        if work == second:
            if not early:
                ready.set()
            assert go.wait(WAIT)
        return send(request, context)

    def launching(box, item, activity, call, *args, **kw):
        generation = launch(box, item, activity, call, *args, **kw)
        if early and call.context.trace.work == first:
            assert ready.wait(WAIT)
        if call.context.trace.work == second and not target:
            target.append((box, generation))
        return generation

    def checking(box):
        tell = may_tell(box)
        if target and tell and not go.is_set():
            go.set()
            if not early:
                assert posted.wait(WAIT)  # the newer reading is in before the flush
        return tell

    def posting(box, generation):
        accepted = post(box, generation)
        if accepted and target == [(box, generation)]:
            posted.set()
        return accepted

    with monkeypatch.context() as patch:
        patch.setattr(_Execution, "width", 2)
        patch.setattr(engine.transport, "send", sending)
        patch.setattr(I.Mailbox, "launch", launching)
        patch.setattr(I.Mailbox, "_may_tell", checking)
        patch.setattr(I.Mailbox, "post", posting)
        try:
            settings = RunSettings(max_workers=2, retries=1)
            run = _ended(engine.start(case.query, settings=settings, on_event=events.append), engine)
            assert ready.is_set() and go.is_set() and posted.is_set()
        finally:
            go.set()
            assert engine.close(WAIT) == ()

    assert run.state == RunState.COMPLETED
    result = run.result()
    try:
        assert result[0].n_rows == 3 and result._account.outstanding() == {}
        assert [e.limit for e in events if isinstance(e, ThrottleChanged)][-1] == (4 if early else 2)
        assert event_problems(events, "run_query", result=result) == []
    finally:
        result.close()
    _nothing_held(engine)


@pytest.mark.parametrize("which", ["virtual", "real"])
@pytest.mark.parametrize("first", ["send", "cancel"])
def test_a_send_already_admitted_when_close_begins_observes_its_runs_cancel(lifecycle_engine, monkeypatch, which, first):
    case = county_case(ONE)
    engine, _, transport = _engine(lifecycle_engine, case, which)
    paused, send, closing, cancel = (threading.Event() for _ in range(4))
    arm = engine._timers.arm

    def armed(*args, **kw):
        entry = arm(*args, **kw)
        out = kw.get("item")
        if isinstance(out, I._Out) and _is_first_data_send(out.activity.name):
            paused.set()  # admitted and armed, its thread still to start
            assert send.wait(WAIT)
        return entry

    with monkeypatch.context() as patch:
        patch.setattr(engine._timers, "arm", armed)
        run = engine.start(case.query)
        try:
            assert paused.wait(WAIT)
            closer = _close_held_before_it_cancels(patch, engine, closing, cancel)
            assert closing.wait(WAIT) and not run._core.cancel.cancelled
            if first == "send":
                send.set()
                assert run.wait(WAIT) and run.state == RunState.COMPLETED
                assert run.result()[0].n_rows == 1 and ("data", 1) in transport.sent
            else:
                cancel.set()
                assert run._core.cancel.wait(WAIT)
        finally:
            send.set()
            cancel.set()
        assert closer.outcome(WAIT) == ((), None)
    if first == "cancel":
        assert run.wait(WAIT) and run.state == RunState.CANCELLED
        assert run.result()[0].n_rows == 0 and ("data", 1) not in transport.sent


@pytest.mark.parametrize("first", ["worker", "owner"])
def test_the_dispatcher_keeps_the_shutdown_reason_and_calls_back_once(monkeypatch, first):
    c = control([].append)
    drive_to(c, RunState.EXECUTING)
    d = c.dispatcher
    stop, owner_done = d._stop, threading.Event()
    order, seen = [], []

    def stopping(reason, *, force=True):
        if force and first == "owner":
            assert owner_done.wait(WAIT)
        if not force and first == "worker":
            assert d.join(WAIT)
        order.append("worker" if force else "owner")
        stop(reason, force=force)
        if not force:
            owner_done.set()

    def broken(event):
        raise RuntimeError("queue broken")

    with monkeypatch.context() as patch:
        d.when_stopped(lambda: seen.append(("before", d.stop_reason)))
        patch.setattr(d, "_stop", stopping)
        patch.setattr(d, "emit", broken)
        try:
            c.finish(RunState.INCOMPLETE, result="R")
        finally:
            owner_done.set()
            assert d.join(WAIT)
    assert c.run.wait(0) and c.run.state == RunState.INCOMPLETE
    assert len(order) == 2 and order[0] == first
    assert d.stopped and d.stop_reason == "error"
    d.when_stopped(lambda: seen.append(("after", d.stop_reason)))
    assert seen == [("before", "error"), ("after", "error")]


@pytest.mark.parametrize("worker, shutdown", [("switched_off", "error"), ("finished", "error"), ("error", "closed")])
@pytest.mark.parametrize("first", ["worker", "shutdown"])
def test_the_first_reason_recorded_under_the_dispatcher_lock_wins(monkeypatch, worker, shutdown, first):
    chosen, record = threading.Event(), threading.Event()
    decisions = []

    def broken(event):
        raise RuntimeError("delivery failed")

    d = EventDispatcher(RUN, broken if worker == "switched_off" else lambda event: None, failure_limit=1)
    stop = d._stop

    def stopping(reason, *, force=True):
        if force:
            decisions.append(reason)
            chosen.set()
            assert record.wait(WAIT)
        elif first == "shutdown":
            # Let the worker record its decision before the caller reaches
            # _stop. Shutdown has already recorded its reason under the lock.
            record.set()
            assert d.join(WAIT)
        stop(reason, force=force)

    with monkeypatch.context() as patch:
        patch.setattr(d, "_stop", stopping)
        patch.setattr(d, "_report", lambda *args: None)
        if worker == "error":
            patch.setattr(d, "_stamp", broken)
        try:
            d.emit(finished() if worker == "finished" else attempt())
            assert chosen.wait(WAIT) and decisions == [worker]
            if first == "worker":
                record.set()
                assert d.join(WAIT)
            d.shutdown(shutdown)
        finally:
            record.set()
            assert d.join(WAIT)
    assert d.stopped and d.stop_reason == (worker if first == "worker" else shutdown)


@pytest.mark.parametrize("first", ["owner", "transport"])
def test_expiry_before_handoff_costs_nothing_even_if_the_owner_gave_up(bench, monkeypatch, first):
    clock, calls, replies = VirtualClock(), [], []
    transport = over_http(clock, service=calls.append)
    b = bench(transport, clock)
    entered, expired, abandoned, posted = (threading.Event() for _ in range(4))
    check, abandon, send = HttpTransport._check, I.AttemptCancel.abandon, transport.send
    decide, post = I._Attempt.decide, I.Mailbox.post
    observed, accepted = [], []

    def checked(*args):
        check(*args)
        entered.set()
        assert expired.wait(WAIT)
        if first == "owner":
            assert abandoned.wait(WAIT)
        observed.append(abandoned.is_set())

    def deciding(attempt, now):
        if first == "transport":
            assert posted.wait(WAIT)  # still filed when the transport returns
        return decide(attempt, now)

    def posting(box, generation):
        accepted.append(post(box, generation))
        posted.set()
        return accepted[-1]

    def giving_up(token):
        abandon(token)
        abandoned.set()

    def sending(request, context):
        replies.append(send(request, context))
        return replies[-1]

    with monkeypatch.context() as patch:
        patch.setattr(HttpTransport, "_check", staticmethod(checked))
        patch.setattr(I._Attempt, "decide", deciding)
        patch.setattr(I.Mailbox, "post", posting)
        patch.setattr(I.AttemptCancel, "abandon", giving_up)
        patch.setattr(transport, "send", sending)
        b.timers.arm(DEADLINE + 1, expired)
        owner = Caller(b.send)
        owner.start()
        try:
            assert entered.wait(WAIT)
            clock.advance(DEADLINE + 1)
            outcome, error = owner.outcome(WAIT)
            assert error is None
            verdict, _ = outcome
            assert b.used() == 0
        finally:
            if owner.is_alive():
                b.cancel.cancel()
                expired.set()
                posted.set()
                abandoned.set()
                owner.join(WAIT)
    assert accepted == [first == "transport"]
    assert observed == [first == "owner"]
    assert verdict == "deadline" and not b.cancel.cancelled and calls == []
    assert transport.throttle(contract.HOSTS[0]).version == 0
    (reply,) = replies
    assert (reply.outcome, reply.failure.kind, reply.failure.reason) == ("retryable", "connection_error", contract.EXPIRED_REASON)


@pytest.mark.parametrize("when", ["on entry", "in flight"])
def test_cancellation_on_entry_and_in_flight_keep_their_reasons(when):
    clock, token, calls = VirtualClock(), CancelToken(), []

    def service(request):
        calls.append(request)
        token.cancel()
        clock.advance(DEADLINE + 1)
        return HttpResponse(200, (), BODY)

    transport = over_http(clock, service=service)
    try:
        if when == "on entry":
            token.cancel()
        reply = transport.send(data(), contract.SendContext(cancel=token, deadline=DEADLINE, timeout=DEADLINE))
        assert len(calls) == int(when == "in flight")
        assert reply.failure.reason == (contract.CANCELLED_REASON if when == "on entry" else contract.IN_FLIGHT_REASON)
    finally:
        transport.close()


def test_a_run_cancelled_by_its_caller_stays_cancelled_when_the_send_also_expires(monkeypatch):
    clock, checked, go = VirtualClock(), threading.Event(), threading.Event()
    engine = world_engine(clock)
    exchange, replies = engine.transport._exchange, []

    def hold(session, prepared, request, context, full, started):
        if request.endpoint == "data":
            checked.set()
            assert go.wait(WAIT)
        reply = exchange(session, prepared, request, context, full, started)
        if request.endpoint == "data":
            replies.append(reply)
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(engine.transport, "_exchange", hold)
        try:
            settings = RunSettings(max_workers=1, timeout=DEADLINE, deadline=DEADLINE)
            run = engine.start(case_query("counties"), settings=settings)
            assert checked.wait(WAIT)
            run.cancel()
            clock.advance(DEADLINE + 1)
            go.set()
            assert run.wait(WAIT) and run.state == RunState.CANCELLED
            assert engine.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
            assert [r.failure.reason for r in replies] == [contract.EXPIRED_REASON]
        finally:
            go.set()
            assert engine.close(WAIT) == ()
