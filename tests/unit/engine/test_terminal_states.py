"""Which terminal states carry a result: a run with no result is FAILED,
and FAILED is the only terminal state from which ``result()`` raises."""

import dataclasses

import pytest

from cendat.contracts import (
    CendatError,
    Issue,
    RunFinished,
    RunStarted,
    RunState,
    event_problems,
)
from cendat.engine.clock import VirtualClock
from cendat.engine.run import RunControl

from .helpers import simple_plan

S = RunState
RUN = "r-00000000000000ad"
NOT_TERMINAL = [S.PENDING, S.RESOLVING, S.PLANNED, S.EXECUTING]


def control(events):
    return RunControl(RUN, object(), clock=VirtualClock(), on_event=events.append, retry=lambda r, **k: None)


def drive_to(c, state):
    c.begin("sha256:00")
    if state == S.PENDING:
        return
    c.advance(S.RESOLVING)
    c.phase("resolving")
    if state == S.RESOLVING:
        return
    c.phase("planning")
    c.planned(simple_plan())
    if state == S.PLANNED:
        return
    c.advance(S.EXECUTING)
    c.phase("executing")


def internal(message="stopped"):
    return CendatError(Issue(code="engine.internal", message=message))


@pytest.mark.parametrize("current", NOT_TERMINAL, ids=lambda s: s.name)
def test_abort_from_any_state_that_is_not_terminal_ends_failed_without_a_result(current):
    got = []
    c = control(got)
    drive_to(c, current)
    assert c.abort(internal()) is True
    assert c.state == S.FAILED and c.run.state == S.FAILED and c.run.wait(0)
    with pytest.raises(CendatError) as info:
        c.run.result()
    assert info.value.codes == ("engine.internal",)
    assert c.dispatcher.join(5)
    final = got[-1]
    assert isinstance(final, RunFinished) and final.state == S.FAILED and final.complete is False
    assert [i.code for i in final.issues] == ["engine.internal"]
    assert event_problems(got, "run_query") == []


def test_abort_of_an_error_without_issues_still_fails_with_an_issue():
    got = []
    c = control(got)
    drive_to(c, S.EXECUTING)
    err = internal()
    err.issues = ()  # an engine's own error that lost its issues
    assert c.abort(err)
    assert c.state == S.FAILED and c.dispatcher.join(5)
    assert [i.code for i in got[-1].issues] == ["engine.internal"]
    with pytest.raises(CendatError) as info:
        c.run.result()
    assert info.value.codes == ("engine.internal",)


@pytest.mark.parametrize("state", [S.COMPLETED, S.INCOMPLETE, S.CANCELLED], ids=lambda s: s.name)
def test_every_other_terminal_state_carries_a_result_and_no_issues(state):
    got = []
    c = control(got)
    drive_to(c, S.EXECUTING)
    reached = c.finish(state, result="R")
    assert reached == state and c.run.result() == "R"
    assert c.dispatcher.join(5)
    final = got[-1]
    assert final.issues == () and final.complete is (state == S.COMPLETED)
    assert event_problems(got, "run_query") == []


def _finished(state, complete, issues=()):
    """A RunFinished built past its own field checks, as a faulty engine
    could deliver one, so that the stream checker is tested on its own."""
    good = RunFinished(run_id=RUN, seq=2, at=0.0, state=S.CANCELLED, complete=False)
    event = dataclasses.replace(good)
    object.__setattr__(event, "state", state)
    object.__setattr__(event, "complete", complete)
    object.__setattr__(event, "issues", issues)
    return event


ISSUE = Issue(code="engine.internal", message="stopped")


@pytest.mark.parametrize(
    "state,complete,issues,problem",
    [
        (S.FAILED, False, (), "a FAILED run without its error's issues"),
        (S.FAILED, True, (ISSUE,), "a FAILED run that is complete"),
        (S.INCOMPLETE, False, (ISSUE,), "a run INCOMPLETE that carries a failure's issues"),
        (S.CANCELLED, False, (ISSUE,), "a run CANCELLED that carries a failure's issues"),
        (S.COMPLETED, False, (), "a run COMPLETED with complete False"),
        (S.CANCELLED, True, (), "a run CANCELLED with complete True"),
        (S.INCOMPLETE, True, (), "a run INCOMPLETE with complete True"),
    ],
    ids=lambda v: v.name if isinstance(v, RunState) else None,
)
def test_the_event_checker_enforces_how_a_run_ends(state, complete, issues, problem):
    started = RunStarted(run_id=RUN, seq=1, at=0.0, query_digest="sha256:00")
    problems = event_problems([started, _finished(state, complete, issues)], "run")
    assert any(problem in p for p in problems), problems
    # The same rule refuses to make such an event at all.
    with pytest.raises(ValueError, match=problem):
        RunFinished(run_id=RUN, seq=2, at=0.0, state=state, complete=complete, issues=issues)


@pytest.mark.parametrize(
    "state,complete,issues",
    [(S.FAILED, False, (ISSUE,)), (S.COMPLETED, True, ()), (S.INCOMPLETE, False, ()), (S.CANCELLED, False, ())],
    ids=lambda v: v.name if isinstance(v, RunState) else None,
)
def test_the_event_checker_accepts_every_way_a_run_may_end(state, complete, issues):
    started = RunStarted(run_id=RUN, seq=1, at=0.0, query_digest="sha256:00")
    finished = RunFinished(run_id=RUN, seq=2, at=0.0, state=state, complete=complete, issues=issues)
    assert event_problems([started, finished], "run") == []
