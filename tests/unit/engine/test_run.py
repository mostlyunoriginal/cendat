"""The run handle and its state machine."""

import itertools
import threading

import pytest

from cendat.contracts import (
    CendatError,
    Issue,
    PhaseChanged,
    PlanReady,
    RunFinished,
    RunStarted,
    RunState,
    RunStateError,
    SelectionError,
)
from cendat.engine.clock import VirtualClock
from cendat.engine.run import RunControl, legal_transition

from .helpers import simple_plan

S = RunState
LEGAL = {
    (S.PENDING, S.RESOLVING),
    (S.PENDING, S.PLANNED),
    (S.RESOLVING, S.PLANNED),
    (S.PLANNED, S.EXECUTING),
    (S.EXECUTING, S.COMPLETED),
    (S.EXECUTING, S.INCOMPLETE),
    (S.PENDING, S.CANCELLED),
    (S.RESOLVING, S.CANCELLED),
    (S.PLANNED, S.CANCELLED),
    (S.EXECUTING, S.CANCELLED),
    (S.PENDING, S.FAILED),
    (S.RESOLVING, S.FAILED),
    (S.PLANNED, S.FAILED),
}


@pytest.mark.parametrize("current,new", list(itertools.product(RunState, RunState)), ids=lambda s: s.name)
def test_every_transition_is_legal_exactly_when_listed(current, new):
    assert legal_transition(current, new) == ((current, new) in LEGAL)


def control(events=None, **kw):
    return RunControl("r-00000000000000aa", object(), clock=VirtualClock(), on_event=events, retry=lambda result, **k: ("retry", result, k), **kw)


def drive_to(c, state, plan=None):
    """Move a fresh control to ``state`` along legal transitions."""
    plan = plan or simple_plan()
    if state == S.PENDING:
        return
    if state == S.RESOLVING:
        c.advance(S.RESOLVING)
        return
    c.advance(S.RESOLVING)
    c.planned(plan)
    if state == S.PLANNED:
        return
    c.advance(S.EXECUTING)
    if state == S.EXECUTING:
        return
    if state == S.FAILED:
        raise AssertionError("not reachable from EXECUTING")
    c.finish(state, result="R")


def error():
    return SelectionError(Issue(code="selection.unknown_product", message="no such product"))


@pytest.mark.parametrize("current", [S.PENDING, S.RESOLVING, S.PLANNED, S.EXECUTING, S.COMPLETED, S.INCOMPLETE, S.CANCELLED], ids=lambda s: s.name)
@pytest.mark.parametrize("new", list(RunState), ids=lambda s: s.name)
def test_the_control_enforces_the_table(current, new):
    c = control()
    drive_to(c, current)
    legal = (current, new) in LEGAL
    try:
        if new == S.PLANNED:
            c.planned(simple_plan())
        elif new == S.FAILED:
            c.finish(new, error=error())
        elif new.terminal:
            c.finish(new, result="R")
        else:
            c.advance(new)
    except RunStateError as exc:
        assert not legal, f"{current.name} -> {new.name} should be legal"
        assert exc.codes == ("run.bad_state",)
        assert c.state == current
    else:
        assert legal, f"{current.name} -> {new.name} should be refused"
        assert c.state == new


def test_a_failed_run_is_refused_by_the_table_from_executing_and_from_failed():
    c = control()
    drive_to(c, S.EXECUTING)
    with pytest.raises(RunStateError):
        c.finish(S.FAILED, error=error())
    c2 = control()
    c2.finish(S.FAILED, error=error())
    with pytest.raises(RunStateError):
        c2.finish(S.FAILED, error=error())


def test_terminal_exactly_once():
    c = control()
    drive_to(c, S.EXECUTING)
    c.finish(S.COMPLETED, result="R")
    for state in (S.COMPLETED, S.INCOMPLETE, S.CANCELLED):
        with pytest.raises(RunStateError):
            c.finish(state, result="R")
    assert c.run.result() == "R"


def test_finish_checks_its_arguments():
    c = control()
    with pytest.raises(RunStateError):
        c.finish(S.EXECUTING, result="R")
    with pytest.raises(ValueError):
        c.finish(S.FAILED, result="R", error=error())
    with pytest.raises(ValueError):
        c.finish(S.FAILED)
    with pytest.raises(ValueError):
        c.finish(S.CANCELLED)
    with pytest.raises(RunStateError):
        c.advance(S.PLANNED)
    with pytest.raises(RunStateError):
        c.advance(S.COMPLETED)
    with pytest.raises(TypeError):
        c.planned("not a plan")
    with pytest.raises(ValueError):
        c.phase("lunch")


