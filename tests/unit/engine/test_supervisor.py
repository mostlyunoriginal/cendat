"""The engine's supervisor: everything the engine owns is on one register,
admission is one decision, ``close()`` reports truthfully what is still
outstanding, a send keeps its place until it really ends, a run's deadline
is enforced while a send is live, and the dispatcher's stop is one decision.

Order is fixed with gates, events, barriers and the engine's virtual
clock, never with sleeps, and nothing is inferred from a quiet interval;
every wait has a timeout, so a wrong ordering fails in seconds.
"""

import logging
import threading

import pytest

from cendat.contracts import (
    AttemptFinished,
    CendatError,
    EngineSettings,
    Progress,
    RunFinished,
    RunSettings,
    RunState,
    RunStateError,
)
from cendat.engine import CancelToken, Credential
from cendat.engine import core as core_module
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.dispatch import EventDispatcher
from cendat.testing import TEST_KEY, Gate, ReferenceEngine, Scenario, Stall, county_case

from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

#: Late thread entry and cleanup, when CENDAT_TEST_DELAY_THREADS is set.
pytestmark = pytest.mark.usefixtures("delayed_threads")

THREE = {"01": ["001"], "10": ["001"], "44": ["001"]}
#: The outer limit on a wait for something that must happen.
WAIT = 10.0
RUN_ID = "r-0123456789abcdef"


@pytest.fixture
def make(key):
    engines = []

    def build(*cases, **kw):
        e = ReferenceEngine(Scenario(*cases), kw.pop("credential", key), **kw)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


class Events:
    def __init__(self):
        self.events = []
        self.finished = threading.Event()
        self.timed_out = threading.Event()

    def __call__(self, event):
        self.events.append(event)
        if isinstance(event, AttemptFinished) and event.outcome == "retryable":
            self.timed_out.set()
        if isinstance(event, RunFinished):
            self.finished.set()


def ended(run, timeout=WAIT):
    assert run.wait(timeout), f"run is still {run.state.name}"
    return run


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


def _kind(name):
    for prefix, kind in (("cendat-send-", "send"), ("cendat-cancel-callbacks", "helper"), ("cendat-run-", "run"),
                         ("cendat-events-", "events"), ("cendat-plan-", "preview"), ("cendat-timer", "timer")):
        if name.startswith(prefix):
            return kind
    return name


def _register_is(e, kinds, timeout=WAIT):
    """Wait until the engine's register holds exactly activities of
    ``kinds`` (a sorted list)."""
    return e.supervisor.wait_until(lambda state, acts: sorted(a.kind for a in acts) == sorted(kinds), timeout)


def _sends_are(e, n, timeout=WAIT):
    """Wait until exactly ``n`` sends are on the engine's register: the
    threads of sends that came before may still be ending theirs."""
    return e.supervisor.wait_until(lambda state, acts: sum(a.kind == "send" for a in acts) == n, timeout)


def _close_began(e, timeout=WAIT):
    """Wait until close() has begun on ``e``."""
    return e.supervisor.wait_until(lambda state, acts: state != "open", timeout)


class _Looks:
    """Every decision a run waiting on a send takes: ``(now, verdict)``."""

    def __init__(self):
        self.cond = threading.Condition()
        self.seen = []

    def wait_for(self, predicate, timeout=WAIT):
        with self.cond:
            return self.cond.wait_for(lambda: any(predicate(*x) for x in self.seen), timeout)


def _decisions(monkeypatch):
    """Record each decision of a run waiting on a send (a barrier on the run
    having looked at the clock), without changing it."""
    from cendat.engine import inflight

    looks, real = _Looks(), inflight._Attempt.decide

    def decide(self, now):
        verdict = real(self, now)
        with looks.cond:
            looks.seen.append((now, verdict))
            looks.cond.notify_all()
        return verdict

    monkeypatch.setattr(inflight._Attempt, "decide", decide)
    return looks


# --------------------------------------------------------------------------
# What was seen to go wrong: start, preview, close, sends, deadlines, the stop
# --------------------------------------------------------------------------


