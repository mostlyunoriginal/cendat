"""The life of a run: it always ends, once, with what arrived; a retry holds
its parent's rows; launch, preview and close follow one protocol; and the
key never reaches a log, a failure or a result."""

import io
import logging
import threading

import pytest

from cendat.contracts import (
    CendatError,
    Feature,
    OperationCancelled,
    Progress,
    QueryError,
    Result,
    RetrySelector,
    RunFinished,
    RunState,
    RunStateError,
    event_problems,
)
from cendat.engine import CancelToken, Credential, ledger
from cendat.engine.run import RunControl
from cendat.engine.store import StoredResult
from cendat.testing import (
    TEST_KEY,
    Fatal,
    Gate,
    ReferenceEngine,
    Retryable,
    Rows,
    Scenario,
    Stall,
    county_case,
    tract_case,
)
from cendat.engine import core as core_module
from cendat.engine import driver as driver_module
from cendat.engine import execute as execute_module
from cendat.engine import planner as planner_module
from cendat.engine import resolve as resolve_module
from cendat.engine import work as work_module

THREE = {"01": ["001"], "10": ["001"], "44": ["001"]}
HEADER = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")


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


class Events:
    """A callback that records events, and says when RunFinished arrived."""

    def __init__(self):
        self.events = []
        self.finished = threading.Event()

    def __call__(self, event):
        self.events.append(event)
        if isinstance(event, RunFinished):
            self.finished.set()


def ended(run, events=None, timeout=10):
    assert run.wait(timeout), f"run is still {run.state.name}"
    if events is not None:
        assert events.finished.wait(timeout)
        last = events.events[-1]
        assert isinstance(last, RunFinished) and last.state == run.state
    return run


def consistent(run, events):
    """RunFinished agrees with the result, and the state with both (the
    shared rule: :func:`cendat.contracts.event_problems` given the result)."""
    result = run.result(timeout=5)
    last = events.events[-1]
    assert last.complete == result.complete and last.summary == result.coverage.summary()
    assert last.state == run.state
    assert event_problems(events.events, "run", result=result) == []
    return result


# --------------------------------------------------------------------------
# Every started run reaches exactly one terminal state
# --------------------------------------------------------------------------


def test_a_5000_digit_integer_cell_ends_as_text_with_a_notice(make):
    case = county_case({"10": ["001", "003"]}, variables=("B01001_001E", "B01001_002E"))
    case.on("data", Rows(HEADER, (("9" * 5000, "1", "C1", "0500000US10001", "10", "001"),
                                  ("0" * 5000 + "12", "2", "C3", "0500000US10003", "10", "003"))))
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    r = consistent(run, events)
    assert run.state == RunState.COMPLETED and r[0].n_rows == 2
    assert r[0].columns[0].effective_type == "string" and r[0].column(0)[0] == "9" * 5000
    assert r[0].columns[1].effective_type == "int"
    assert [n.code for n in r.notices] == ["type.fallback_text"] and "B01001_001E" in r.notices[0].message


def test_an_error_while_resolving_fails_the_run(make, monkeypatch):
    case = county_case(THREE)
    monkeypatch.setattr(resolve_module._Context, "resolve", lambda self, **kw: 1 / 0)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    assert run.state == RunState.FAILED
    with pytest.raises(CendatError) as info:
        run.result()
    assert info.value.codes == ("engine.internal",) and "ZeroDivisionError" in str(info.value)


def test_an_error_while_planning_fails_the_run(make, monkeypatch):
    case = county_case(THREE)

    def broken(**kw):
        raise KeyError("planner")

    monkeypatch.setattr(planner_module, "make_plan", broken)
    run = ended(make(case).start(case.query))
    assert run.state == RunState.FAILED


