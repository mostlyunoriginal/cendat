"""A tab's controller over the engine of the test kit: no network, no Qt.

Runs are held at gates the tests release; waits are on conditions the test
can see, each with a bound that fails it."""

import errno
import threading
import time
from datetime import datetime, timezone

import pytest

from cendat.contracts import EventsDropped, Progress, RunFinished, RunState
from cendat.engine import Credential, RetrySelector
from cendat.testing import TEST_KEY, Fatal, Gate, ReferenceEngine, Retryable, Scenario, Stall, county_case

from cendat_gui.controller import ControllerError, Message, MessageQueue, TabController

BOUND = 10.0


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


class Wakeups:
    """Counts wake-up requests (the Qt side is tested in test_wakeup)."""

    def __init__(self):
        self.count = 0
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            self.count += 1


class Recording:
    """The engine, with every callback it was given and every run it
    started kept for the test; ``wrap`` changes what the controller's
    callback receives (a delivery that fails, events that never arrive)."""

    def __init__(self, engine, wrap=None):
        self.engine = engine
        self.wrap = wrap
        self.callbacks = []
        self.runs = []

    def _cb(self, on_event):
        self.callbacks.append(on_event)
        return self.wrap(on_event) if self.wrap else on_event

    def start(self, what, *, settings=None, on_event=None):
        kwargs = {} if settings is None else {"settings": settings}
        run = self.engine.start(what, on_event=self._cb(on_event), **kwargs)
        self.runs.append(run)
        return run

    def retry(self, result, *, which=RetrySelector(), settings=None, on_event=None):
        run = self.engine.retry(result, which=which, settings=settings, on_event=self._cb(on_event))
        self.runs.append(run)
        return run


class HoldingClock:
    """A clock whose waits of a second or more hold until cancelled (a
    safety bound ends them otherwise): a request waiting to be retried."""

    def __init__(self):
        self.waiting = threading.Event()

    def monotonic(self):
        return time.monotonic()

    def now(self):
        return datetime.now(timezone.utc)

    def sleep(self, seconds, cancel=None):
        if seconds < 1:
            return bool(cancel is not None and cancel.cancelled)
        self.waiting.set()
        if cancel is None:
            return False
        return cancel.wait(BOUND)


def drain_until(ctl, predicate, timeout=BOUND):
    """Drain as the window would, until ``predicate()``; the updates seen."""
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


