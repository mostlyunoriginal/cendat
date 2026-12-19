"""Coverage: what was asked, what was done, and what came of it.

For every target, every clause that applies to it, every part of its
geography and every column asked for, exactly one outcome is on record: a
validated answer, a confirmed-empty answer, or an explicit unresolved outcome
with its reason. :func:`check_conservation` tests that invariant on a ledger
of partitions; engine tests call it after every operation that touches the
ledger.

These values are built by the library, so a value that breaks its own rules
is a programming error and raises ``ValueError``.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from . import errors as E
from ._json import BAD, Reader, load_document
from .ids import ALL, PARTITION_ID_RE, WORK_ID_RE, is_code, is_level_name
from .plan import Intent, Partition, Work, _read_intent, _read_partition, _read_work
from .query import Query
from .result import FailureRecord, read_failure

WORK_STATES = ("answered", "empty", "failed", "cancelled", "not_attempted", "limit_exceeded", "expanded")
#: Work states that end unresolved and carry a failure record.
UNRESOLVED_WORK_STATES = ("failed", "cancelled", "not_attempted", "limit_exceeded")
ATTEMPT_OUTCOMES = ("ok", "empty", "retryable", "fatal", "refused", "cancelled")
DATA_OUTCOMES = ("answered", "empty", "unresolved", "split")
GEOMETRY_OUTCOMES = ("answered", "empty", "unresolved", "not_owed", "split")
#: The most row identifiers a partition lists as lacking geometry; the count
#: in ``rows_without_geometry`` stays exact.
MISSING_GEOIDS_CAP = 1000
#: The largest coverage document ``Coverage.from_json`` reads.
MAX_COVERAGE_JSON_BYTES = 512 * 1024 * 1024


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _opt_nonneg_int(value: Any) -> bool:
    return value is None or (_is_int(value) and value >= 0)


def _nonneg_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


def _tuple(value: Any, what: str) -> tuple:
    if isinstance(value, list):
        value = tuple(value)
    _require(isinstance(value, tuple), f"{what} is a tuple")
    return value


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Attempt:
    """One send of one work item, and what came back. ``at`` is seconds since
    the run started."""

    n: int
    at: float
    seconds: float
    outcome: str
    status: Optional[int] = None
    kind: Optional[str] = None
    rows: Optional[int] = None
    bytes: Optional[int] = None
    wait_before_next: Optional[float] = None

    def __post_init__(self) -> None:
        _require(_is_int(self.n) and self.n >= 1, "Attempt.n is 1 or more")
        _require(_nonneg_number(self.at), "Attempt.at is a finite, non-negative number")
        _require(_nonneg_number(self.seconds), "Attempt.seconds is a finite, non-negative number")
        _require(self.outcome in ATTEMPT_OUTCOMES, f"Attempt.outcome is one of {ATTEMPT_OUTCOMES}")
        _require(self.status is None or _is_int(self.status), "Attempt.status is an int or None")
        _require(self.kind is None or self.kind in E.FAILURE_KINDS, "Attempt.kind is a failure kind or None")
        _require(self.outcome not in ("ok", "empty") or self.kind is None, "a successful attempt has no failure kind")
        _require(_opt_nonneg_int(self.rows), "Attempt.rows is None or a non-negative int")
        _require(_opt_nonneg_int(self.bytes), "Attempt.bytes is None or a non-negative int")
        _require(self.wait_before_next is None or _nonneg_number(self.wait_before_next), "Attempt.wait_before_next is None or a non-negative number")

    def to_json(self) -> dict:
        return {
            "n": self.n,
            "at": self.at,
            "seconds": self.seconds,
            "outcome": self.outcome,
            "status": self.status,
            "kind": self.kind,
            "rows": self.rows,
            "bytes": self.bytes,
            "wait_before_next": self.wait_before_next,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkRecord:
    """A work item, its state, and every attempt made for it.

    ``expanded`` means the item's outcome is carried by ``children``. A work
    item that ended unresolved carries its :class:`~.result.FailureRecord`.
    """

    work: Work
    state: str
    attempts: tuple = ()
    rows: Optional[int] = None
    children: tuple = ()
    failure: Optional[FailureRecord] = None

    def __post_init__(self) -> None:
        _require(isinstance(self.work, Work), "WorkRecord.work is a Work")
        _require(self.state in WORK_STATES, f"WorkRecord.state is one of {WORK_STATES}")
        attempts = _tuple(self.attempts, "WorkRecord.attempts")
        _require(all(isinstance(a, Attempt) for a in attempts), "WorkRecord.attempts holds Attempt")
        _require([a.n for a in attempts] == list(range(1, len(attempts) + 1)), "attempts are numbered 1, 2, 3 ...")
        _require(self.state != "not_attempted" or not attempts, "work not attempted has no attempts")
        _require(_opt_nonneg_int(self.rows), "WorkRecord.rows is None or a non-negative int")
        children = _tuple(self.children, "WorkRecord.children")
        _require(all(isinstance(c, str) and WORK_ID_RE.fullmatch(c) for c in children), "WorkRecord.children holds work ids")
        _require((self.state == "expanded") == bool(children), "work is expanded exactly when it has children")
        _require(self.failure is None or isinstance(self.failure, FailureRecord), "WorkRecord.failure is a FailureRecord or None")
        _require(
            (self.failure is not None) == (self.state in UNRESOLVED_WORK_STATES),
            "work that ended unresolved carries a failure record, and only such work",
        )
        _require(
            self.failure is None or self.failure.work_id in (None, self.work.id),
            "a work record's failure names its own work item",
        )
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "children", children)

    def to_json(self) -> dict:
        return {
            "work": self.work.to_json(),
            "state": self.state,
            "attempts": [a.to_json() for a in self.attempts],
            "rows": self.rows,
            "children": list(self.children),
            "failure": None if self.failure is None else self.failure.to_json(),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class PartitionCoverage:
    """The outcome of one partition, for data and for geometry.

    ``split`` means the outcome is carried by the partition's children.
    ``reason`` is a failure kind or an issue code, and is required when
    anything is unresolved.
    """

    partition: Partition
    data: str
    columns_unresolved: tuple = ()
    geometry: str = "not_owed"
    reason: Optional[str] = None
    rows: int = 0
    rows_without_geometry: int = 0
    missing_geoids: tuple = ()
    work: tuple = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.partition, Partition), "PartitionCoverage.partition is a Partition")
        _require(self.data in DATA_OUTCOMES, f"PartitionCoverage.data is one of {DATA_OUTCOMES}")
        _require(self.geometry in GEOMETRY_OUTCOMES, f"PartitionCoverage.geometry is one of {GEOMETRY_OUTCOMES}")
        _require((self.data == "split") == (self.geometry == "split"), "data and geometry are split together")
        _require(self.data != "empty" or self.geometry in ("not_owed", "empty"), "no geometry is owed to empty data")
        columns = _tuple(self.columns_unresolved, "PartitionCoverage.columns_unresolved")
        _require(all(isinstance(c, str) and c for c in columns), "PartitionCoverage.columns_unresolved holds names")
        _require(not columns or self.data == "unresolved", "only unresolved data has unresolved columns")
        unresolved = self.data == "unresolved" or self.geometry == "unresolved"
        _require(
            self.reason is None or self.reason in E.FAILURE_KINDS or self.reason in E.ISSUE_CODES,
            "PartitionCoverage.reason is a failure kind, an issue code or None",
        )
        _require(not unresolved or self.reason is not None, "an unresolved outcome has a reason")
        _require(_is_int(self.rows) and self.rows >= 0, "PartitionCoverage.rows is a non-negative int")
        _require(
            _is_int(self.rows_without_geometry) and 0 <= self.rows_without_geometry <= self.rows,
            "rows_without_geometry is between 0 and rows",
        )
        _require(self.geometry != "answered" or self.rows_without_geometry == 0, "answered geometry leaves no row without it")
        missing = _tuple(self.missing_geoids, "PartitionCoverage.missing_geoids")
        _require(all(isinstance(g, str) for g in missing), "missing_geoids holds identifiers")
        _require(len(missing) <= min(MISSING_GEOIDS_CAP, self.rows_without_geometry), "missing_geoids is capped and never exceeds the count")
        work = _tuple(self.work, "PartitionCoverage.work")
        _require(all(isinstance(w, str) and WORK_ID_RE.fullmatch(w) for w in work), "PartitionCoverage.work holds work ids")
        object.__setattr__(self, "columns_unresolved", columns)
        object.__setattr__(self, "missing_geoids", missing)
        object.__setattr__(self, "work", work)

    @property
    def id(self) -> str:
        return self.partition.id

    def to_json(self) -> dict:
        return {
            "partition": self.partition.to_json(),
            "data": self.data,
            "columns_unresolved": list(self.columns_unresolved),
            "geometry": self.geometry,
            "reason": self.reason,
            "rows": self.rows,
            "rows_without_geometry": self.rows_without_geometry,
            "missing_geoids": list(self.missing_geoids),
            "work": list(self.work),
        }

    @property
    def is_leaf(self) -> bool:
        """Whether the partition carries its own outcome (it is not split)."""
        return self.data != "split"

    @property
    def unresolved(self) -> bool:
        return self.data == "unresolved" or self.geometry == "unresolved"


def is_data_complete(partitions: Iterable[PartitionCoverage]) -> bool:
    """True when no partition's data is unresolved."""
    return all(p.data != "unresolved" for p in partitions)


