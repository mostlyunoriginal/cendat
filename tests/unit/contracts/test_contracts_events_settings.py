"""Run states, events and execution settings."""

import dataclasses

import pytest

from cendat.contracts import (
    AttemptFinished,
    Budgets,
    CoverageSummary,
    EngineSettings,
    Event,
    EventsDropped,
    Issue,
    Notice,
    PhaseChanged,
    PlanPolicy,
    PlanReady,
    Progress,
    QueryError,
    RetryScheduled,
    RetrySelector,
    RunFinished,
    RunSettings,
    RunStarted,
    RunState,
    ThrottleChanged,
    WorkAdded,
    WorkFinished,
    new_run_id,
)
from cendat.contracts.events import EVENT_TYPES

RUN = new_run_id()
BASE = dict(run_id=RUN, seq=1, at=0.25)
ISSUE = Issue(code="scope.code_returned_nothing", message="Code 999 returned nothing.")
SUMMARY = CoverageSummary(
    partitions=1, answered=1, empty=0, unresolved=0, split=0, geometry_unresolved=0, rows=3,
    rows_without_geometry=0, work=1, attempts=1, work_unresolved=0, complete=True, data_complete=True,
)

EXAMPLES = [
    RunStarted(**BASE, query_digest="sha256:" + "a" * 64),
    PhaseChanged(**BASE, phase="resolving"),
    PlanReady(**BASE, intents=2, work=5, requests_exact=4, requests_estimated=9, warnings=(ISSUE,)),
    WorkAdded(**BASE, parent="w000001", work=("w000010", "w000011")),
    AttemptFinished(**BASE, work_id="w000001", attempt=1, outcome="ok", status=200, rows=3, bytes=100, seconds=0.5),
    RetryScheduled(**BASE, work_id="w000001", attempt=1, delay=2.0, reason="HTTP 503"),
    WorkFinished(**BASE, work_id="w000001", state="answered", rows=3),
    ThrottleChanged(**BASE, host="api.census.gov", limit=16, reason="HTTP 429"),
    Progress(**BASE, done=3, total=10, estimated=True, rows=30, bytes=1000, failures=1),
    Notice(**BASE, issue=ISSUE),
    EventsDropped(**BASE, count=12),
    RunFinished(**BASE, state=RunState.COMPLETED, complete=True, summary=SUMMARY),
]

DELIVERY = {
    RunStarted: "always",
    PhaseChanged: "always",
    PlanReady: "always",
    WorkAdded: "droppable",
    AttemptFinished: "droppable",
    RetryScheduled: "droppable",
    WorkFinished: "droppable",
    ThrottleChanged: "coalesced",
    Progress: "coalesced",
    Notice: "capped",
    EventsDropped: "always",
    RunFinished: "always",
}


def test_every_event_type_has_an_example_and_a_delivery_rule():
    assert {type(e) for e in EXAMPLES} == set(EVENT_TYPES) == set(DELIVERY)


@pytest.mark.parametrize("event", EXAMPLES, ids=lambda e: type(e).__name__)
def test_events_are_frozen_and_marked(event):
    assert isinstance(event, Event)
    assert event.run_id == RUN and event.seq == 1 and event.at == 0.25
    assert type(event).delivery == DELIVERY[type(event)]
    assert event.droppable == (DELIVERY[type(event)] != "always")
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.seq = 2
    assert not hasattr(event, "__dict__")


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(run_id="run-1"),
        dict(seq=0),
        dict(seq=True),
        dict(at=-1.0),
        dict(at=float("nan")),
    ],
)
def test_event_header_rules(kwargs):
    fields = dict(BASE, phase="planning")
    fields.update(kwargs)
    with pytest.raises(ValueError):
        PhaseChanged(**fields)