def test_handle_reads_state_plan_and_result():
    c = control()
    run = c.run
    assert run.state == S.PENDING and run.id == "r-00000000000000aa" and "PENDING" in repr(run)
    assert run.parent_run_id is None and run.query is not None
    assert not run.wait(0)
    with pytest.raises(TimeoutError):
        run.plan(timeout=0)
    with pytest.raises(TimeoutError):
        run.result(timeout=0)
    plan = simple_plan()
    c.advance(S.RESOLVING)
    c.planned(plan)
    assert run.plan(timeout=0) is plan
    c.advance(S.EXECUTING)
    c.finish(S.INCOMPLETE, result="partial")
    assert run.wait(0) and run.result(timeout=0) == "partial" and run.plan() is plan
    assert run.retry(which="x") == ("retry", "partial", {"which": "x"})


def test_a_failed_run_raises_its_error_and_has_no_plan():
    c = control()
    c.advance(S.RESOLVING)
    err = error()
    c.finish(S.FAILED, error=err)
    with pytest.raises(SelectionError) as info:
        c.run.result()
    # A fresh exception for each caller, equal to the one that refused the run.
    assert info.value is not err and info.value.issues == err.issues
    with pytest.raises(RunStateError):
        c.run.plan()


def test_cancel_sets_the_token_and_is_safe_to_repeat_and_after_the_end():
    c = control()
    c.run.cancel()
    c.run.cancel()
    assert c.cancelled and c.cancel_token.cancelled
    c.finish(S.CANCELLED, result="so far")
    c.run.cancel()
    assert c.run.result() == "so far"


def test_events_of_a_run_start_with_run_started_and_end_with_run_finished():
    got = []
    c = control(got.append)
    c.begin("sha256:abc")
    c.advance(S.RESOLVING)
    c.phase("resolving")
    c.planned(simple_plan())
    c.advance(S.EXECUTING)
    c.finish(S.COMPLETED, result="R")
    assert c.dispatcher.join(5)
    assert [type(e) for e in got] == [RunStarted, PhaseChanged, PlanReady, RunFinished]
    assert got[-1].state == S.COMPLETED and got[-1].complete is True
    assert got[2].work == 1 and got[2].requests_exact == 1


def test_run_finished_for_a_failed_run_carries_its_issues():
    got = []
    c = control(got.append)
    c.finish(S.FAILED, error=error())
    assert c.dispatcher.join(5)
    assert got[-1].issues[0].code == "selection.unknown_product" and got[-1].complete is False


def test_waiters_on_many_threads_all_wake_once_the_run_ends():
    c = control()
    woke = []
    lock = threading.Lock()

    def waiter():
        ok = c.run.wait(5)
        with lock:
            woke.append(ok)

    threads = [threading.Thread(target=waiter) for _ in range(8)]
    for t in threads:
        t.start()
    c.advance(S.RESOLVING)
    c.finish(S.CANCELLED, result="R")
    for t in threads:
        t.join(5)
    assert woke == [True] * 8