def is_complete(partitions: Iterable[PartitionCoverage]) -> bool:
    """True when no partition is unresolved in data or geometry."""
    return all(not p.unresolved for p in partitions)


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetCoverage:
    """One target's partitions, and their counts by outcome."""

    target: int
    partitions: tuple
    answered: int
    empty: int
    unresolved: int
    split: int
    geometry_unresolved: int
    rows: int
    rows_without_geometry: int


@dataclass(frozen=True, slots=True, kw_only=True)
class CoverageSummary:
    """The totals a report or a status bar shows."""

    partitions: int
    answered: int
    empty: int
    unresolved: int
    split: int
    geometry_unresolved: int
    rows: int
    rows_without_geometry: int
    work: int
    attempts: int
    work_unresolved: int
    complete: bool
    data_complete: bool


def _counts(partitions: Sequence[PartitionCoverage]) -> dict:
    leaves = [p for p in partitions if p.is_leaf]
    return {
        "answered": sum(p.data == "answered" for p in leaves),
        "empty": sum(p.data == "empty" for p in leaves),
        "unresolved": sum(p.data == "unresolved" for p in leaves),
        "split": sum(not p.is_leaf for p in partitions),
        "geometry_unresolved": sum(p.geometry == "unresolved" for p in leaves),
        "rows": sum(p.rows for p in leaves),
        "rows_without_geometry": sum(p.rows_without_geometry for p in leaves),
    }


