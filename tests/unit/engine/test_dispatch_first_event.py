"""The first event a callback receives is RunStarted: a count of dropped
events never comes before it, and always comes before RunFinished."""

import pytest

from cendat.contracts import (
    AttemptFinished,
    EventsDropped,
    PhaseChanged,
    PlanReady,
    Progress,
    RunFinished,
    RunStarted,
    RunState,
    WorkFinished,
    event_problems,
)
from cendat.engine.dispatch import EventDispatcher

RUN = "r-0123456789abcdee"
ATTEMPTS = 5


def ev(cls, **kw):
    return cls(run_id=RUN, seq=1, at=0.0, **kw)


def whole_run():
    """A valid stream of a run of a query, as an engine emits it."""
    out = [ev(RunStarted, query_digest="sha256:00"), ev(PhaseChanged, phase="resolving"),
           ev(PhaseChanged, phase="planning"),
           ev(PlanReady, intents=1, work=1, requests_exact=1, requests_estimated=1),
           ev(PhaseChanged, phase="executing")]
    out += [ev(AttemptFinished, work_id="w000001", attempt=n, outcome="ok") for n in range(1, ATTEMPTS + 1)]
    out += [ev(WorkFinished, work_id="w000001", state="answered", rows=3),
            ev(Progress, done=1, total=1, estimated=False, rows=3),
            ev(PhaseChanged, phase="reconciling"), ev(PhaseChanged, phase="finishing"),
            ev(RunFinished, state=RunState.COMPLETED, complete=True)]
    return out


def deliver_queued(events, capacity, *, close=False):
    """Queue every event before delivery starts, then deliver them."""
    got = []
    d = EventDispatcher(RUN, got.append, capacity=capacity, start=False)
    for e in events:
        d.emit(e)
    d.start()
    if close:
        d.close()
    assert d.join(5)
    return got, d


@pytest.mark.parametrize("capacity", [1, 2, 3])
def test_a_whole_stream_queued_before_delivery_starts_with_run_started(capacity):
    got, d = deliver_queued(whole_run(), capacity)
    assert isinstance(got[0], RunStarted) and isinstance(got[-1], RunFinished)
    assert event_problems(got, "run_query") == []
    dropped = sum(e.count for e in got if isinstance(e, EventsDropped))
    delivered = sum(1 for e in got if isinstance(e, (AttemptFinished, WorkFinished)))
    assert dropped > 0 and dropped + delivered == ATTEMPTS + 1 == d.dropped_total + delivered
    last_drop = max(i for i, e in enumerate(got) if isinstance(e, EventsDropped))
    assert 0 < last_drop < len(got) - 1


def test_a_count_pending_at_run_started_is_reported_before_run_finished():
    events = [ev(RunStarted, query_digest="sha256:00")]
    events += [ev(AttemptFinished, work_id="w000001", attempt=n, outcome="ok") for n in range(1, 4)]
    events.append(ev(RunFinished, state=RunState.CANCELLED, complete=False))
    got, _ = deliver_queued(events, 1)
    assert [type(e).__name__ for e in got] == ["RunStarted", "EventsDropped", "RunFinished"]
    assert got[1].count == 3
    assert event_problems(got, "run") == []


def test_a_preview_queued_before_delivery_starts_with_run_started():
    events = [ev(RunStarted, query_digest="sha256:00"), ev(PhaseChanged, phase="resolving")]
    events += [ev(AttemptFinished, work_id="w000001", attempt=n, outcome="ok") for n in range(1, 4)]
    events += [ev(PhaseChanged, phase="planning"),
               ev(PlanReady, intents=1, work=1, requests_exact=1, requests_estimated=1)]
    got, d = deliver_queued(events, 1, close=True)
    assert isinstance(got[0], RunStarted) and isinstance(got[-1], PlanReady)
    assert sum(e.count for e in got if isinstance(e, EventsDropped)) == 3 == d.dropped_total
    assert event_problems(got, "preview") == []
