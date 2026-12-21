"""What a run publishes and how it ends.

* The query is checked again, at publication, for a key the engine holds
  then: a key set during a run to a value its query uses ends the run
  ``FAILED`` with ``query.contains_key``, nothing published or kept.
* One terminal decision: the state, ``RunFinished`` and the result agree on
  every path (a complete result ends ``COMPLETED`` even when a cancel
  arrived); a terminal event that cannot be built is an internal error,
  never replaced by one that contradicts the result.
* ``Progress`` counts the bytes of every reply the run receives, whatever
  its kind and outcome, and so does each attempt's record.
* A defect in the send path while a preview resolves is the library's own
  error, and no message names a private class.

Order is fixed with gates and events, never with sleeps; every wait has a
timeout, so a wrong order fails instead of hanging.
"""

from __future__ import annotations

import logging
import threading

import pytest

from cendat.contracts import (
    Budgets,
    CendatError,
    Progress,
    QueryError,
    RunFinished,
    RunSettings,
    RunStarted,
    RunState,
    event_problems,
)
from cendat.engine import Credential
from cendat.engine import execute as execute_module
from cendat.engine import run as run_module
from cendat.engine.clock import VirtualClock
from cendat.engine.run import RunControl
from cendat.testing import (
    TEST_KEY,
    FakeCensusAPI,
    FakeTransport,
    Fault,
    Gate,
    InternalError,
    ReferenceEngine,
    Retryable,
    Scenario,
    Stall,
    Wire,
    World,
    county_case,
)
from cendat.testing.world import case_query

WAIT = 10.0
#: A variable name that is also a well-formed key (32 letters and digits).
NAME_KEY = "ZQXJ7KV2WM9PLR4TYB8NCD3HFG6SA5EU"
THREE = {"01": ["001"], "10": ["001"], "44": ["001"]}


class Events:
    """A callback that records events, and says when RunFinished arrived."""

    def __init__(self):
        self.events = []
        self.finished = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, event):
        with self._lock:
            self.events.append(event)
        if isinstance(event, RunFinished):
            self.finished.set()

    def wait(self):
        assert self.finished.wait(WAIT), "RunFinished was not delivered"
        return list(self.events)


@pytest.fixture
def make(key):
    engines = []

    def build(*cases, **kw):
        credential = kw.pop("credential", key)
        e = ReferenceEngine(Scenario(*cases), credential, **kw)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


class PhaseBarrier:
    """Holds the run thread of the first run, once armed, that announces
    ``phase``, until :meth:`release`: the test acts while the run is there.
    The run thread waits with a timeout, so a test that never releases it
    fails instead of hanging."""

    def __init__(self, monkeypatch, phase):
        self.phase = phase
        self.armed = False
        self.entered = threading.Event()
        self.go = threading.Event()
        self.timed_out = False
        real = RunControl.phase
        barrier = self

        def phase_(control, name):
            real(control, name)
            if barrier.armed and name == barrier.phase and not barrier.entered.is_set():
                barrier.entered.set()
                if not barrier.go.wait(WAIT):
                    barrier.timed_out = True

        monkeypatch.setattr(RunControl, "phase", phase_)

    def wait_entered(self):
        assert self.entered.wait(WAIT), f"no run reached the {self.phase!r} phase"

    def release(self):
        self.go.set()


def _results(monkeypatch):
    """Every result the engine builds, so a test can see none was kept."""
    built = []
    real = execute_module.StoredResult

    def capture(*args, **kw):
        result = real(*args, **kw)
        built.append(result)
        return result

    monkeypatch.setattr(execute_module, "StoredResult", capture)
    return built


def _no_rows_published(got, *, planned=True):
    """The last Progress (when the run reached its plan) says no rows: the
    run published none."""
    progress = [e for e in got if isinstance(e, Progress)]
    if planned:
        assert progress, "a run past its plan delivered no Progress"
    if progress:
        last = progress[-1]
        assert last.rows == 0 and last.done == last.total and not last.estimated
    assert isinstance(got[-1], RunFinished)


def _no_value(text, value=NAME_KEY):
    return value.lower() not in str(text).lower()


def _published_nothing(run, events, built, caplog, *, planned=True):
    """The run ended FAILED with query.contains_key, nothing published, no
    rows kept, and the value repeated nowhere."""
    assert run.state == RunState.FAILED
    with pytest.raises(QueryError) as info:
        run.result(timeout=WAIT)
    assert info.value.codes == ("query.contains_key",)
    assert _no_value(info.value) and _no_value(info.value.issues)
    got = events.wait()
    assert event_problems(got, "run", result=None) == []
    last = got[-1]
    assert last.state == RunState.FAILED and [i.code for i in last.issues] == ["query.contains_key"]
    assert all(_no_value(repr(e)) for e in got)
    _no_rows_published(got, planned=planned)
    assert built, "the run built a result before it was refused"
    assert all(r.closed and r.retained_bytes == 0 for r in built)
    assert all(_no_value(r.getMessage()) for r in caplog.records)