@dataclass(frozen=True, slots=True, kw_only=True)
class Coverage:
    """A run's ledger with its outcomes, and every work record.

    ``complete`` and ``data_complete`` are derived from the partitions.
    Construction checks that the record is internally consistent (ids
    unique; every partition, work, child, parent and dependency named exists;
    splits marked; no dependency cycle) and raises ``ValueError`` listing
    every inconsistency found.
    """

    intents: tuple
    partitions: tuple
    work: tuple = ()

    def __post_init__(self) -> None:
        intents = _tuple(self.intents, "Coverage.intents")
        _require(all(isinstance(i, Intent) for i in intents), "Coverage.intents holds Intent")
        partitions = _tuple(self.partitions, "Coverage.partitions")
        _require(all(isinstance(p, PartitionCoverage) for p in partitions), "Coverage.partitions holds PartitionCoverage")
        work = _tuple(self.work, "Coverage.work")
        _require(all(isinstance(w, WorkRecord) for w in work), "Coverage.work holds WorkRecord")
        problems = _coverage_inconsistencies(partitions, work)
        if problems:
            raise ValueError("Coverage is inconsistent:\n  " + "\n  ".join(problems))
        object.__setattr__(self, "intents", intents)
        object.__setattr__(self, "partitions", partitions)
        object.__setattr__(self, "work", work)

    @property
    def complete(self) -> bool:
        return is_complete(self.partitions)

    @property
    def data_complete(self) -> bool:
        return is_data_complete(self.partitions)

    def unresolved(self) -> tuple:
        """The partitions unresolved in data or geometry."""
        return tuple(p for p in self.partitions if p.unresolved)

    def for_target(self, i: int) -> TargetCoverage:
        own = tuple(p for p in self.partitions if p.partition.target == i)
        return TargetCoverage(target=i, partitions=own, **_counts(own))

    def to_json(self) -> dict:
        return {
            "intents": [i.to_json() for i in self.intents],
            "partitions": [p.to_json() for p in self.partitions],
            "work": [w.to_json() for w in self.work],
        }

    @classmethod
    def from_json(cls, data: Any) -> "Coverage":
        """Read an untrusted coverage document: JSON text, bytes or a mapping.
        Structural problems raise :class:`~.errors.QueryFileError`; a record
        that is well-formed but inconsistent is reported the same way."""
        document = load_document(data, limit_bytes=MAX_COVERAGE_JSON_BYTES, what="coverage")
        r = Reader()
        return r.finish(read_coverage(r, document, ()))

    def summary(self) -> CoverageSummary:
        return CoverageSummary(
            partitions=len(self.partitions),
            work=len(self.work),
            attempts=sum(len(w.attempts) for w in self.work),
            work_unresolved=sum(w.state in UNRESOLVED_WORK_STATES for w in self.work),
            complete=self.complete,
            data_complete=self.data_complete,
            **_counts(self.partitions),
        )


