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
from cendat.engine.dispatch import EventDispatcher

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
            assert self.release.wait(60)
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
    assert cb.entered.wait(60)

    def produce():
        for n in range(1, 20_001):
            d.emit(attempt(n))
        d.emit(ev(PhaseChanged, phase="executing"))
        d.emit(finished())

    producer = threading.Thread(target=produce, name="test-producer")
    producer.start()
    producer.join(60)  # a guard against a hang only
    # Every emit returned while the callback was still held on the first
    # event: the producer never waited for it.
    assert not producer.is_alive() and not cb.release.is_set() and cb.events == []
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
        d.emit(ev(ThrottleChanged, host="api.census.gov", limit=limit, reason="429"))
    d.emit(finished())
    cb.release.set()
    assert d.join(5)
    progresses = [e for e in cb.events if isinstance(e, Progress)]
    throttles = [e for e in cb.events if isinstance(e, ThrottleChanged)]
    assert [p.done for p in progresses] == [100]
    assert [t.limit for t in throttles] == [2]


class _Counted:
    """A callback that records events and signals each one."""

    def __init__(self):
        self.got = []
        self.cond = threading.Condition()

    def __call__(self, event):
        with self.cond:
            self.got.append(event)
            self.cond.notify_all()

    def wait_for(self, n, timeout=10.0):
        with self.cond:
            return self.cond.wait_for(lambda: len(self.got) >= n, timeout)


def _until(predicate, timeout=10.0):
    """Wait, looking every millisecond, until ``predicate()`` holds: a
    barrier on a state no event announces."""
    pause = threading.Event()
    for _ in range(int(timeout * 1000)):
        if predicate():
            return True
        pause.wait(0.001)
    return predicate()


def test_progress_is_paced_to_the_interval_but_never_lost():
    now = [0.0]  # the injected pacing clock: it never moves here
    cb = _Counted()
    d = EventDispatcher(RUN, cb, progress_interval=10.0, pace_clock=lambda: now[0])
    d.emit(progress(1))
    assert cb.wait_for(1)
    d.emit(progress(2))
    d.emit(progress(3))
    # The delivery thread has set the newest Progress aside (``_held``), or,
    # were it not paced, delivered it: either is seen, and then judged.
    assert _until(lambda: d._held is not None or len(cb.got) > 1)
    assert [p.done for p in cb.got] == [1]  # the next is held until the interval passes
    d.emit(finished())  # ...or until the run finishes
    assert d.join(5)
    assert [getattr(e, "done", None) for e in cb.got] == [1, 3, None]


def test_progress_is_released_when_its_interval_passes():
    now = [0.0]  # the injected pacing clock, moved by the test
    cb = _Counted()
    d = EventDispatcher(RUN, cb, progress_interval=0.05, pace_clock=lambda: now[0])
    d.emit(progress(1))
    assert cb.wait_for(1)
    d.emit(progress(2))
    assert _until(lambda: d._held is not None or len(cb.got) > 1)
    assert [p.done for p in cb.got] == [1]  # set aside: its interval has not passed
    now[0] = 1.0  # the interval passes; the delivery thread looks again within it
    assert cb.wait_for(2), "a Progress whose interval passed was not released"
    assert [p.done for p in cb.got] == [1, 2]
    d.emit(finished())
    assert d.join(5)
    assert [getattr(e, "done", None) for e in cb.got] == [1, 2, None]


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
    # The traceback is in the message, already redacted: never as exc_info,
    # which a handler would format from the raw exception.
    assert len(errors) == 1 and errors[0].exc_info is None
    assert "Traceback" in errors[0].getMessage() and "RuntimeError: boom" in errors[0].getMessage()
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


# --------------------------------------------------------------------------
# Robust delivery, order and time
# --------------------------------------------------------------------------


@pytest.mark.parametrize("exc", [SystemExit(2), KeyboardInterrupt(), GeneratorExit(), ValueError("x")], ids=lambda e: type(e).__name__)
def test_a_callback_raising_any_base_exception_never_stops_delivery(exc):
    calls = []

    def cb(e):
        calls.append(e)
        if len(calls) == 1:
            raise exc

    d = EventDispatcher(RUN, cb)
    d.emit(attempt(1))
    d.emit(attempt(2))
    d.emit(finished())
    assert d.join(5)
    assert len(calls) == 3 and d.failures == 1 and d.stop_reason == "finished" and d.stopped


def test_a_failure_inside_logging_never_stops_delivery():
    class Raising(logging.Filter):
        def filter(self, record):
            raise RuntimeError("logging is broken")

    log = logging.getLogger("cendat.engine")
    f = Raising()
    log.addFilter(f)
    try:
        calls = []

        def bad(e):
            calls.append(e)
            raise RuntimeError("boom")

        d = EventDispatcher(RUN, bad, failure_limit=2)
        for n in range(1, 4):
            d.emit(attempt(n))
        d.emit(finished())
        assert d.join(5)
    finally:
        log.removeFilter(f)
    assert len(calls) == 2 and d.stop_reason == "switched_off" and not d.active


def test_a_callback_exception_carrying_the_key_is_logged_redacted(caplog):
    from cendat.engine import Credential

    key = "AbCdEf0123456789AbCdEf0123456789"

    def bad(e):
        raise RuntimeError(f"oops {key} and {key.lower()}")

    d = EventDispatcher(RUN, bad, redact=Credential(key).redact)
    with caplog.at_level(logging.DEBUG, logger="cendat"):
        d.emit(attempt())
        d.emit(finished())
        assert d.join(5)
    text = "\n".join(r.getMessage() for r in caplog.records) + caplog.text
    assert "[redacted]" in text and key.lower() not in text.lower()


