"""The app's job runner: no Qt. Jobs are held at events the tests set."""

import threading
import time
from concurrent.futures import Future

import pytest

from cendat_gui.jobs import GENERAL, PAGES, JobRunner, Owner

BOUND = 10.0


class Wakes:
    def __init__(self):
        self.count = 0
        self.event = threading.Event()

    def __call__(self):
        self.count += 1
        self.event.set()


def drain_until(runner, predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runner.drain()
        if predicate():
            return True
        time.sleep(0.005)
    runner.drain()
    return predicate()


@pytest.fixture
def runner():
    wakes = Wakes()
    r = JobRunner(wakes, workers=2)
    r.wakes = wakes
    yield r
    r.close(timeout=2)


def test_a_job_runs_off_the_callers_thread_and_ends_on_the_drain(runner):
    seen = []
    caller = threading.current_thread().name
    handle = runner.submit("work", lambda token: threading.current_thread().name, seen.append)
    assert handle.done.wait(BOUND)
    assert seen == []  # nothing is delivered until the window's thread drains
    assert runner.wakes.event.wait(BOUND)
    assert runner.drain() == 1
    assert seen[0].ok and seen[0].value != caller and seen[0].value in runner.thread_names


def test_many_outcomes_before_a_drain_ask_for_one_wake_up(runner):
    gate = threading.Event()
    handles = [runner.submit(f"j{k}", lambda token: gate.wait(BOUND)) for k in range(6)]
    gate.set()
    for h in handles:
        assert h.done.wait(BOUND)
    assert runner.wakes.count == 1
    runner.drain()
    assert runner.submit("again", lambda token: 1).done.wait(BOUND)
    assert wait(lambda: runner.wakes.count == 2)


def wait(predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_an_error_is_delivered_not_raised(runner):
    seen = []

    def boom(token):
        raise ValueError("no")

    runner.submit("boom", boom, seen.append)
    assert drain_until(runner, lambda: seen)
    assert isinstance(seen[0].error, ValueError) and not seen[0].ok


def test_a_job_finishing_after_its_owner_has_gone(runner):
    owner = Owner("tab")
    entered, release = threading.Event(), threading.Event()
    seen, dropped = [], []

    def work(token):
        entered.set()
        release.wait(BOUND)
        return "a result"

    handle = runner.submit("load", work, seen.append, owner=owner, on_drop=dropped.append)
    assert entered.wait(BOUND)
    owner.close()
    assert handle.cancelled  # its token says so; the work did not look
    release.set()
    assert handle.done.wait(BOUND)
    assert drain_until(runner, lambda: dropped)
    assert seen == []  # never called after its owner went
    assert dropped == ["a result"]  # the value nobody will see is handed back to be closed
    # A job submitted for a closed owner never runs.
    ran = []
    late = runner.submit("late", lambda token: ran.append(1), seen.append, owner=owner)
    assert late.done.is_set() and late.outcome.cancelled and ran == []


def test_cancel_during_a_job(runner):
    entered = threading.Event()
    seen = []

    def work(token):
        entered.set()
        assert token.wait(BOUND)  # a cancellable step: ends as soon as it is cancelled
        raise RuntimeError("stopped")

    handle = runner.submit("sort", work, seen.append)
    assert entered.wait(BOUND)
    handle.cancel()
    assert drain_until(runner, lambda: seen)
    assert seen[0].cancelled and not seen[0].ok


def test_close_with_jobs_running_and_waiting():
    runner = JobRunner(lambda: None, workers=1)
    entered, release = threading.Event(), threading.Event()
    seen, dropped, abandoned = [], [], []

    def busy(token):
        entered.set()
        release.wait(BOUND)
        return "late value"

    running = runner.submit("busy", busy, seen.append, on_drop=dropped.append)
    waiting = runner.submit("waiting", lambda token: "never", seen.append)
    runner.execute("queued", lambda: abandoned.append("ran"), lambda: abandoned.append("abandoned"))
    assert entered.wait(BOUND)
    runner.close(timeout=0)
    assert waiting.done.is_set() and waiting.outcome.cancelled  # never started
    assert abandoned == ["abandoned"]  # a queued function's clean-up ran instead of it
    release.set()
    assert running.done.wait(BOUND)
    assert seen == [] and runner.drain() == 0
    assert dropped == ["late value"]
    with pytest.raises(RuntimeError):
        runner.execute("after", lambda: None)
    after = runner.submit("after", lambda token: 1)
    assert after.outcome.cancelled
    runner.close()  # twice is harmless


def test_execute_runs_on_the_pool_and_reports_nothing(runner):
    done = threading.Event()
    names = []

    def fn():
        names.append(threading.current_thread().name)
        done.set()

    runner.execute("fn", fn)
    assert done.wait(BOUND)
    assert names[0] in runner.thread_names


def test_pages_never_wait_behind_slow_work(runner):
    """Every general worker is held; a page fetch still runs at once, on the
    page lane."""
    release = threading.Event()
    held = [runner.submit(f"slow{k}", lambda token: release.wait(BOUND)) for k in range(2)]
    assert wait(lambda: runner.busy() == 2)
    page_done = threading.Event()
    names = []

    def page():
        names.append(threading.current_thread().name)
        page_done.set()

    runner.page_executor()(page)
    try:
        assert page_done.wait(BOUND)
        assert names[0] in runner.page_thread_names
    finally:
        release.set()
    for h in held:
        assert h.done.wait(BOUND)


def test_pages_are_taken_newest_first():
    runner = JobRunner(lambda: None, workers=1, page_workers=1)
    try:
        hold, entered = threading.Event(), threading.Event()
        order = []

        def first():
            entered.set()
            hold.wait(BOUND)

        run = runner.page_executor()
        run(first)
        assert entered.wait(BOUND)
        done = threading.Event()
        for k in range(3):
            run(lambda k=k: (order.append(k), done.set() if k == 0 else None))
        hold.set()
        assert done.wait(BOUND)
        assert order == [2, 1, 0]
    finally:
        runner.close(timeout=2)


def test_a_future_is_delivered_without_holding_a_worker(runner):
    future = Future()
    seen = []
    runner.watch("key", future, seen.append)
    # Both workers stay free while the future is pending.
    results = [runner.submit(f"j{k}", lambda token: k) for k in range(2)]
    for r in results:
        assert r.done.wait(BOUND)
    future.set_result("stored")
    assert drain_until(runner, lambda: seen)
    assert seen[0].value == "stored"


def test_wake_up_given_later_announces_what_waited():
    runner = JobRunner(None, workers=1)
    try:
        assert runner.submit("early", lambda token: 1, lambda o: None).done.wait(BOUND)
        wakes = Wakes()
        runner.set_wakeup(wakes)
        assert wakes.count == 1
        assert runner.drain() == 1
    finally:
        runner.close()


def test_cleanup_runs_exactly_once_whenever_on_done_will_not():
    """Four ways a job's on_done is not called; each runs its cleanup once.
    (When on_done is called, cleanup is the caller's to do there.)"""
    runner = JobRunner(lambda: None, workers=1)
    counts = {}

    def cleanup(name):
        return lambda: counts.__setitem__(name, counts.get(name, 0) + 1)

    try:
        # The owner had gone before it was submitted.
        gone = Owner("gone")
        gone.close()
        runner.submit("a", lambda token: 1, lambda o: None, owner=gone, cleanup=cleanup("owner gone at submit"))
        # The owner goes while it runs; on_done is suppressed at the drain.
        owner = Owner("tab")
        entered, release = threading.Event(), threading.Event()
        running = runner.submit("b", lambda token: (entered.set(), release.wait(BOUND)), lambda o: None, owner=owner,
                                cleanup=cleanup("owner gone while running"))
        assert entered.wait(BOUND)
        owner.close()
        release.set()
        assert running.done.wait(BOUND)
        assert drain_until(runner, lambda: counts.get("owner gone while running") == 1)
        # Queued behind a job that holds the only worker, then the runner shuts down.
        hold, held = threading.Event(), threading.Event()
        blocker = runner.submit("hold", lambda token: (held.set(), hold.wait(BOUND)))
        assert held.wait(BOUND)
        runner.submit("c", lambda token: 1, lambda o: None, cleanup=cleanup("queued at shutdown"))
        runner.close(timeout=0)
        hold.set()
        assert blocker.done.wait(BOUND)
        # Submitted after the runner closed.
        runner.submit("d", lambda token: 1, lambda o: None, cleanup=cleanup("runner closed"))
    finally:
        runner.close(timeout=2)
    assert counts == {"owner gone at submit": 1, "owner gone while running": 1, "queued at shutdown": 1,
                      "runner closed": 1}


# --------------------------------------------------------------------------
# Work per wake-up is bounded
# --------------------------------------------------------------------------


def test_a_drain_is_bounded_and_asks_once_for_the_rest():
    wakes = Wakes()
    runner = JobRunner(wakes, workers=1)
    try:
        seen = []
        handles = [runner.submit(f"j{k}", lambda token, k=k: k, seen.append) for k in range(10)]
        for h in handles:
            assert h.done.wait(BOUND)
        assert wakes.count == 1
        assert runner.drain(limit=4) == 4
        assert wakes.count == 2  # one further wake-up for the rest
        assert runner.drain(limit=4) == 4 and wakes.count == 3
        assert runner.drain(limit=4) == 2 and wakes.count == 3  # emptied: nothing more asked
        assert [o.value for o in seen] == list(range(10))
    finally:
        runner.close(timeout=2)


def test_an_outcome_arriving_while_the_continuation_is_armed_is_kept_and_asks_nothing_more():
    wakes = Wakes()
    runner = JobRunner(wakes, workers=1)
    try:
        seen = []
        for h in [runner.submit(f"j{k}", lambda token, k=k: k, seen.append) for k in range(3)]:
            assert h.done.wait(BOUND)
        go = threading.Event()
        late = runner.submit("late", lambda token: (go.wait(BOUND), "late")[1], seen.append)

        def arming():
            go.set()  # the late job ends exactly while the continuation is being armed
            assert late.done.wait(BOUND)

        runner._on_rearm = arming
        before = wakes.count
        runner.drain(limit=1)
        runner._on_rearm = None
        assert wakes.count == before + 1  # one continuation, not two
        while runner.drain(limit=1):
            pass
        assert [o.value for o in seen] == [0, 1, 2, "late"]  # nothing lost
        assert wakes.count == before + 3  # one per drain that left work behind, never doubled
    finally:
        runner.close(timeout=2)


def test_an_owner_gone_cleanup_in_a_bounded_drain_is_never_dropped():
    runner = JobRunner(lambda: None, workers=1)
    try:
        owner = Owner("tab")
        cleaned = []
        handles = [runner.submit(f"j{k}", lambda token: k, lambda o: None, owner=owner,
                                 cleanup=lambda k=k: cleaned.append(k)) for k in range(5)]
        for h in handles:
            assert h.done.wait(BOUND)
        owner.close()
        while runner.drain(limit=2) or runner._done:
            pass
        assert wait(lambda: sorted(cleaned) == [0, 1, 2, 3, 4])
    finally:
        runner.close(timeout=2)


# --------------------------------------------------------------------------
# The page lane as the table model's executor: submit(fn) -> future
# --------------------------------------------------------------------------


class ModelDouble:
    """What the table model does with its executor: submit a fetch, keep
    its future, cancel it when no longer needed, and learn of every
    ending through a done-callback."""

    def __init__(self, executor):
        self.executor = executor
        self.endings = []

    def fetch(self, name, fn):
        future = self.executor.submit(fn)
        future.add_done_callback(lambda f: self.endings.append((name, "cancelled" if f.cancelled() else
                                                               "error" if f.exception() else f.result())))
        return future


def _hold_page_lane(runner):
    entered, release = threading.Event(), threading.Event()
    runner.page_executor()(lambda: (entered.set(), release.wait(BOUND)))
    assert entered.wait(BOUND)
    return release


def test_a_page_fetch_runs_and_its_future_says_so():
    runner = JobRunner(lambda: None, workers=1)
    try:
        model = ModelDouble(runner.page_executor())
        future = model.fetch("p1", lambda: "rows")
        assert future.result(BOUND) == "rows"
        assert wait(lambda: model.endings == [("p1", "rows")])
        failing = model.fetch("p2", lambda: 1 / 0)
        assert isinstance(failing.exception(BOUND), ZeroDivisionError)
        assert wait(lambda: ("p2", "error") in model.endings)
    finally:
        runner.close(timeout=2)


def test_cancelling_a_queued_fetch_takes_it_out_of_the_lane():
    runner = JobRunner(lambda: None, workers=1)
    try:
        release = _hold_page_lane(runner)
        ran = []
        model = ModelDouble(runner.page_executor())
        future = model.fetch("p1", lambda: ran.append(1))
        assert len(runner._pending["pages"]) == 1
        assert future.cancel()
        assert runner._pending["pages"] == type(runner._pending["pages"])()  # really removed
        assert model.endings == [("p1", "cancelled")]  # the callback ran at once
        release.set()
        assert runner.wait_idle(BOUND) and ran == []
    finally:
        runner.close(timeout=2)


def test_a_fetch_queued_at_shutdown_ends_cancelled_and_a_late_one_is_refused():
    runner = JobRunner(lambda: None, workers=1)
    release = _hold_page_lane(runner)
    model = ModelDouble(runner.page_executor())
    future = model.fetch("p1", lambda: "never")
    runner.close(timeout=0)
    release.set()
    assert future.cancelled() and model.endings == [("p1", "cancelled")]
    with pytest.raises(RuntimeError):
        runner.page_executor().submit(lambda: None)  # a refusal: the model clears the page's pending columns
    runner.page_executor()(lambda: None)  # the plain callable swallows it


@pytest.mark.parametrize("lane", [GENERAL, PAGES])
@pytest.mark.parametrize("ends", ["returns", "raises"])
def test_an_idle_worker_lets_go_of_its_last_job(lane, ends, monkeypatch):
    import gc
    import logging
    import weakref

    # The test run's own log keeps the traceback of what is logged.
    monkeypatch.setattr(logging.getLogger("cendat_gui.jobs"), "disabled", True)

    class Big:
        pass

    def let_go(ref):
        gc.collect()
        return ref() is None

    runner = JobRunner(workers=1, page_workers=1)
    try:
        held, spare = Big(), Big()
        refs = [weakref.ref(held), weakref.ref(spare)]

        def work(value=held):
            assert ends == "returns"

        runner.execute("hold", work, lambda value=spare: value, lane=lane)
        del held, spare, work
        assert runner.wait_idle(5)
        # Let go of before it is idle: nothing else is sent to it.
        assert all(let_go(ref) for ref in refs)
    finally:
        assert runner.close(timeout=5)