# --------------------------------------------------------------------------
# 1. The query is checked again for a held key when its result is published
# --------------------------------------------------------------------------


def _name_case():
    return county_case(THREE, variables=(NAME_KEY,))


def test_a_key_set_during_a_run_to_a_name_its_query_uses_publishes_nothing(make, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="cendat")
    case = _name_case()
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "44"})
    e = make(case)
    built = _results(monkeypatch)
    events = Events()
    run = e.start(case.query, on_event=events)
    assert gate.wait_entered(WAIT)
    e.set_credential(Credential(NAME_KEY))
    gate.release()
    assert run.wait(WAIT)
    _published_nothing(run, events, built, caplog)


def test_a_key_set_during_a_retry_to_a_name_its_query_uses_publishes_nothing(make, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="cendat")
    case = _name_case()
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    parent = e.start(case.query).result(timeout=WAIT)
    assert not parent.complete
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "44"})
    built = _results(monkeypatch)
    events = Events()
    run = e.retry(parent, on_event=events)
    assert gate.wait_entered(WAIT)
    e.set_credential(Credential(NAME_KEY))
    gate.release()
    assert run.wait(WAIT)
    _published_nothing(run, events, built, caplog)
    # The parent is untouched: it was published before the key was held.
    assert parent[0].n_rows == 2 and not parent.closed
    parent.close()


def test_a_key_set_while_a_run_is_cancelled_before_its_plan_publishes_nothing(make, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG, logger="cendat")
    case = _name_case()
    gate = Gate()
    case.on("metadata", Stall(gate))
    e = make(case)
    built = _results(monkeypatch)
    events = Events()
    run = e.start(case.query, on_event=events)
    assert gate.wait_entered(WAIT)
    e.set_credential(Credential(NAME_KEY))
    run.cancel()
    gate.release()
    assert run.wait(WAIT)
    _published_nothing(run, events, built, caplog, planned=False)


def test_a_key_set_during_a_run_that_occurs_nowhere_in_its_query_changes_nothing(make):
    case = _name_case()
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "44"})
    e = make(case)
    events = Events()
    run = e.start(case.query, on_event=events)
    assert gate.wait_entered(WAIT)
    e.set_credential(Credential("0123456789abcdefABCDEF0123456789"))
    gate.release()
    assert run.wait(WAIT)
    result = run.result(timeout=WAIT)
    assert run.state == RunState.COMPLETED and result[0].n_rows == 3
    assert result[0].columns[0].name == NAME_KEY
    got = events.wait()
    assert event_problems(got, "run_query", result=result) == []
    result.close()


def test_a_check_at_publication_that_fails_is_an_internal_error(make, monkeypatch):
    from cendat.engine import driver as driver_module

    case = county_case(THREE)
    e = make(case)

    def broken(self):
        raise RuntimeError("cannot check")

    monkeypatch.setattr(driver_module._Driver, "_query_holds_key", broken)
    built = _results(monkeypatch)
    events = Events()
    run = e.start(case.query, on_event=events)
    assert run.wait(WAIT)
    got = events.wait()
    assert run.state == RunState.FAILED and [i.code for i in got[-1].issues] == ["engine.internal"]
    assert event_problems(got, "run_query", result=None) == []
    _no_rows_published(got)
    assert built and all(r.closed for r in built)


# --------------------------------------------------------------------------
# 2. One terminal decision: the state follows the result
# --------------------------------------------------------------------------


@pytest.mark.parametrize("rows", [3, 200])
def test_a_retry_of_a_complete_result_cancelled_before_its_plan_completes(make, monkeypatch, rows):
    states = THREE if rows == 3 else {"10": [f"{i:03d}" for i in range(1, 201)]}
    case = county_case(states)
    e = make(case)
    parent = e.start(case.query).result(timeout=WAIT)
    assert parent.complete and parent[0].n_rows == rows
    barrier = PhaseBarrier(monkeypatch, "resolving")
    barrier.armed = True
    events = Events()
    run = e.retry(parent, on_event=events)
    barrier.wait_entered()
    run.cancel()
    barrier.release()
    assert run.wait(WAIT) and not barrier.timed_out
    result = run.result(timeout=WAIT)
    got = events.wait()
    assert result.complete and result[0].n_rows == rows
    assert run.state == RunState.COMPLETED
    last = got[-1]
    assert (last.state, last.complete, last.summary) == (RunState.COMPLETED, True, result.coverage.summary())
    assert event_problems(got, "retry", result=result) == []
    result.close()
    parent.close()