def test_concurrent_finishers_reach_exactly_one_terminal_state():
    for _ in range(20):
        c = control()
        drive_to(c, S.EXECUTING)
        outcomes = []
        barrier = threading.Barrier(4)

        def finisher(state):
            barrier.wait()
            try:
                c.finish(state, result=state.name)
                outcomes.append(state)
            except RunStateError:
                pass

        threads = [threading.Thread(target=finisher, args=(s,)) for s in (S.COMPLETED, S.INCOMPLETE, S.CANCELLED, S.COMPLETED)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert len(outcomes) == 1 and c.state == outcomes[0]


def test_an_engine_internal_error_is_a_cendat_error():
    e = CendatError(Issue(code="engine.internal", message="x"))
    c = control()
    c.finish(S.FAILED, error=e)
    with pytest.raises(CendatError):
        c.run.result()


# --------------------------------------------------------------------------
# Publication, outcome and errors
# --------------------------------------------------------------------------


class _Coverage:
    def __init__(self, summary):
        self._summary = summary

    def summary(self):
        return self._summary


class FakeResult:
    """A result that says whether it is complete, with a coverage summary."""

    def __init__(self, complete, summary=None):
        self.complete = complete
        self.coverage = _Coverage(summary)


def _summary(complete):
    from cendat.contracts import CoverageSummary

    fields = {f: 0 for f in CoverageSummary.__dataclass_fields__}
    fields["complete"] = complete
    return CoverageSummary(**fields)


def test_a_cancel_with_nothing_left_unsettled_ends_completed_and_run_finished_agrees():
    got = []
    c = control(got.append)
    drive_to(c, S.EXECUTING)
    result = FakeResult(True, _summary(True))
    assert c.finish(S.CANCELLED, result=result) == S.COMPLETED
    assert c.state == S.COMPLETED and c.run.result() is result
    assert c.dispatcher.join(5)
    assert got[-1].state == S.COMPLETED and got[-1].complete is True and got[-1].summary == _summary(True)


@pytest.mark.parametrize("asked", [S.COMPLETED, S.INCOMPLETE, S.CANCELLED], ids=lambda s: s.name)
def test_an_incomplete_result_is_never_completed_and_run_finished_says_so(asked):
    got = []
    c = control(got.append)
    drive_to(c, S.EXECUTING)
    reached = c.finish(asked, result=FakeResult(False, _summary(False)))
    assert reached == (S.CANCELLED if asked == S.CANCELLED else S.INCOMPLETE)
    assert c.dispatcher.join(5)
    assert got[-1].complete is False and got[-1].summary == _summary(False) and got[-1].state == reached


def test_run_finished_that_cannot_be_built_is_an_error_and_never_replaced():
    """A RunFinished that cannot be built is never replaced by a smaller one
    that could contradict the result: finish() raises and nothing changes;
    the engine then ends the run with abort(), FAILED."""
    got = []
    c = control(got.append)
    drive_to(c, S.EXECUTING)
    with pytest.raises(ValueError):
        c.finish(S.INCOMPLETE, result=FakeResult(False, "not a summary"))
    assert c.state == S.EXECUTING and not any(isinstance(e, RunFinished) for e in got)
    assert c.abort(CendatError(Issue(code="engine.internal", message="An internal error stopped the run.")))
    assert c.state == S.FAILED and c.dispatcher.join(5)
    assert isinstance(got[-1], RunFinished) and got[-1].state == S.FAILED and got[-1].complete is False


def test_a_dispatcher_that_cannot_take_run_finished_is_stopped_and_the_run_still_ends():
    got = []
    c = control(got.append)
    drive_to(c, S.EXECUTING)

    def broken(event):
        raise RuntimeError("queue broken")

    c.dispatcher.emit = broken
    c.finish(S.INCOMPLETE, result="R")
    assert c.run.wait(0) and c.state == S.INCOMPLETE
    assert c.dispatcher.join(5) and c.dispatcher.stopped and c.dispatcher.stop_reason == "error"


def _until(predicate, timeout=10.0):
    """Wait, looking every millisecond, until ``predicate()`` holds: a
    barrier on a state no event announces."""
    pause = threading.Event()
    for _ in range(int(timeout * 1000)):
        if predicate():
            return True
        pause.wait(0.001)
    return predicate()


class _AnnouncingRLock:
    """A reentrant lock that says when another thread has to wait for it."""

    def __init__(self):
        self._lock = threading.RLock()
        self.contended = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if self._lock.acquire(False):
            return True
        if not blocking:
            return False
        self.contended.set()
        return self._lock.acquire(True, timeout)

    def release(self):
        self._lock.release()

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *exc):
        self.release()


class HeldEmit:
    """Wraps a dispatcher's emit so that queuing one event class waits at a
    gate: a test can act while that event is being published."""

    def __init__(self, dispatcher, cls):
        self.real = dispatcher.emit
        self.cls = cls
        self.entered = threading.Event()
        self.go = threading.Event()
        dispatcher.emit = self

    def __call__(self, event):
        if isinstance(event, self.cls):
            self.entered.set()
            assert self.go.wait(10)
        self.real(event)


def test_waiters_wake_only_once_run_finished_is_queued():
    c = control(lambda e: None)
    drive_to(c, S.EXECUTING)
    held = HeldEmit(c.dispatcher, RunFinished)
    woke = threading.Event()
    waiter = threading.Thread(target=lambda: c.run.wait(10) and woke.set())
    finisher = threading.Thread(target=lambda: c.finish(S.INCOMPLETE, result="R"))
    waiter.start()
    # The waiter is waiting on the run's condition before the run finishes.
    # (``_waiters`` is CPython's own list of a Condition's waiters; another
    # interpreter would need the waiter to announce itself.)
    assert _until(lambda: len(c._core.cond._waiters) == 1)
    finisher.start()
    assert held.entered.wait(5)
    # The state and its event are one step: while RunFinished is being
    # queued, the run's condition is still held, so no waiter can wake.
    assert not c._core.cond.acquire(blocking=False)
    assert not woke.is_set()
    held.go.set()
    finisher.join(5)
    waiter.join(5)
    assert woke.is_set() and c.dispatcher.join(5)


