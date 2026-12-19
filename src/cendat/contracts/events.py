"""Run states and the events a run delivers to its callback.

Every event carries ``run_id``, ``seq`` (1, 2, 3 ... per run) and ``at``
(seconds since the run started). Each event class says how it is delivered
under pressure in :attr:`Event.delivery`:

* ``"always"``: never dropped;
* ``"droppable"``: may be dropped and counted (reported by ``EventsDropped``);
* ``"coalesced"``: only the latest waits in the queue;
* ``"capped"``: the first hundred are delivered, the rest counted.

:attr:`Event.droppable` is true for every delivery but ``"always"``.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from typing import Any, ClassVar, Optional

from . import errors as E
from .coverage import ATTEMPT_OUTCOMES, WORK_STATES, CoverageSummary
from .ids import RUN_ID_RE, WORK_ID_RE

PHASES = ("resolving", "planning", "executing", "reconciling", "finishing")
DELIVERIES = ("always", "droppable", "coalesced", "capped")


class RunState(enum.IntEnum):
    """The states of a run, in order. The last four are terminal."""

    PENDING = 0
    RESOLVING = 1
    PLANNED = 2
    EXECUTING = 3
    COMPLETED = 4
    INCOMPLETE = 5
    CANCELLED = 6
    FAILED = 7

    @property
    def terminal(self) -> bool:
        return self >= RunState.COMPLETED


TERMINAL_STATES = (RunState.COMPLETED, RunState.INCOMPLETE, RunState.CANCELLED, RunState.FAILED)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _nonneg_int(value: Any, what: str) -> None:
    _require(_is_int(value) and value >= 0, f"{what} is a non-negative int")


def _nonneg_number(value: Any, what: str) -> None:
    _require(
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0,
        f"{what} is a finite, non-negative number",
    )


def _work_id(value: Any, what: str) -> None:
    _require(isinstance(value, str) and WORK_ID_RE.fullmatch(value) is not None, f"{what} is a work id")


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """Base of every event."""

    delivery: ClassVar[str] = "always"

    run_id: str
    seq: int
    at: float

    def __post_init__(self) -> None:
        _require(isinstance(self.run_id, str) and RUN_ID_RE.fullmatch(self.run_id) is not None, "run_id is a run id")
        _require(_is_int(self.seq) and self.seq >= 1, "seq is 1 or more")
        _nonneg_number(self.at, "at")
        self._check()

    def _check(self) -> None:
        """Checks of the event's own fields."""

    @property
    def droppable(self) -> bool:
        """Whether the event may be dropped, coalesced or counted instead of
        delivered."""
        return self.delivery != "always"


@dataclass(frozen=True, slots=True, kw_only=True)
class RunStarted(Event):
    """The run began; ``query_digest`` is the digest of its query."""

    query_digest: str

    def _check(self) -> None:
        _require(isinstance(self.query_digest, str) and self.query_digest.startswith("sha256:"), "query_digest is a digest")


@dataclass(frozen=True, slots=True, kw_only=True)
class PhaseChanged(Event):
    phase: str

    def _check(self) -> None:
        _require(self.phase in PHASES, f"phase is one of {PHASES}")


@dataclass(frozen=True, slots=True, kw_only=True)
class PlanReady(Event):
    """The plan is fixed: counts of intents and work, requests exact and
    estimated, and the plan's warnings."""

    intents: int
    work: int
    requests_exact: int
    requests_estimated: int
    warnings: tuple = ()

    def _check(self) -> None:
        for name in ("intents", "work", "requests_exact", "requests_estimated"):
            _nonneg_int(getattr(self, name), name)
        _require(isinstance(self.warnings, tuple) and all(isinstance(w, E.Issue) for w in self.warnings), "warnings is a tuple of Issue")


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkAdded(Event):
    """Work the executor added at run time, expanded from ``parent``."""

    delivery: ClassVar[str] = "droppable"

    parent: str
    work: tuple

    def _check(self) -> None:
        _work_id(self.parent, "parent")
        _require(isinstance(self.work, tuple) and len(self.work) > 0, "work is a non-empty tuple")
        for w in self.work:
            _work_id(w, "work")