def test_a_cancelled_retry_of_an_incomplete_result_ends_cancelled(make, monkeypatch):
    case = county_case(THREE)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    parent = e.start(case.query).result(timeout=WAIT)
    assert not parent.complete
    barrier = PhaseBarrier(monkeypatch, "resolving")
    barrier.armed = True
    events = Events()
    run = e.retry(parent, on_event=events)
    barrier.wait_entered()
    run.cancel()
    barrier.release()
    assert run.wait(WAIT) and not barrier.timed_out
    result = run.result(timeout=WAIT)
    got = events.wait()
    assert run.state == RunState.CANCELLED and not result.complete and result[0].n_rows == 2
    last = got[-1]
    assert (last.state, last.complete, last.summary) == (RunState.CANCELLED, False, result.coverage.summary())
    assert event_problems(got, "retry", result=result) == []
    result.close()
    parent.close()


@pytest.mark.parametrize("complete", [True, False])
def test_a_cancel_after_the_last_work_but_before_publication(make, monkeypatch, complete):
    case = county_case(THREE)
    if not complete:
        case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    barrier = PhaseBarrier(monkeypatch, "finishing")
    barrier.armed = True
    events = Events()
    run = e.start(case.query, on_event=events)
    barrier.wait_entered()
    run.cancel()
    barrier.release()
    assert run.wait(WAIT) and not barrier.timed_out
    result = run.result(timeout=WAIT)
    got = events.wait()
    # Nothing was left to cancel: the result decides.
    assert result.complete is complete
    assert run.state == (RunState.COMPLETED if complete else RunState.INCOMPLETE)
    assert got[-1].state == run.state and got[-1].complete is complete
    assert event_problems(got, "run_query", result=result) == []
    result.close()