def _coverage_inconsistencies(partitions: tuple, work: tuple) -> list:
    problems: list = []
    ids = [p.id for p in partitions]
    for pid in sorted(i for i, n in Counter(ids).items() if n > 1):
        problems.append(f"partition id {pid} appears more than once")
    wids = [w.work.id for w in work]
    for wid in sorted(i for i, n in Counter(wids).items() if n > 1):
        problems.append(f"work id {wid} appears more than once")
    known_p, known_w = set(ids), set(wids)
    has_children = {p.partition.split_from for p in partitions if p.partition.split_from is not None}
    for parent in sorted(has_children - known_p):
        problems.append(f"partition {parent} has split children but is not in the ledger")
    for p in partitions:
        if (p.id in has_children) != (not p.is_leaf):
            problems.append(f"partition {p.id} is marked split exactly when it has children, and it is not")
        for wid in p.work:
            if wid not in known_w:
                problems.append(f"partition {p.id} lists work {wid}, which is not in the work records")
    for record in work:
        w = record.work
        for pid in w.partitions:
            if pid not in known_p:
                problems.append(f"work {w.id} serves partition {pid}, which is not in the ledger")
        for child in record.children:
            if child not in known_w:
                problems.append(f"work {w.id} lists child {child}, which is not in the work records")
        if w.parent is not None and w.parent not in known_w:
            problems.append(f"work {w.id} expands {w.parent}, which is not in the work records")
        for dep in w.depends_on:
            if dep not in known_w:
                problems.append(f"work {w.id} depends on {dep}, which is not in the work records")
    problems.extend(_dependency_cycles(work))
    return problems


def _dependency_cycles(work: tuple) -> list:
    graph = {r.work.id: r.work.depends_on for r in work}
    state: dict = {}  # 1: on the current path, 2: done
    found: list = []
    for start in sorted(graph):
        if state.get(start):
            continue
        stack = [(start, iter(graph[start]))]
        path = [start]
        state[start] = 1
        while stack:
            node, deps = stack[-1]
            nxt = next(deps, None)
            if nxt is None:
                stack.pop()
                path.pop()
                state[node] = 2
            elif nxt in graph:
                if state.get(nxt) == 1:
                    cycle = path[path.index(nxt):] + [nxt]
                    found.append("dependency cycle: " + " -> ".join(cycle))
                elif not state.get(nxt):
                    state[nxt] = 1
                    path.append(nxt)
                    stack.append((nxt, iter(graph[nxt])))
    return found


# --------------------------------------------------------------------------
# Reading JSON
# --------------------------------------------------------------------------


def read_attempt(r: Reader, value: Any, path: tuple) -> Any:
    fields = ("status", "kind", "rows", "bytes", "wait_before_next")
    o = r.obj(value, path, ("n", "at", "seconds", "outcome"), fields)
    if o is BAD:
        return BAD
    return r.build(
        path,
        Attempt,
        n=r.integer(o["n"], path + ("n",)),
        at=r.number(o["at"], path + ("at",)),
        seconds=r.number(o["seconds"], path + ("seconds",)),
        outcome=r.text(o["outcome"], path + ("outcome",)),
        status=r.integer(o.get("status"), path + ("status",), nullable=True),
        kind=r.text(o.get("kind"), path + ("kind",), nullable=True),
        rows=r.integer(o.get("rows"), path + ("rows",), nullable=True),
        bytes=r.integer(o.get("bytes"), path + ("bytes",), nullable=True),
        wait_before_next=r.number(o.get("wait_before_next"), path + ("wait_before_next",), nullable=True),
    )


def read_work_record(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("work", "state"), ("attempts", "rows", "children", "failure"))
    if o is BAD:
        return BAD
    failure = o.get("failure")
    return r.build(
        path,
        WorkRecord,
        work=_read_work(r, o["work"], path + ("work",)),
        state=r.text(o["state"], path + ("state",)),
        attempts=r.array(o.get("attempts", []), path + ("attempts",), lambda v, p: read_attempt(r, v, p)),
        rows=r.integer(o.get("rows"), path + ("rows",), nullable=True),
        children=r.array(o.get("children", []), path + ("children",), r.text),
        failure=None if failure is None else read_failure(r, failure, path + ("failure",)),
    )