def test_close_returns_at_its_deadline_and_names_a_run_whose_thread_start_is_paused(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    entered, go = threading.Event(), threading.Event()
    real = threading.Thread

    class SlowStart(real):
        def start(self):
            if self.name.startswith("cendat-run-"):
                entered.set()
                assert go.wait(WAIT)
            super().start()

    monkeypatch.setattr(core_module.threading, "Thread", SlowStart)
    runs, closed = [], []
    launcher = real(target=lambda: runs.append(e.start(case.query)))
    launcher.start()
    try:
        assert entered.wait(WAIT)
        closer = real(target=lambda: closed.append(e.close(0.05)))
        closer.start()
        closer.join(WAIT)
        # close() came back while the start was still paused (go is set only
        # below), at its own deadline, naming the run that is starting.
        assert not closer.is_alive() and not go.is_set()
        assert [_kind(n) for n in closed[0]] == ["run"]
    finally:
        go.set()
        launcher.join(WAIT)
    assert ended(runs[0]).state == RunState.CANCELLED
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


def test_a_preview_whose_event_delivery_cannot_start_raises_the_librarys_error_and_leaves_nothing(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    real = threading.Thread

    class NoStart(real):
        def start(self):
            if self.name.startswith("cendat-events-"):
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", NoStart)
    out = _catch(lambda: e.plan(case.query, on_event=lambda event: None))
    monkeypatch.setattr(threading, "Thread", real)
    assert isinstance(out, CendatError) and out.codes == ("engine.internal",)
    assert e.supervisor.snapshot() == () and e.redactor.count == 1
    assert e.close(WAIT) == () and e.close(WAIT) == ()
    assert e.supervisor.state == "closed"


def test_a_preview_held_just_before_it_returns_its_plan_loses_to_close(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    entered, go = threading.Event(), threading.Event()
    real = core_module.CoreEngine._remember

    def held(self, plan, resolution):
        entered.set()
        assert go.wait(WAIT)
        return real(self, plan, resolution)

    monkeypatch.setattr(core_module.CoreEngine, "_remember", held)
    out, closed = [], []
    preview = threading.Thread(target=lambda: out.append(_catch(lambda: e.plan(case.query))))
    preview.start()
    try:
        assert entered.wait(WAIT)
        closer = threading.Thread(target=lambda: closed.append(e.close(WAIT)))
        closer.start()
        assert _close_began(e)
    finally:
        go.set()
        preview.join(WAIT)
    closer.join(WAIT)
    assert isinstance(out[0], RunStateError) and out[0].codes == ("run.bad_state",)
    assert closed == [()] and e._plans == []


def test_close_names_a_held_send_and_a_blocked_cancel_callback_until_each_has_ended(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "10"})
    e = make(case)
    release, blocked = threading.Event(), threading.Event()

    def stuck():
        blocked.set()
        release.wait(WAIT * 3)

    run = e.start(case.query)
    run._core.cancel.on_cancel(stuck)
    try:
        assert gate.wait_entered(WAIT)
        first = e.close(0.2)
        kinds = [_kind(n) for n in first]
        # The send and the helper are outstanding (the helper was reserved
        # when closing began, and its callback blocks until released); a run
        # or the timer may still have been winding down at the deadline,
        # nothing else.
        assert blocked.wait(WAIT) and {"send", "helper"} <= set(kinds) <= {"send", "helper", "run", "timer"}
        assert ended(run).state == RunState.CANCELLED
        assert _register_is(e, ["helper", "send"])
        second = e.close(0.05)
        assert sorted(_kind(n) for n in second) == ["helper", "send"] and set(second) <= set(first)
        assert e.supervisor.state == "closing"
        release.set()
        assert _register_is(e, ["send"])
        third = e.close(0.05)
        assert [_kind(n) for n in third] == ["send"] and third[0] in first
        (send,) = e.supervisor.snapshot()
        assert send.lingering and send.state == "running"
    finally:
        release.set()
        gate.release()
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


def test_close_names_a_held_send_every_time_until_it_returns(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "10"})
    e = make(case)
    run = e.start(case.query, settings=RunSettings(max_workers=1))  # the held request is the only one out
    try:
        assert gate.wait_entered(WAIT)
        assert _sends_are(e, 1) and e.in_flight() == 1
        first = e.close(0.1)
        assert ended(run).state == RunState.CANCELLED
        assert _register_is(e, ["send"])
        second = e.close(0.05)
        sends = [n for n in first if _kind(n) == "send"]
        assert len(sends) == 1 and second == tuple(sends)
        assert e.transport.wire.in_flight() == 1 and e.in_flight() == 1
    finally:
        gate.release()
    assert e.close(WAIT) == () and e.in_flight() == 0 and e.transport.wire.in_flight() == 0


def test_a_live_send_past_its_deadline_is_a_timeout_and_lingers_until_it_returns(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    # A send that does not look at its cancel: given up, it lingers.
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "10"})
    clock = VirtualClock()
    e = make(case, clock=clock)
    events = Events()
    looks = _decisions(monkeypatch)
    run = e.start(case.query, settings=RunSettings(max_workers=1, timeout=1.0, deadline=1.0), on_event=events)
    try:
        assert gate.wait_entered(WAIT)
        # At its deadline, not past it: the run looks and goes on waiting.
        clock.advance(1.0)
        assert looks.wait_for(lambda now, verdict: now == 1.0 and verdict is None)
        assert not events.timed_out.is_set()  # live, within its deadline
        clock.advance(29.0)
        assert events.timed_out.wait(WAIT), "the send was never given up at its deadline"
        assert ended(run).state == RunState.COMPLETED  # by its retry rules
        result = run.result()
        (work,) = [w for w in result.coverage.work if len(w.attempts) == 2]
        late, good = work.attempts
        assert late.outcome == "retryable" and late.kind == "connection_error" and late.status is None
        assert good.outcome == "ok" and work.state == "answered"
        # The abandoned send is still on the register, holding its place.
        assert _sends_are(e, 1) and e.in_flight() == 1
        (send,) = [a for a in e.supervisor.snapshot() if a.kind == "send"]
        assert send.lingering and send.run_id == run.id
        assert events.finished.wait(WAIT)
        rows, summary, seen = result[0].n_rows, result.coverage.summary(), len(events.events)
    finally:
        gate.release()
    # Its late reply changes nothing.
    assert e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
    assert result[0].n_rows == rows == 3 and result.coverage.summary() == summary
    assert len(events.events) == seen and isinstance(events.events[-1], RunFinished)
    assert run.result() is result and e.close(WAIT) == ()