def test_a_terminal_event_that_cannot_be_built_fails_the_run(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    # The full RunFinished refuses a summary that is not a coverage summary.
    monkeypatch.setattr(run_module, "_summary_of", lambda result, fallback: "not a summary")
    built = _results(monkeypatch)
    events = Events()
    run = e.start(case.query, on_event=events)
    assert run.wait(WAIT)
    got = events.wait()
    assert run.state == RunState.FAILED
    with pytest.raises(CendatError) as info:
        run.result()
    assert info.value.codes == ("engine.internal",)
    last = got[-1]
    assert last.state == RunState.FAILED and not last.complete and [i.code for i in last.issues] == ["engine.internal"]
    assert event_problems(got, "run_query", result=None) == []
    _no_rows_published(got)
    assert built and all(r.closed for r in built)


def test_event_problems_reports_a_terminal_event_that_disagrees_with_the_result(make):
    case = county_case(THREE)
    e = make(case)
    events = Events()
    run = e.start(case.query, on_event=events)
    result = run.result(timeout=WAIT)
    got = events.wait()
    assert result.complete and event_problems(got, "run_query", result=result) == []
    started = got[0]
    assert isinstance(started, RunStarted)

    def finished(state, complete, summary):
        return RunFinished(run_id=started.run_id, seq=2, at=started.at, state=state, complete=complete, summary=summary)

    summary = result.coverage.summary()
    # The contradiction the review found: CANCELLED and not complete, no summary.
    problems = event_problems([started, finished(RunState.CANCELLED, False, None)], "run", result=result)
    assert any("complete" in p for p in problems) and any("summary" in p for p in problems)
    assert event_problems([started, finished(RunState.COMPLETED, True, summary)], "run", result=result) == []
    assert event_problems([started, finished(RunState.COMPLETED, True, summary)], "run", result=None) != []
    assert event_problems([started], "run", result=result) == ["a run that ended delivered no RunFinished"]
    from cendat.contracts import Issue

    failed = RunFinished(run_id=started.run_id, seq=2, at=started.at, state=RunState.FAILED, complete=False,
                         issues=(Issue(code="engine.internal", message="An internal error stopped the run."),))
    assert event_problems([started, failed], "run", result=None) == []
    assert event_problems([started, failed], "run", result=result) == ["a FAILED run returned a result"]
    assert event_problems([started, finished(RunState.COMPLETED, True, summary)], "run", result=object()) == [
        "the result cannot say whether it is complete (AttributeError)"]
    # The last Progress describes what was published.
    progress = [e for e in got if isinstance(e, Progress)][-1]
    assert progress.rows == 3 and event_problems(got, "run_query", result=result) == []
    assert "the last Progress has 3 rows, the published result 0" in event_problems(got, "run_query", result=None)
    assert "the result cannot say how many rows it holds (AttributeError)" in event_problems(got, "run_query", result=object())
    result.close()


# --------------------------------------------------------------------------
# 3. Progress counts the bytes of every reply
# --------------------------------------------------------------------------


class _World:
    def __init__(self, settings=None):
        self.world = World()
        self.clock = VirtualClock()
        self.transport = FakeTransport(FakeCensusAPI(self.world), wire=Wire(), clock=self.clock)
        self.engine = ReferenceEngine.for_world(self.world, Credential(TEST_KEY), transport=self.transport, clock=self.clock)

    def run(self, name, settings=RunSettings()):
        events = Events()
        run = self.engine.start(case_query(name), settings=settings, on_event=events)
        assert run.wait(WAIT)
        got = events.wait()
        return run, got

    def received(self, run_id):
        """The bytes of every body the transport returned to the run, by its
        own record."""
        sends = [s for s in self.transport.sends() if s.run == run_id]
        assert all(s.nbytes is not None for s in sends)
        return sum(s.nbytes for s in sends), sum(s.nbytes for s in sends if s.kind == "metadata")


@pytest.fixture
def world():
    w = _World()
    yield w
    w.transport.lift_all()
    w.engine.close()


def _check_bytes(w, run, got):
    result = run.result(timeout=WAIT)
    total, metadata = w.received(run.id)
    last = [e for e in got if isinstance(e, Progress)][-1]
    assert last.bytes == total
    recorded = sum(a.bytes or 0 for r in result.coverage.work if r.run == run.id for a in r.attempts)
    assert recorded == total - metadata
    assert metadata > 0
    return result, total


def test_progress_counts_every_reply_of_an_ordinary_run(world):
    run, got = world.run("counties")
    assert run.state == RunState.COMPLETED
    result, total = _check_bytes(world, run, got)
    result.close()


def test_progress_counts_the_body_of_a_failed_attempt(world):
    world.transport.inject(Fault("data", "html", times=1))
    run, got = world.run("counties", RunSettings(retries=0))
    assert run.state == RunState.INCOMPLETE
    result, total = _check_bytes(world, run, got)
    failed = [a for r in result.coverage.work for a in r.attempts if a.outcome not in ("ok", "empty")]
    assert failed and all(a.bytes and a.bytes > 0 for a in failed)
    result.close()


def test_progress_counts_boundaries_refused_by_the_feature_budget(world):
    run, got = world.run("geometry", RunSettings(budgets=Budgets(features=1)))
    result, total = _check_bytes(world, run, got)
    refused = [r for r in result.coverage.work if r.state == "limit_exceeded"]
    assert refused and all(a.bytes and a.bytes > 0 for r in refused for a in r.attempts)
    result.close()


def test_rows_the_engine_makes_itself_are_not_counted():
    """A join's rows are not a reply: the chunks are counted as they arrive,
    and the join adds nothing."""
    w = _World()
    try:
        from cendat.contracts import PlanPolicy

        run, got = w.run("wide", RunSettings(plan=PlanPolicy(max_columns=3)))
        assert run.state == RunState.COMPLETED
        result = run.result(timeout=WAIT)
        assert any(r.work.kind == "join" for r in result.coverage.work)
        total, _ = w.received(run.id)
        assert [e for e in got if isinstance(e, Progress)][-1].bytes == total
        assert all(not r.attempts for r in result.coverage.work if r.work.kind == "join")
        result.close()
    finally:
        w.transport.lift_all()
        w.engine.close()


# --------------------------------------------------------------------------
# 4. A defect while resolving a preview is the library's error
# --------------------------------------------------------------------------


def test_a_send_defect_while_a_preview_resolves_is_the_librarys_error(make):
    case = county_case(THREE)
    case.on("metadata", InternalError("a defect"))
    e = make(case)
    with pytest.raises(CendatError) as info:
        e.plan(case.query)
    assert type(info.value) is CendatError and info.value.codes == ("engine.internal",)
    assert "_Internal" not in str(info.value)


def test_a_send_defect_while_a_run_resolves_names_no_private_class(make):
    case = county_case(THREE)
    case.on("metadata", InternalError("a defect"))
    e = make(case)
    events = Events()
    run = e.start(case.query, on_event=events)
    assert run.wait(WAIT)
    got = events.wait()
    assert run.state == RunState.FAILED
    with pytest.raises(CendatError) as info:
        run.result()
    assert info.value.codes == ("engine.internal",)
    assert "_Internal" not in str(info.value) and all("_Internal" not in i.message for i in got[-1].issues)