def test_an_ordinary_exception_during_execution_keeps_what_arrived(make, monkeypatch):
    case = county_case(THREE)
    real = execute_module._Execution._do
    calls = []

    def flaky(self, ws):
        calls.append(ws.work.id)
        if len(calls) == 2:
            raise ValueError(f"bad reply near {TEST_KEY}")
        return real(self, ws)

    monkeypatch.setattr(execute_module._Execution, "_do", flaky)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    r = consistent(run, events)
    assert run.state == RunState.INCOMPLETE and r[0].n_rows == 1
    assert [w.state for w in r.coverage.work] == ["answered", "failed", "not_attempted"]
    failure = r.coverage.work[1].failure
    assert failure.kind == "exception" and "ValueError" in failure.reason and TEST_KEY not in failure.reason
    assert [f["kind"] for f in r.failures] == ["exception", "not_attempted"]


@pytest.mark.parametrize("failing", ["WorkFinished", "Progress", "executing", "finishing"])
def test_an_event_that_cannot_be_published_during_execution_keeps_what_arrived(make, monkeypatch, failing):
    case = county_case(THREE)
    real = RunControl.emit
    seen = []

    def emit(self, cls, **fields):
        if failing in (cls.__name__, fields.get("phase")):
            seen.append(cls)
            if len(seen) == 1:
                raise RuntimeError("cannot publish")
        return real(self, cls, **fields)

    monkeypatch.setattr(RunControl, "emit", emit)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    r = run.result()
    assert run.state in (RunState.INCOMPLETE, RunState.COMPLETED)
    assert events.events[-1].complete == r.complete
    assert ledger.rows_problems(r) == ()
    if failing == "executing":  # before any work: nothing arrived, nothing was attempted
        assert run.state == RunState.INCOMPLETE and r[0].n_rows == 0
        assert {w.state for w in r.coverage.work} == {"not_attempted"}
    else:
        assert r[0].n_rows >= 1


def test_an_event_that_cannot_be_published_before_execution_fails_the_run(make, monkeypatch):
    case = county_case(THREE)

    def emit(self, cls, **fields):
        raise RuntimeError("cannot publish")

    monkeypatch.setattr(RunControl, "emit", emit)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    assert run.state == RunState.FAILED


def test_a_result_that_cannot_be_typed_is_assembled_again_as_text(make, monkeypatch):
    case = county_case(THREE)

    def broken(columns, segments):
        raise OverflowError("cannot type")

    monkeypatch.setattr(execute_module, "effective_columns", broken)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    r = consistent(run, events)
    assert run.state == RunState.COMPLETED and r[0].n_rows == 3
    assert {c.effective_type for c in r[0].columns} == {"string"}
    assert [n.code for n in r.notices] == ["type.fallback_text"]


def test_a_result_that_cannot_be_assembled_at_all_is_published_empty(make, monkeypatch):
    case = county_case(THREE)
    real = ledger.build_coverage
    calls = []

    def broken(*args, **kw):
        calls.append(1)
        # Normal assembly, text fallback and the preceding step all fail.
        if len(calls) <= 3:
            raise RuntimeError("ledger broken")
        return real(*args, **kw)

    monkeypatch.setattr(ledger, "build_coverage", broken)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    r = consistent(run, events)
    assert run.state == RunState.INCOMPLETE and r[0].n_rows == 0
    assert [pc.reason for pc in r.coverage.partitions] == ["exception"]


def test_a_run_that_cannot_build_even_an_empty_result_still_ends(make, monkeypatch):
    case = county_case(THREE)

    def broken(*args, **kw):
        raise RuntimeError("ledger broken")

    monkeypatch.setattr(ledger, "build_coverage", broken)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    assert run.state == RunState.FAILED and events.events[-1].complete is False
    assert [i.code for i in events.events[-1].issues] == ["engine.internal"]
    with pytest.raises(CendatError) as info:
        run.result()
    assert info.value.codes == ("engine.internal",)