def read_partition_coverage(r: Reader, value: Any, path: tuple) -> Any:
    fields = ("columns_unresolved", "geometry", "reason", "rows", "rows_without_geometry", "missing_geoids", "work")
    o = r.obj(value, path, ("partition", "data"), fields)
    if o is BAD:
        return BAD
    return r.build(
        path,
        PartitionCoverage,
        partition=_read_partition(r, o["partition"], path + ("partition",)),
        data=r.text(o["data"], path + ("data",)),
        columns_unresolved=r.array(o.get("columns_unresolved", []), path + ("columns_unresolved",), r.text),
        geometry=r.text(o.get("geometry", "not_owed"), path + ("geometry",)),
        reason=r.text(o.get("reason"), path + ("reason",), nullable=True),
        rows=r.integer(o.get("rows", 0), path + ("rows",)),
        rows_without_geometry=r.integer(o.get("rows_without_geometry", 0), path + ("rows_without_geometry",)),
        missing_geoids=r.array(o.get("missing_geoids", []), path + ("missing_geoids",), r.text),
        work=r.array(o.get("work", []), path + ("work",), r.text),
    )


def read_coverage(r: Reader, value: Any, path: tuple) -> Any:
    """Read a :class:`Coverage` from parsed, untrusted JSON with a
    :class:`~._json.Reader`."""
    o = r.obj(value, path, ("intents", "partitions"), ("work",))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Coverage,
        intents=r.array(o["intents"], path + ("intents",), lambda v, p: _read_intent(r, v, p)),
        partitions=r.array(o["partitions"], path + ("partitions",), lambda v, p: read_partition_coverage(r, v, p)),
        work=r.array(o.get("work", []), path + ("work",), lambda v, p: read_work_record(r, v, p)),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedQuery:
    """A query checked against metadata, with its ledger and the lookups that
    were sent to build it."""

    query: Query
    catalog_generation: int
    capability_version: int
    intents: tuple
    columns: tuple
    partitions: tuple
    lookups: tuple = ()
    notices: tuple = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.query, Query), "ResolvedQuery.query is a Query")
        _require(_is_int(self.catalog_generation) and self.catalog_generation >= 0, "catalog_generation is a non-negative int")
        _require(_is_int(self.capability_version) and self.capability_version >= 0, "capability_version is a non-negative int")
        intents = _tuple(self.intents, "ResolvedQuery.intents")
        _require(all(isinstance(i, Intent) for i in intents), "ResolvedQuery.intents holds Intent")
        _require(len(intents) == len(self.query.targets), "one intent per target")
        columns = tuple(_tuple(c, "ResolvedQuery.columns entry") for c in _tuple(self.columns, "ResolvedQuery.columns"))
        _require(len(columns) == len(self.query.targets), "one column list per target")
        _require(all(isinstance(n, str) for c in columns for n in c), "columns are names")
        partitions = _tuple(self.partitions, "ResolvedQuery.partitions")
        _require(all(isinstance(p, Partition) for p in partitions), "ResolvedQuery.partitions holds Partition")
        _require(len({p.id for p in partitions}) == len(partitions), "partition ids are unique")
        _require(all(p.target < len(self.query.targets) for p in partitions), "a partition names a target of the query")
        lookups = _tuple(self.lookups, "ResolvedQuery.lookups")
        _require(all(isinstance(w, WorkRecord) and w.work.kind == "lookup" for w in lookups), "lookups are lookup work records")
        notices = _tuple(self.notices, "ResolvedQuery.notices")
        _require(all(isinstance(n, E.Issue) for n in notices), "notices are Issue values")
        object.__setattr__(self, "intents", intents)
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "partitions", partitions)
        object.__setattr__(self, "lookups", lookups)
        object.__setattr__(self, "notices", notices)


# --------------------------------------------------------------------------
# Conservation of the ledger
# --------------------------------------------------------------------------
#
# A partition covers a set of "atoms": one per target code (or one for ALL),
# each the parent path's values followed by the code. Because wildcards are
# always innermost, every atom is an explicit prefix followed only by ALL, and
# two atoms overlap exactly when one prefix is a prefix of the other. That
# makes every check below a dictionary lookup per prefix instead of a
# comparison of every pair.


class _Entry:
    __slots__ = ("pid", "target", "path", "codes", "asserted", "parent", "outcome", "coverage", "children", "found_by")

    def __init__(self, item: Any) -> None:
        if isinstance(item, PartitionCoverage):
            partition = item.partition
            self.outcome = item.data
            self.coverage = True
        elif isinstance(item, Partition):
            partition = item
            self.outcome = item.state
            self.coverage = False
        else:
            raise TypeError(f"a ledger holds Partition or PartitionCoverage values, not {type(item).__name__}")
        self.pid = partition.id
        self.target = partition.target
        self.path = partition.path
        self.codes = partition.codes
        self.asserted = partition.asserted
        self.parent = partition.split_from
        self.found_by = partition.found_by
        self.children: list = []


