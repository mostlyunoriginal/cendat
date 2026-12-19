"""Closing an engine waits for every thread it started, within its timeout."""

import threading
import time

from cendat.contracts import RunState
from cendat.testing import Gate, ReferenceEngine, Scenario, Stall, county_case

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
        release.wait(10)

    run = e.start(case.query, on_event=stuck)
    assert blocked.wait(5) and gate.wait_entered(5)
    start = time.monotonic()
    left = e.close(timeout=0.3)
    assert 0.2 <= time.monotonic() - start < 5  # coarse timers on some systems
    assert run.state == RunState.CANCELLED
    assert len(left) == 1 and left[0].startswith("cendat-events-")
    assert any("gave up" in r.getMessage() for r in caplog.records)
    release.set()
    deadline = time.monotonic() + 5
    while ours(e) and time.monotonic() < deadline:
        time.sleep(0.01)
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