def test_a_terminal_publication_that_fails_still_ends_the_run(make, monkeypatch):
    case = county_case(THREE)

    def finish(self, state, **kw):
        raise RuntimeError("cannot finish")

    monkeypatch.setattr(RunControl, "finish", finish)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    assert run.state == RunState.FAILED
    with pytest.raises(CendatError):
        run.result()


def test_an_error_while_handling_a_cancel_before_the_plan_fails_the_run(make, monkeypatch):
    case = county_case(THREE)
    gate = Gate()
    case.on("metadata", Stall(gate))

    def broken(self, stop):
        raise RuntimeError("cannot wind up")

    monkeypatch.setattr(driver_module._Driver, "_finish_cancelled_before_plan", broken)
    e = make(case)
    run = e.start(case.query)
    assert gate.wait_entered(5)
    run.cancel()
    assert ended(run).state == RunState.FAILED


def test_a_lease_that_fails_to_release_does_not_stop_the_retry(make, monkeypatch):
    from cendat.engine.store import ResultLease

    case = county_case(THREE)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    first = e.start(case.query).result(timeout=5)

    def broken(self):
        raise RuntimeError("cannot release")

    monkeypatch.setattr(ResultLease, "release", broken)
    again = ended(e.retry(first))
    assert again.state == RunState.COMPLETED and again.result()[0].n_rows == 3


def test_a_cancel_with_nothing_left_unsettled_completes(make):
    case = county_case({"10": ["001"]}, codes={"10": ["999"]}, geometry=True)
    gate = Gate()
    case.on("geometry", Stall(gate))
    events = Events()
    run = make(case).start(case.query, on_event=events)
    assert gate.wait_entered(5)
    run.cancel()
    ended(run, events)
    r = consistent(run, events)
    assert r.complete and run.state == RunState.COMPLETED and events.events[-1].complete is True


def test_run_finished_agrees_with_the_result_when_a_cancel_leaves_work_undone(make):
    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    events = Events()
    run = make(case).start(case.query, on_event=events)
    assert gate.wait_entered(5)
    run.cancel()
    ended(run, events)
    r = consistent(run, events)
    assert run.state == RunState.CANCELLED and not r.complete


# --------------------------------------------------------------------------
# A retry holds a lease on its parent
# --------------------------------------------------------------------------


def _partial(e, case):
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    return e.start(case.query).result(timeout=5)