def _show(names: tuple, atom: tuple) -> str:
    labels = names + ("<target>",)
    return " ".join(f"{labels[i]}={'*' if v is ALL else v}" for i, v in enumerate(atom))


def _show_prefix(names: tuple, prefix: tuple) -> str:
    atom = prefix + (ALL,) * (len(names) + 1 - len(prefix))
    return _show(names, atom)


def _region_atoms(path: tuple, codes: Any, names: tuple) -> Any:
    """The prefixes of a region's atoms, or a text problem."""
    values = [c for _, c in path] + [ALL] * (len(names) - len(path))
    out = []
    for code in (ALL,) if codes is ALL else codes:
        full = tuple(values) + (code,)
        k = next((i for i, v in enumerate(full) if v is ALL), len(full))
        if any(v is not ALL for v in full[k:]):
            return f"has an explicit code below a wildcard ({_show(names, full)})"
        out.append(full[:k])
    return out


def _normalize_region(region: Any) -> tuple:
    if isinstance(region, (Partition, PartitionCoverage)):
        part = region.partition if isinstance(region, PartitionCoverage) else region
        return part.path, part.codes
    if not isinstance(region, (tuple, list)) or len(region) != 2:
        raise TypeError("an intended region is (path, codes)")
    path, codes = region
    path = tuple(tuple(p) for p in path)
    if not all(len(p) == 2 and is_level_name(p[0]) and (p[1] is ALL or p[1] == "*" or is_code(p[1])) for p in path):
        raise ValueError("an intended path holds (level name, code or ALL) pairs")
    path = tuple((n, ALL if c == "*" else c) for n, c in path)
    if codes == "*" or codes is ALL:
        codes = ALL
    else:
        codes = tuple(codes)
        if not codes or not all(is_code(c) for c in codes):
            raise ValueError("intended codes are ALL or one or more codes")
    return path, codes


def check_conservation(intended: Any, ledger: Iterable) -> tuple:
    """Check that a ledger covers exactly what was intended, once.

    ``intended`` maps each target index to its intended regions, each a
    ``(path, codes)`` pair in the form a :class:`~.plan.Partition` uses
    (``"*"`` may stand for ``ALL``). Regions that a lookup has expanded must be
    given expanded: a wildcard is only covered by a wildcard. A sequence is
    read as target 0, 1, 2 ...

    ``ledger`` holds :class:`~.plan.Partition` or :class:`PartitionCoverage`
    values, split children included (``split_from``). A partition with
    children is a parent; the others are leaves and carry the outcomes.

    Returns one precise message per problem, empty when the ledger is
    conserved:

    * a gap: an intended atom no leaf covers;
    * an overlap: two leaves covering the same atom, except a wildcard
      remainder and an explicit child carved out beside it (see below);
    * an atom covered beyond what was intended;
    * a split whose children do not cover exactly their parent;
    * a partition without exactly one outcome: a leaf marked ``split``, a
      parent with an outcome of its own, an unknown or cyclic ``split_from``,
      or a duplicate id.

    Splits follow these rules. A partition with explicit codes splits into
    children whose atoms add up to its own. A wildcard partition splits into
    a remainder (a child with the same path and ``ALL``) and explicit
    children carved out of it: a child with explicit codes under the same
    path (codes a clause asserted, or codes a reply showed to be missing), or
    a child matching one of the parent's ``asserted`` entries. The remainder
    means "everything under this path except its explicit siblings", so a
    remainder and a carved child, and their descendants, are not an overlap.
    Two carved children covering the same code are.

    A wildcard partition whose branch could not be listed may also be
    *refined* once a lookup lists it: into one child per code found at its
    first wildcard parent position, each extending its explicit path by
    exactly that position, all with the same ``found_by`` (the lookup's work
    id), and no remainder. The children stand for the parent on the lookup's
    authority, so the parent counts as covered; two children with the same
    code still overlap.
    """
    if isinstance(intended, Mapping):
        intended_by_target = {int(k): [_normalize_region(r) for r in v] for k, v in intended.items()}
    else:
        intended_by_target = {i: [_normalize_region(r) for r in v] for i, v in enumerate(intended)}

    problems: list = []
    entries: dict = {}
    for item in ledger:
        entry = _Entry(item)
        if entry.pid in entries:
            problems.append(f"partition {entry.pid}: the id appears more than once in the ledger")
            continue
        entries[entry.pid] = entry

    for entry in entries.values():
        if entry.parent is None:
            continue
        parent = entries.get(entry.parent)
        if parent is None:
            problems.append(f"partition {entry.pid}: split_from names {entry.parent}, which is not in the ledger")
        elif parent.target != entry.target:
            problems.append(
                f"partition {entry.pid}: belongs to target {entry.target} but was split from {parent.pid} of target {parent.target}"
            )
        else:
            parent.children.append(entry)

    # Cycles in split_from.
    cyclic = set()
    for entry in entries.values():
        seen = []
        node = entry
        while node is not None and node.parent is not None:
            if node.pid in seen:
                cyclic.update(seen[seen.index(node.pid):])
                break
            seen.append(node.pid)
            node = entries.get(node.parent)
    for pid in sorted(cyclic):
        problems.append(f"partition {pid}: split_from forms a cycle")

    by_target: dict = {}
    for entry in entries.values():
        by_target.setdefault(entry.target, []).append(entry)
    for target in sorted(set(by_target) | set(intended_by_target)):
        if target not in intended_by_target:
            ids = ", ".join(sorted(e.pid for e in by_target[target]))
            problems.append(f"target {target}: nothing was intended, but the ledger holds {ids}")
            continue
        problems.extend(
            _check_target(target, intended_by_target[target], by_target.get(target, []), entries, cyclic)
        )
    return tuple(problems)


