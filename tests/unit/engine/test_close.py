"""Closing an engine waits for every thread it started, within its timeout."""

import threading
import time

import pytest

from cendat.contracts import RunState
from cendat.testing import Gate, ReferenceEngine, Scenario, Stall, county_case

from .scheduling import delayed_threads  # noqa: F401 - the fixture, by name

#: Late thread entry and cleanup, when CENDAT_TEST_DELAY_THREADS is set.
pytestmark = pytest.mark.usefixtures("delayed_threads")

STATES = {"10": ["001", "003"], "44": ["001"]}


def ours(engine):
    return [t for t in threading.enumerate() if t.name.startswith(("cendat-run-", "cendat-events-")) and t.is_alive()]


def test_close_waits_for_a_finished_run_whose_callback_raises(key):
    case = county_case(STATES)
    e = ReferenceEngine(Scenario(case), key)
    started = threading.Event()

    def bad(event):
        started.set()
        time.sleep(0.01)  # slow enough that delivery outlives result()
        raise RuntimeError("broken front end")

    runs = [e.start(case.query, on_event=bad) for _ in range(3)]
    for r in runs:
        assert r.result(timeout=5).complete
    assert started.wait(5)
    assert e.close(timeout=10) == ()
    assert ours(e) == []


def test_close_waits_for_a_slow_callback_that_finishes_in_time(key):
    case = county_case(STATES)
    e = ReferenceEngine(Scenario(case), key)
    seen = []

    def slow(event):
        time.sleep(0.02)
        seen.append(event)

    run = e.start(case.query, on_event=slow)
    run.result(timeout=5)
    assert e.close(timeout=10) == ()
    assert ours(e) == [] and type(seen[-1]).__name__ == "RunFinished"


def test_close_gives_up_on_a_callback_blocked_past_the_timeout_and_says_so(key, caplog):
    case = county_case(STATES)
    gate = Gate()
    case.on("data", Stall(gate))
    e = ReferenceEngine(Scenario(case), key)
    blocked = threading.Event()
    release = threading.Event()

    def stuck(event):
        blocked.set()
        release.wait(60)

    run = e.start(case.query, on_event=stuck)
    assert blocked.wait(60) and gate.wait_entered(60)
    start = time.monotonic()
    left = e.close(timeout=0.3)
    took = time.monotonic() - start
    # close() waited its timeout (a lower bound, coarse timers allowed for),
    # then returned while the callback was still blocked (it is released
    # only below), naming the delivery thread it gave up on. What else was
    # still ending at the deadline (the run, its dropped send, the timer)
    # may be named too.
    assert took >= 0.2 and took < 60  # the upper bound guards against a hang only
    delivery = [n for n in left if n.startswith("cendat-events-")]
    assert not release.is_set() and len(delivery) == 1
    assert {n.split("-")[1] for n in left} <= {"events", "run", "send", "timer"}
    assert any(t.name == delivery[0] and t.is_alive() for t in threading.enumerate())
    assert run.wait(60) and run.state == RunState.CANCELLED
    assert any("gave up" in r.getMessage() for r in caplog.records)
    release.set()
    # Once the callback returns, everything ends: the next close() says so,
    # having joined every thread of the engine.
    assert e.close(timeout=60) == () and e.supervisor.state == "closed"
    assert ours(e) == []


def test_close_also_waits_for_runs_pruned_from_the_registry(key):
    case = county_case(STATES)
    e = ReferenceEngine(Scenario(case), key)

    def slow(event):
        time.sleep(0.005)

    for _ in range(4):  # each start prunes runs that have ended
        e.start(case.query, on_event=slow).result(timeout=5)
    assert e.close(timeout=10) == ()
    assert ours(e) == []