@pytest.mark.parametrize(
    "cls, kwargs",
    [
        (RunStarted, dict(query_digest="abc")),
        (PhaseChanged, dict(phase="waiting")),
        (PlanReady, dict(intents=-1, work=0, requests_exact=0, requests_estimated=0)),
        (PlanReady, dict(intents=0, work=0, requests_exact=0, requests_estimated=0, warnings=("w",))),
        (WorkAdded, dict(parent="w000001", work=())),
        (WorkAdded, dict(parent="x", work=("w000002",))),
        (WorkAdded, dict(parent="w000001", work=("x",))),
        (AttemptFinished, dict(work_id="w000001", attempt=0, outcome="ok")),
        (AttemptFinished, dict(work_id="w000001", attempt=1, outcome="great")),
        (AttemptFinished, dict(work_id="w000001", attempt=1, outcome="ok", status="200")),
        (AttemptFinished, dict(work_id="w000001", attempt=1, outcome="ok", rows=-1)),
        (AttemptFinished, dict(work_id="w000001", attempt=1, outcome="ok", bytes=-1)),
        (RetryScheduled, dict(work_id="w000001", attempt=1, delay=-1, reason="x")),
        (RetryScheduled, dict(work_id="w000001", attempt=0, delay=1, reason="x")),
        (RetryScheduled, dict(work_id="w000001", attempt=1, delay=1, reason=None)),
        (WorkFinished, dict(work_id="w000001", state="done")),
        (WorkFinished, dict(work_id="w000001", state="answered", rows=-2)),
        (ThrottleChanged, dict(host="api.census.gov", limit=0, reason="x")),
        (ThrottleChanged, dict(host="", limit=1, reason="x")),
        (ThrottleChanged, dict(host="api.census.gov", limit=1, reason=5)),
        (Progress, dict(done=11, total=10, estimated=False)),
        (Progress, dict(done=1, total=10, estimated="yes")),
        (Notice, dict(issue="text")),
        (EventsDropped, dict(count=0)),
        (RunFinished, dict(state=RunState.EXECUTING, complete=False)),
        (RunFinished, dict(state=RunState.INCOMPLETE, complete=True)),
        (RunFinished, dict(state=RunState.COMPLETED, complete=True, summary="s")),
        (RunFinished, dict(state=RunState.FAILED, complete=False)),
        (RunFinished, dict(state=RunState.COMPLETED, complete=True, issues=(ISSUE,))),
        (RunFinished, dict(state=RunState.FAILED, complete=False, issues=("x",))),
        (RunFinished, dict(state="COMPLETED", complete=True)),
    ],
)
def test_event_field_rules(cls, kwargs):
    with pytest.raises(ValueError):
        cls(**BASE, **kwargs)


def test_failed_run_finished_carries_issues():
    event = RunFinished(**BASE, state=RunState.FAILED, complete=False, issues=(ISSUE,))
    assert event.issues == (ISSUE,) and event.summary is None


def test_run_states_are_ordered():
    assert RunState.PENDING < RunState.RESOLVING < RunState.PLANNED < RunState.EXECUTING
    assert all(s >= RunState.PLANNED for s in (RunState.EXECUTING, RunState.COMPLETED))
    assert [s.name for s in RunState if s.terminal] == ["COMPLETED", "INCOMPLETE", "CANCELLED", "FAILED"]


# Settings ------------------------------------------------------------------


def test_settings_defaults():
    assert EngineSettings().max_in_flight == 32 and EngineSettings().connect_timeout == 10.0
    rs = RunSettings()
    assert (rs.max_workers, rs.retries, rs.timeout, rs.deadline) == (25, 3, 30.0, 300.0)
    assert rs.plan == PlanPolicy() and rs.budgets == Budgets()
    assert RetrySelector().what == "all" and RetrySelector().partitions is None


@pytest.mark.parametrize(
    "cls, kwargs, n",
    [
        (EngineSettings, dict(max_in_flight=0), 1),
        (EngineSettings, dict(max_in_flight=None, connect_timeout=0), 2),
        (EngineSettings, dict(connect_timeout=float("inf")), 1),
        (RunSettings, dict(max_workers=None), 1),
        (RunSettings, dict(max_workers=1000, retries=-1, timeout=0, deadline=True), 4),
        (RunSettings, dict(timeout=60, deadline=30), 1),
        (RunSettings, dict(budgets={}, plan=None), 2),
        (Budgets, dict(rows=0, features=-5, work=1.5), 3),
        (RetrySelector, dict(what="everything"), 1),
        (RetrySelector, dict(partitions="p000001"), 1),
        (RetrySelector, dict(partitions=("p000001", "x", 3)), 2),
    ],
)
def test_settings_out_of_range(cls, kwargs, n):
    with pytest.raises(QueryError) as info:
        cls(**kwargs)
    assert [i.code for i in info.value.issues] == ["settings.out_of_range"] * n
    assert all(i.field == "settings" for i in info.value.issues)


def test_retry_selector_partitions():
    assert RetrySelector(what="data", partitions=["p000001", "p000001", "p000002.1"]).partitions == ("p000001", "p000002.1")