def _check_target(target: int, regions: list, entries: list, all_entries: dict, cyclic: set) -> list:
    out: list = []
    tag = f"target {target}"

    # The parent names, from the longest path; every path must be a prefix.
    sequences = [tuple(n for n, _ in path) for path, _ in regions] + [tuple(n for n, _ in e.path) for e in entries]
    names = max(sequences, key=len) if sequences else ()
    for seq in sequences:
        if seq != names[: len(seq)]:
            return [f"{tag}: path levels {' > '.join(seq) or '(none)'} do not follow {' > '.join(names)}"]

    intended_atoms: list = []
    for path, codes in regions:
        atoms = _region_atoms(path, codes, names)
        if isinstance(atoms, str):
            out.append(f"{tag}: an intended region {atoms}")
            continue
        intended_atoms.extend(atoms)
    if not regions:
        out.append(f"{tag}: no region is intended")

    atoms_of: dict = {}
    for e in entries:
        atoms = _region_atoms(e.path, e.codes, names)
        if isinstance(atoms, str):
            out.append(f"{tag}: partition {e.pid} {atoms}")
            atoms = []
        atoms_of[e.pid] = atoms

    # Outcomes: a parent's is carried by its children; a leaf has its own.
    # (A Partition's state says how it was resolved; only a PartitionCoverage
    # records 'split'.)
    for e in sorted(entries, key=lambda x: x.pid):
        if e.children and e.coverage and e.outcome != "split":
            out.append(
                f"{tag}: partition {e.pid} is split into {', '.join(sorted(c.pid for c in e.children))} "
                f"but has its own outcome {e.outcome!r}; a split partition's data outcome is 'split'"
            )
        elif not e.children and e.outcome == "split":
            out.append(f"{tag}: partition {e.pid} is marked 'split' but has no children, so it has no outcome")

    # Each split is covered exactly by its children.
    carved: dict = {}  # pid of a carve-out child -> pid of its wildcard parent
    remainder_of: dict = {}  # pid of a remainder child -> pid of its parent
    refined: set = set()  # atoms of parents covered by a refinement, on a lookup's authority
    for e in sorted(entries, key=lambda x: x.pid):
        if not e.children or e.pid in cyclic:
            continue
        if _is_refinement(e, atoms_of, names):
            refined.update(atoms_of[e.pid])
            continue
        parent_atoms = set(atoms_of[e.pid])
        asserted = {_asserted_prefix(a, names) for a in e.asserted}
        child_atoms: set = set()
        remainders = [c for c in e.children if set(atoms_of[c.pid]) == parent_atoms and e.codes is ALL]
        for c in e.children:
            for atom in atoms_of[c.pid]:
                if atom in parent_atoms:
                    child_atoms.add(atom)
                    if c in remainders:
                        remainder_of[c.pid] = e.pid
                elif remainders and (atom in asserted or (c.path == e.path and c.codes is not ALL)):
                    carved[c.pid] = e.pid
                else:
                    out.append(
                        f"{tag}: partition {c.pid} (split from {e.pid}) covers {_show_prefix(names, atom)}, "
                        "which its parent does not cover"
                        + (" as a whole, as an explicit code under its path, or as an asserted code" if e.codes is ALL else "")
                    )
        missing = parent_atoms - child_atoms
        for atom in sorted(missing, key=_prefix_sort_key):
            out.append(
                f"{tag}: partition {e.pid} is split, but none of its children "
                f"({', '.join(sorted(c.pid for c in e.children))}) covers {_show_prefix(names, atom)}"
            )

    leaves = [e for e in entries if not e.children]
    index: dict = {}
    for e in leaves:
        for atom in atoms_of[e.pid]:
            index.setdefault(atom, []).append(e.pid)

    # Overlaps between leaves: equal prefixes, or one a prefix of the other.
    reported = set()
    for atom, owners in sorted(index.items(), key=lambda kv: _prefix_sort_key(kv[0])):
        for j in range(len(atom) + 1):
            broader = atom[:j]
            for other in index.get(broader, ()):
                for mine in owners:
                    if other == mine or (other, mine) in reported:
                        continue
                    if j == len(atom) and (mine, other) in reported:
                        continue
                    if _excused(mine, other, all_entries, carved, remainder_of):
                        continue
                    reported.add((other, mine))
                    out.append(
                        f"{tag}: partitions {min(other, mine)} and {max(other, mine)} overlap: "
                        f"both cover {_show_prefix(names, atom)}"
                    )

    # Gaps: every intended atom lies inside some leaf atom, or inside a
    # parent that a lookup refined.
    for atom in sorted(set(intended_atoms), key=_prefix_sort_key):
        if not any(atom[:j] in index or atom[:j] in refined for j in range(len(atom) + 1)):
            out.append(f"{tag}: gap: {_show_prefix(names, atom)} is intended but no leaf partition covers it")

    # Nothing beyond the intent: every leaf atom lies inside some intended atom.
    intended_set = set(intended_atoms)
    for atom, owners in sorted(index.items(), key=lambda kv: _prefix_sort_key(kv[0])):
        if not any(atom[:j] in intended_set for j in range(len(atom) + 1)):
            out.append(
                f"{tag}: partition {', '.join(sorted(owners))} covers {_show_prefix(names, atom)}, which was not intended"
            )
    return out