def test_the_deadline_is_noticed_even_when_the_timer_cannot_start(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    clock = VirtualClock()
    e = make(case, clock=clock)
    real = threading.Thread

    class NoTimer(real):
        def start(self):
            if self.name == "cendat-timer":
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", NoTimer)
    events = Events()
    run = e.start(case.query, settings=RunSettings(timeout=1.0, deadline=1.0), on_event=events)
    try:
        assert gate.wait_entered(WAIT)
        clock.advance(30.0)
        assert events.timed_out.wait(WAIT)
        assert ended(run).state == RunState.COMPLETED
    finally:
        gate.release()
    monkeypatch.setattr(threading, "Thread", real)
    assert e.close(WAIT) == ()


def test_a_send_that_never_returns_is_reported_by_every_close_until_it_is_released(make):
    """A hold with no safety net: only the test's own release ends it."""
    case = county_case(THREE)
    gate = Gate("never", safety_net=False)
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "10"})
    clock = VirtualClock()
    e = make(case, clock=clock)
    events = Events()
    try:
        # One request at a time: the held one is the only send there is.
        run = e.start(case.query, settings=RunSettings(timeout=1.0, deadline=1.0, max_workers=1), on_event=events)
        assert gate.wait_entered(WAIT)
        assert e.supervisor.wait_until(lambda state, acts: any(a.kind == "send" and "-w" in a.name for a in acts), WAIT)
        assert _sends_are(e, 1)
        (send,) = [a for a in e.supervisor.snapshot() if a.kind == "send"]
        clock.advance(30.0)
        assert events.timed_out.wait(WAIT), "the attempt never timed out"
        assert ended(run).state == RunState.COMPLETED and events.finished.wait(WAIT)
        assert send.lingering and not send.ended
        for _ in range(3):
            left = e.close(0.1)
            assert send.name in left and {_kind(n) for n in left} <= {"send", "timer"}
            assert e.supervisor.state == "closing"
            with pytest.raises(RunStateError) as info:
                e.start(case.query)
            assert info.value.codes == ("run.bad_state",)
        assert gate.entered and not gate.released
    finally:
        gate.release()
    assert e.close(WAIT) == () and e.supervisor.state == "closed"