def drain_job(ctl, job, timeout=BOUND):
    """Drain until the job's end has come through the queue."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if job in ctl.drain().jobs:
            return job
        time.sleep(0.005)
    raise AssertionError(f"job {job.name} did not end in time")


def wait_for(predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


@pytest.fixture
def engines():
    made = []

    def make(case, **kwargs):
        engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), **kwargs)
        made.append(engine)
        return engine

    yield make
    for engine in made:
        engine.close(timeout=5)


def finished(ctl):
    return lambda: not ctl.running and ctl.last_state is not None


# --------------------------------------------------------------------------
# The message queue
# --------------------------------------------------------------------------


def _progress(done):
    return Progress(run_id="r-" + "0" * 16, seq=1, at=0.0, done=done, total=10, estimated=True)


def test_the_queue_coalesces_progress_and_asks_for_one_wake_up():
    q = MessageQueue(capacity=4)
    asks = [q.put(Message(1, 1, None, "progress", _progress(k))) for k in range(5)]
    assert asks == [True, False, False, False, False]
    items, dropped = q.take_all()
    assert [m.payload.done for m in items] == [4] and dropped == 0
    assert q.put(Message(1, 1, None, "progress", _progress(6))) is True  # a new wake-up after the drain


def test_the_queue_drops_hints_when_full_but_never_an_end():
    q = MessageQueue(capacity=2)
    for _ in range(5):
        q.put(Message(1, 1, None, "event", None))
    q.put(Message(1, 1, None, "end", None))
    items, dropped = q.take_all()
    assert dropped == 3
    assert [m.kind for m in items] == ["event", "event", "end"]


# --------------------------------------------------------------------------
# Starting, cancelling, editing
# --------------------------------------------------------------------------


def test_start_returns_at_once_and_only_cancel_is_allowed_while_running(engines):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    engine = engines(case)
    ctl = TabController(engine, Wakeups())
    try:
        t0 = time.monotonic()
        ctl.start(case.query)
        assert time.monotonic() - t0 < 1.0
        assert ctl.running
        with pytest.raises(ControllerError):
            ctl.start(case.query)
        with pytest.raises(ControllerError):
            ctl.retry()
        assert gate.wait_entered(BOUND)
        ctl.cancel()
        assert ctl.cancelling
        drain_until(ctl, finished(ctl))
        assert ctl.last_state == RunState.CANCELLED
        assert ctl.result is not None  # the partial result is shown
    finally:
        gate.release()
        ctl.close()


def test_editing_the_query_keeps_the_result_and_marks_it_earlier(engines):
    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    result = ctl.result
    assert not ctl.result_is_stale
    ctl.edit(county_case({"10": ["001"]}).query)
    assert ctl.result is result and not result.closed
    assert ctl.result_is_stale
    ctl.close()


def test_a_finished_result_is_collected_once_and_stays_open_while_current(engines):
    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    ctl.start(case.query)
    updates = drain_until(ctl, finished(ctl))
    for _ in range(5):
        updates.append(ctl.drain())
    assert sum(u.published for u in updates) == 1
    assert sum(u.ended is not None for u in updates) == 1
    assert ctl.last_state == RunState.COMPLETED
    assert not ctl.result.closed
    result = ctl.result
    ctl.close()
    assert result.closed


def test_a_refused_start_leaves_nothing_running(engines):
    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    with pytest.raises(Exception):
        ctl.start("not a query")
    assert not ctl.running
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.COMPLETED
    ctl.close()


def test_a_failed_run_reports_its_error_and_publishes_nothing(engines):
    case = county_case()
    other = county_case({"10": ["001"]}, name="other")  # not in the scenario
    ctl = TabController(engines(case), Wakeups())
    ctl.start(other.query)
    updates = drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.FAILED
    assert any(u.error is not None for u in updates)
    assert ctl.result is None
    ctl.close()


# --------------------------------------------------------------------------
# Named cases
# --------------------------------------------------------------------------


def test_cancel_while_a_request_waits_to_be_retried(engines):
    clock = HoldingClock()
    case = county_case()
    case.on("data", Retryable(retry_after=60.0), where={"state": "44"})
    ctl = TabController(engines(case, clock=clock), Wakeups())
    ctl.start(case.query)
    assert clock.waiting.wait(BOUND), "the request never waited to be retried"
    t0 = time.monotonic()
    ctl.cancel()
    drain_until(ctl, finished(ctl), timeout=BOUND)
    assert time.monotonic() - t0 < 2.0  # the wait ended at once, not after its 60 s
    assert ctl.last_state == RunState.CANCELLED
    result = ctl.result
    assert result is not None and not result.complete
    # Recorded as cancelled, never as the server error it was waiting out.
    assert [f.kind for f in result.failures] == ["cancelled"]
    ctl.close()


def test_a_late_event_from_a_replaced_run_is_ignored(engines):
    case = county_case()
    engine = Recording(engines(case))
    ctl = TabController(engine, Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    first_run = engine.runs[0]
    gate = Gate("second", safety_net=False)
    case.on("data", Stall(gate), where={"state": "44"})
    try:
        ctl.start(case.query)
        assert gate.wait_entered(BOUND)
        late = Progress(run_id=first_run.id, seq=99, at=1.0, done=1, total=1, estimated=False)
        engine.callbacks[0](late)  # the first launch's callback, after it was replaced
        engine.callbacks[0](RunFinished(run_id=first_run.id, seq=100, at=1.0, state=RunState.COMPLETED,
                                        complete=True))
        update = ctl.drain()
        assert update.ignored >= 2  # and the first run's own late messages, if any came after its end
        assert ctl.progress is None or ctl.progress.run_id == engine.runs[1].id
        assert ctl.running  # the second run is untouched
        # A message naming another run under the current launch is ignored too.
        engine.callbacks[1](Progress(run_id=first_run.id, seq=5, at=1.0, done=1, total=1, estimated=False))
        assert ctl.drain().ignored == 1
    finally:
        gate.release()
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.COMPLETED
    ctl.close()


def test_events_dropped_still_end_in_the_true_state(engines):
    """The engine drops events (a tiny dispatcher capacity) and the
    controller's own queue drops hints; the end state and result are read
    from the run."""
    case = county_case({f"{s:02d}": ["001", "003"] for s in range(1, 30)})
    engine = engines(case, dispatcher_options={"capacity": 1})
    wake = Wakeups()
    ctl = TabController(engine, wake, queue_capacity=1)
    seen = []
    ctl.start(case.query)
    wait_for(lambda: ctl.run.state.terminal)
    updates = drain_until(ctl, finished(ctl))
    seen.extend(updates)
    assert ctl.last_state == RunState.COMPLETED
    assert sum(s.n_rows for s in ctl.result.sets) == 58
    assert sum(u.dropped for u in seen) > 0
    ctl.close()


def test_the_dispatcher_failing_so_that_no_final_event_arrives(engines):
    """Every delivery to the callback fails: the dispatcher switches it off
    and nothing reaches the controller, RunFinished included."""
    case = county_case()

    def failing(on_event):
        def deliver(event):
            raise RuntimeError("delivery failed")

        return deliver

    engine = Recording(engines(case, dispatcher_options={"failure_limit": 1}), wrap=failing)
    ctl = TabController(engine, Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.COMPLETED and ctl.result is not None
    ctl.close()


def test_only_the_final_event_lost(engines):
    case = county_case()

    def no_end(on_event):
        return lambda e: None if isinstance(e, RunFinished) else on_event(e)

    engine = Recording(engines(case), wrap=no_end)
    ctl = TabController(engine, Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.COMPLETED
    ctl.close()


def test_a_retry_keeps_the_old_result_until_the_new_one_is_ready(engines):
    gate = Gate("retry", safety_net=False)
    case = county_case()
    case.on("data", Fatal(), where={"state": "44"})
    case.on("data", Stall(gate), where={"state": "44"})
    engine = Recording(engines(case))
    ctl = TabController(engine, Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.INCOMPLETE
    old = ctl.result
    reader = ctl.acquire()
    try:
        ctl.retry()
        assert gate.wait_entered(BOUND)
        ctl.drain()
        assert ctl.result is old and not old.closed and ctl.running
    finally:
        gate.release()
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.COMPLETED
    assert ctl.result is not old and ctl.result.parent_run_id == old.run_id
    assert not old.closed  # a reader still holds it
    reader.release()
    assert old.closed
    reader.release()  # harmless twice
    ctl.close()


class SettingsSeen(Recording):
    """The engine, with the run settings of every start and retry kept."""

    def __init__(self, engine):
        super().__init__(engine)
        self.seen = []

    def start(self, what, *, settings=None, on_event=None):
        self.seen.append(("start", settings))
        return super().start(what, settings=settings, on_event=on_event)

    def retry(self, result, *, which=RetrySelector(), settings=None, on_event=None):
        self.seen.append(("retry", settings))
        return super().retry(result, which=which, settings=settings, on_event=on_event)


def test_new_run_settings_are_used_by_the_next_start_and_retry_and_not_by_a_running_run(engines):
    from cendat.engine import RunSettings

    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "10"})
    case.on("data", Fatal(), where={"state": "44"})
    engine = SettingsSeen(engines(case))
    first, later = RunSettings(retries=3), RunSettings(retries=6)
    ctl = TabController(engine, Wakeups(), settings=first)
    try:
        ctl.start(case.query)
        assert gate.wait_entered(BOUND)
        ctl.use_settings(later)
        assert ctl.settings is later
        assert engine.seen == [("start", first)]  # the run going keeps what it started with
    finally:
        gate.release()
    drain_until(ctl, finished(ctl))
    assert ctl.last_state == RunState.INCOMPLETE
    ctl.retry()  # a retry of an earlier result
    assert engine.seen[-1] == ("retry", later)
    drain_until(ctl, finished(ctl))
    ctl.start(case.query)
    assert engine.seen[-1] == ("start", later)
    drain_until(ctl, finished(ctl))
    with pytest.raises(TypeError):
        ctl.use_settings({"retries": 1})
    ctl.close()


def test_a_retry_finishing_after_its_tab_closed(engines):
    gate = Gate("retry", safety_net=False)
    case = county_case()
    case.on("data", Fatal(), where={"state": "44"})
    case.on("data", Stall(gate, ignore_cancel=True), where={"state": "44"})
    engine = Recording(engines(case))
    ctl = TabController(engine, Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    old = ctl.result
    ctl.retry()
    assert gate.wait_entered(BOUND)
    t0 = time.monotonic()
    ctl.close()
    assert time.monotonic() - t0 < 1.0  # closing never waits for the run
    assert old.closed  # no longer current, no readers
    retry_run = engine.runs[-1]
    gate.release()
    assert retry_run.wait(BOUND)
    result = retry_run.result()
    assert wait_for(lambda: result.closed), "the retry's result was left open"
    with pytest.raises(ControllerError):
        ctl.start(case.query)


def test_a_run_that_ended_before_close_is_closed_by_close(engines):
    case = county_case()
    engine = Recording(engines(case))
    ctl = TabController(engine, Wakeups())
    ctl.start(case.query)
    run = engine.runs[0]
    assert run.wait(BOUND)
    ctl.close()  # never drained
    assert wait_for(lambda: run.result().closed)


def test_release_if_idle_during_an_export(engines, tmp_path):
    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    entered, go_on = threading.Event(), threading.Event()

    def export(result, token):
        entered.set()
        go_on.wait(BOUND)
        return result.view().to_csv(tmp_path / "out.csv", cancel=token)

    job = ctl.submit("export", export)
    assert entered.wait(BOUND)
    assert ctl.readers() == 1
    assert ctl.release_if_idle() is False
    assert not ctl.result.closed
    go_on.set()
    drain_job(ctl, job)
    assert ctl.readers() == 0
    assert job.error is None and (tmp_path / "out.csv").exists()
    result = ctl.result
    assert ctl.release_if_idle() is True
    assert result.closed and ctl.held.released
    assert ctl.release_if_idle() is False  # nothing left to release
    with pytest.raises(ControllerError):
        ctl.acquire()
    ctl.close()


def test_export_csv_writes_the_table_on_a_worker(engines, tmp_path):
    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    job = ctl.export_csv(tmp_path / "t.csv")
    drain_job(ctl, job)
    assert job.error is None, job.error
    assert job.value.rows == 8
    ctl.close()


def test_a_save_that_fails_for_lack_of_space_leaves_the_controller_usable(engines, tmp_path):
    """The writer (the app's store) runs out of space: the job fails with
    that error, the previous archive is left as the writer left it, no
    reader is left behind, and a later save succeeds."""
    case = county_case()
    calls = {"n": 0}

    def writer(result, folder):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        target = folder / f"save{calls['n']}"
        return result.save(target)

    ctl = TabController(engines(case), Wakeups(), archive_writer=writer)
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    target = tmp_path / "tab1"
    target.mkdir()

    def run_job(job):
        drain_job(ctl, job)
        assert ctl.readers() == 0
        return job

    first = run_job(ctl.save_archive(target))
    assert first.error is None
    before = sorted(p.relative_to(target).as_posix() for p in target.rglob("*"))
    failed = run_job(ctl.save_archive(target))
    assert isinstance(failed.error, OSError) and failed.error.errno == errno.ENOSPC
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*")) == before
    again = run_job(ctl.save_archive(target))
    assert again.error is None and (target / "save3" / "manifest.json").exists()
    with ctl.acquire() as reader:
        assert reader.result is ctl.result
    ctl.close()


def test_the_default_writer_is_the_engine_save(engines, tmp_path):
    from cendat.engine import load_result

    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    job = drain_job(ctl, ctl.save_archive(tmp_path / "a"))
    assert job.error is None
    loaded = load_result(tmp_path / "a")
    assert loaded.view().n_rows == ctl.result.view().n_rows
    loaded.close()
    ctl.close()


def test_cancel_and_close_never_wait_on_a_busy_worker(engines):
    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    entered, release = threading.Event(), threading.Event()

    def busy(result, token):
        entered.set()
        release.wait(BOUND)  # does not look at its token: a worker in one long step
        return "done"

    job = ctl.submit("sort", busy)
    assert entered.wait(BOUND)
    result = ctl.result
    t0 = time.monotonic()
    ctl.cancel()
    ctl.close()
    assert time.monotonic() - t0 < 0.5
    assert job.cancelled and not job.done.is_set()
    assert not result.closed  # the worker still reads it
    release.set()
    assert job.done.wait(BOUND)
    assert wait_for(lambda: result.closed)


def test_events_reach_the_controller_through_one_wake_up_per_drain(engines):
    case = county_case({f"{s:02d}": ["001"] for s in range(1, 20)})
    wake = Wakeups()
    ctl = TabController(engines(case), wake)
    ctl.start(case.query)
    assert ctl.run.wait(BOUND)
    assert wait_for(lambda: wake.count >= 1)
    before = wake.count
    time.sleep(0.05)  # events delivered meanwhile ask for no further wake-up until a drain
    assert wake.count == before
    drain_until(ctl, finished(ctl))
    ctl.close()


def test_a_message_from_another_tab_is_ignored(engines):
    case = county_case()
    ctl = TabController(engines(case), Wakeups())
    ctl._post(Message(ctl.instance + 1000, 1, None, "progress", _progress(3)))
    assert ctl.drain().ignored == 1 and ctl.progress is None
    ctl.close()


def test_events_dropped_by_the_engine_are_counted(engines):
    gate = Gate("held", safety_net=False)
    case = county_case()
    case.on("data", Stall(gate), where={"state": "44"})
    engine = Recording(engines(case))
    ctl = TabController(engine, Wakeups())
    try:
        ctl.start(case.query)
        assert gate.wait_entered(BOUND)
        run_id = engine.runs[0].id
        engine.callbacks[0](EventsDropped(run_id=run_id, seq=50, at=0.0, count=7))
        update = ctl.drain()
        assert update.dropped >= 7 and ctl.dropped_events >= 7
    finally:
        gate.release()
    drain_until(ctl, finished(ctl))
    ctl.close()


def test_a_result_is_stale_exactly_when_the_digest_of_the_query_differs(engines):
    case = county_case()
    other = county_case({"10": ["001"]}).query
    ctl = TabController(engines(case), Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    assert not ctl.result_is_stale
    ctl.edit(None)  # the draft no longer compiles: the result belongs to an earlier query
    assert ctl.result_is_stale
    ctl.edit(case.query)  # the same query again: current again
    assert not ctl.result_is_stale
    ctl.edit(other)
    assert ctl.result_is_stale
    ctl.edit(type(case.query).from_json(case.query.to_json()))  # an equal query, another object
    assert not ctl.result_is_stale
    ctl.close()


def test_a_run_in_between_makes_its_own_query_current(engines):
    case = county_case()
    small = county_case({"10": ["001"]})
    engine = ReferenceEngine(Scenario(case, small), Credential(TEST_KEY))
    ctl = TabController(engine, Wakeups())
    ctl.start(case.query)
    drain_until(ctl, finished(ctl))
    ctl.start(small.query)
    drain_until(ctl, finished(ctl))
    assert not ctl.result_is_stale
    ctl.edit(case.query)  # the query of the result before: no longer the one on screen
    assert ctl.result_is_stale
    ctl.edit(small.query)
    assert not ctl.result_is_stale
    ctl.close()
    engine.close(timeout=5)
