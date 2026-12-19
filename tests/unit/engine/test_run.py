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
from cendat.engine import RunControl, VirtualClock, legal_transition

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
    assert info.value is err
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