def _is_refinement(e: Any, atoms_of: dict, names: tuple) -> bool:
    """Whether a split is a refinement: a parent with a wildcard at some
    parent position, split into children that each extend its explicit path
    by exactly that one position, all listed by the same lookup, with no
    remainder."""
    parent = atoms_of[e.pid]
    if e.codes is not ALL or len(parent) != 1:
        return False
    (prefix,) = parent
    k = len(prefix)
    if k >= len(names):
        return False
    found = {c.found_by for c in e.children}
    if len(found) != 1 or None in found:
        return False
    for c in e.children:
        explicit = [v for _, v in c.path if v is not ALL]
        if len(explicit) != k + 1 or tuple(n for n, _ in c.path[: k + 1]) != names[: k + 1]:
            return False
        if any(v is ALL for _, v in c.path[: k + 1]) or tuple(v for _, v in c.path[:k]) != prefix:
            return False
    return True


def _asserted_prefix(asserted: tuple, names: tuple) -> tuple:
    values = list(asserted[:-1]) + [ALL] * (len(names) - (len(asserted) - 1)) + [asserted[-1]]
    k = next((i for i, v in enumerate(values) if v is ALL), len(values))
    return tuple(values[:k])


def _prefix_sort_key(prefix: tuple) -> tuple:
    return (len(prefix), prefix)


def _ancestors(pid: str, entries: dict) -> list:
    chain = [pid]
    seen = {pid}
    node = entries.get(pid)
    while node is not None and node.parent is not None and node.parent not in seen:
        chain.append(node.parent)
        seen.add(node.parent)
        node = entries.get(node.parent)
    return chain[::-1]


def _excused(a: str, b: str, entries: dict, carved: dict, remainder_of: dict) -> bool:
    """Two overlapping leaves are excused when, below their closest common
    ancestor, one descends from the wildcard remainder and the other from a
    child carved out of it for an asserted code."""
    pa = _ancestors(a, entries)
    pb = _ancestors(b, entries)
    common = None
    k = 0
    while k < min(len(pa), len(pb)) and pa[k] == pb[k]:
        common = pa[k]
        k += 1
    if common is None or k >= len(pa) or k >= len(pb):
        return False
    ca, cb = pa[k], pb[k]
    return (remainder_of.get(ca) == common and carved.get(cb) == common) or (
        remainder_of.get(cb) == common and carved.get(ca) == common
    )


def assert_conserved(intended: Any, ledger: Iterable) -> None:
    """Raise ``AssertionError`` listing every problem :func:`check_conservation`
    finds."""
    problems = check_conservation(intended, ledger)
    if problems:
        raise AssertionError("ledger not conserved:\n  " + "\n  ".join(problems))