@pytest.mark.parametrize("ends", ["raises", "returns"])
def test_a_lingering_send_is_logged_once_when_it_ends(make, monkeypatch, caplog, ends):
    case = county_case(THREE)
    e = make(case)
    entered, let_go = threading.Event(), threading.Event()
    real = e.transport.send

    def held(request, context):
        if request.endpoint == "data" and not entered.is_set():
            entered.set()
            assert let_go.wait(WAIT)
            if ends == "raises":
                raise ValueError(f"the service said {TEST_KEY}")
        return real(request, context)

    monkeypatch.setattr(e.transport, "send", held)
    caplog.set_level(logging.DEBUG, logger="cendat.engine")
    run = e.start(case.query)
    try:
        assert entered.wait(WAIT)
        run.cancel()
        assert ended(run).state == RunState.CANCELLED
        assert e.supervisor.wait_until(lambda state, acts: any(a.kind == "send" and a.lingering for a in acts), WAIT)
        (send,) = [a for a in e.supervisor.snapshot() if a.kind == "send"]
    finally:
        let_go.set()
    assert e.supervisor.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT)
    told = [r for r in caplog.records if "stopped waiting" in r.getMessage()]
    assert len(told) == 1 and send.name in told[0].getMessage()
    if ends == "raises":
        assert told[0].levelno == logging.WARNING and "ValueError" in told[0].getMessage()
    else:
        assert told[0].levelno == logging.DEBUG
    assert TEST_KEY not in caplog.text and "the service said" not in caplog.text
    assert e.close(WAIT) == ()


class _Announcing:
    """A lock that says when a thread has to wait for it."""

    def __init__(self, contended):
        self._lock = threading.Lock()
        self._contended = contended

    def acquire(self, blocking=True, timeout=-1):
        if self._lock.acquire(False):
            return True
        if not blocking:
            return False
        self._contended.set()
        return self._lock.acquire(True, timeout)

    def release(self):
        self._lock.release()

    def locked(self):
        return self._lock.locked()

    __enter__ = acquire

    def __exit__(self, *exc):
        self.release()


def _until(predicate, timeout=WAIT):
    """Wait, looking every millisecond, until ``predicate()`` holds: a
    barrier on a state no event announces."""
    pause = threading.Event()
    end = Clock().monotonic() + timeout
    while not predicate():
        if Clock().monotonic() > end:
            return False
        pause.wait(0.001)
    return True


def _stoppable():
    """A dispatcher with a callback whose thread is never started: stopping
    it (``close()``) runs its stop callbacks on the calling thread."""
    return EventDispatcher(RUN_ID, lambda event: None, start=False)


class _Counter:
    def __init__(self):
        self.calls = 0
        self.lock = threading.Lock()
        self.called = threading.Event()

    def __call__(self):
        with self.lock:
            self.calls += 1
        self.called.set()


@pytest.mark.parametrize("point", ["before", "at_the_stop", "inside_a_stop_callback", "after"])
def test_a_callback_registered_at_any_point_around_the_stop_is_called_exactly_once(point):
    d = _stoppable()
    fn = _Counter()
    if point == "before":
        d.when_stopped(fn)
    elif point == "at_the_stop":
        # Registered from another thread at the moment delivery is marked
        # stopped: after the stop callbacks were taken and before the flag
        # is set, when those are two steps.
        stopped = d._stopped
        registering = []
        contended = threading.Event()
        d._cond = threading.Condition(_Announcing(contended))

        class AtTheStop(threading.Event):
            def set(self):
                t = threading.Thread(target=d.when_stopped, args=(fn,))
                registering.append(t)
                t.start()
                # One decision: the registration waits for the stop. Go on
                # once it is waiting for the dispatcher's lock (or, were the
                # stop two steps, has already registered and returned).
                assert _until(lambda: contended.is_set() or not t.is_alive())
                stopped.set()

            def is_set(self):
                return stopped.is_set()

        d._stopped = AtTheStop()
    elif point == "inside_a_stop_callback":
        d.when_stopped(lambda: d.when_stopped(fn))
    d.close()
    if point == "after":
        assert d.stopped
        d.when_stopped(fn)
    if point == "at_the_stop":
        registering[0].join(WAIT)
    assert fn.called.wait(WAIT), "a callback registered around the stop was never called"
    assert fn.calls == 1