def test_a_retry_leases_its_parent_before_it_returns_and_until_it_ends(make):
    case = county_case(THREE)
    e = make(case)
    parent = _partial(e, case)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "44"})
    run = e.retry(parent)
    assert parent._leases == 1  # held before retry() returned
    assert gate.wait_entered(5)
    parent.close()
    with pytest.raises(RunStateError):
        parent[0].page(0, 1)
    gate.release()
    child = ended(run).result()
    assert run.state == RunState.COMPLETED and child[0].n_rows == 3
    assert parent._leases == 0 and parent._released
    assert [r[-2] for r in child[0].page(0, 3).rows] == ["01", "10", "44"]


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed-launch"])
def test_the_lease_ends_on_every_outcome(make, outcome, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    parent = _partial(e, case)
    if outcome == "completed":
        ended(e.retry(parent))
    elif outcome == "cancelled":
        gate = Gate()
        case.on("data", Stall(gate), where={"state": "44"})
        run = e.retry(parent)
        assert gate.wait_entered(5)
        run.cancel()
        ended(run)
    else:
        def refuse(*a, **k):
            raise RunStateError(work_module._issue("run.bad_state", "no"))

        monkeypatch.setattr(ReferenceEngine, "_launch", refuse)
        with pytest.raises(RunStateError):
            e.retry(parent)
    assert parent._leases == 0


def test_a_closed_result_or_one_without_a_lease_is_refused_for_retry(make):
    case = county_case(THREE)
    e = make(case)
    parent = _partial(e, case)

    class Imitation:
        """Every member of the Result interface, defined on the class and
        read from a real result, but no lease."""

        def __len__(self):
            return len(parent)

        def __getitem__(self, i):
            return parent[i]

        def __iter__(self):
            return iter(parent)

    members = ("run_id", "parent_run_id", "query", "plan_digest", "catalog_generation", "started_at", "finished_at",
               "sets", "coverage", "policy_version", "capability_version", "complete", "data_complete", "failures",
               "notices", "column_names", "raise_for_incomplete", "retry_eligibility", "view", "save", "estimate_archive_bytes",
               "close", "policy", "closed", "retained_bytes", "held_bytes", "to_records", "to_csv", "to_polars", "to_pandas",
               "to_geopandas", "tabulate")
    for name in members:
        setattr(Imitation, name, property(lambda self, n=name: getattr(parent, n)))

    imitation = Imitation()
    assert isinstance(imitation, Result) and not isinstance(imitation, StoredResult)
    with pytest.raises(QueryError) as info:
        e.retry(imitation)
    assert info.value.codes == ("query.bad_value",)
    parent.close()
    with pytest.raises(RunStateError) as info:
        e.retry(parent)
    assert info.value.codes == ("run.bad_state",)


# --------------------------------------------------------------------------
# Launch, preview and close
# --------------------------------------------------------------------------


def test_close_reports_a_launch_whose_thread_is_slow_to_start_and_never_joins_before_start(make, monkeypatch):
    """A run is registered before its thread is started, outside every lock:
    a close() meanwhile is not held up by the start, returns at its own
    deadline naming the run, and the run, once started, ends cancelled."""
    case = county_case(THREE)
    e = make(case)
    entered, go = threading.Event(), threading.Event()
    real = threading.Thread

    class SlowStart(real):
        def start(self):
            if self.name.startswith("cendat-run-"):
                entered.set()
                assert go.wait(10)
            super().start()

    monkeypatch.setattr(core_module.threading, "Thread", SlowStart)
    runs, closed = [], []
    launcher = real(target=lambda: runs.append(e.start(case.query)))
    launcher.start()
    try:
        assert entered.wait(5)
        closer = real(target=lambda: closed.append(e.close(0.05)))
        closer.start()
        closer.join(5)
        assert not closer.is_alive() and not go.is_set()  # close() returned while the start was still held
        (left,) = closed
        assert len(left) == 1 and left[0].startswith("cendat-run-")
        assert e.supervisor.state == "closing"
    finally:
        go.set()
        launcher.join(10)
    assert runs and ended(runs[0]).state == RunState.CANCELLED
    assert e.close(10) == () and e.supervisor.state == "closed"


def test_a_launch_that_finds_the_engine_closed_starts_nothing(make):
    case = county_case(THREE)
    e = make(case)
    first = e.start(case.query).result(timeout=5)
    assert e.close() == ()
    events = Events()
    with pytest.raises(RunStateError):
        e.start(case.query, on_event=events)
    with pytest.raises(RunStateError):
        e.retry(first)
    with pytest.raises(RunStateError):
        e.plan(case.query)
    with pytest.raises(RunStateError):
        e.set_credential(Credential(TEST_KEY))
    assert events.events == [] and e.close() == ()


def test_close_cancels_a_blocked_preview_which_then_returns_no_plan(make):
    case = tract_case("44", {"001": 2})
    gate = Gate()
    case.on("lookup", Stall(gate))
    e = make(case)
    out = []
    t = threading.Thread(target=lambda: out.append(_catch(lambda: e.plan(case.query))))
    t.start()
    assert gate.wait_entered(5)
    assert e.close(10) == ()
    t.join(10)
    assert isinstance(out[0], RunStateError) and out[0].codes == ("run.bad_state",)
    assert e._plans == []


def test_a_preview_that_finishes_after_close_returns_no_plan(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    real = resolve_module._Context.initial_plan
    planning = threading.Event()

    def slow(self, resolution):
        planning.set()  # the preview is in progress, past its resolution
        assert self.cancel.wait(10)  # close() has begun
        return real(self, resolution)

    monkeypatch.setattr(resolve_module._Context, "initial_plan", slow)
    out = []
    t = threading.Thread(target=lambda: out.append(_catch(lambda: e.plan(case.query))))
    t.start()
    assert planning.wait(10)
    assert e.close(10) == ()
    t.join(10)
    assert isinstance(out[0], RunStateError) and out[0].codes == ("run.bad_state",)


def test_a_cancelled_preview_raises_operation_cancelled(make):
    case = tract_case("44", {"001": 2})
    gate = Gate()
    case.on("lookup", Stall(gate))
    e = make(case)
    token = CancelToken()
    out = []
    t = threading.Thread(target=lambda: out.append(_catch(lambda: e.plan(case.query, cancel=token))))
    t.start()
    assert gate.wait_entered(5)
    token.cancel()
    t.join(10)
    assert isinstance(out[0], OperationCancelled)
    # The preview has ended; its dropped send leaves the register when it returns.
    assert e.supervisor.wait_until(lambda state, activities: not activities, 5)


def test_close_reports_a_preview_it_gave_up_on(make):
    case = county_case(THREE)
    e = make(case)
    blocked, release = threading.Event(), threading.Event()

    def stuck(event):
        blocked.set()
        release.wait(10)

    out = []
    t = threading.Thread(target=lambda: out.append(_catch(lambda: e.plan(case.query, on_event=stuck))))
    t.start()
    assert blocked.wait(5)
    left = e.close(0.2)
    assert any(name.startswith("cendat-plan-") for name in left)
    assert any(name.startswith("cendat-events-") for name in left)
    release.set()
    t.join(10)
    assert out and e.close(5) == ()


def test_close_from_an_event_callback_does_not_join_its_own_thread(make):
    case = county_case(THREE)
    e = make(case)
    out = []
    done = threading.Event()

    def cb(event):
        if isinstance(event, RunFinished):
            out.append(_catch(lambda: e.close(5)))
            out.append(threading.current_thread().name)
            done.set()

    run = e.start(case.query, on_event=cb)
    assert ended(run).state == RunState.COMPLETED and done.wait(10)
    left, me = out
    assert isinstance(left, tuple) and me not in left


def test_a_blocking_cancel_callback_cannot_consume_the_timeout_or_stop_the_cancel(make):
    import time

    case = county_case(THREE)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    release = threading.Event()
    blocked = threading.Event()

    def stuck():
        blocked.set()
        release.wait(60)

    run._core.cancel.on_cancel(stuck)
    run._core.cancel.on_cancel(lambda: 1 / 0)
    assert gate.wait_entered(60)
    start = time.monotonic()
    try:
        left = e.close(timeout=0.5)
        # close() returned while the callback was still blocked (it is
        # released only below), named the helper it gave up on, and the
        # cancel went on. What else was still winding down at the deadline
        # (the run, its dropped send, the timer) may be named too.
        assert blocked.wait(10) and not release.is_set()
        assert "cendat-cancel-callbacks" in left
        assert {n.split("-")[1] for n in left} <= {"cancel", "run", "send", "timer"}
        assert ended(run).state == RunState.CANCELLED
        assert e.supervisor.wait_until(lambda state, acts: [a.kind for a in acts] == ["helper"], 10)
        assert e.close(timeout=0.05) == ("cendat-cancel-callbacks",)
        assert any(t.name == "cendat-cancel-callbacks" and t.is_alive() for t in threading.enumerate())
        assert time.monotonic() - start < 60  # a guard against a hang only
    finally:
        release.set()
    assert e.close(10) == ()


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


# --------------------------------------------------------------------------
# The key
# --------------------------------------------------------------------------


def _percent(text):
    return "".join(f"%{ord(c):02X}" for c in text)


@pytest.mark.parametrize("echo", [TEST_KEY, TEST_KEY.upper(), _percent(TEST_KEY), "x" + _percent(TEST_KEY)[:30] + TEST_KEY[10:]])
def test_a_data_reply_that_contains_the_key_is_refused_and_nothing_of_it_is_kept(make, echo):
    case = county_case({"10": ["001", "003"]})
    case.on("data", Rows(HEADER, (("1", echo, "C1", "0500000US10001", "10", "001"), ("2", "3", "C3", "0500000US10003", "10", "003"))))
    run = ended(make(case).start(case.query))
    r = run.result()
    (work,) = [w for w in r.coverage.work if w.work.kind == "data"]
    assert work.state == "failed" and work.failure.kind == "credential_echo" and len(work.attempts) == 1
    assert not work.failure.retryable and r[0].n_rows == 0 and not r.complete
    assert [f["kind"] for f in r.failures] == ["credential_echo"]


def test_a_lookup_reply_that_contains_the_key_is_refused(make):
    case = tract_case("44", {"001": 2})
    case.on("lookup", Rows(("county", "state"), (("001", "44"), (TEST_KEY, "44"))))
    r = ended(make(case).start(case.query)).result()
    (lookup,) = [w for w in r.coverage.work if w.work.kind == "lookup"]
    assert lookup.state == "failed" and lookup.failure.kind == "credential_echo"
    assert r[0].n_rows == 0


def test_a_boundary_that_contains_the_key_is_refused(make):
    case = county_case({"10": ["001", "003"]}, geometry=True)
    good = case.features[0]["0500000US10001"]
    case.features[0]["0500000US10001"] = Feature(geoid=good.geoid, bounds=good.bounds,
                                                 geojson='{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]],"note":"%s"}' % TEST_KEY)
    r = ended(make(case).start(case.query)).result()
    (geo,) = [w for w in r.coverage.work if w.work.kind.startswith("geometry")]
    assert geo.state == "failed" and geo.failure.kind == "credential_echo"
    assert r[0].n_rows == 2 and r[0].geometry.n_features == 0


def test_no_key_reaches_the_librarys_log(make):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    log = logging.getLogger("cendat")
    log.addHandler(handler)
    old = log.level
    log.setLevel(logging.DEBUG)
    try:
        case = county_case(THREE)
        e = make(case)

        def bad(event):
            raise RuntimeError(f"oops {TEST_KEY} {_percent(TEST_KEY)}")

        for _ in range(3):
            run = e.start(case.query, on_event=bad)
            run.result(timeout=5)
        assert e.close(10) == ()
    finally:
        log.removeHandler(handler)
        log.setLevel(old)
    text = stream.getvalue()
    assert "[redacted]" in text and not Credential(TEST_KEY).occurs_in(text)


def test_a_key_wrapped_again_is_not_a_replaced_key(make):
    case = county_case(THREE, geometry=True)
    case.on("data", Fatal(kind="invalid_key", status=302), where={"state": "01"})
    e = make(case)
    run = ended(e.start(case.query))
    first = run.result()
    e.set_credential(Credential(TEST_KEY))  # the same rejected value, in a new object
    again = ended(e.retry(first)).result()
    assert any(n.code == "retry.not_retryable" and "invalid_key" in n.message for n in again.notices)
    e.set_credential(Credential("Z" * 32))
    third = ended(e.retry(again)).result()
    assert third.complete


def test_the_engine_keeps_no_old_credential(make):
    case = county_case(THREE)
    events = Events()
    e = make(case)
    run = e.start(case.query, on_event=events)
    ended(run, events)
    assert run._core.dispatcher.join(5)
    assert e.redactor.count == 1  # only the engine's current key
    e.set_credential(Credential("Z" * 32))
    assert e.redactor.count == 1
    assert e.close() == ()
    assert e.redactor.count == 0 and e._credential is None and len(e._fingerprints) == 0


def test_progress_and_events_keep_their_order_in_a_whole_run(make):
    case = county_case(THREE, geometry=True)
    events = Events()
    run = ended(make(case).start(case.query, on_event=events), events)
    ats = [x.at for x in events.events]
    assert ats == sorted(ats) and [x.seq for x in events.events] == list(range(1, len(events.events) + 1))
    assert isinstance([x for x in events.events if isinstance(x, Progress)][-1], Progress)
    consistent(run, events)


def test_a_retry_selector_still_works_with_the_lease(make):
    case = county_case(THREE)
    e = make(case)
    parent = _partial(e, case)
    only = ended(e.retry(parent, which=RetrySelector(what="geometry"))).result()
    assert only[0].n_rows == parent[0].n_rows


def test_a_launch_or_preview_that_loses_the_race_to_close_leaves_no_thread(make, monkeypatch):
    case = county_case(THREE)
    e = make(case)
    e.close()
    # As if close() had happened between the first check and registration.
    monkeypatch.setattr(ReferenceEngine, "_check_open", lambda self: None)
    monkeypatch.setattr(ReferenceEngine, "_snapshot_credential", lambda self: Credential(TEST_KEY))
    events = Events()
    with pytest.raises(RunStateError):
        e.start(case.query, on_event=events)
    with pytest.raises(RunStateError):
        e.plan(case.query, on_event=events)
    assert events.events == []
    assert not [t for t in threading.enumerate() if t.name.startswith("cendat-events-") and t.is_alive()]


@pytest.mark.parametrize("which", ["cendat-run-", "cendat-events-"])
def test_a_run_whose_thread_cannot_start_fails_and_leaves_nothing_registered(make, monkeypatch, which):
    """A start that fails ends the run FAILED with the engine's internal
    error, ends its entries on the register and releases its key; its events
    still end with RunFinished when their own thread could start."""
    case = county_case(THREE)
    e = make(case)
    real = threading.Thread

    class NoStart(real):
        def start(self):
            if self.name.startswith(which):
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(core_module.threading, "Thread", NoStart)
    events = Events()
    run = e.start(case.query, on_event=events)
    assert ended(run).state == RunState.FAILED
    with pytest.raises(CendatError) as info:
        run.result()
    assert info.value.codes == ("engine.internal",) and "RuntimeError" in str(info.value)
    if which == "cendat-run-":
        assert events.finished.wait(5) and events.events[-1].state == RunState.FAILED
    assert e.supervisor.wait_until(lambda state, activities: not activities, 5)
    assert e.redactor.count == 1
    monkeypatch.setattr(core_module.threading, "Thread", real)
    assert e.close(5) == () and e.close(5) == ()


def test_a_progress_set_aside_is_delivered_when_the_stream_closes():
    from cendat.engine.dispatch import EventDispatcher

    got = []
    d = EventDispatcher("r-0123456789abcdef", got.append, progress_interval=10.0, pace_clock=lambda: 0.0)
    d.emit(Progress(run_id="r-0123456789abcdef", seq=1, at=0.0, done=1, total=3, estimated=False))
    d.emit(Progress(run_id="r-0123456789abcdef", seq=1, at=0.0, done=2, total=3, estimated=False))
    d.close()
    assert d.join(5)
    assert [e.done for e in got][-1] == 2


def test_a_keyless_engine_retries_without_a_key(make):
    case = county_case(THREE)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = ReferenceEngine(Scenario(case, requires_key=False), None)
    try:
        first = e.start(case.query).result(timeout=5)
        assert not e._key_replaced(first.run_id, None)
        assert e._key_replaced(first.run_id, Credential(TEST_KEY))
        assert e._key_replaced("r-ffffffffffffffff", None)
        assert ended(e.retry(first)).result().complete
    finally:
        e.close()