def test_concurrent_control_calls_never_lose_a_required_event():
    got = []
    c = control(got.append)
    c.advance(S.RESOLVING)
    held = HeldEmit(c.dispatcher, PlanReady)
    publish = c._core.publish = _AnnouncingRLock()
    outcome = []
    planner = threading.Thread(target=lambda: c.planned(simple_plan()))
    canceller = threading.Thread(target=lambda: outcome.append(c.finish(S.CANCELLED, result="R")))
    planner.start()
    assert held.entered.wait(5)
    canceller.start()  # waits for the plan's publication to end
    assert publish.contended.wait(5), "the cancel did not wait for the plan's publication"
    assert canceller.is_alive() and outcome == []
    held.go.set()
    planner.join(5)
    canceller.join(5)
    assert c.dispatcher.join(5) and outcome == [S.CANCELLED]
    assert [type(e).__name__ for e in got] == ["PlanReady", "RunFinished"]
    for _ in range(30):  # and freely interleaved, never a lost or late event
        got = []
        c = control(got.append)
        c.advance(S.RESOLVING)
        barrier = threading.Barrier(2)

        def plan_it():
            barrier.wait()
            try:
                c.planned(simple_plan())
            except RunStateError:
                pass

        def cancel_it():
            barrier.wait()
            c.finish(S.CANCELLED, result="R")

        threads = [threading.Thread(target=plan_it), threading.Thread(target=cancel_it)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert c.dispatcher.join(5)
        kinds = [type(e).__name__ for e in got]
        assert kinds[-1] == "RunFinished" and kinds.count("RunFinished") == 1
        assert (c._core.plan is not None) == ("PlanReady" in kinds)


def test_each_caller_gets_a_fresh_exception_and_tracebacks_do_not_grow():
    from cendat.contracts import MetadataUnavailableError

    c = control()
    c.advance(S.RESOLVING)
    err = MetadataUnavailableError(Issue(code="metadata.unavailable", message="down", retryable=True), partial={"x": 1})
    c.finish(S.FAILED, error=err)
    seen = []
    for _ in range(3):
        try:
            c.run.result()
        except MetadataUnavailableError as exc:
            depth = 0
            tb = exc.__traceback__
            while tb is not None:
                depth += 1
                tb = tb.tb_next
            seen.append((exc, depth))
    assert len({id(e) for e, _ in seen}) == 3 and len({d for _, d in seen}) == 1
    first = seen[0][0]
    assert first.retryable and first.partial == {"x": 1} and first.issues == err.issues
    assert first.__context__ is None and first.__cause__ is None


def test_a_failed_runs_issues_are_redacted_in_the_error_and_in_run_finished():
    from cendat.engine import Credential

    key = "AbCdEf0123456789AbCdEf0123456789"
    got = []
    c = RunControl("r-00000000000000ab", object(), clock=VirtualClock(), on_event=got.append, retry=lambda r, **k: None,
                   redact=Credential(key).redact)
    c.finish(S.FAILED, error=CendatError(Issue(code="engine.internal", message=f"saw {key}", value=key)))
    with pytest.raises(CendatError) as info:
        c.run.result()
    assert key not in str(info.value) and key not in (info.value.issues[0].value or "")
    assert c.dispatcher.join(5)
    assert key not in got[-1].issues[0].message


@pytest.mark.parametrize("current", [S.PENDING, S.RESOLVING, S.PLANNED, S.EXECUTING], ids=lambda s: s.name)
def test_abort_always_reaches_a_terminal_state_with_run_finished(current):
    got = []
    c = control(got.append)
    drive_to(c, current)
    err = CendatError(Issue(code="engine.internal", message="stopped"))
    assert c.abort(err) is True
    expected = S.FAILED
    assert c.state == expected and c.run.wait(0)
    with pytest.raises(CendatError) as info:
        c.run.result()
    assert info.value.codes == ("engine.internal",)
    assert c.abort(err) is False
    assert c.dispatcher.join(5)
    assert isinstance(got[-1], RunFinished) and got[-1].state == expected and got[-1].complete is False


def test_abort_survives_a_dispatcher_that_cannot_queue():
    c = control(lambda e: None)
    drive_to(c, S.EXECUTING)

    def broken(event):
        raise RuntimeError("queue broken")

    c.dispatcher.emit = broken
    assert c.abort(CendatError(Issue(code="engine.internal", message="x")))
    assert c.state == S.FAILED and c.dispatcher.join(5) and c.dispatcher.stopped


def test_events_can_start_later_and_a_never_started_dispatcher_does_not_block():
    got = []
    c = RunControl("r-00000000000000ac", object(), clock=VirtualClock(), on_event=got.append, retry=lambda r, **k: None,
                   start_events=False)
    c.begin("sha256:abc")
    assert c.dispatcher.join(0) and got == []
    c.start_events()
    c.start_events()
    c.finish(S.CANCELLED, result="R")
    assert c.dispatcher.join(5) and [type(e).__name__ for e in got] == ["RunStarted", "RunFinished"]