def test_callbacks_registered_from_many_threads_while_delivery_stops_are_each_called_once():
    d = EventDispatcher(RUN_ID, lambda event: None)
    counters = [_Counter() for _ in range(40)]
    barrier = threading.Barrier(len(counters) + 1)

    def register(fn):
        barrier.wait(WAIT)
        d.when_stopped(fn)

    threads = [threading.Thread(target=register, args=(fn,)) for fn in counters]
    for t in threads:
        t.start()
    barrier.wait(WAIT)
    d.close()
    for t in threads:
        t.join(WAIT)
    assert d.join(WAIT)
    assert all(fn.called.wait(WAIT) for fn in counters)
    assert [fn.calls for fn in counters] == [1] * len(counters)


# --------------------------------------------------------------------------
# Admission, close and the register
# --------------------------------------------------------------------------


def test_every_entry_point_is_refused_once_close_has_begun(make):
    case = county_case(THREE)
    e = make(case)
    parent = e.start(case.query).result(timeout=WAIT)
    plan = e.plan(case.query)
    gate = Gate()
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "10"})
    run = e.start(case.query)
    calls = {
        "start a query": lambda: e.start(case.query),
        "start a plan": lambda: e.start(plan),
        "retry": lambda: e.retry(parent),
        "plan": lambda: e.plan(case.query),
        "set_credential": lambda: e.set_credential(Credential("Z" * 32)),
    }
    try:
        assert gate.wait_entered(WAIT)
        assert e.close(0.05) and e.supervisor.state == "closing"
        for name, call in calls.items():
            with pytest.raises(RunStateError) as info:
                call()
            assert info.value.codes == ("run.bad_state",), name
    finally:
        gate.release()
    assert ended(run).state == RunState.CANCELLED
    assert e.close(WAIT) == () and e.supervisor.state == "closed"
    for name, call in calls.items():
        with pytest.raises(RunStateError) as info:
            call()
        assert info.value.codes == ("run.bad_state",), name
    assert e.redactor.count == 0 and e.supervisor.snapshot() == ()
    parent.close()


