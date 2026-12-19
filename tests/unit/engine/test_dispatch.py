"""The event dispatcher: order, delivery classes, failures, and never
blocking a producer."""

import logging
import threading
import time

import pytest

from cendat.contracts import (
    AttemptFinished,
    EventsDropped,
    Issue,
    Notice,
    PhaseChanged,
    Progress,
    RunFinished,
    RunStarted,
    RunState,
    ThrottleChanged,
    WorkFinished,
)
from cendat.engine import EventDispatcher

RUN = "r-0123456789abcdef"


def ev(cls, **kw):
    return cls(run_id=RUN, seq=1, at=0.0, **kw)


def attempt(n=1):
    return ev(AttemptFinished, work_id="w000001", attempt=n, outcome="ok")


def progress(done, total=100):
    return ev(Progress, done=done, total=total, estimated=False)


def finished():
    return ev(RunFinished, state=RunState.COMPLETED, complete=True)


class Gated:
    """A callback that blocks on its first event until released."""

    def __init__(self):
        self.events = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.threads = set()

    def __call__(self, event):
        self.threads.add(threading.get_ident())
        if not self.entered.is_set():
            self.entered.set()
            assert self.release.wait(5)
        self.events.append(event)


def test_events_arrive_in_order_with_contiguous_seq_on_one_other_thread():
    got = []
    threads = set()

    def cb(e):
        threads.add(threading.get_ident())
        got.append(e)

    d = EventDispatcher(RUN, cb)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    for phase in ("resolving", "planning", "executing"):
        d.emit(ev(PhaseChanged, phase=phase))
    for n in range(1, 6):
        d.emit(attempt(n))
    d.emit(finished())
    assert d.join(5)
    assert [e.seq for e in got] == list(range(1, 11))
    assert isinstance(got[0], RunStarted) and isinstance(got[-1], RunFinished)
    assert [e.attempt for e in got if isinstance(e, AttemptFinished)] == [1, 2, 3, 4, 5]
    assert threads and threading.get_ident() not in threads and len(threads) == 1
    assert d.delivered == 10 and not d.active


def test_nothing_is_delivered_after_run_finished():
    got = []
    d = EventDispatcher(RUN, got.append)
    d.emit(finished())
    d.emit(attempt())
    d.emit(ev(PhaseChanged, phase="finishing"))
    assert d.join(5)
    assert len(got) == 1 and isinstance(got[0], RunFinished)


def test_a_producer_never_blocks_on_a_slow_callback_and_drops_are_counted():
    cb = Gated()
    d = EventDispatcher(RUN, cb, capacity=50)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    start = time.monotonic()
    for n in range(1, 20_001):
        d.emit(attempt(n))
    d.emit(ev(PhaseChanged, phase="executing"))
    d.emit(finished())
    assert time.monotonic() - start < 5.0  # far less in practice; the callback is still blocked throughout
    cb.release.set()
    assert d.join(5)
    kinds = [type(e).__name__ for e in cb.events]
    delivered = sum(1 for e in cb.events if isinstance(e, AttemptFinished))
    dropped = sum(e.count for e in cb.events if isinstance(e, EventsDropped))
    assert delivered == 50 and delivered + dropped == 20_000
    assert kinds[-1] == "RunFinished" and "PhaseChanged" in kinds
    assert [e.seq for e in cb.events] == list(range(1, len(cb.events) + 1))
    assert d.dropped_total == dropped


def test_events_dropped_comes_before_the_next_event_delivered():
    cb = Gated()
    d = EventDispatcher(RUN, cb, capacity=2)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    for n in range(1, 6):
        d.emit(attempt(n))
    d.emit(ev(PhaseChanged, phase="executing"))
    d.emit(finished())
    cb.release.set()
    assert d.join(5)
    names = [type(e).__name__ for e in cb.events]
    # The queue held RunStarted's successor slots: two attempts, then the rest were dropped.
    assert names.count("AttemptFinished") == 1 or names.count("AttemptFinished") == 2
    i = names.index("EventsDropped")
    assert names[i + 1] in ("PhaseChanged", "AttemptFinished")
    assert sum(e.count for e in cb.events if isinstance(e, EventsDropped)) + names.count("AttemptFinished") == 5


