"""A tab's controller on the app's job runner: runs started off the
caller's thread, results closed on the pool, and every job's reader let go
of exactly once. No Qt; held at gates the tests release."""

import threading
import time

import pytest

from cendat.contracts import OperationCancelled, RunState
from cendat.engine import Credential
from cendat.testing import TEST_KEY, Fatal, Gate, ReferenceEngine, Scenario, Stall, county_case

from cendat_gui.controller import TabController
from cendat_gui.jobs import JobRunner

BOUND = 10.0


def wait_for(predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def drain_until(ctl, predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    updates = []
    while time.monotonic() < deadline:
        updates.append(ctl.drain())
        if predicate():
            return updates
        time.sleep(0.005)
    updates.append(ctl.drain())
    assert predicate(), "condition not reached in time"
    return updates


def finished(ctl):
    return lambda: not ctl.running and ctl.last_state is not None


class Pool:
    """The job runner as the controller's executor, recording where each
    named function ran."""

    def __init__(self, workers=2):
        self.runner = JobRunner(lambda: None, workers=workers)
        self.ran = []  # (name, thread name)
        self.lock = threading.Lock()

    def __call__(self, name, fn, on_abandon=None):
        def body():
            with self.lock:
                self.ran.append((name, threading.current_thread().name))
            fn()

        self.runner.execute(name, body, on_abandon)

    def names(self, name):
        with self.lock:
            return [t for n, t in self.ran if n == name]


class GatedEngine:
    """The engine, with ``retry`` held at a gate the test releases."""

    def __init__(self, engine):
        self.engine = engine
        self.retry_gate = threading.Event()
        self.retry_entered = threading.Event()
        self.retry_gate.set()
        self.threads = []
        self.retry_runs = []

    def start(self, what, **kwargs):
        self.threads.append(("start", threading.current_thread().name))
        return self.engine.start(what, **kwargs)

    def retry(self, result, **kwargs):
        self.threads.append(("retry", threading.current_thread().name))
        self.retry_entered.set()
        assert self.retry_gate.wait(BOUND)
        run = self.engine.retry(result, **kwargs)
        self.retry_runs.append(run)
        return run


@pytest.fixture
def made():
    engines, pools = [], []

    def make(case, workers=2):
        engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
        engines.append(engine)
        pool = Pool(workers)
        pools.append(pool)
        return engine, pool

    yield make
    for pool in pools:
        pool.runner.close(timeout=2)
    for engine in engines:
        engine.close(timeout=5)


def test_start_is_made_on_the_pool_and_the_tab_runs_at_once(made):
    case = county_case()
    engine, pool = made(case)
    gated = GatedEngine(engine)
    ctl = TabController(gated, lambda: None, executor=pool)
    ctl.start(case.query)
    assert ctl.running  # at once, before the engine handed the run over
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.COMPLETED
    assert [n for n, _ in gated.threads] == ["start"]
    assert gated.threads[0][1] in pool.runner.thread_names
    ctl.close()


def test_a_refused_start_ends_the_launch_failed(made):
    case = county_case()
    engine, pool = made(case)
    ctl = TabController(engine, lambda: None, executor=pool)
    other = county_case({"10": ["001"]}, name="other").query  # not in the scenario: fails
    ctl.start(other)
    updates = drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.FAILED and ctl.result is None
    assert any(u.error is not None for u in updates)
    ctl.close()


def _incomplete(made, then=()):
    case = county_case()
    case.on("data", Fatal(), *then, where={"state": "44"})
    engine, pool = made(case)
    gated = GatedEngine(engine)
    ctl = TabController(gated, lambda: None, executor=pool)
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.INCOMPLETE
    return case, gated, pool, ctl


def test_retry_is_made_on_the_pool_and_holds_the_result_until_then(made):
    case, gated, pool, ctl = _incomplete(made)
    old = ctl.result
    gated.retry_gate.clear()
    ctl.retry()
    assert ctl.running and ctl.starting
    assert gated.retry_entered.wait(BOUND)
    assert ctl.readers() == 1  # the retry's hold on the result while the engine takes its lease
    gated.retry_gate.set()
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.COMPLETED and ctl.result is not old
    assert [t for n, t in gated.threads if n == "retry"][0] in pool.runner.thread_names
    assert wait_for(lambda: old.closed)
    assert pool.names("dispose") and all(t in pool.runner.thread_names for t in pool.names("dispose"))
    ctl.close()


def test_retry_started_and_the_tab_closed_before_the_run_is_handed_over(made):
    case, gated, pool, ctl = _incomplete(made)
    old = ctl.result
    gated.retry_gate.clear()
    ctl.retry()
    assert gated.retry_entered.wait(BOUND)
    ctl.close()
    assert not old.closed  # the retry still holds it
    gated.retry_gate.set()
    assert wait_for(lambda: gated.retry_runs)
    retry_run = gated.retry_runs[0]
    assert retry_run.wait(BOUND)
    # Cancelled as soon as it was handed over (a run that quick may finish
    # first); its result is closed either way, and nothing is delivered.
    assert retry_run.state in (RunState.CANCELLED, RunState.COMPLETED)
    assert wait_for(lambda: retry_run.result(timeout=0).closed)
    assert wait_for(lambda: old.closed)  # released by the retry, then closed: no reader is left


def test_cancel_before_the_run_is_handed_over(made):
    held = Gate("retry held", safety_net=False)
    # The retry's request is held until cancelled: the run can only end by the cancel.
    case, gated, pool, ctl = _incomplete(made, then=(Stall(held),))
    try:
        gated.retry_gate.clear()
        ctl.retry()
        assert gated.retry_entered.wait(BOUND)
        ctl.cancel()
        assert ctl.cancelling
        gated.retry_gate.set()
        drain_until(ctl, finished(ctl))
    finally:
        held.release()
    assert ctl.last_state == RunState.CANCELLED
    assert ctl.readers() == 0
    ctl.close()


def test_a_result_retired_while_a_reader_holds_it(made):
    case = county_case()
    engine, pool = made(case)
    ctl = TabController(engine, lambda: None, executor=pool)
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    old = ctl.result
    reader = ctl.acquire()
    ctl.start(case.query)
    drain_until(ctl, lambda: ctl.result is not old and not ctl.running)
    assert not old.closed  # retired, still read
    caller = threading.current_thread().name
    reader.release()
    assert wait_for(lambda: old.closed)
    assert pool.names("dispose") and caller not in pool.names("dispose")
    ctl.close()


# --------------------------------------------------------------------------
# A job's reader is let go of exactly once, in each of five cases
# --------------------------------------------------------------------------


def _ready(made, workers=1):
    case = county_case()
    engine, pool = made(case, workers)
    ctl = TabController(engine, lambda: None, executor=pool)
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    return ctl, pool


def _occupy(pool):
    entered, release = threading.Event(), threading.Event()
    pool.runner.submit("occupy", lambda token: (entered.set(), release.wait(BOUND)))
    assert entered.wait(BOUND)
    return release


def test_reader_released_when_the_job_ran(made):
    ctl, pool = _ready(made)
    job = ctl.submit("work", lambda result, token: result.view().n_rows)
    assert job.done.wait(BOUND)
    assert job.value == 8 and ctl.readers() == 0
    ctl.close()


def test_reader_released_when_cancelled_before_it_started(made):
    ctl, pool = _ready(made)
    release = _occupy(pool)
    ran = []
    job = ctl.submit("work", lambda result, token: ran.append(1))
    assert ctl.readers() == 1
    job.cancel()
    release.set()
    assert job.done.wait(BOUND)
    assert ran == [] and isinstance(job.error, OperationCancelled)
    assert ctl.readers() == 0
    ctl.close()


def test_reader_released_when_the_queue_refuses_the_job(made):
    ctl, pool = _ready(made)
    pool.runner.close(timeout=2)
    with pytest.raises(RuntimeError):
        ctl.submit("work", lambda result, token: 1)
    assert ctl.readers() == 0 and ctl.jobs() == ()
    ctl.close()


def test_reader_released_when_the_runner_shuts_down_with_the_job_queued(made):
    ctl, pool = _ready(made)
    release = _occupy(pool)
    ran = []
    job = ctl.submit("work", lambda result, token: ran.append(1))
    assert ctl.readers() == 1
    pool.runner.close(timeout=0)
    assert job.done.is_set() and ran == []
    assert ctl.readers() == 0
    release.set()
    ctl.close()


def test_reader_released_when_the_owner_went_and_nothing_is_delivered(made):
    ctl, pool = _ready(made)
    entered, release = threading.Event(), threading.Event()

    def work(result, token):
        entered.set()
        release.wait(BOUND)
        return "late"

    job = ctl.submit("work", work)
    assert entered.wait(BOUND)
    result = ctl.result
    ctl.close()
    assert not result.closed  # still read
    release.set()
    assert job.done.wait(BOUND)
    assert ctl.drain().jobs == ()  # nothing delivered to a closed tab
    assert wait_for(lambda: result.closed)
    assert ctl.readers() == 0


def test_a_held_send_still_cancels(made):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    engine, pool = made(case)
    ctl = TabController(engine, lambda: None, executor=pool)
    try:
        ctl.start(case.query)
        assert gate.wait_entered(BOUND)
        ctl.cancel()
        drain_until(ctl, finished(ctl))
        assert ctl.last_state == RunState.CANCELLED and ctl.result is not None
    finally:
        gate.release()
    ctl.close()
