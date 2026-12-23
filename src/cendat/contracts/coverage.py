"""Coverage: what was asked, what was done, and what came of it.

For every target, every clause that applies to it, every part of its
geography and every column asked for, exactly one outcome is on record: a
validated answer, a confirmed-empty answer, or an explicit unresolved outcome
with its reason. :func:`check_conservation` tests that invariant on a ledger
of partitions.

The places of a target are worked out by a walk of its geography: its
leaves are the root partitions, and its listings are the coverage's
:class:`~.scope_walk.Discovery` records. Every target is accounted for by
its leaves, its listings, or both: a walk whose listings all answered
"none" has no leaf and is complete with no rows. A listing still owed
(pending, failed, unlistable or conflict) means the set of places under it
is not known to be all there are, so the data is incomplete, the listing is
among what is unresolved and among the failures, and a retry is about
it.

These values are built by the library, so a value that breaks its own rules
is a programming error and raises ``ValueError``.
"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from . import errors as E
from ._json import BAD, Reader, check_schema, load_document
from .ids import RUN_ID_RE, WORK_ID_RE, is_code
from .ledger_rules import (
    DATA_WORK_KINDS,
    asks_for_problems,
    assert_conserved,
    bounded,
    check_conservation,
    decide_leaves,
    deciding_work,
    join_problems,
    run_order,
    show_ids,
    split_graph,
    split_problems,
    target_names,
)
from .plan import Intent, Partition, Work, _read_intent, _read_partition, _read_work
from .query import Query
from .result import FailureRecord, read_failure
from .scope_walk import Discovery, read_discovery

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
    """A finite, non-negative number that a float can hold (as JSON reads
    it back): a whole number too large for a float is refused."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return number >= 0 and math.isfinite(number)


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
    """One attempt at a work item and its outcome. A cancellation or timeout
    can be recorded before the transport accepts a send. Such an attempt
    costs no send. ``at`` is seconds since the run started."""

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
    ``found`` holds the codes an answered lookup returned: the evidence the
    listing that names it is checked against. ``run`` names the run that
    made the record, so that a leaf's outcome is decided by its latest
    run's work.
    """

    work: Work
    state: str
    attempts: tuple = ()
    rows: Optional[int] = None
    children: tuple = ()
    failure: Optional[FailureRecord] = None
    found: tuple = ()
    run: Optional[str] = None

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
        found = _tuple(self.found, "WorkRecord.found")
        _require(all(is_code(c) for c in found), "WorkRecord.found holds codes")
        _require(len(set(found)) == len(found), "WorkRecord.found names each code once")
        _require(
            not found or (self.work.kind == "lookup" and self.state == "answered"),
            "only an answered lookup keeps the codes it found",
        )
        _require(
            self.run is None or (isinstance(self.run, str) and RUN_ID_RE.fullmatch(self.run) is not None),
            "WorkRecord.run is a run id or None",
        )
        object.__setattr__(self, "attempts", attempts)
        object.__setattr__(self, "children", children)
        object.__setattr__(self, "found", tuple(sorted(found)))

    def to_json(self) -> dict:
        out = {
            "work": self.work.to_json(),
            "state": self.state,
            "attempts": [a.to_json() for a in self.attempts],
            "rows": self.rows,
            "children": list(self.children),
            "failure": None if self.failure is None else self.failure.to_json(),
        }
        if self.found:  # written only when set, so other digests are unchanged
            out["found"] = list(self.found)
        if self.run is not None:
            out["run"] = self.run
        return out


@dataclass(frozen=True, slots=True, kw_only=True)
class Witness:
    """A block of data addresses no surviving piece proves. The original
    work record travels with it even when its root has disappeared."""

    target: int
    source: WorkRecord
    addresses: tuple

    def __post_init__(self) -> None:
        _require(_is_int(self.target) and self.target >= 0, "a witness names a target")
        _require(isinstance(self.source, WorkRecord) and self.source.run is not None
                 and self.source.state in ("answered", "expanded") and self.source.work.kind in DATA_WORK_KINDS
                 and self.source.rows, "a data witness names a successful producer")
        addresses = tuple(tuple(a) for a in _tuple(self.addresses, "Witness.addresses"))
        _require(0 < len(addresses) <= min(1024, self.source.rows)
                 and all(a and all(is_code(c) for c in a) for a in addresses), "a witness holds a block of addresses")
        object.__setattr__(self, "addresses", addresses)

    def to_json(self) -> dict:
        return {"target": self.target, "source": self.source.to_json(), "addresses": [list(a) for a in self.addresses]}

    @property
    def nbytes(self) -> int:
        """Charge the producer and each retained tuple and code."""
        return 256 + len(json.dumps(self.source.to_json())) + sum(
            64 + sum(64 + 4 * len(c) for c in a) for a in self.addresses)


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
        _require(self.data != "empty" or self.rows == 0, "empty data has no rows")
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
    """The totals a report or a status bar shows.

    ``outstanding`` counts what is still unresolved now: the partitions
    unresolved in data or geometry, and the listings still owed
    (``discoveries_owed``): what a retry is about. ``work_unresolved`` is
    history: every work item on record, in this run or an earlier one it
    continues, that ended unresolved, including those a later attempt
    recovered.
    """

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
    outstanding: int = 0
    discoveries_owed: int = 0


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
    """A run's ledger with its outcomes, every work record, and the
    listings of a walk of the geography (``discoveries``).

    ``complete`` and ``data_complete`` are derived from the partitions and
    the discoveries: false while any partition is unresolved (in data, or
    for ``complete`` also in geometry) and while any discovery is owed
    (:meth:`owed_discoveries`; a ``conflict`` is always owed).
    Construction checks that the record is internally consistent and raises
    ``ValueError`` listing every inconsistency found: ids unique; every
    partition, work, child, parent and dependency named exists; splits
    marked; no dependency cycle and no cycle of ``split_from``; every
    intent's target accounted for by a root partition or a discovery (a
    target with no evidence at all is refused) and no partition without an
    intent; every split explicit (:func:`~.ledger_rules.split_problems`);
    every data, confirmation or join item serving exactly one partition and
    asking for exactly its pattern or being a check of it; a lookup serving
    no partition, and every lookup a discovery names on record; no run with
    two items deciding one partition.
    """

    intents: tuple
    partitions: tuple
    work: tuple = ()
    discoveries: tuple = ()
    witnesses: tuple = ()

    def __post_init__(self) -> None:
        witnesses = _tuple(self.witnesses, "Coverage.witnesses")
        _require(all(isinstance(w, Witness) for w in witnesses), "Coverage.witnesses holds Witness")
        object.__setattr__(self, "witnesses", witnesses)
        intents = _tuple(self.intents, "Coverage.intents")
        _require(all(isinstance(i, Intent) for i in intents), "Coverage.intents holds Intent")
        partitions = _tuple(self.partitions, "Coverage.partitions")
        _require(all(isinstance(p, PartitionCoverage) for p in partitions), "Coverage.partitions holds PartitionCoverage")
        work = _tuple(self.work, "Coverage.work")
        _require(all(isinstance(w, WorkRecord) for w in work), "Coverage.work holds WorkRecord")
        problems = _coverage_inconsistencies(partitions, work)
        discoveries = _tuple(self.discoveries, "Coverage.discoveries")
        _require(all(isinstance(d, Discovery) for d in discoveries), "Coverage.discoveries holds Discovery")
        problems.extend(p for p in _structure_problems(intents, partitions, work, discoveries) if p not in problems)
        problems.extend(_discovery_problems(intents, discoveries, work))
        if problems:
            raise ValueError("Coverage is inconsistent:\n  " + "\n  ".join(bounded(problems, 100)))
        object.__setattr__(self, "intents", intents)
        object.__setattr__(self, "partitions", partitions)
        object.__setattr__(self, "work", work)
        object.__setattr__(self, "discoveries", discoveries)

    @property
    def complete(self) -> bool:
        return is_complete(self.partitions) and not self.owed_discoveries()

    @property
    def data_complete(self) -> bool:
        return is_data_complete(self.partitions) and not self.owed_discoveries()

    def unresolved(self) -> tuple:
        """The partitions unresolved in data or geometry. The listings
        still owed are unresolved too: :meth:`owed_discoveries`."""
        return tuple(p for p in self.partitions if p.unresolved)

    def owed_discoveries(self) -> tuple:
        """The discoveries still owed (pending, failed, unlistable or
        conflict), in the order recorded."""
        return tuple(d for d in self.discoveries if d.owed)

    def for_target(self, i: int) -> TargetCoverage:
        own = tuple(p for p in self.partitions if p.partition.target == i)
        return TargetCoverage(target=i, partitions=own, **_counts(own))

    def to_json(self) -> dict:
        out = {
            "schema": 2,
            "intents": [i.to_json() for i in self.intents],
            "partitions": [p.to_json() for p in self.partitions],
            "work": [w.to_json() for w in self.work],
        }
        if self.witnesses:
            out["witnesses"] = [w.to_json() for w in self.witnesses]
        if self.discoveries:
            out["discoveries"] = [d.to_json() for d in self.discoveries]
        return out

    @classmethod
    def from_json(cls, data: Any) -> "Coverage":
        """Read an untrusted coverage document: JSON text, bytes or a mapping.
        Structural problems raise :class:`~.errors.QueryFileError`; a record
        that is well-formed but inconsistent is reported the same way."""
        document = load_document(data, limit_bytes=MAX_COVERAGE_JSON_BYTES, what="coverage")
        if "schema" not in document or document.get("schema") == 1:
            raise E.QueryFileError(E.Issue(code=E.FILE_MALFORMED, field="file", path=("schema",),
                                          message="This earlier coverage was written by a development version of "
                                                  "cendat. This version cannot read it. Run the query again."))
        check_schema(document, current=2, migrations={}, what="coverage")
        r = Reader()
        return r.finish(read_coverage(r, {k: v for k, v in document.items() if k != "schema"}, ()))

    def summary(self) -> CoverageSummary:
        owed = len(self.owed_discoveries())
        return CoverageSummary(
            partitions=len(self.partitions),
            work=len(self.work),
            attempts=sum(len(w.attempts) for w in self.work),
            work_unresolved=sum(w.state in UNRESOLVED_WORK_STATES for w in self.work),
            complete=self.complete,
            data_complete=self.data_complete,
            outstanding=sum(p.is_leaf and p.unresolved for p in self.partitions) + owed,
            discoveries_owed=owed,
            **_counts(self.partitions),
        )


def _discovery_problems(intents: tuple, discoveries: tuple, work: tuple = ()) -> list:
    """Each discovery belongs to a target that has an intent, no target has
    two discoveries of one prefix, and the lookup a discovery names is a
    lookup on record."""
    problems: list = []
    targets = {i.target for i in intents}
    records = {r.work.id: r for r in work}
    seen: set = set()
    for d in discoveries:
        if d.target not in targets:
            problems.append(f"a discovery belongs to target {d.target}, which has no intent")
        key = (d.target, d.prefix)
        if key in seen:
            problems.append(f"target {d.target} has two discoveries of one prefix")
        seen.add(key)
        if d.work is not None and (d.work not in records or records[d.work].work.kind != "lookup"):
            problems.append(f"a discovery of target {d.target} names {d.work}, which is not a lookup on record")
    return problems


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


def _structure_problems(intents: tuple, partitions: tuple, work: tuple, discoveries: tuple = ()) -> list:
    """The ledger's shape: roots, split graph, splits, and which work serves
    which partition."""
    problems: list = []
    by_target_intent: dict = {}
    for i in intents:
        if i.target in by_target_intent:
            problems.append(f"target {i.target} has more than one intent")
        by_target_intent[i.target] = i
    entries = {pc.id: pc.partition for pc in partitions}
    children, cyclic, graph = split_graph(entries)
    problems.extend(graph)
    roots: dict = {}
    for p in entries.values():
        if p.target not in by_target_intent:
            problems.append(f"partition {p.id} belongs to target {p.target}, which has no intent")
        elif p.split_from is None:
            roots.setdefault(p.target, []).append(p)
            extra = set(p.clauses) - set(by_target_intent[p.target].clauses)
            if extra:
                problems.append(f"partition {p.id} names clauses {sorted(extra)}, which do not apply to target {p.target}")
    listed = {d.target for d in discoveries}
    for t in sorted(by_target_intent):
        if t not in roots and t not in listed:
            problems.append(f"target {t} has no root partition and no listing: nothing accounts for it")
    records = {r.work.id: r for r in work}
    by_target: dict = {}
    for p in entries.values():
        by_target.setdefault(p.target, []).append(p)
    names_of = {t: target_names(ps) for t, ps in by_target.items()}
    for t, names in names_of.items():
        if isinstance(names, str):
            problems.append(f"target {t}: {names}")
    for parent, kids in sorted(children.items()):
        if parent in cyclic or isinstance(names_of.get(entries[parent].target), str):
            continue
        found = split_problems(entries[parent], [entries[k] for k in kids], names=names_of[entries[parent].target])
        problems.extend(found)
    order = run_order(work)
    serving: dict = {}
    for r in work:
        w = r.work
        if w.kind == "lookup" and w.partitions:
            problems.append(f"work {w.id} is a lookup that serves partitions; a lookup serves a listing")
        if w.kind not in DATA_WORK_KINDS:
            continue
        if len(w.partitions) != 1:
            problems.append(f"work {w.id} ({w.kind}) serves {len(w.partitions)} partitions; one request batch serves one leaf")
            continue
        pid = w.partitions[0]
        if pid in entries:
            problems.extend(asks_for_problems(r, entries[pid]))
            serving.setdefault(pid, []).append(r)
    for pid, own in serving.items():
        decider, found = deciding_work(own, order, entries.get(pid))
        problems.extend(f"partition {pid}: {m}" for m in found)
        if decider is not None and decider.state == "expanded" and pid in children:
            idle = [k for k in children[pid] if k not in serving]
            if len(idle) > 1:
                problems.append(
                    f"partition {pid}: the reply of {decider.work.id} can settle only one of its children without work of "
                    f"their own, not {show_ids(idle)}"
                )
    problems.extend(_outcome_problems(by_target_intent, partitions, work))
    return problems


def _outcome_problems(intents: Mapping, partitions: tuple, work: tuple) -> list:
    """Each leaf's data outcome against the one derivation of it
    (:func:`~.ledger_rules.decide_leaves`), every join that claims an
    answer against its chunks (:func:`~.ledger_rules.join_problems`), and
    each leaf's geometry against its intent. A leaf set aside because its
    stored rows failed the check against the ledger is unresolved with
    reason ``exception`` whatever its work decided."""
    out: list = []
    records = {r.work.id: r for r in work}
    for r in work:
        if r.work.kind == "join" and r.state in ("answered", "expanded", "empty"):
            out.extend(f"partition {', '.join(r.work.partitions)}: {m}" for m in join_problems(r, records))
    decisions = decide_leaves([pc.partition for pc in partitions], work)
    for pc in partitions:
        if not pc.is_leaf:
            continue
        p = pc.partition
        d = decisions.get(p.id)
        if pc.data == "empty" and d is not None and d.data == "empty" and d.work is None:
            out.append(f"partition {p.id} is empty, but no work on record found it empty")
            continue
        if d is not None and pc.data != d.data and not (pc.data == "unresolved" and pc.reason in ("exception", "code_unconfirmed")):
            if pc.data in ("answered", "empty"):
                what = "answered it" if pc.data == "answered" else "found it empty"
                out.append(f"partition {p.id} is {pc.data}, but no work on record {what} (the work on record decides it {d.data})")
            else:
                out.append(f"partition {p.id} is {pc.data}, but its deciding work {d.work or '(none)'} decides it {d.data}")
        intent = intents.get(p.target)
        if intent is None:
            continue
        if pc.data == "empty" and pc.geometry != "not_owed":
            out.append(f"partition {p.id} has empty data, so no geometry is owed, but its geometry is {pc.geometry!r}")
        elif intent.geometry and pc.data == "answered" and pc.geometry == "not_owed":
            out.append(f"partition {p.id} has answered data and its target owes geometry, but its geometry is 'not_owed'")
        elif not intent.geometry and pc.geometry != "not_owed":
            out.append(f"partition {p.id} belongs to a target that does not owe geometry, but its geometry is {pc.geometry!r}")
    return out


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
    o = r.obj(value, path, ("n", "at", "seconds", "outcome", "status", "kind", "rows", "bytes", "wait_before_next"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Attempt,
        n=r.integer(o["n"], path + ("n",)),
        at=r.number(o["at"], path + ("at",)),
        seconds=r.number(o["seconds"], path + ("seconds",)),
        outcome=r.text(o["outcome"], path + ("outcome",)),
        status=r.integer(o["status"], path + ("status",), nullable=True),
        kind=r.text(o["kind"], path + ("kind",), nullable=True),
        rows=r.integer(o["rows"], path + ("rows",), nullable=True),
        bytes=r.integer(o["bytes"], path + ("bytes",), nullable=True),
        wait_before_next=r.number(o["wait_before_next"], path + ("wait_before_next",), nullable=True),
    )


def read_work_record(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("work", "state", "attempts", "rows", "children", "failure"), ("found", "run"))
    if o is BAD:
        return BAD
    failure = o["failure"]
    return r.build(
        path,
        WorkRecord,
        work=_read_work(r, o["work"], path + ("work",)),
        state=r.text(o["state"], path + ("state",)),
        attempts=r.array(o["attempts"], path + ("attempts",), lambda v, p: read_attempt(r, v, p)),
        rows=r.integer(o["rows"], path + ("rows",), nullable=True),
        children=r.array(o["children"], path + ("children",), r.text),
        failure=None if failure is None else read_failure(r, failure, path + ("failure",)),
        found=r.array(o.get("found", []), path + ("found",), r.text),
        run=r.text(o.get("run"), path + ("run",), nullable=True),
    )


def read_partition_coverage(r: Reader, value: Any, path: tuple) -> Any:
    fields = ("partition", "data", "columns_unresolved", "geometry", "reason", "rows", "rows_without_geometry", "missing_geoids", "work")
    o = r.obj(value, path, fields)
    if o is BAD:
        return BAD
    return r.build(
        path,
        PartitionCoverage,
        partition=_read_partition(r, o["partition"], path + ("partition",)),
        data=r.text(o["data"], path + ("data",)),
        columns_unresolved=r.array(o["columns_unresolved"], path + ("columns_unresolved",), r.text),
        geometry=r.text(o["geometry"], path + ("geometry",)),
        reason=r.text(o["reason"], path + ("reason",), nullable=True),
        rows=r.integer(o["rows"], path + ("rows",)),
        rows_without_geometry=r.integer(o["rows_without_geometry"], path + ("rows_without_geometry",)),
        missing_geoids=r.array(o["missing_geoids"], path + ("missing_geoids",), r.text),
        work=r.array(o["work"], path + ("work",), r.text),
    )


def read_witness(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("target", "source", "addresses"))
    if o is BAD:
        return BAD
    return r.build(path, Witness, target=r.integer(o["target"], path + ("target",)),
                   source=read_work_record(r, o["source"], path + ("source",)),
                   addresses=r.array(o["addresses"], path + ("addresses",), lambda v, p: r.array(v, p, r.text)))


def read_coverage(r: Reader, value: Any, path: tuple) -> Any:
    """Read a :class:`Coverage` from parsed, untrusted JSON with a
    :class:`~._json.Reader`."""
    o = r.obj(value, path, ("intents", "partitions", "work"), ("discoveries", "witnesses"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Coverage,
        intents=r.array(o["intents"], path + ("intents",), lambda v, p: _read_intent(r, v, p)),
        partitions=r.array(o["partitions"], path + ("partitions",), lambda v, p: read_partition_coverage(r, v, p)),
        work=r.array(o["work"], path + ("work",), lambda v, p: read_work_record(r, v, p)),
        witnesses=r.array(o.get("witnesses", []), path + ("witnesses",), lambda v, p: read_witness(r, v, p)),
        discoveries=r.array(o.get("discoveries", []), path + ("discoveries",), lambda v, p: read_discovery(r, v, p)),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedQuery:
    """A query checked against metadata, with its ledger, the lookups that
    were sent to build it, and the evidence of what was resolved
    (``resolution``)."""

    query: Query
    catalog_generation: int
    capability_version: int
    intents: tuple
    columns: tuple
    partitions: tuple
    lookups: tuple = ()
    notices: tuple = ()
    #: The listings the walk of each target's geography recorded
    #: (:class:`~.scope_walk.Discovery`, each naming its lookup).
    discoveries: tuple = ()
    #: What the resolver resolved (:class:`~.obligations.Resolution`), which
    #: a result keeps and an archive saves so what the query owes can be
    #: computed again; None only for a resolution made without it.
    resolution: Any = None

    def __post_init__(self) -> None:
        from .obligations import Resolution

        _require(isinstance(self.query, Query), "ResolvedQuery.query is a Query")
        _require(self.resolution is None or isinstance(self.resolution, Resolution), "ResolvedQuery.resolution is a Resolution")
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
        _require(all(isinstance(d, Discovery) for d in _tuple(self.discoveries, "ResolvedQuery.discoveries")),
                 "ResolvedQuery.discoveries holds Discovery")
        object.__setattr__(self, "discoveries", tuple(self.discoveries))
        notices = _tuple(self.notices, "ResolvedQuery.notices")
        _require(all(isinstance(n, E.Issue) for n in notices), "notices are Issue values")
        object.__setattr__(self, "intents", intents)
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "partitions", partitions)
        object.__setattr__(self, "lookups", lookups)
        object.__setattr__(self, "notices", notices)


# --------------------------------------------------------------------------
# The failures a result carries
# --------------------------------------------------------------------------


def _work_stage(record: WorkRecord) -> str:
    kind = record.work.kind
    return "lookup" if kind == "lookup" else "geometry" if kind.startswith("geometry") else "data"


def failure_records(coverage: Coverage, query: Query, extra: Optional[Mapping] = None) -> tuple:
    """The failures a result with ``coverage`` carries, by the one rule
    stated on :class:`~.result.FailureRecord`: one per work item that ended
    unresolved, is the latest work of its kind for some partition it
    serves, and bears on a partition still unresolved; one per unresolved
    leaf partition no such record covers (``extra`` may give the record of
    a leaf, by partition id); one per discovery still owed (stage
    ``discovery``, :data:`DISCOVERY_FAILURE_KINDS`); one geometry summary per target whose rows
    lack boundaries (kind ``geometry_unsupported`` when the capability map
    has none for every such row, else ``incomplete_geometry``). Each names
    its ``target_index`` and ``partition_ids``. Ordered
    by stage, then plan order."""
    import dataclasses

    from . import errors as _E

    by_id = {pc.id: pc for pc in coverage.partitions}
    children: dict = {}
    for pc in coverage.partitions:
        if pc.partition.split_from is not None:
            children.setdefault(pc.partition.split_from, []).append(pc.id)

    def open_below(pid: str) -> bool:
        stack = [pid]
        seen = set()
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            pc = by_id.get(node)
            if pc is None:
                continue
            if pc.is_leaf:
                if pc.unresolved:
                    return True
                continue
            stack.extend(children.get(node, ()))
        return False

    records = list(coverage.work)
    order = {r.work.id: k for k, r in enumerate(records)}
    runs = run_order(records)
    latest: dict = {}
    for r in records:
        for pid in r.work.partitions:
            key = (pid, _work_stage(r))
            latest[key] = max(latest.get(key, -1), runs.get(r.run, -1))

    def target_of(pids: Sequence[str]) -> Optional[int]:
        targets = {by_id[p].partition.target for p in pids if p in by_id}
        return targets.pop() if len(targets) == 1 else None

    out = []
    covered: set = set()
    for r in records:
        if r.failure is None:
            continue
        mine = runs.get(r.run, -1)
        if all(latest[(pid, _work_stage(r))] > mine for pid in r.work.partitions):
            continue
        if any(open_below(pid) for pid in r.work.partitions):
            pids = tuple(p for p in r.work.partitions if p in by_id)
            rec = dataclasses.replace(r.failure, target_index=target_of(pids), partition_ids=pids)
            out.append((rec.sort_key(order[r.work.id]), rec))
            covered.update(r.work.partitions)
    n = len(records)
    extra = extra or {}
    for k, pc in enumerate(coverage.partitions):
        if not (pc.is_leaf and pc.data == "unresolved"):
            continue
        p = pc.partition
        if pc.id in extra:
            rec = dataclasses.replace(extra[pc.id], target_index=p.target, partition_ids=(pc.id,))
            out.append((rec.sort_key(n + k), rec))
            continue
        if pc.id in covered:
            continue
        kind = pc.reason if pc.reason in _E.FAILURE_KINDS else (
            "parent_not_listable" if pc.reason == _E.SCOPE_PARENT_NOT_LISTABLE else "not_attempted")
        target = query.targets[p.target]
        if kind == "code_unconfirmed":
            rec = FailureRecord(stage="data", kind=kind, retryable=True,
                                reason=f"Partition {p.id} lacks a row at a place where another reply showed data.",
                                product=target.product, level=target.level, target_index=p.target, partition_ids=(pc.id,))
            out.append((rec.sort_key(n + k), rec))
            continue
        rec = FailureRecord(stage="discovery" if kind in ("parent_not_listable", "lookup_failed") else "planning",
                            kind=kind, reason=f"Partition {p.id} is unresolved: {pc.reason}.",
                            product=target.product, level=target.level, target_index=p.target, partition_ids=(pc.id,))
        out.append((rec.sort_key(n + k), rec))
    by_work = {r.work.id: r for r in records}
    for k, d in enumerate(coverage.owed_discoveries()):
        rec = discovery_failure(d, query, by_work.get(d.work) if d.work is not None else None)
        out.append((rec.sort_key(2 * n + k), rec))
    for i, target in enumerate(query.targets):
        lacking = tuple(pc.id for pc in coverage.partitions if pc.is_leaf and pc.partition.target == i and pc.rows_without_geometry)
        if lacking:
            count = sum(by_id[pid].rows_without_geometry for pid in lacking)
            # Boundaries the capability map does not have are named as such:
            # trying again cannot help.
            unsupported = all(by_id[pid].reason == "geometry_unsupported" for pid in lacking)
            kind = "geometry_unsupported" if unsupported else "incomplete_geometry"
            rec = FailureRecord(stage="geometry", kind=kind, reason=f"{count} row(s) of set {i} have no boundaries.",
                                product=target.product, level=target.level, target_index=i, partition_ids=lacking)
            out.append((rec.sort_key(2 * n + i), rec))
    out.sort(key=lambda kv: kv[0])
    return tuple(rec for _, rec in out)


#: The failure kind a discovery still owed is reported under, by outcome.
DISCOVERY_FAILURE_KINDS = {
    "pending": "not_attempted",
    "failed": "lookup_failed",
    "unlistable": "parent_not_listable",
    "conflict": "listing_conflict",
}


def discovery_failure(discovery: Discovery, query: Query, lookup: Optional[WorkRecord] = None) -> FailureRecord:
    """The failure record of a discovery still owed: stage ``discovery``,
    the kind :data:`DISCOVERY_FAILURE_KINDS` gives for its outcome (a
    listing the product cannot make is not retryable; the others are),
    naming its target. It names no partition: a discovery is not one. A
    failed listing whose lookup is on record (``lookup``) is that lookup's
    own failure (its request, attempts, cause and whether trying again can
    help), named for the discovery's target."""
    if not discovery.owed:
        raise ValueError("only a discovery still owed is a failure")
    if discovery.outcome == "failed" and lookup is not None and lookup.failure is not None:
        import dataclasses

        return dataclasses.replace(lookup.failure, stage="discovery", kind=DISCOVERY_FAILURE_KINDS["failed"],
                                   target_index=discovery.target, partition_ids=())
    kind = DISCOVERY_FAILURE_KINDS[discovery.outcome]
    where = "/".join(discovery.prefix) if discovery.prefix else "the top"
    what = {
        "pending": "were not listed",
        "failed": "could not be listed",
        "unlistable": "cannot be listed for this product",
        "conflict": "were listed, but the data showed codes the listing left out",
    }[discovery.outcome]
    reason = f"The codes of {E.shown_text(discovery.listed)} under {E.shown_text(where)} {what}."
    if discovery.evidence:
        shown = ", ".join(f"{E.shown_text(code)} ({kind} from run {E.shown_text(run)})"
                          for code, run, kind in discovery.evidence[:5])
        reason += f" Left out: {shown}."
    target = query.targets[discovery.target] if discovery.target < len(query.targets) else None
    return FailureRecord(stage="discovery", kind=kind, reason=reason, retryable=discovery.outcome != "unlistable",
                         product=None if target is None else target.product, level=None if target is None else target.level,
                         target_index=discovery.target)


# --------------------------------------------------------------------------
# Conservation of the ledger: see ledger_rules
# --------------------------------------------------------------------------

__all__ = [
    "Attempt",
    "Coverage",
    "CoverageSummary",
    "DISCOVERY_FAILURE_KINDS",
    "PartitionCoverage",
    "ResolvedQuery",
    "TargetCoverage",
    "WorkRecord",
    "assert_conserved",
    "check_conservation",
    "discovery_failure",
    "failure_records",
    "is_complete",
    "is_data_complete",
]