def test_coalesced_progress_keeps_only_the_latest_and_the_last_is_exact():
    cb = Gated()
    d = EventDispatcher(RUN, cb)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    for done in range(101):
        d.emit(progress(done))
    for limit in (8, 4, 2):
        d.emit(ev(ThrottleChanged, limit=limit, reason="429"))
    d.emit(finished())
    cb.release.set()
    assert d.join(5)
    progresses = [e for e in cb.events if isinstance(e, Progress)]
    throttles = [e for e in cb.events if isinstance(e, ThrottleChanged)]
    assert [p.done for p in progresses] == [100]
    assert [t.limit for t in throttles] == [2]


def test_progress_is_paced_to_the_interval_but_never_lost():
    now = [0.0]
    got = []
    d = EventDispatcher(RUN, got.append, progress_interval=10.0, pace_clock=lambda: now[0])
    d.emit(progress(1))
    deadline = time.monotonic() + 5
    while not got and time.monotonic() < deadline:
        time.sleep(0.001)
    d.emit(progress(2))
    d.emit(progress(3))
    time.sleep(0.05)
    assert [p.done for p in got] == [1]  # the next is held until the interval passes
    d.emit(finished())  # ...or until the run finishes
    assert d.join(5)
    assert [getattr(e, "done", None) for e in got] == [1, 3, None]


def test_progress_is_released_when_its_interval_passes():
    got = []
    d = EventDispatcher(RUN, got.append, progress_interval=0.02)
    d.emit(progress(1))
    deadline = time.monotonic() + 5
    while not got and time.monotonic() < deadline:
        time.sleep(0.001)
    d.emit(progress(2))
    while len(got) < 2 and time.monotonic() < deadline:
        time.sleep(0.005)
    d.emit(finished())
    assert d.join(5)
    assert [getattr(e, "done", None) for e in got][:2] == [1, 2]


def test_notices_are_capped_and_the_rest_counted():
    cb = Gated()
    d = EventDispatcher(RUN, cb, notice_cap=3)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    for k in range(10):
        d.emit(ev(Notice, issue=Issue(code="scope.code_returned_nothing", message=f"n{k}")))
    d.emit(finished())
    cb.release.set()
    assert d.join(5)
    notices = [e for e in cb.events if isinstance(e, Notice)]
    assert [n.issue.message for n in notices] == ["n0", "n1", "n2"]
    assert sum(e.count for e in cb.events if isinstance(e, EventsDropped)) == 7


def test_a_callback_that_raises_is_logged_once_and_switched_off_after_ten(caplog):
    calls = []

    def bad(e):
        calls.append(e)
        raise RuntimeError("boom")

    d = EventDispatcher(RUN, bad)
    with caplog.at_level(logging.WARNING, logger="cendat.engine"):
        for n in range(1, 31):
            d.emit(ev(WorkFinished, work_id=f"w{n:06d}", state="answered"))
        d.emit(finished())
        assert d.join(5)
    assert len(calls) == 10
    assert d.failures == 10 and not d.active
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(errors) == 1 and errors[0].exc_info is not None
    assert len(warnings) == 1 and "switched off" in warnings[0].getMessage()
    d.emit(attempt())  # harmless once switched off


def test_a_callback_that_raises_a_few_times_keeps_receiving():
    calls = []

    def flaky(e):
        calls.append(e)
        if len(calls) <= 3:
            raise ValueError("x")

    d = EventDispatcher(RUN, flaky)
    for n in range(1, 6):
        d.emit(attempt(n))
    d.emit(finished())
    assert d.join(5)
    assert len(calls) == 6 and d.failures == 3 and d.delivered == 3


def test_without_a_callback_there_is_no_thread_and_emit_is_free():
    d = EventDispatcher(RUN, None)
    d.emit(attempt())
    d.emit(finished())
    d.emit(attempt())
    assert d.join(0) and d.emitted == 2 and not d.active


def test_close_ends_a_stream_without_run_finished():
    got = []
    d = EventDispatcher(RUN, got.append)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    d.close()
    d.emit(attempt())
    assert d.join(5)
    assert [type(e).__name__ for e in got] == ["RunStarted"]


def test_emit_takes_events_only():
    d = EventDispatcher(RUN, None)
    with pytest.raises(TypeError):
        d.emit("not an event")