def test_admission_refuses_a_launch_or_preview_that_passed_the_first_check(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    assert e.close() == ()
    monkeypatch.setattr(ReferenceEngine, "_check_open", lambda self: None)
    monkeypatch.setattr(ReferenceEngine, "_snapshot_credential", lambda self: Credential(TEST_KEY))
    events = Events()
    for call in (lambda: e.start(case.query, on_event=events), lambda: e.plan(case.query, on_event=events)):
        with pytest.raises(RunStateError) as info:
            call()
        assert info.value.codes == ("run.bad_state",)
    assert events.events == [] and e.supervisor.snapshot() == ()


def test_close_from_inside_an_event_callback_returns_without_waiting_for_itself(make):
    case = county_case(THREE)
    e = make(case)
    out, done = [], threading.Event()

    def callback(event):
        if isinstance(event, RunFinished):
            out.append((e.close(WAIT * 3), threading.current_thread().name))
            done.set()

    run = e.start(case.query, on_event=callback)
    assert ended(run).state == RunState.COMPLETED and done.wait(WAIT)
    (left, me), = out
    assert left == () and me.startswith("cendat-events-")
    # The delivery thread was the caller's own activity: once it has ended,
    # the engine is closed.
    assert e.supervisor.wait_until(lambda state, acts: state == "closed" and not acts, WAIT)


def test_a_hundred_runs_started_and_closed_leave_nothing_registered_and_no_thread(key):
    case = county_case(THREE)
    before = {t.ident for t in threading.enumerate()}
    for i in range(100):
        e = ReferenceEngine(Scenario(case), key)
        run = e.start(case.query, on_event=lambda event: None)
        if i % 2:
            assert run.wait(WAIT)
        assert e.close(WAIT) == ()
        assert e.supervisor.snapshot() == () and e.supervisor.state == "closed"
        assert run.state.terminal
    left = [t.name for t in threading.enumerate() if t.ident not in before and t.name.startswith("cendat-") and t.is_alive()]
    assert left == []


def test_the_register_never_holds_more_sends_than_the_limit_lingering_ones_included(make):
    a, b, c = (county_case({s: ["001"]}, name=n) for s, n in (("10", "a"), ("44", "b"), ("01", "c")))
    ga, gb, gc = Gate("a"), Gate("b"), Gate("c")
    a.on("data", Stall(ga, ignore_cancel=True))
    b.on("data", Stall(gb, ignore_cancel=True))
    c.on("data", Stall(gc))
    e = make(a, b, c, settings=EngineSettings(max_in_flight=2))
    e.supervisor.peak_sends(reset=True)
    refused, real_ask = threading.Event(), e.supervisor.grants.ask

    def ask(requester, want, wake):
        waiter = real_ask(requester, want, wake)
        if waiter.state == "waiting":
            refused.set()  # a send of run c asked for a place and has to wait
        return waiter
    try:
        ra = e.start(a.query)
        assert ga.wait_entered(WAIT)
        ra.cancel()
        assert ended(ra).state == RunState.CANCELLED
        # The run's thread winds down; its send stays (the timer may idle a while).
        assert e.supervisor.wait_until(lambda state, acts: [x.kind for x in acts if x.kind != "timer"] == ["send"], WAIT)
        (lingering,) = [x for x in e.supervisor.snapshot() if x.kind == "send"]
        assert lingering.lingering and e.in_flight() == 1
        rb = e.start(b.query)
        assert gb.wait_entered(WAIT) and e.in_flight() == 2
        e.supervisor.grants.ask = ask
        rc = e.start(c.query)
        assert refused.wait(WAIT), "run c's send never waited for a place"
        assert not gc.entered, "a third send went out under a limit of two"
        assert e.in_flight() == 2 and e.supervisor.peak_sends() == 2
        ga.release()  # the lingering send returns: its place is free
        assert gc.wait_entered(WAIT)
        assert e.in_flight() == 2 and e.supervisor.peak_sends() == 2
        gb.release()
        gc.release()
        assert ended(rb).state == RunState.COMPLETED and ended(rc).state == RunState.COMPLETED
        assert e.supervisor.peak_sends() == 2
    finally:
        for g in (ga, gb, gc):
            g.release()
    assert e.close(WAIT) == () and e.in_flight() == 0


def test_a_send_whose_thread_cannot_start_fails_its_work_and_leaves_nothing(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    real = threading.Thread

    class NoSend(real):
        def start(self):
            if self.name.startswith("cendat-send-") and "-w" in self.name:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", NoSend)
    run = ended(e.start(case.query))
    monkeypatch.setattr(threading, "Thread", real)
    result = run.result()
    assert run.state == RunState.INCOMPLETE and not result.complete
    assert {f["kind"] for f in result.failures} >= {"exception"}
    assert e.supervisor.wait_until(lambda state, acts: not acts, WAIT) and e.close(WAIT) == ()


def test_a_transport_error_reaches_the_run_from_the_sends_own_thread(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    seen = []

    def broken(request, context):
        seen.append(threading.current_thread().name)
        raise ValueError("a transport that breaks")

    monkeypatch.setattr(e.transport, "send", broken)
    run = ended(e.start(case.query))
    assert run.state == RunState.FAILED and seen and seen[0].startswith("cendat-send-")
    assert e.close(WAIT) == ()


def test_the_cancel_helper_that_cannot_start_does_not_stop_close(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    assert gate.wait_entered(WAIT)
    real = threading.Thread

    class NoHelper(real):
        def start(self):
            if self.name == "cendat-cancel-callbacks":
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", NoHelper)
    try:
        # The flags are set; the run (and its dropped send) end without the
        # callbacks, whose helper could not start.
        assert e.close(WAIT) == ()
        assert ended(run).state == RunState.CANCELLED
    finally:
        monkeypatch.setattr(threading, "Thread", real)
        gate.release()


def test_a_send_is_not_admitted_once_close_has_begun_even_before_its_run_is_cancelled(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "01"})
    e = make(case)
    run = e.start(case.query)
    try:
        assert gate.wait_entered(WAIT)
        e.supervisor.begin_close()  # admission stops; no cancel flag is set yet
    finally:
        gate.release()
    # The next send is refused: the run ends as cancelled at that point.
    assert ended(run).state == RunState.CANCELLED and not run._core.cancel.cancelled
    assert e.close(WAIT) == ()


def test_a_launch_whose_bookkeeping_fails_leaves_nothing_registered(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)

    def broken(credential):
        raise RuntimeError("bookkeeping")

    monkeypatch.setattr(e, "_fingerprint", broken)
    with pytest.raises(RuntimeError):
        e.start(case.query, on_event=lambda event: None)
    assert e.supervisor.wait_until(lambda state, acts: not acts, WAIT) and e.redactor.count == 1
    assert e.close(WAIT) == ()


# --------------------------------------------------------------------------
# The parts on their own
# --------------------------------------------------------------------------


def test_the_supervisor_admits_while_open_and_refuses_once_closing():
    from cendat.engine.supervisor import KINDS, Supervisor, SupervisorClosing

    s = Supervisor(2)
    token = CancelToken()
    run, events = s.admit(("run", "cendat-run-x", token, None), ("events", "cendat-events-x", None, None), run_id="x")
    assert s.state == "open" and s.names() == ("cendat-run-x", "cendat-events-x") and s.count() == 2
    one = s.admit_send("cendat-send-x-1", run_id="x", cancel=token)
    two = s.admit_send("cendat-send-x-2", run_id="x", cancel=token)
    assert s.admit_send("cendat-send-x-3", run_id="x", cancel=token) is None  # the limit
    assert s.count("send") == 2 and s.peak_sends(reset=True) == 2 and s.send_limit == 2
    one.running()
    one.linger()
    assert one.lingering and "lingering" in repr(one) and one.state == "running" and one.thread is threading.current_thread()
    one.end()
    one.end()  # safe to repeat
    one.running()
    one.linger()  # neither changes an activity that has ended
    assert one.state == "ended" and one.ended
    assert one.ended and s.count("send") == 1 and s.peak_sends() == 2
    assert s.commit(run) is True
    assert s.begin_close() == (token,) and s.state == "closing"
    assert s.commit(run) is False
    with pytest.raises(RunStateError):
        s.admit(("preview", "cendat-plan-y", None, None))
    with pytest.raises(SupervisorClosing):
        s.admit_send("cendat-send-x-4", run_id="x", cancel=token)
    helper = s.register("helper", "cendat-cancel-callbacks")  # helpers of admitted work, in any state
    with pytest.raises(ValueError):
        s.register("thread", "a kind that does not exist")
    assert s.wait_empty(lambda: 0.0) == ("cendat-run-x", "cendat-events-x", "cendat-send-x-2", "cendat-cancel-callbacks")
    for a in (run, events, two, helper):
        a.end()
    assert s.state == "closed" and s.wait_empty(lambda: 0.0) == () and s.begin_close() == ()
    assert set(KINDS) == {"run", "events", "preview", "send", "timer", "helper", "fetch"}


def test_closing_an_empty_supervisor_is_closed_at_once_and_waiting_never_blocks_the_register():
    from cendat.engine.supervisor import Supervisor

    s = Supervisor(1)
    assert s.begin_close() == () and s.state == "closed"
    s2 = Supervisor(1)
    a = s2.register("timer", "cendat-timer")
    out, looked = [], threading.Event()

    def empty(state, acts):
        looked.set()
        return not acts

    ended_it = threading.Thread(target=lambda: out.append(s2.wait_until(empty, WAIT)))
    ended_it.start()
    # Once the waiter has looked (and is waiting, the lock released), the
    # register can still be changed, and the change wakes it.
    assert looked.wait(WAIT)
    a.end()
    ended_it.join(WAIT)
    assert out == [True]


def test_wait_empty_never_waits_for_the_callers_own_activity_or_a_preview_it_delivers_but_reports_the_preview():
    from cendat.engine.supervisor import Supervisor

    s = Supervisor(1)
    me = threading.current_thread()
    preview, events = s.admit(("preview", "cendat-plan-p", None, None), ("events", "cendat-events-p", None, me), run_id="p")
    other = s.register("helper", "cendat-cancel-callbacks")
    s.begin_close()
    assert s.wait_empty(lambda: 0.0, me) == ("cendat-plan-p", "cendat-cancel-callbacks")
    other.end()
    # Not waited for (a remaining time that never runs out returns at once),
    # still reported; the caller's own delivery is neither.
    assert s.wait_empty(lambda: WAIT * 100, me) == ("cendat-plan-p",)
    for x in (preview, events):
        x.end()
    assert s.state == "closed" and s.wait_empty(lambda: 0.0, me) == ()


def test_the_timer_wakes_a_wait_at_its_deadline_on_a_real_clock_and_on_cancel():
    from cendat.engine.inflight import send_one
    from cendat.engine.supervisor import Supervisor

    s = Supervisor(1)
    timers = s.timers(Clock())
    wake = threading.Event()
    timers.arm(Clock().monotonic() - 1.0, wake)  # already due
    assert wake.wait(WAIT)
    # The flag of a cancel is noticed by the send's owner though no callback
    # of the token runs.
    token, gate = CancelToken(), threading.Event()
    activity = s.admit_send("cendat-send-r-w1-1", run_id="r", cancel=token)

    def held():
        token.cancel_deferred()  # the flag only
        return gate.wait(WAIT)

    try:
        assert send_one(activity, held, cancel=token, timers=timers,
                        deadline=Clock().monotonic() + 3600.0) == ("cancelled", None)
        assert not gate.is_set()
    finally:
        gate.set()
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT) and not timers.running


def test_carry_returns_a_reply_an_error_or_gives_up():
    from cendat.engine.inflight import send_one
    from cendat.engine.supervisor import Supervisor

    s = Supervisor(4)
    clock = VirtualClock()
    timers = s.timers(clock)
    token = CancelToken()

    def send(name):
        return s.admit_send(name, run_id="r", cancel=token)

    assert send_one(send("a"), lambda: "reply", cancel=token, timers=timers, deadline=10.0) == ("reply", "reply")
    error = ValueError("broken")

    def broken():
        raise error

    assert send_one(send("b"), broken, cancel=token, timers=timers, deadline=10.0) == ("raised", error)
    gate, entered, released = threading.Event(), threading.Event(), []
    activity = send("c")

    def held():
        entered.set()  # on the wire; only now does the clock pass the deadline
        return gate.wait(WAIT)

    def past_the_deadline():
        assert entered.wait(WAIT)
        clock.advance(11.0)

    mover = threading.Thread(target=past_the_deadline)
    mover.start()
    assert send_one(activity, held, cancel=token, timers=timers, deadline=10.0,
                 release=lambda: released.append(1)) == ("deadline", None)
    mover.join(WAIT)
    assert activity.lingering and not activity.ended and released == []
    gate.set()
    assert s.wait_until(lambda state, acts: not any(a.kind == "send" for a in acts), WAIT) and released == [1]
    timers.close()
    assert s.wait_until(lambda state, acts: not acts, WAIT)


def test_a_transport_holds_a_send_until_released_its_deadline_or_a_cancel_it_honours():
    from cendat.engine.inflight import Wire, hold

    clock = VirtualClock()

    class Context:
        deadline = 5.0
        cancel = CancelToken()

    gate = Gate()
    gate.release()
    assert hold(gate, Context, clock, 0.0) == "released"
    late = Gate()
    clock.advance(6.0)
    assert hold(late, Context, clock, 0.0) == "deadline"
    dropped = Gate()
    Context.cancel.cancel()
    assert hold(dropped, Context, None, 0.0, drop_on_cancel=True) == "cancelled"
    wire = Wire()
    wire.enter()
    wire.reap()  # nothing to do: a send leaves the count when it returns
    assert wire.in_flight() == 1 and wire.peak(reset=True) == 1
    wire.exit()
    assert wire.in_flight() == 0


def test_the_dispatcher_exit_hook_runs_once_as_the_threads_last_act_or_at_once():
    got, exits = [], []
    d = EventDispatcher(RUN_ID, got.append)
    d.on_exit(lambda: exits.append(threading.current_thread().name))
    d.emit(Progress(run_id=RUN_ID, seq=1, at=0.0, done=1, total=1, estimated=False))
    d.close()
    assert d.join(WAIT) and exits == [f"cendat-events-{RUN_ID}"]
    later = []
    d.on_exit(lambda: later.append(1))  # already exited: at once
    assert later == [1]
    unstarted = EventDispatcher(RUN_ID, got.append, start=False, on_exit=lambda: exits.append("unstarted"))
    unstarted.shutdown()
    assert exits[-1] == "unstarted"