@dataclass(frozen=True, slots=True, kw_only=True)
class AttemptFinished(Event):
    delivery: ClassVar[str] = "droppable"

    work_id: str
    attempt: int
    outcome: str
    status: Optional[int] = None
    rows: Optional[int] = None
    bytes: Optional[int] = None
    seconds: float = 0.0

    def _check(self) -> None:
        _work_id(self.work_id, "work_id")
        _require(_is_int(self.attempt) and self.attempt >= 1, "attempt is 1 or more")
        _require(self.outcome in ATTEMPT_OUTCOMES, f"outcome is one of {ATTEMPT_OUTCOMES}")
        _require(self.status is None or _is_int(self.status), "status is an int or None")
        _require(self.rows is None or (_is_int(self.rows) and self.rows >= 0), "rows is None or a non-negative int")
        _require(self.bytes is None or (_is_int(self.bytes) and self.bytes >= 0), "bytes is None or a non-negative int")
        _nonneg_number(self.seconds, "seconds")


@dataclass(frozen=True, slots=True, kw_only=True)
class RetryScheduled(Event):
    delivery: ClassVar[str] = "droppable"

    work_id: str
    attempt: int
    delay: float
    reason: str

    def _check(self) -> None:
        _work_id(self.work_id, "work_id")
        _require(_is_int(self.attempt) and self.attempt >= 1, "attempt is 1 or more")
        _nonneg_number(self.delay, "delay")
        _require(isinstance(self.reason, str), "reason is text")


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkFinished(Event):
    delivery: ClassVar[str] = "droppable"

    work_id: str
    state: str
    rows: Optional[int] = None

    def _check(self) -> None:
        _work_id(self.work_id, "work_id")
        _require(self.state in WORK_STATES, f"state is one of {WORK_STATES}")
        _require(self.rows is None or (_is_int(self.rows) and self.rows >= 0), "rows is None or a non-negative int")


@dataclass(frozen=True, slots=True, kw_only=True)
class ThrottleChanged(Event):
    """The limit on requests in flight changed, and why."""

    delivery: ClassVar[str] = "coalesced"

    limit: int
    reason: str

    def _check(self) -> None:
        _require(_is_int(self.limit) and self.limit >= 1, "limit is 1 or more")
        _require(isinstance(self.reason, str), "reason is text")


@dataclass(frozen=True, slots=True, kw_only=True)
class Progress(Event):
    """Work done of the total (an estimate until the plan's expansions are
    known), rows, bytes and failures so far."""

    delivery: ClassVar[str] = "coalesced"

    done: int
    total: int
    estimated: bool
    rows: int = 0
    bytes: int = 0
    failures: int = 0

    def _check(self) -> None:
        for name in ("done", "total", "rows", "bytes", "failures"):
            _nonneg_int(getattr(self, name), name)
        _require(self.done <= self.total, "done never exceeds total")
        _require(isinstance(self.estimated, bool), "estimated is a bool")


@dataclass(frozen=True, slots=True, kw_only=True)
class Notice(Event):
    """A remark that is not a failure."""

    delivery: ClassVar[str] = "capped"

    issue: E.Issue

    def _check(self) -> None:
        _require(isinstance(self.issue, E.Issue), "issue is an Issue")


@dataclass(frozen=True, slots=True, kw_only=True)
class EventsDropped(Event):
    """How many droppable events were dropped since the last one delivered."""

    count: int

    def _check(self) -> None:
        _require(_is_int(self.count) and self.count >= 1, "count is 1 or more")


@dataclass(frozen=True, slots=True, kw_only=True)
class RunFinished(Event):
    """Always the last event. ``summary`` is the coverage summary (absent for
    a failed run); ``issues`` holds a failed run's error issues."""

    state: RunState
    complete: bool
    summary: Any = None
    issues: tuple = ()

    def _check(self) -> None:
        _require(isinstance(self.state, RunState) and self.state.terminal, "state is a terminal RunState")
        _require(isinstance(self.complete, bool), "complete is a bool")
        _require(not self.complete or self.state == RunState.COMPLETED, "only a completed run is complete")
        _require(self.summary is None or isinstance(self.summary, CoverageSummary), "summary is a CoverageSummary or None")
        _require(isinstance(self.issues, tuple) and all(isinstance(i, E.Issue) for i in self.issues), "issues is a tuple of Issue")
        _require((self.state == RunState.FAILED) == bool(self.issues), "a failed run, and only a failed run, carries its error's issues")


EVENT_TYPES = (
    RunStarted,
    PhaseChanged,
    PlanReady,
    WorkAdded,
    AttemptFinished,
    RetryScheduled,
    WorkFinished,
    ThrottleChanged,
    Progress,
    Notice,
    EventsDropped,
    RunFinished,
)