def test_callers_can_tell_why_delivery_stopped():
    d = EventDispatcher(RUN, None)
    assert d.stopped and d.stop_reason == "no_callback"
    d = EventDispatcher(RUN, lambda e: None)
    assert not d.stopped and d.stop_reason is None
    d.emit(finished())
    assert d.join(5) and d.stopped and d.stop_reason == "finished"
    d = EventDispatcher(RUN, lambda e: None)
    d.close()
    assert d.join(5) and d.stop_reason == "closed"
    d = EventDispatcher(RUN, lambda e: None, start=False)
    d.emit(attempt())
    d.close()
    assert d.join(0) and d.stopped and d.stop_reason == "closed"
    d.start()  # too late: nothing is delivered and no thread starts
    assert not d.thread.is_alive()
    cb = Gated()
    d = EventDispatcher(RUN, cb)
    d.emit(attempt(1))
    assert cb.entered.wait(5)
    d.emit(attempt(2))
    d.shutdown("error")
    cb.release.set()
    assert d.join(5) and d.stop_reason == "error" and len(cb.events) == 1


def test_at_never_decreases_across_delivered_events():
    cb = Gated()
    d = EventDispatcher(RUN, cb)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    d.emit(AttemptFinished(run_id=RUN, seq=1, at=5.0, work_id="w000001", attempt=1, outcome="ok"))
    d.emit(AttemptFinished(run_id=RUN, seq=1, at=3.0, work_id="w000002", attempt=1, outcome="ok"))
    d.emit(RunFinished(run_id=RUN, seq=1, at=4.0, state=RunState.COMPLETED, complete=True))
    cb.release.set()
    assert d.join(5)
    ats = [e.at for e in cb.events]
    assert ats == sorted(ats) and ats[-3:] == [5.0, 5.0, 5.0]


def test_a_coalesced_event_takes_the_place_of_its_latest_emission():
    cb = Gated()
    d = EventDispatcher(RUN, cb)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    d.emit(Progress(run_id=RUN, seq=1, at=1.0, done=1, total=9, estimated=False))
    d.emit(AttemptFinished(run_id=RUN, seq=1, at=2.0, work_id="w000001", attempt=1, outcome="ok"))
    d.emit(Progress(run_id=RUN, seq=1, at=3.0, done=2, total=9, estimated=False))
    d.emit(ev(ThrottleChanged, host="api.census.gov", limit=4, reason="429"))
    d.emit(finished())
    cb.release.set()
    assert d.join(5)
    names = [type(e).__name__ for e in cb.events]
    assert names == ["RunStarted", "AttemptFinished", "Progress", "ThrottleChanged", "RunFinished"]
    assert [e.done for e in cb.events if isinstance(e, Progress)] == [2]
    ats = [e.at for e in cb.events]
    assert ats == sorted(ats)


def test_a_paced_progress_never_holds_back_later_events():
    now = [0.0]
    got = []
    delivered = threading.Event()

    def cb(e):
        got.append(e)
        delivered.set()

    d = EventDispatcher(RUN, cb, progress_interval=10.0, pace_clock=lambda: now[0])
    d.emit(progress(1))
    assert delivered.wait(5)
    delivered.clear()
    d.emit(progress(2))
    d.emit(attempt(1))
    assert delivered.wait(5)
    deadline = time.monotonic() + 60  # a guard against a hang only
    while not any(isinstance(e, AttemptFinished) for e in got) and time.monotonic() < deadline:
        time.sleep(0.001)
    assert [type(e).__name__ for e in got] == ["Progress", "AttemptFinished"]  # the progress is set aside
    d.emit(progress(3))  # replaces what is set aside
    d.emit(finished())
    assert d.join(5)
    assert [getattr(e, "done", type(e).__name__) for e in got] == [1, "AttemptFinished", 3, "RunFinished"]


def test_capacity_bounds_only_droppable_events():
    cb = Gated()
    d = EventDispatcher(RUN, cb, capacity=2, notice_cap=3)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    for _ in range(5):
        d.emit(ev(PhaseChanged, phase="executing"))
    for n in range(1, 6):
        d.emit(attempt(n))
    for k in range(3):
        d.emit(ev(Notice, issue=Issue(code="scope.code_returned_nothing", message=f"n{k}")))
    d.emit(progress(1))
    d.emit(finished())
    cb.release.set()
    assert d.join(5)
    names = [type(e).__name__ for e in cb.events]
    assert names.count("PhaseChanged") == 5 and names.count("Notice") == 3 and names.count("Progress") == 1
    assert names.count("AttemptFinished") == 0  # the queue already held more than capacity
    assert sum(e.count for e in cb.events if isinstance(e, EventsDropped)) == 5


def test_superseded_coalesced_slots_do_not_pile_up():
    cb = Gated()
    d = EventDispatcher(RUN, cb)
    d.emit(ev(RunStarted, query_digest="sha256:00"))
    assert cb.entered.wait(5)
    for k in range(5_000):
        d.emit(progress(k % 100))
        d.emit(ev(ThrottleChanged, host="api.census.gov", limit=1 + k % 8, reason="429"))
    assert len(d._queue) < 200
    d.emit(finished())
    cb.release.set()
    assert d.join(5)
    assert [type(e).__name__ for e in cb.events][-3:] == ["Progress", "ThrottleChanged", "RunFinished"]
