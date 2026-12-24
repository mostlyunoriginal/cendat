"""Run states and the events a run delivers to its callback.

Every event carries ``run_id``, ``seq`` (1, 2, 3 ... per run) and ``at``
(seconds since the run started). Each event class says how it is delivered
under pressure in :attr:`Event.delivery`:

* ``"always"``: never dropped;
* ``"droppable"``: may be dropped and counted (reported by ``EventsDropped``);
* ``"coalesced"``: only the latest waits in the queue;
* ``"capped"``: the first hundred are delivered, the rest counted.

:attr:`Event.droppable` is true for every delivery but ``"always"``.

**Which events each operation emits, in which order.** :data:`OPERATIONS`
names the four operations; :func:`event_problems` checks a delivered stream
against these rules, and every engine's tests (and the acceptance exercise)
call it:

* every stream starts with ``RunStarted``; ``seq`` is 1, 2, 3 ... in
  delivery order (numbered at delivery, so a dropped event leaves no gap);
  ``at`` never decreases; every event names the same run;
* ``PhaseChanged`` events come in the order of :data:`PHASES`, each at most
  once, and only those the operation has (:data:`OPERATION_PHASES`): a
  preview ``resolving`` then ``planning``; a run of a query and a retry
  all five; a run of a plan starts planned, so ``executing``,
  ``reconciling`` and ``finishing`` only;
* ``PlanReady`` comes at most once: in a preview and a run of a query or a
  retry after ``planning`` and before ``executing``; in a run of a plan
  before ``executing``. A preview that returns a plan ends with it;
* work events (``AttemptFinished``, ``RetryScheduled``, ``WorkFinished``)
  come before ``PlanReady`` only while ``resolving`` (the lookups);
  ``WorkAdded`` and ``Progress`` come only after ``PlanReady``;
* ``Notice``, ``ThrottleChanged`` and ``EventsDropped`` may come anywhere
  after ``RunStarted``, never before it (see **Dropped events**);
* a run (not a preview) ends with exactly one ``RunFinished``, and nothing
  is delivered after it; a preview delivers none;
* **how a run ends:** a run with no result is ``FAILED``, and only a
  ``FAILED`` run has no result. Its ``RunFinished`` carries the error's
  issues (at least one) and ``complete`` false. ``COMPLETED``,
  ``INCOMPLETE`` and ``CANCELLED`` always carry a result (possibly holding
  nothing); their ``RunFinished`` carries no issues, and ``complete`` is
  true exactly when the state is ``COMPLETED``;
* **the state follows the result:** the terminal state, the
  ``RunFinished`` (its state, ``complete`` and summary) and the result
  agree. A run whose result is complete ends ``COMPLETED``, even when a
  cancel arrived (nothing was left to cancel); ``CANCELLED`` is for a
  cancelled run whose result is not complete. ``RunFinished.complete`` is
  the result's ``complete``, and its summary the result's coverage summary
  (checked by :func:`event_problems` when it is given the result); the
  last ``Progress`` of a run that ends ``FAILED`` after its plan reports no
  rows;
* the last ``Progress`` of a run that ended is exact: ``done == total`` and
  ``estimated`` is false.

A run that is cancelled or refused may stop anywhere: its stream is a prefix
of the above, followed by ``RunFinished``.

**Dropped events.** ``RunStarted`` and ``RunFinished`` are never dropped or
coalesced. The first event a callback receives for a run (or a preview) is
``RunStarted``; events dropped or counted under pressure are reported by an
``EventsDropped`` that comes after it, at the first delivery after any were
dropped, and always before ``RunFinished`` when anything was dropped. The
event dispatcher of :mod:`cendat.engine` delivers by this rule and
:func:`event_problems` checks it.

**Units of the counters.** In ``Progress``: ``done`` and ``total`` count
this run's work items (planned and added at run time; lookups made while
resolving are not counted), ``done`` those that ended in any state;
``total`` grows as work is added and ``estimated`` says whether unfinished
work may still add more. ``rows`` is the rows the result holds so far
(rows shared from a retried parent included): the last ``Progress`` of a
run equals the result's row count. ``bytes`` is the bytes of reply bodies
this run received, after decompression, cumulative: every body is counted
once, when it arrives, whatever its kind (metadata, listing, data,
confirmation, boundary) and outcome (used, failed, refused by a check or a
budget, or arrived before a cancel took effect); rows the engine makes
itself (a join of column chunks) are not a reply and are not counted. ``failures`` is the work items of this run that ended
unresolved so far, cumulative (a work item recovered later by another
stays counted). In ``AttemptFinished`` (and an attempt's record), ``rows`` and ``bytes``
are one reply's, ``bytes`` after decompression: a number is the size of
the body the attempt received, whatever its outcome, and None means it
received no body, or an empty one. ``ThrottleChanged`` names the host
whose limit changed or that asked for a pause (:data:`~.transport.HOSTS`).
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass, fields
from typing import Any, ClassVar, Optional

from . import errors as E
from .coverage import ATTEMPT_OUTCOMES, WORK_STATES, CoverageSummary
from .ids import RUN_ID_RE, WORK_ID_RE
from .result import LIMIT_NAMES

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
    #: For work a limit stopped (``limit_exceeded``), the limit's name (see
    #: ``FailureRecord.limit``); None otherwise.
    limit: Optional[str] = None

    def _check(self) -> None:
        _work_id(self.work_id, "work_id")
        _require(self.state in WORK_STATES, f"state is one of {WORK_STATES}")
        _require(self.rows is None or (_is_int(self.rows) and self.rows >= 0), "rows is None or a non-negative int")
        _require(self.limit is None or self.limit in LIMIT_NAMES, "limit is the name of a limit or None")
        _require(self.limit is None or self.state == "limit_exceeded", "only work stopped by a limit names one")


@dataclass(frozen=True, slots=True, kw_only=True)
class ThrottleChanged(Event):
    """The limit on requests in flight to ``host`` changed, or the host asked
    for a pause, and why (``reason``: an engine writes ``throttled`` or
    ``recovered``). ``limit`` is None when there is no limit. ``pause`` is how
    many seconds from ``at`` nothing is sent to the host (None: no pause is
    pending); that it is over is not an event. The latest for each host is
    delivered."""

    delivery: ClassVar[str] = "coalesced"

    host: str
    limit: Optional[int]
    reason: str
    pause: Optional[float] = None

    def _check(self) -> None:
        _require(isinstance(self.host, str) and self.host != "" and "/" not in self.host, "host is a host name")
        _require(self.limit is None or (_is_int(self.limit) and self.limit >= 1), "limit is 1 or more, or None")
        _require(isinstance(self.reason, str), "reason is text")
        if self.pause is not None:
            _nonneg_number(self.pause, "pause")
            _require(self.pause > 0, "pause is more than 0 seconds, or None")

    def __setstate__(self, state: Any) -> None:
        # A copy pickled before the last fields were added has fewer values.
        for f, value in zip(fields(self), tuple(state) + (None,) * (len(fields(self)) - len(state))):
            object.__setattr__(self, f.name, value)


@dataclass(frozen=True, slots=True, kw_only=True)
class Progress(Event):
    """Work done of the total (an estimate until the plan's expansions are
    known), rows, bytes and failures so far; the units are in the module
    docstring."""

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
        _require(self.summary is None or isinstance(self.summary, CoverageSummary), "summary is a CoverageSummary or None")
        _require(isinstance(self.issues, tuple) and all(isinstance(i, E.Issue) for i in self.issues), "issues is a tuple of Issue")
        problems = _how_a_run_ends(self.state, self.complete, self.issues)
        _require(not problems, problems[0] if problems else "")


def _how_a_run_ends(state: RunState, complete: bool, issues: tuple) -> list:
    """What breaks the rule of how a run ends (the module docstring) in a
    ``RunFinished`` of ``state``, ``complete`` and ``issues``; empty when
    nothing does. A failed run carries its error's issues and is not
    complete; any other state carries none, and ``complete`` says whether
    the state is ``COMPLETED``. ``RunFinished`` refuses to be made against
    it, and :func:`event_problems` checks every delivered one by it."""
    out = []
    if state == RunState.FAILED:
        if not issues:
            out.append("a FAILED run without its error's issues")
        if complete:
            out.append("a FAILED run that is complete")
    else:
        if issues:
            out.append(f"a run {state.name} that carries a failure's issues")
        if complete != (state == RunState.COMPLETED):
            out.append(f"a run {state.name} with complete {complete}")
    return out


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


# --------------------------------------------------------------------------
# The events of each operation
# --------------------------------------------------------------------------

#: ``preview``: ``Engine.plan``; ``run_query``: ``Engine.start`` of a query;
#: ``run_plan``: ``Engine.start`` of a plan; ``retry``: ``Engine.retry``.
#: ``run`` stands for any of the last three, when the caller does not know.
OPERATIONS = ("preview", "run_query", "run_plan", "retry", "run")
OPERATION_PHASES = {
    "preview": ("resolving", "planning"),
    "run_query": PHASES,
    "retry": PHASES,
    "run_plan": ("executing", "reconciling", "finishing"),
    "run": PHASES,
}
_WORK_EVENTS = (AttemptFinished, RetryScheduled, WorkFinished)


_NOT_GIVEN: Any = object()


def event_problems(events: Any, operation: str, *, ended: bool = True, result: Any = _NOT_GIVEN) -> list:
    """What is wrong with a delivered event stream of ``operation`` (see the
    module docstring); empty when nothing is. ``ended``: the operation has
    returned (a preview its plan) or the run has reached a terminal state,
    so the stream is complete. ``result``, when given: what the ended run
    returned (None for a run with no result); the terminal event must then
    agree with it (:func:`_finish_problems`)."""
    if operation not in OPERATIONS:
        raise ValueError(f"operation is one of {OPERATIONS}")
    events = list(events)
    out: list = []
    if not events:
        return ["no event was delivered"]
    if not isinstance(events[0], RunStarted):
        out.append(f"the stream starts with {type(events[0]).__name__}, not RunStarted")
    if [e.seq for e in events] != list(range(1, len(events) + 1)):
        out.append("seq is not 1, 2, 3 ...")
    if len({e.run_id for e in events}) != 1:
        out.append("the events name more than one run")
    if any(b.at < a.at for a, b in zip(events, events[1:])):
        out.append("'at' decreases")
    allowed = OPERATION_PHASES[operation]
    phase_index = -1
    phase: Optional[str] = None
    ready_at: Optional[int] = None
    finished_at: Optional[int] = None
    for i, e in enumerate(events):
        name = type(e).__name__
        if finished_at is not None:
            out.append(f"{name} (seq {e.seq}) after RunFinished")
            continue
        if isinstance(e, RunStarted):
            if i:
                out.append(f"a second RunStarted (seq {e.seq})")
        elif isinstance(e, PhaseChanged):
            if e.phase not in allowed:
                out.append(f"phase {e.phase!r} (seq {e.seq}) is not one of this operation's")
            elif PHASES.index(e.phase) <= phase_index:
                out.append(f"phase {e.phase!r} (seq {e.seq}) is out of order")
            else:
                phase_index = PHASES.index(e.phase)
                phase = e.phase
            if e.phase in ("executing", "reconciling", "finishing") and ready_at is None and operation != "preview":
                out.append(f"phase {e.phase!r} (seq {e.seq}) before PlanReady")
        elif isinstance(e, PlanReady):
            if ready_at is not None:
                out.append(f"a second PlanReady (seq {e.seq})")
            elif operation in ("preview", "run_query", "retry") and phase != "planning":
                out.append(f"PlanReady (seq {e.seq}) outside the planning phase")
            elif phase in ("executing", "reconciling", "finishing"):
                out.append(f"PlanReady (seq {e.seq}) after execution began")
            ready_at = i
        elif isinstance(e, _WORK_EVENTS):
            if ready_at is None and phase != "resolving":
                out.append(f"{name} (seq {e.seq}) before PlanReady and outside resolving")
        elif isinstance(e, (WorkAdded, Progress)):
            if ready_at is None:
                out.append(f"{name} (seq {e.seq}) before PlanReady")
        elif isinstance(e, RunFinished):
            if operation == "preview":
                out.append(f"a preview delivered RunFinished (seq {e.seq})")
            out.extend(f"RunFinished (seq {e.seq}): {p}" for p in _how_a_run_ends(e.state, e.complete, e.issues))
            finished_at = i
        elif not isinstance(e, (Notice, ThrottleChanged, EventsDropped)):
            out.append(f"{name} (seq {e.seq}) is not an event of this package")
    if ended:
        if operation == "preview":
            if not isinstance(events[-1], PlanReady):
                out.append("a preview that returned its plan does not end with PlanReady")
        elif finished_at is None:
            out.append("a run that ended delivered no RunFinished")
        if result is not _NOT_GIVEN and operation != "preview":
            finished = events[finished_at] if finished_at is not None else None
            out.extend(_finish_problems(finished, result))
        progress = [e for e in events if isinstance(e, Progress)]
        if progress and operation != "preview":
            last = progress[-1]
            if last.done != last.total or last.estimated:
                out.append(f"the last Progress is {last.done} of {last.total}{' (estimated)' if last.estimated else ''}, not exact")
            if result is not _NOT_GIVEN:
                out.extend(_published_rows_problems(last, result))
    return out


def _finish_problems(finished: Any, result: Any) -> list:
    """What breaks **the state follows the result** (the module docstring)
    between a run's ``RunFinished`` (None when none was delivered, already
    reported) and its result (None for a run with no result)."""
    if finished is None:
        return []
    if result is None:
        return [] if finished.state == RunState.FAILED else [f"a run {finished.state.name} returned no result"]
    out = []
    if finished.state == RunState.FAILED:
        return ["a FAILED run returned a result"]
    try:
        complete = result.complete
        summary = result.coverage.summary()
    except Exception as exc:  # noqa: BLE001 - a result that cannot say is itself a problem
        return [f"the result cannot say whether it is complete ({type(exc).__name__})"]
    if finished.complete != complete:
        out.append(f"RunFinished says complete {finished.complete}, the result {complete}")
    if (finished.state == RunState.COMPLETED) != complete:
        out.append(f"a run {finished.state.name} whose result is {'complete' if complete else 'not complete'}")
    if finished.summary != summary:
        out.append("RunFinished's summary is not the result's coverage summary")
    return out


def _published_rows_problems(last: Progress, result: Any) -> list:
    """The last ``Progress`` describes the result as published: its rows,
    or none for a run with no result (None)."""
    try:
        rows = 0 if result is None else sum(s.n_rows for s in result.sets)
    except Exception as exc:  # noqa: BLE001 - a result that cannot say is itself a problem
        return [f"the result cannot say how many rows it holds ({type(exc).__name__})"]
    if last.rows != rows:
        return [f"the last Progress has {last.rows} rows, the published result {rows}"]
    return []
