"""Operations on the ledger of partitions, as pure functions. Internal to
engines: front ends read a result's coverage and its retry answer instead.

The ledger is every partition of every target: one root per leaf of the
walk of its geography, and the children made by splitting them at run time.
The leaves of a target ask for each place at most once; with the listings
of the walk (the coverage's discoveries) they account for what the query
asked of it. Every function here returns new values and leaves its inputs
alone.

* :func:`number_partitions`: order draft partitions and give them ids.
* :func:`split_explicit`: the one kind of split (of explicit codes);
  :func:`split_for_batches` makes one leaf per request batch.
* :func:`place_evidence`, :func:`mark_conflicts`: a listing that rows held
  contradict is ``conflict``, derived from the rows and the listing's
  answer.
* :func:`decide_leaves`, :func:`derive_partitions`, :func:`build_coverage`:
  each partition's data and geometry outcome, from the work records and
  what was stored; :func:`derive_coverage`, the one way a publishable
  coverage is built, from what the query owes.
* :func:`carry_settled`, :func:`retry_needs`: the starting ledger of a retry,
  and what the retry must still do.
* :func:`ledger_problems`: whether a result's ledger is what its query
  owes (:func:`cendat.contracts.obligations`); :func:`rows_problems`:
  whether its stored rows, fragments and boundaries agree with its
  ledger and every outcome is the one the shared derivation gives;
  :func:`result_problems`: both, as an engine checks a result before it
  is published and the loader checks a saved one.

Outcomes are derived, never stored by hand. A leaf's data outcome comes from
its own current work, the latest run's (see :func:`decide_leaves`).

The checks that read stored rows (:func:`place_evidence`,
:func:`geometry_facts`, :func:`rows_problems`) step the pacer of a save or
a load running in their context (:func:`cendat.engine.store.current_pacer`)
every :data:`~cendat.engine.store.PACE_ROWS` rows they read, so that a
cancel stops them and their reading is counted; with no pacer they read as
they always did.
"""

from __future__ import annotations

import dataclasses
import itertools
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Mapping, Optional, Sequence

from cendat.contracts import (
    ALL,
    CendatError,
    Coverage,
    Intent,
    Issue,
    ObligationError,
    Obligations,
    Partition,
    PartitionCoverage,
    QueryError,
    Resolution,
    RetrySelector,
    WorkRecord,
    child_partition_id,
    column_problems,
    fragment_id,
    obligation_problems,
    obligations,
    partition_id,
)
from cendat.contracts.coverage import MISSING_GEOIDS_CAP, Witness
from cendat.contracts.ids import code_sort_key, is_code
from cendat.contracts.ledger_rules import (
    MAX_PROBLEMS,
    LeafDecision,
    bounded,
    check_addresses,
    decide_leaves,
    expect_within,
    ledger_order,
    pad,
    parents_of,
    predicates,
)
from cendat.contracts.scope_walk import Discovery
from cendat.contracts.retry import NOT_RETRYABLE as _NOT_RETRYABLE
from cendat.contracts.retry import retry_eligibility
from cendat.contracts.patterns import PatternIndex

from . import budget as B
from .permit import aside, crossing, stepped
from .permit import step as permit_step
from .store import PACE_ROWS, Piece, Segment, SegmentRun, current_pacer, whole_number_type

DATA_KINDS = ("data", "confirm", "join")
GEOMETRY_KINDS = ("geometry_count", "geometry_page", "geometry_join")

#: Reasons that trying again cannot change: the branch cannot be listed, or
#: the boundaries are not available (a refused key is decided by
#: :func:`~cendat.contracts.retry.retry_eligibility`).
NOT_RETRYABLE = _NOT_RETRYABLE


# --------------------------------------------------------------------------
# Order and identity
# --------------------------------------------------------------------------


def failure_status(attempts: Sequence) -> Optional[int]:
    """The status a work item's failure records: that of the last attempt
    that has one, or None. The one rule: the engine records a failure by
    it, and the loader of a saved result checks a failure against it."""
    return next((a.status for a in reversed(attempts) if a.status is not None), None)


def _child_key(pid: str) -> tuple:
    return tuple(int(x) for x in pid[1:].split("."))


def leaves(partitions: Iterable[Partition]) -> tuple:
    """The partitions that carry their own outcome, in ledger order."""
    ordered = ledger_order(partitions)
    split = parents_of(ordered)
    return tuple(p for p in ordered if p.id not in split)


def number_partitions(drafts: Iterable[Partition]) -> tuple:
    """Sort draft partitions by target, then path (codes in text order,
    wildcard last), then codes, and number them ``p000001``, ``p000002`` ...

    Drafts may carry any id; ``split_from`` must be ``None``.
    """
    items = list(drafts)
    if any(p.split_from is not None for p in items):
        raise ValueError("number_partitions takes partitions the resolver made, not split children")
    items.sort(key=lambda p: (p.sort_key(), _codes_key(p.codes)))
    return tuple(dataclasses.replace(p, id=partition_id(i + 1)) for i, p in enumerate(items))


def _codes_key(codes: Any) -> tuple:
    return (1, ()) if codes is ALL else (0, tuple(codes))


# --------------------------------------------------------------------------
# Splitting
# --------------------------------------------------------------------------


def split_explicit(partition: Partition, groups: Sequence[Sequence[str]]) -> tuple:
    """Split a partition with explicit codes into children whose codes are
    the given groups, in order. The groups must be non-empty, disjoint, at
    least two, and together exactly the partition's codes. Each child keeps
    the expected places among its codes."""
    if partition.codes is ALL:
        raise ValueError(f"{partition.id} is a wildcard partition; only explicit codes are split")
    groups = [tuple(sorted(set(g))) for g in groups]
    if len(groups) < 2 or any(not g for g in groups):
        raise ValueError("a split needs at least two non-empty groups of codes")
    flat = [c for g in groups for c in g]
    if len(set(flat)) != len(flat):
        raise ValueError("the groups of a split are disjoint")
    if set(flat) != set(partition.codes):
        raise ValueError(f"the groups of a split add up to the codes of {partition.id}")
    children = []
    for k, codes in enumerate(groups, start=1):
        children.append(
            Partition(
                id=child_partition_id(partition.id, k),
                target=partition.target,
                clauses=partition.clauses,
                path=partition.path,
                codes=codes,
                expect=expect_within(partition.expect, codes),
                split_from=partition.id,
                state=partition.state,
                reason=partition.reason,
            )
        )
    return tuple(children)


def split_for_batches(partition: Partition, batches: Sequence[Sequence[str]]) -> tuple:
    """The leaves one request batch each serves: the partition itself when
    one batch asks for all of it, otherwise its explicit split into one
    child per batch, in order. Every data, confirmation or join item then
    serves exactly one leaf and asks for exactly its pattern."""
    batches = [b if b is ALL else tuple(b) for b in batches]
    if len(batches) == 1 and (batches[0] is ALL or partition.codes is ALL or set(batches[0]) == set(partition.codes)):
        return (partition,)
    if partition.codes is ALL:
        raise ValueError(f"{partition.id} asks for every code; it is one batch")
    return split_explicit(partition, batches)


# --------------------------------------------------------------------------
# Outcomes
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GeometryFacts:
    """What reconciling one leaf's rows with boundaries found.

    ``rows_without`` rows lack a usable feature and ``missing_geoids`` names
    them (capped where the coverage keeps them). The count is decided by the
    rows and every feature the result holds, whatever fetched it: features
    carried from an earlier result count. ``kind`` is set when the latest
    boundary work for the leaf did not answer (the failure kind,
    ``cancelled`` or ``not_attempted``): it is the reason of an unresolved
    outcome. With ``kind`` set and ``rows_without`` left out (None), every
    row lacks geometry; without ``kind``, None means none does.
    """

    rows_without: Optional[int] = None
    missing_geoids: tuple = ()
    kind: Optional[str] = None


def derive_partitions(
    intents: Sequence[Intent],
    partitions: Iterable[Partition],
    work: Iterable[WorkRecord],
    *,
    rows: Optional[Mapping[str, int]] = None,
    geometry: Optional[Mapping[str, GeometryFacts]] = None,
    broken: Optional[Mapping[str, str]] = None,
) -> tuple:
    """Every partition's outcome, in ledger order.

    ``rows`` gives the rows stored for each leaf; ``geometry`` what
    reconciling them with boundaries found; ``broken`` maps leaves whose
    stored rows failed the check against the ledger to the failure kind
    they end unresolved with. A partition that has been split is ``split``.
    A leaf's data is decided by :func:`decide_leaves`; geometry is
    ``not_owed`` when the query did not ask for it or the data is empty;
    ``unresolved`` (with the data's reason) when the data is; otherwise
    ``answered`` when every row has a feature and ``unresolved`` when some
    row has none.
    """
    rows = rows or {}
    geometry = geometry or {}
    broken = broken or {}
    owed = {i.target: i.geometry for i in intents}
    ordered = ledger_order(partitions)
    split = parents_of(ordered)
    work = tuple(work)
    decisions = decide_leaves(ordered, work)
    serving: dict = {}
    for r in work:
        for pid in r.work.partitions:
            serving.setdefault(pid, []).append(r.work.id)
    out = []
    permit_step()
    for p in stepped(ordered):
        work_ids = tuple(serving.get(p.id, ()))
        if p.id in split:
            out.append(PartitionCoverage(partition=p, data="split", geometry="split", work=work_ids))
            continue
        decision = decisions[p.id]
        data, reason, columns = decision.data, decision.reason, decision.columns
        if p.id in broken and (data != "unresolved" or broken[p.id] == "exception"):
            data, reason, columns = "unresolved", broken[p.id], ()
        n = int(rows.get(p.id, 0)) if data != "empty" else 0
        if not owed.get(p.target, False) or data == "empty":
            geo, without, missing = "not_owed", 0, ()
        else:
            facts = geometry.get(p.id)
            if facts is None:
                facts = GeometryFacts(kind="not_attempted")
            if facts.rows_without is None:
                without = n if facts.kind is not None else 0
            else:
                without = min(n, facts.rows_without)
            if data == "unresolved":
                geo = "unresolved"
                missing = tuple(facts.missing_geoids)[: min(MISSING_GEOIDS_CAP, without)]
            elif without == 0:
                geo, missing = "answered", ()
            else:
                missing = tuple(facts.missing_geoids)[: min(MISSING_GEOIDS_CAP, without)]
                geo, reason = "unresolved", facts.kind or "incomplete_geometry"
        out.append(
            PartitionCoverage(
                partition=p,
                data=data,
                columns_unresolved=columns if data == "unresolved" else (),
                geometry=geo,
                reason=reason,
                rows=n,
                rows_without_geometry=without,
                missing_geoids=missing,
                work=work_ids,
            )
        )
    return tuple(out)


def build_coverage(
    intents: Sequence[Intent],
    partitions: Iterable[Partition],
    work: Iterable[WorkRecord],
    *,
    rows: Optional[Mapping[str, int]] = None,
    geometry: Optional[Mapping[str, GeometryFacts]] = None,
    broken: Optional[Mapping[str, str]] = None,
    discoveries: Sequence[Discovery] = (),
) -> Coverage:
    """A :class:`~cendat.contracts.Coverage` from the ledger, the work
    records and the listings of the walks (``discoveries``), with every
    outcome derived by :func:`derive_partitions`. Work records keep their
    order."""
    work = tuple(work)
    return Coverage(
        intents=tuple(intents),
        partitions=derive_partitions(intents, partitions, work, rows=rows, geometry=geometry, broken=broken),
        work=work,
        discoveries=tuple(discoveries),
    )


def derive_coverage(owed: Obligations, partitions: Iterable[Partition], work: Iterable[WorkRecord], *,
                    rows: Optional[Mapping[str, int]] = None, geometry: Optional[Mapping[str, GeometryFacts]] = None,
                    broken: Optional[Mapping[str, str]] = None, discoveries: Optional[Sequence[Discovery]] = None) -> Coverage:
    """The one way a publishable coverage is built: what the query owes
    (``owed``, :func:`~cendat.contracts.obligations`), the ledger of
    validated splits and the work records, the listings (``discoveries``:
    those ``owed`` replayed, with the contradictions the rows show marked,
    :func:`mark_conflicts`), and the facts of the data held (rows per leaf,
    boundary facts, leaves set aside). Raises ``ValueError`` when the
    ledger is not what the query owes
    (:func:`~cendat.contracts.obligation_problems`). An engine builds the
    coverage it publishes this way; the loader rebuilds a saved one this
    way and compares."""
    partitions = tuple(partitions)
    work = tuple(work)
    permit_step()
    problems = obligation_problems(owed, partitions, work)
    permit_step()
    if problems:
        raise ValueError("the ledger is not what the query owes: " + "; ".join(problems[:3]))
    return build_coverage(owed.intents, partitions, work, rows=rows, geometry=geometry, broken=broken,
                          discoveries=owed.discoveries if discoveries is None else discoveries)


def owed_by(result: Any) -> Optional[Obligations]:
    """What a result's query owes, computed from its resolution evidence and
    its recorded listings, or None when it has none or the evidence cannot
    give it."""
    resolution = getattr(result, "resolution", None)
    if not isinstance(resolution, Resolution):
        return None
    try:
        return obligations(result.query, resolution, result.coverage.discoveries)
    except (ObligationError, CendatError):
        return None


# --------------------------------------------------------------------------
# Reading stored rows, paced
# --------------------------------------------------------------------------


#: Rows read between two steps of the permit: what reads them (their codes
#: checked, each looked for among its leaf's) takes several microseconds a row.
ROW_STEP = 256


def _blocks(items: Iterable, n: int = 1024) -> Iterator[list]:
    """``items``, ``n`` at a time."""
    items = iter(items)
    while block := list(itertools.islice(items, n)):
        yield block


def _rows_of(segments: Sequence, columns: Sequence) -> Iterator[tuple]:
    """The cells of ``columns`` of every row of ``segments`` (pieces, or
    anything whose ``cells(column)`` gives a column's cells), one tuple a
    row, in order. While a save or a load is paced, a step of its pacer
    before each piece and after every :data:`PACE_ROWS` rows, counting a
    read of each column of each row; and paced or not, a step of the permit
    (:mod:`cendat.engine.permit`) after every :data:`ROW_STEP` rows."""
    pacer = current_pacer()
    for seg in itertools.chain.from_iterable(s.parts if isinstance(s, SegmentRun) else (s,) for s in segments):
        if not isinstance(seg, (Piece, Segment)) or seg.n_rows <= PACE_ROWS:
            cells = [seg.cells(j) for j in columns]
            if pacer and cells:
                pacer.rows(len(cells[0]) * len(columns))
            yield from stepped(zip(*cells), ROW_STEP)
            continue
        source = seg.segment if isinstance(seg, Piece) else seg
        first = seg.first if isinstance(seg, Piece) else 0
        made = [source.column(j) for j in columns]  # for as long as this piece is read
        for a in range(first, first + seg.n_rows, PACE_ROWS):
            b = min(first + seg.n_rows, a + PACE_ROWS)
            if pacer:
                pacer.rows((b - a) * len(columns))
            yield from stepped(zip(*(column.cells(a, b) for column in made)), ROW_STEP)


def _cells_of(segments: Sequence, j: int) -> Iterator[Any]:
    """Every cell of column j, paced as for rows."""
    for (cell,) in _rows_of(segments, (j,)):
        yield cell


# --------------------------------------------------------------------------
# Listings the data contradicts
# --------------------------------------------------------------------------


def _address_rows(columns: Sequence, pieces: Sequence, level: Any, checkpoint: Any = None) -> Iterator[tuple]:
    """Geography cells only, from the layout that actually produced them."""
    index = {c.name: c.index for c in columns or () if c.role == "geography"}
    if not all(n in index for n in level.hierarchy):
        return
    geo = [index[n] for n in level.hierarchy]
    for piece in pieces:
        for k, address in enumerate(_rows_of([piece], geo)):
            if checkpoint and k % PACE_ROWS == 0:
                checkpoint()
            if all(is_code(x) for x in address):
                yield address


class ComparisonStorageError(CendatError):
    """The temporary index needed to compare geography codes is unavailable."""


@contextmanager
def _temporary_index() -> Iterator[Any]:
    """Open a private database only when the comparison spills to disk."""
    try:
        import sqlite3
    except ImportError:
        raise ComparisonStorageError(Issue(
            code="engine.temporary_storage", retryable=True,
            message="Comparing this many geography codes requires SQLite. Use a Python build with SQLite support and try again.",
        )) from None

    def unavailable() -> ComparisonStorageError:
        return ComparisonStorageError(Issue(
            code="engine.temporary_storage", retryable=True,
            message="The temporary SQLite index for geography codes could not be used. "
                    "Check that the temporary folder is writable and has enough free space, then try again.",
        ))

    # What SQLite does may reach a disk: it is done outside the permit.
    try:
        with aside():
            connection = sqlite3.connect("")
    except (sqlite3.Error, OSError):
        raise unavailable() from None
    try:
        try:
            with aside():
                connection.execute("pragma cache_size=-256")
                connection.execute("pragma journal_mode=off")
                connection.execute("create table places(t integer, a text, flags integer, primary key(t,a)) without rowid")
            yield connection
        finally:
            with aside():
                connection.close()
    except sqlite3.Error:
        # File reads outside SQLite keep their own errors.
        raise unavailable() from None


# One pair of statements per connection, independent of the lengths of
# partial blocks. In both, the first parameter is the target, followed by
# the names in order. Reuse that target in every row of the insert.
_CLAIM_ROWS = 256
_CLAIM_CHARS = 16 * 1024
_CLAIM_FOUND = "select 1 from places where t=? and a in (" + ",".join(["?"] * _CLAIM_ROWS) + ") limit 1"
_CLAIM_INSERT = "insert into places values " + ",".join(["(?1,?,2)"] * _CLAIM_ROWS)


def _claim_group(index: "_Places", target: int, names: list) -> bool:
    """Insert a whole group known to be new, or leave it for ordered insertion."""
    # Bound copies of the names in the bindings and the IN index within
    # the existing temporary index workspace, even for very wide paths.
    if len(names) != _CLAIM_ROWS or sum(map(len, names)) > _CLAIM_CHARS or len(set(names)) != len(names):
        return False
    db = index.db
    params = [target, *names]
    with aside():
        crossing("a database")
        if index._groups_fit is None:
            import sqlite3

            # The private connection keeps its limits for its lifetime.
            # Allow four UTF-8 bytes per character and room for the record
            # header, integer target and flags. If in doubt, bind in order
            # so a later oversized value cannot mask an earlier duplicate.
            index._groups_fit = (
                db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) >= len(params)
                and db.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH) >= max(len(_CLAIM_FOUND), len(_CLAIM_INSERT))
                and db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) >= 4 * _CLAIM_CHARS + 64
            )
        if not index._groups_fit:
            return False
        # The lookup prevents expected duplicates. With journalling off,
        # a failed insert may still leave rows behind. Let the error escape
        # and discard the index without retrying on this connection.
        if db.execute(_CLAIM_FOUND, params).fetchone() is not None:
            return False
        db.execute(_CLAIM_INSERT, params)
    return True


class _Places:
    """Exact membership in arbitrary row order, with a bounded cache.

    Small comparisons stay in memory. Larger ones use a private temporary
    database, closed even on a failed comparison. No hash or sort order
    of the service's rows is assumed. Codes cannot contain a slash.

    How long a disk takes is bounded by no number of rows, so nothing is asked
    of the database while the permit is held: its callers read their rows a
    block at a time and give each block over :meth:`apart`.
    """

    def __init__(self, db: Any) -> None:
        self.db = db
        self.small: dict = {}
        self._groups_fit: Optional[bool] = None

    @classmethod
    @contextmanager
    def open(cls, account: Any, count: int, width: int) -> Iterator["_Places"]:
        """Reserve the workspace before opening the index and release it even if opening fails."""
        spill = count > 1024
        amount = (512 * 1024 if spill else count * (256 + 96 * width)) + min(count, PACE_ROWS) * width * 96
        held = account.reserve({"bytes_in_flight": amount}) if count and account else nullcontext()
        if not held:
            raise B.plan_refusal(held, what="Comparing place evidence")
        with held, _temporary_index() if spill else nullcontext() as db:
            yield cls(db)

    def apart(self) -> Any:
        """A ``with`` block for a block of additions and questions: outside
        the permit when they may reach a disk."""
        return aside() if self.db else nullcontext()

    def _fetched(self, *query: Any) -> Iterator[tuple]:
        with aside():
            found = self.db.execute(*query)
        while True:
            with aside():
                rows = found.fetchmany(1024)
            if not rows:
                return
            yield from stepped(rows, ROW_STEP)

    def add(self, target: int, address: tuple, flags: int) -> None:
        if self.db:
            crossing("a database")
            self.db.execute("insert into places values(?,?,?) on conflict(t,a) do update set flags=flags|excluded.flags",
                            (target, "/".join(address), flags))
        else:
            key = (target, address)
            self.small[key] = self.small.get(key, 0) | flags

    def has(self, target: int, address: tuple) -> bool:
        if self.db:
            crossing("a database")
            return self.db.execute("select 1 from places where t=? and a=?", (target, "/".join(address))).fetchone() is not None
        return (target, address) in self.small

    def claim(self, target: int, addresses: Sequence) -> Optional[tuple]:
        """Add places that are to be new, in order: the first that is there
        already, or None. Database work is grouped and outside the permit."""
        if not self.db:
            for address in addresses:
                if self.has(target, address):
                    return address
                self.add(target, address, 2)
            return None
        import sqlite3  # there is a database, so there is SQLite

        # Build every name before the first write, even for a bad address
        # at the end. Group the names without requiring sliceable input.
        names = ["/".join(a) for a in addresses]
        for group, part in enumerate(_blocks(names, _CLAIM_ROWS)):
            if _claim_group(self, target, part):
                continue
            # A repeated name can follow an earlier hit in the index. Let
            # the original ordered inserts decide which came first and
            # keep exactly the successful prefix.
            rows = [(target, name) for name in part]
            with aside():
                crossing("a database")
                before = self.db.total_changes
                try:
                    self.db.executemany("insert into places values(?,?,2)", rows)
                except sqlite3.IntegrityError:
                    return addresses[group * _CLAIM_ROWS + (self.db.total_changes - before)]
        return None

    def missing(self) -> Iterator[tuple]:
        if self.db:
            for t, a in self._fetched("select t,a from places where flags=1"):
                yield t, tuple(a.split("/"))
        else:
            yield from (key for key, flags in self.small.items() if flags == 1)


class ReplacementRows(_Places):
    """Share a single geography read between replacement and evidence.

    New pieces of a leaf all come from this run. Index them as one
    population for comparison, then project their union once. Older
    pieces and fragments can have different producers, so keep each
    separate until the surviving sources are known.
    """

    def __init__(self, db: Any) -> None:
        super().__init__(db)
        self.groups: dict = {}

    def covers_previous(self, target: Any, columns: tuple, new: Sequence, previous: Sequence, fragments: Sequence,
                        checkpoint: Any) -> bool:
        if not new:
            return not any(p.n_rows for p in previous) and not any(f.n_rows for f in fragments)
        group = len(self.groups) + 1
        for k, piece in enumerate(new):
            self.groups[id(piece)] = group if k == 0 else None
        for block in _blocks(_address_rows(columns, new, target.level, checkpoint)):
            with self.apart():
                for a in block:
                    self.add(group, a, 2)
        covers = True
        for cols, pieces in [(columns, previous)] + [(f.columns, [f.segment]) for f in fragments]:
            for piece in pieces:
                earlier = len(self.groups) + 1
                self.groups[id(piece)] = earlier
                for block in _blocks(_address_rows(cols, [piece], target.level, checkpoint)):
                    with self.apart():
                        for a in block:
                            self.add(earlier, a, 1)
                            if covers and not self.has(group, a):
                                covers = False
        return covers

    def addresses(self, piece: Any) -> Iterator[tuple]:
        group = self.groups[id(piece)]
        if group is None:
            return
        if self.db:
            for (a,) in self._fetched("select a from places where t=?", (group,)):
                yield tuple(a.split("/"))
        else:
            yield from (a for t, a in self.small if t == group)


def _reaches(source: Any, receiver: Any) -> bool:
    a, b = source.level, receiver.level
    if source.product != receiver.product or a.hierarchy[:len(b.hierarchy)] != b.hierarchy:
        return False
    return len(a.hierarchy) > len(b.hierarchy) or not a.sumlev or not b.sumlev or a.sumlev == b.sumlev


def _witness_valid(w: Witness, query: Any, intents: Sequence, records: dict) -> bool:
    """Check a retired producer against its own request and applicable scope."""
    if w.target >= len(query.targets):
        return False
    t = query.targets[w.target]
    r = w.source
    item = r.work
    exp = item.expects
    req = item.request
    if item.id in records and r != records[item.id]:
        return False
    if exp.level != t.level or tuple(n for n, _ in exp.path) != t.level.requires:
        return False
    if item.kind != "join":
        if (req is None or req.product != t.product or req.for_ != (t.level.name, exp.codes)
                or req.in_ != predicates(exp.path) or not r.attempts or r.attempts[-1].outcome != "ok"
                or r.attempts[-1].rows != r.rows):
            return False
    elif not item.depends_on:
        return False
    clauses = [query.scope[k].where_map for i in intents if i.target == w.target for k in i.clauses]
    for a in w.addresses:
        if (len(a) != len(t.level.hierarchy) or (exp.codes is not ALL and a[-1] not in exp.codes)
                or any(c is not ALL and c != v for (_, c), v in zip(exp.path, a))):
            return False
        if not any(all(where.get(n, ALL) is ALL or c in where[n] for n, c in zip(t.level.hierarchy, a))
                   for where in clauses):
            return False
    return True


def place_evidence(query: Any, intents: Sequence, discoveries: Sequence, partitions: Sequence,
                   work: Sequence, sets: Sequence, *, witnesses: tuple = (), retired: Sequence = (),
                   account: Any = None, checkpoint: Any = None, retained: int = 0,
                   compared: Optional[ReplacementRows] = None) -> tuple:
    """Derive listing disagreements, data gaps and irreducible proof.

    A successful lookup speaks only for geography. A row also speaks
    for every receiving population on its exact ancestor path. Matching
    against the actual leaves intersects that implication with each
    target's own clauses. No source of evidence supplies a request.
    """
    targets = query.targets
    records = {r.work.id: r for r in work}
    wanted: dict = {}
    shown: dict = {}
    for d in discoveries:
        if d.outcome in ("found", "empty", "conflict") and d.target < len(targets):
            key = (targets[d.target].product, d.parents[:len(d.prefix) + 1], d.prefix)
            missing = shown[d.target, d.prefix] = {}
            wanted.setdefault(key, []).append((set(d.found), missing))

    def geography(product: Any, names: tuple, address: tuple, run: str, kind: str) -> None:
        for k, code in enumerate(address):
            for found, missing in wanted.get((product, names[:k+1], address[:k]), ()):
                if code not in found and run:
                    if code not in missing or (kind == "rows" and missing[code][-1] == "listing"):
                        missing[code] = (code, run, kind)

    pacer = current_pacer()

    def step() -> None:
        if checkpoint:
            checkpoint()
        if pacer:
            pacer.step()
        else:
            permit_step()

    for r in work:
        if r.work.kind != "lookup" or r.state != "answered":
            continue
        if not r.found or not r.attempts or r.attempts[-1].outcome != "ok" or r.attempts[-1].rows != r.rows:
            raise ValueError("an answered lookup lacks its validated positive codes")
        req = r.work.request
        path = r.work.expects.path
        names = tuple(n for n, _ in path) + (req.for_[0],)
        prefix = tuple(c for _, c in path)
        if (req.in_ != predicates(path) or req.for_[1] is not ALL or not all(is_code(c) for c in prefix)
                or not any(t.product == req.product and t.level.requires[:len(names)] == names for t in targets)
                or r.rows != len(r.found) or not r.run):
            raise ValueError("a lookup's positive codes do not agree with its request or hierarchy")
        for k, c in enumerate(r.found):
            if k % PACE_ROWS == 0:
                step()
            geography(req.product, names, prefix + (c,), r.run, "listing")

    listed = {(product, names) for product, names, _ in wanted}
    recipients = [[j for j, b in enumerate(targets) if _reaches(a, b)] for a in targets]
    # A single target with no retired pieces proves its own rows directly.
    indexed = {j for i, group in enumerate(recipients) for j in group if i != j}
    indexed.update(w.target for w in witnesses)
    indexed.update(i for i, *_ in retired)
    addresses = [PatternIndex() for t in targets]
    for p in leaves(partitions):
        if p.target in indexed:
            for code in ((ALL,) if p.codes is ALL else p.codes):
                addresses[p.target].add(tuple(c for _, c in p.path) + (code,), p.id)
    count = sum((sum(p.n_rows for p in s.segments) + sum(f.n_rows for f in s.fragments))
                * len(indexed.intersection(recipients[i])) for i, s in enumerate(sets))
    count += sum(len(w.addresses) for w in witnesses) * len(targets)
    count += sum(p.n_rows for _, _, p, _ in retired) * len(targets)
    width = max((len(t.level.hierarchy) for t in targets), default=1)
    gaps = {}
    residual = []
    with _Places.open(account, count, width) as index:
        def project(i: int, a: tuple, run: str, row: bool) -> None:
            t = targets[i]
            if wanted:
                geography(t.product, t.level.hierarchy, a, run, "rows")
            for j in recipients[i]:
                if j in indexed:
                    index.add(j, a[:len(targets[j].level.hierarchy)], 2 if row and i == j else 1)

        def read(piece: Any, cols: Sequence, level: Any, depth: int) -> Iterator[tuple]:
            if compared is not None and id(piece) in compared.groups:
                for k, a in enumerate(compared.addresses(piece)):
                    if k % PACE_ROWS == 0:
                        step()
                    yield a[:depth]
            elif depth == len(level.hierarchy):
                yield from _address_rows(cols, [piece], level, checkpoint)
            else:
                indexes = {c.name: c.index for c in cols or () if c.role == "geography"}
                if any(n not in indexes for n in level.hierarchy[:depth]):
                    return
                geo = [indexes[n] for n in level.hierarchy[:depth]]
                for k, a in enumerate(_rows_of([piece], geo)):
                    if checkpoint and k % PACE_ROWS == 0:
                        checkpoint()
                    yield a

        for i, s in enumerate(sets):
            level = targets[i].level
            if not indexed.intersection(recipients[i]):
                # For an unchanged population with no cross-target claims,
                # read only the prefixes a listing actually asserted.
                depths = [k for k in range(1, len(level.hierarchy) + 1)
                          if (targets[i].product, level.hierarchy[:k]) in listed]
                if not depths:
                    continue
                depth = max(depths)
                for cols, piece, wid in ([(s.columns, p, p.work) for p in s.segments]
                                         + [(f.columns, f.segment, f.work_id) for f in s.fragments]):
                    if wid not in records:
                        continue
                    previous = None
                    for a in read(piece, cols, level, depth):
                        if a != previous and all(is_code(c) for c in a):
                            geography(targets[i].product, level.hierarchy, a, records[wid].run, "rows")
                        previous = a
                continue
            for p in s.segments:
                if p.work in records:
                    for block in _blocks(read(p, s.columns, level, len(level.hierarchy))):
                        with index.apart():
                            for a in block:
                                project(i, a, records[p.work].run, True)
            for f in s.fragments:
                if f.work_id in records:
                    for rows in _blocks(read(f.segment, f.columns, level, len(level.hierarchy))):
                        with index.apart():
                            for a in rows:
                                project(i, a, records[f.work_id].run, False)

        def keep(i: int, source: WorkRecord, block: list) -> None:
            nonlocal retained
            w = Witness(target=i, source=source, addresses=tuple(block))
            if account:
                retained += w.nbytes
                extra = retained - account.used("retained_bytes")
                if extra > 0:
                    refused = account.charge({"retained_bytes": extra})
                    if refused is not None:
                        raise B.plan_refusal(refused, what="Keeping the retry's place evidence")
            residual.append(w)

        def retain(i: int, source: WorkRecord, rows: Iterable) -> None:
            block: list = []
            for part in _blocks(rows):
                with index.apart():
                    for address in part:
                        if index.has(i, address):
                            continue
                        project(i, address, source.run, False)
                        block.append(address)
                        if len(block) == 1024:
                            keep(i, source, block)
                            block.clear()
            if block:
                keep(i, source, block)

        producers: dict = {}
        totals: dict = {}
        for w in witnesses:
            step()
            wid = w.source.work.id
            totals[wid] = totals.get(wid, 0) + len(w.addresses)
            if (not _witness_valid(w, query, intents, records) or totals[wid] > w.source.rows
                    or producers.setdefault(wid, (w.target, w.source)) != (w.target, w.source)):
                raise ValueError("a retained positive is outside its producer's request or scope")
            retain(w.target, w.source, w.addresses)
        for i, columns, piece, source in retired:
            retain(i, source, _address_rows(columns, [piece], targets[i].level, checkpoint))
        for k, (i, address) in enumerate(index.missing()):
            if k % PACE_ROWS == 0:
                step()
            for _, pid in addresses[i].supersets(address):
                gaps[pid] = "code_unconfirmed"
    return mark_conflicts(discoveries, shown), gaps, tuple(residual)


def retain_listings(current: Sequence, earlier: Sequence) -> tuple:
    """Splice in only branches behind an unanswered listing for replay.
    A successful new listing always replaces its predecessor."""
    prior = {(d.target, d.prefix): d for d in earlier}
    out = {(d.target, d.prefix): d for d in current}
    for key, d in list(out.items()):
        old = prior.get(key)
        if d.outcome != "failed" or d.backing or old is None or not old.found:
            continue
        out[key] = dataclasses.replace(d, found=old.found, backing=old.backing or old.work)
        for child, previous in prior.items():
            if child[0] == d.target and child[1][:len(d.prefix)] == d.prefix:
                out.setdefault(child, previous)
    return tuple(sorted(out.values(), key=Discovery.sort_key))


def mark_conflicts(discoveries: Sequence[Discovery], shown: Mapping) -> tuple:
    """Recompute every exhaustive claim from independent positives."""
    out = []
    for d in discoveries:
        if d.outcome in ("found", "empty", "conflict"):
            evidence = tuple(shown.get((d.target, d.prefix), {}).values())
            d = dataclasses.replace(d, outcome="conflict" if evidence else "found" if d.found else "empty",
                                    evidence=evidence, reason="listing_conflict" if evidence else None)
        out.append(d)
    return tuple(out)


# --------------------------------------------------------------------------
# Retry
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CarriedLedger:
    """An earlier result's ledger as a retry starts from it: the same
    partitions with the same ids and splits, the earlier work records (so
    the retry can keep the attempts for surviving roots), which leaves are settled
    (their rows are shared, never fetched again) and which are not."""

    partitions: tuple
    work: tuple
    settled: tuple
    unresolved: tuple
    next_work: int


def carry_settled(coverage: Coverage) -> CarriedLedger:
    """The starting point of a retry of a result whose coverage is
    ``coverage``. A leaf is settled when its data is answered or empty;
    geometry may still be owed to a settled leaf."""
    partitions = tuple(pc.partition for pc in coverage.partitions)
    settled = tuple(pc.id for pc in coverage.partitions if pc.is_leaf and pc.data in ("answered", "empty"))
    unresolved = tuple(pc.id for pc in coverage.partitions if pc.is_leaf and pc.data == "unresolved")
    numbers = [int(w.work.id[1:]) for w in coverage.work]
    numbers.extend(int(w.source.work.id[1:]) for w in coverage.witnesses)
    return CarriedLedger(
        partitions=partitions,
        work=tuple(coverage.work),
        settled=settled,
        unresolved=unresolved,
        next_work=(max(numbers) + 1) if numbers else 1,
    )


def root_identity(p: Partition, columns: Optional[Sequence[str]]) -> tuple:
    """What makes two roots the same leaf of a walk, so a retry may carry
    one for the other: its target, its explicit prefix, its codes (or
    all), its expected places and the target's ordered columns."""
    prefix = tuple(c for _, c in p.path if c is not ALL)
    return (p.target, prefix, len(p.path), p.codes, tuple(p.expect), None if columns is None else tuple(columns))


def tree_of(partitions: Sequence[Partition], root: str) -> tuple:
    """The partitions of ``root``'s tree (it and every partition split from
    it, below it), in ledger order."""
    children: dict = {}
    for p in partitions:
        if p.split_from is not None:
            children.setdefault(p.split_from, []).append(p)
    by_id = {p.id: p for p in partitions}
    out = []
    stack = [root]
    while stack:
        pid = stack.pop()
        if pid not in by_id:
            continue
        out.append(by_id[pid])
        stack.extend(c.id for c in children.get(pid, ()))
    return ledger_order(out)


def _shows_every_place(places: Sequence, segments: Sequence, columns: Sequence, hierarchy: Sequence[str]) -> bool:
    """Whether the rows of ``segments`` (with a set's ``columns``) hold a
    row for each of ``places``, full addresses over ``hierarchy``: what the
    rows check asks of a leaf answered without checks for those places.
    False when a geography column is not held or a row's is incomplete."""
    if not places:
        return True
    geo = [_column(columns, n, "geography") for n in hierarchy]
    if any(g is None for g in geo):
        return False
    shown = set()
    for point in _addresses(segments, geo):
        if point is None:
            return False
        shown.add(point)
    return all(tuple(a) in shown for a in places)


@dataclass(frozen=True)
class RetryNeeds:
    """What a retry must do, by leaf partition id, in ledger order.

    * ``walk``: the targets whose geography is listed and walked afresh
      for selected data, listings or boundaries still owed;
    * ``data``: leaves whose data is owed and requested again (on a fresh
      root identical to theirs; a fresh root with no identical root is
      fetched whole);
    * ``geometry``: leaves whose data is answered and whose boundaries are
      requested again;
    * ``left``: ``(id, reason)`` of unresolved leaves that trying again
      cannot change; they stay as they are and are reported;
    * ``left_discoveries``: listings still owed that trying again cannot
      change (the product cannot make them), with the reason;
    * ``excluded``: unresolved leaves the selector left out;
    * ``carried``: settled leaves, whose rows may be shared;
    * ``named``: whether the selector named partitions (then only the
      fresh roots identical to theirs are fetched).
    """

    data: tuple = ()
    geometry: tuple = ()
    left: tuple = ()
    excluded: tuple = ()
    carried: tuple = ()
    walk: tuple = ()
    left_discoveries: tuple = ()
    named: bool = False

    @property
    def empty(self) -> bool:
        return not (self.data or self.geometry or self.walk)


def _selector_leaves(coverage: Coverage, selector: RetrySelector) -> Optional[set]:
    if selector.partitions is None:
        return None
    by_id = {pc.id: pc for pc in coverage.partitions}
    children: dict = {}
    for pc in coverage.partitions:
        if pc.partition.split_from is not None:
            children.setdefault(pc.partition.split_from, []).append(pc.id)
    unknown = [pid for pid in selector.partitions if pid not in by_id]
    if unknown:
        raise QueryError(
            tuple(
                Issue(
                    code="settings.out_of_range",
                    message=f"Partition {pid} is not in this result's ledger.",
                    field="settings",
                    path=("partitions",),
                    value=pid,
                )
                for pid in unknown
            )
        )
    chosen: set = set()
    seen: set = set()
    stack = list(selector.partitions)
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        if pid in children:
            stack.extend(children[pid])
        else:
            chosen.add(pid)
    return chosen


def _column_key(c: Any) -> tuple:
    return (c.name, c.occurrence, c.role, c.declared_type, c.attribute_of, c.added_for)


def unaccepted_claims(coverage: Coverage, query: Any, held: Sequence, live: Sequence) -> dict:
    """The settled leaves of ``coverage`` whose claims a retry does not
    accept, by id, with the reason: a retry re-makes its plan from the
    query with the live catalog's columns (``live``, per target) and
    accepts a leaf answered or confirmed empty only where the claim
    matches that plan exactly: the set's columns (``held``, per target) are
    the live ones, and the work that decided the leaf asked for the
    columns the live catalog gives, in order (a join: its chunks asked for
    none other). A leaf empty on a listing's authority, or as the resolver
    made it, is owed by the query's computed obligations and is accepted.
    A retry with any claim not accepted is refused: it would be another
    retrieval, not a retry."""
    partitions = [pc.partition for pc in coverage.partitions]
    decisions = decide_leaves(partitions, coverage.work)
    records = {r.work.id: r for r in coverage.work}
    out: dict = {}
    for pc in coverage.partitions:
        if not pc.is_leaf or pc.data not in ("answered", "empty"):
            continue
        t = pc.partition.target
        columns = live[t] if t < len(live) else None
        if columns is None:
            out[pc.id] = "the query's columns are not known now"
            continue
        names = tuple(c.name for c in columns)
        mine = held[t] if t < len(held) else None
        if mine is not None and [_column_key(c) for c in mine] != [_column_key(c) for c in columns]:
            out[pc.id] = "the catalog gives the target other columns now"
            continue
        d = decisions.get(pc.id)
        if d is None or d.data != pc.data:
            out[pc.id] = "its work does not decide it so"
            continue
        if d.work is None or records[d.work].work.kind == "lookup":
            continue
        w = records[d.work].work
        if tuple(w.expects.columns) != names:
            out[pc.id] = f"{w.id} asked for other columns than the query asks for now"
            continue
        if w.kind == "join":
            get = set(names)
            chunks = [records.get(x) for x in w.depends_on]
            if any(c is None or not set(c.work.expects.columns) <= get for c in chunks):
                out[pc.id] = f"a chunk joined by {w.id} asked for other columns than the query asks for now"
    return out


def retry_needs(coverage: Coverage, selector: RetrySelector = RetrySelector(), *, key_replaced: bool = True) -> RetryNeeds:
    """What a retry of a result with this coverage must do for ``selector``.

    Partitions already answered or confirmed empty are never requested
    again (an engine refuses the retry when the plan re-made from the query
    does not accept their claims, :func:`unaccepted_claims`). Unresolved
    leaves and listings still owed that trying again cannot help, by
    :func:`~cendat.contracts.retry.retry_eligibility` (``no``, and
    ``after_new_key`` unless the key has been replaced since), are left,
    with the reason. ``selector.what`` narrows the kind of obligation
    retried: ``"data"`` retries unresolved data and listings still owed
    (boundaries for the rows it recovers are still owed), ``"geometry"``
    only boundaries of rows already held (after fresh discovery), ``"all"``
    both. A target with work to send is walked afresh; with
    partitions named, only the targets of the leaves named.
    """
    if not isinstance(selector, RetrySelector):
        raise TypeError("retry_needs takes a RetrySelector")
    chosen = _selector_leaves(coverage, selector)
    eligibility = retry_eligibility(coverage)
    answers = {p.partition: p for p in eligibility.partitions}
    data, geometry, left, excluded, carried = [], [], [], [], []
    walk: set = set()
    left_discoveries = []

    def helped(answer: Any) -> bool:
        return not (answer.answer == "no" or (answer.answer == "after_new_key" and not key_replaced))

    for pc in coverage.partitions:
        if not pc.is_leaf:
            continue
        if pc.data in ("answered", "empty"):
            carried.append(pc.id)
        if not pc.unresolved:
            continue
        if chosen is not None and pc.id not in chosen:
            excluded.append(pc.id)
            continue
        answer = answers[pc.id]
        if not helped(answer):
            left.append((pc.id, answer.reason))
            continue
        if pc.data == "unresolved":
            if selector.what in ("all", "data"):
                data.append(pc.id)
                walk.add(pc.partition.target)
            else:
                excluded.append(pc.id)
        elif selector.what in ("all", "geometry"):
            geometry.append(pc.id)
            walk.add(pc.partition.target)
        else:
            excluded.append(pc.id)
    for answer in eligibility.discoveries:
        d = answer.discovery
        if not helped(answer):
            left_discoveries.append((d, answer.reason))
        elif chosen is None and selector.what in ("all", "data"):
            walk.add(d.target)
    return RetryNeeds(
        data=tuple(data),
        geometry=tuple(geometry),
        left=tuple(left),
        excluded=tuple(excluded),
        carried=tuple(carried),
        walk=tuple(sorted(walk)),
        left_discoveries=tuple(left_discoveries),
        named=chosen is not None,
    )


# --------------------------------------------------------------------------
# Rows agree with the ledger
# --------------------------------------------------------------------------


def _column(columns: Sequence, name: str, role: Optional[str] = None) -> Optional[int]:
    for c in columns:
        if c.name == name and (role is None or c.role == role):
            return c.index
    return None


def geometry_facts(intents: Sequence[Intent], partitions: Iterable[Partition], records: Sequence[WorkRecord],
                   segments: Mapping[str, Sequence], features: Mapping[int, Any], geoid_columns: Mapping[int, Optional[int]],
                   available: Any = None) -> dict:
    """What reconciling each leaf's stored rows with the boundaries held
    found (:class:`GeometryFacts`), by leaf id, for the leaves of targets
    that owe boundaries and hold rows: the one rule an engine uses to build
    its coverage and a check uses to repeat it.

    ``segments`` gives each leaf's stored pieces (each a range of a segment,
    with ``n_rows`` and ``cells(column)``), ``features`` each
    target's features by identifier (anything with ``in``), and
    ``geoid_columns`` the index of each target's identifier column (None:
    no row can be matched). ``available(target)`` says whether boundaries
    are available for the target at all (else every row lacks one, kind
    ``geometry_unsupported``). A row lacks a boundary when its identifier
    is null or no feature has it, whatever fetched the feature; the latest
    boundary work for the leaf or the partition it was split from gives the
    reason when the work did not answer (``not_attempted`` when there is
    none)."""
    available = available or (lambda t: True)
    owed = {i.target for i in intents if i.geometry}
    ordered = ledger_order(partitions)
    by_id = {p.id: p for p in ordered}
    latest: dict = {}
    for r in records:
        if r.work.kind.startswith("geometry"):
            for pid in r.work.partitions:
                if pid not in latest or int(r.work.id[1:]) > int(latest[pid].work.id[1:]):
                    latest[pid] = r
    facts = {}
    for leaf in leaves(ordered):
        mine = segments.get(leaf.id, ())
        if leaf.target not in owed or not sum(s.n_rows for s in mine):
            continue
        if not available(leaf.target):
            facts[leaf.id] = GeometryFacts(kind="geometry_unsupported")
            continue
        g = None
        node: Optional[str] = leaf.id
        while node is not None and node in by_id:
            if node in latest:
                g = latest[node]
                break
            node = by_id[node].split_from
        kind = None
        if g is None:
            kind = "not_attempted"
        elif g.state not in ("answered", "empty"):
            kind = g.failure.kind if g.failure else g.state
        held = features.get(leaf.target) or {}
        gcol = geoid_columns.get(leaf.target)
        missing = []
        if gcol is None:
            missing.extend([None] * sum(seg.n_rows for seg in mine))
        else:
            missing.extend(x for x in _cells_of(mine, gcol) if x is None or x not in held)
        facts[leaf.id] = GeometryFacts(rows_without=len(missing), missing_geoids=tuple(x for x in missing if x is not None), kind=kind)
    return facts


def ledger_problems(result: Any) -> tuple:
    """Whether a result's ledger is what its query owes: the intents are the
    query's (:func:`~cendat.contracts.intents_for`), and the ledger and its
    work agree with :func:`~cendat.contracts.obligations` computed from the
    query and the result's resolution evidence
    (:func:`~cendat.contracts.obligation_problems`). One message per
    problem, empty when they agree; a result without resolution evidence
    cannot be checked, and says so."""
    resolution = getattr(result, "resolution", None)
    if not isinstance(resolution, Resolution):
        return ("the result keeps no resolution evidence, so what its query owes cannot be computed",)
    coverage = result.coverage
    try:
        owed = obligations(result.query, resolution, coverage.discoveries)
    except (ObligationError, CendatError) as exc:
        return (f"what the query owes cannot be computed from the result's evidence: {exc}",)
    permit_step()
    out = []
    if tuple(coverage.intents) != tuple(owed.intents):
        out.append(f"the result's intents {[i.to_json() for i in coverage.intents][:3]} are not its query's "
                   f"{[i.to_json() for i in owed.intents][:3]}")
    out.extend(obligation_problems(owed, coverage.partitions, coverage.work))
    return tuple(bounded(out, MAX_PROBLEMS))


def result_problems(result: Any) -> tuple:
    """Everything that makes a result other than what its query owes and its
    evidence shows: :func:`ledger_problems` (as ``(None, message)``) and
    :func:`rows_problems`."""
    return tuple((None, m) for m in ledger_problems(result)) + rows_problems(result)


# Only the check of the very result just assembled can use these facts.
# A load or a later check always repeats the comparison from the pieces.
_publication: ContextVar = ContextVar("publication", default=None)


@contextmanager
def publication(result: Any, gaps: dict, account: Any) -> Iterator[None]:
    token = _publication.set((result, gaps, account))
    try:
        yield
    finally:
        _publication.reset(token)


def rows_problems(result: Any) -> tuple:
    """Whether a result's stored rows, fragments and boundaries agree with
    its coverage: ``(partition id or None, problem)`` for each disagreement,
    empty when they agree. The whole check reads the result's storage under
    its read guard, so closing the result meanwhile cannot release it.

    * every outcome in the coverage is the one the shared derivation gives
      (:func:`derive_partitions`) from the ledger, the work, the rows held
      and the boundaries held (:func:`geometry_facts`): data outcome,
      reason, row and boundary counts, the identifiers lacking one;
    * every leaf holds the rows its ledger says: an empty leaf none, an
      unresolved one only the rows of the work that did answer for it; its
      rows all come from its producers (:class:`LeafDecision`), and each
      producer's row count is its rows';
    * each producer's rows fit what it asked for (:func:`_leaf_rows_problem`):
      with explicit codes an answered leaf holds exactly those codes; a
      check's rows lie among the places it asked for, which the primary
      reply did not show; every expected place of a wildcard leaf is a row
      of its reply or was checked; where the target's rows are one per
      place, no place is held twice in one leaf;
    * no listing is contradicted by the rows held without being marked so,
      and none is marked so without evidence (:func:`place_evidence`);
    * every piece of the index lies inside its segment and no two pieces
      share a row, so every row held belongs to exactly one leaf;
    * a set's rows are its leaves' rows, in ledger order; its columns are
      those its query asks for (:func:`~cendat.contracts.column_problems`)
      and every cell of a column read as a number is one;
    * a fragment belongs to an unresolved leaf, comes from a chunk on
      record that succeeded for that leaf, has exactly that chunk's columns
      in order with the roles their names imply, and its rows lie inside
      the leaf;
    * boundaries are held exactly where they are owed.
    """
    guard = getattr(result, "_reading", None)
    if guard is None:
        return _rows_problems(result)
    with guard():
        return _rows_problems(result)


def _rows_problems(result: Any) -> tuple:
    coverage = result.coverage
    out: list = []
    resolution = getattr(result, "resolution", None)
    unique = resolution.unique if isinstance(resolution, Resolution) else (lambda t: False)
    available = resolution.boundaries if isinstance(resolution, Resolution) else (lambda t: True)
    by_id = {pc.id: pc for pc in coverage.partitions}
    partitions = [pc.partition for pc in coverage.partitions]
    work = tuple(coverage.work)
    records = {r.work.id: r for r in work}
    permit_step()
    decisions = decide_leaves(partitions, work)
    permit_step()
    owed = owed_by(result)
    permit_step()
    owes_geometry = {i.target: i.geometry for i in coverage.intents}
    names_of: dict = {}
    for p in partitions:
        names_of.setdefault(p.target, []).append(p)
    names_of = {t: max((p.names for p in ps), key=len) for t, ps in names_of.items()}
    order = {p.id: k for k, p in enumerate(leaves(partitions))}
    stored_segments: dict = {}
    features: dict = {}
    geoid_columns: dict = {}
    for i, s in enumerate(result.sets):
        if i >= len(result.query.targets):
            out.append((None, f"set {i} answers no target of the query"))
            continue
        target = result.query.targets[i]
        own_leaves = [pc for pc in coverage.partitions if pc.partition.target == i and pc.is_leaf]
        segs: dict = {}
        last = -1
        for seg in s.segments:
            segs.setdefault(seg.partition, []).append(seg)
            k = order.get(seg.partition, -1)
            if k < last:
                out.append((None, f"set {i}: the rows of {seg.partition} come after rows of a partition later in the ledger"))
            last = max(last, k)
        stored_segments.update(segs)
        for pid in segs:
            pc = by_id.get(pid)
            if pc is None or pc.partition.target != i:
                out.append((None, f"set {i} holds rows for {pid}, which is not a partition of its target"))
            elif not pc.is_leaf:
                out.append((pid, f"partition {pid} is split but holds rows of its own"))
        total = 0
        columns = s.columns or ()
        geo = [_column(columns, n, "geography") for n in target.level.hierarchy]
        geoid = _column(columns, "GEO_ID", "geoid")
        geoid_columns[i] = geoid
        held = s.geometry
        if held is not None:
            # The whole check already owns the read guard. A second
            # public lookup could be refused if close began meanwhile.
            features[i] = held._held() if hasattr(held, "_held") else _FeatureIds(held)
        if s.columns is None and segs:
            out.append((None, f"set {i} holds rows but its columns were never learned"))
            continue
        owed_columns = owed.columns[i] if owed is not None and i < len(owed.columns) else None
        for m in column_problems(result.query, i, s.columns, owed_columns):
            out.append((None, m))
        out.extend((None, m) for m in _type_problems(i, s.columns, s.segments))
        if owes_geometry.get(i, False) and s.columns is not None and held is None:
            out.append((None, f"set {i} owes boundaries but holds none"))
        if not owes_geometry.get(i, False) and held is not None:
            out.append((None, f"set {i} holds boundaries the query did not ask for"))
        width = len(names_of.get(i, ())) + 1
        for pc in stepped(own_leaves, 16):
            p = pc.partition
            mine = segs.get(p.id, [])
            n = sum(seg.n_rows for seg in mine)
            total += n
            if n != pc.rows:
                out.append((p.id, f"partition {p.id} holds {n} row(s), but the ledger says {pc.rows}"))
            decision = decisions.get(p.id)
            producers = decision.producers if decision is not None else ()
            if pc.data == "unresolved" and pc.reason == "exception" and decision is not None and decision.data != "unresolved":
                producers = ()  # set aside: its rows are not held
            if pc.data == "empty" or (pc.data == "unresolved" and not producers):
                if mine:
                    out.append((p.id, f"partition {p.id} is {pc.data} but holds {n} row(s)"))
                    continue
            elif pc.data == "answered" and n == 0:
                out.append((p.id, f"partition {p.id} is answered but holds no rows"))
                continue
            stray = next((seg.work for seg in mine if seg.work not in producers), None)
            if stray is not None:
                out.append((p.id, f"partition {p.id} holds rows from {stray}, which is not a reply that settled it"))
                continue
            by_work: dict = {}
            for seg in mine:
                by_work.setdefault(seg.work, []).append(seg)
            counted = next((w for w in producers if w in records and records[w].rows is not None
                            and records[w].rows != sum(seg.n_rows for seg in by_work.get(w, ()))), None)
            if counted is not None:
                held_rows = sum(seg.n_rows for seg in by_work.get(counted, ()))
                out.append((p.id, f"partition {p.id} holds {held_rows} row(s) of {counted}, but {counted} counted {records[counted].rows}"))
                continue
            if any(j is None for j in geo):
                if mine:
                    out.append((p.id, f"set {i} lacks the geography columns to place the rows of {p.id}"))
                continue
            problem = _leaf_rows_problem(p, decision, by_work, records, geo, width, unique=unique(i),
                                         complete=pc.data == "answered")
            if problem is not None:
                out.append((p.id, problem))
            if pc.geometry == "answered" and held is not None and geoid is not None:
                ids = list(_cells_of(mine, geoid))
                lacking = sum(1 for g in ids if g is None or g not in features[i])
                if lacking:
                    out.append((p.id, f"partition {p.id} has answered geometry, but {lacking} of its rows have no boundary"))
        if total != s.n_rows:
            out.append((None, f"set {i} holds {s.n_rows} row(s), but its leaves hold {total}"))
        for f in s.fragments:
            out.extend(_fragment_problems(f, i, target, by_id, records, decisions, names_of, unique(i)))
    out.extend(_piece_problems(result))
    discoveries = tuple(getattr(coverage, "discoveries", ()))
    live = _publication.get()
    if live is not None and live[0] is result:
        gaps = live[1]
    else:
        gaps = {}
        try:
            claims, gaps, residual = place_evidence(result.query, coverage.intents, discoveries, partitions, work,
                                                    result.sets, witnesses=coverage.witnesses)
            if claims != discoveries or residual != coverage.witnesses:
                out.append((None, "the listing conflicts or retained positives disagree with the result's own evidence"))
        except (ValueError, IndexError, AttributeError, TypeError) as exc:
            out.append((None, f"the recorded place evidence is invalid: {exc}"))
    for pc in coverage.partitions:
        if pc.partition.target >= len(result.sets):
            out.append((pc.id, f"partition {pc.id} belongs to target {pc.partition.target}, which has no set"))
    # Every outcome is the one the shared derivation gives.
    rows = {pid: sum(seg.n_rows for seg in segs) for pid, segs in stored_segments.items()}
    permit_step()
    facts = geometry_facts(coverage.intents, partitions, work, stored_segments, features, geoid_columns, available)
    broken = {pc.id: "exception" for pc in coverage.partitions
              if pc.is_leaf and pc.data == "unresolved" and pc.reason == "exception" and decisions.get(pc.id) is not None
              and decisions[pc.id].data != "unresolved"}
    broken = {**gaps, **broken}
    try:
        if owed is not None:
            derived = derive_coverage(owed, partitions, work, rows=rows, geometry=facts, broken=broken).partitions
        else:
            derived = derive_partitions(coverage.intents, partitions, work, rows=rows, geometry=facts, broken=broken)
    except ValueError as exc:
        out.append((None, f"the coverage's outcomes cannot be derived: {exc}"))
        derived = ()
    permit_step()
    if derived and tuple(pc.partition.id for pc in derived) != tuple(pc.id for pc in coverage.partitions):
        out.append((None, "the coverage's partitions are not in ledger order"))
    else:
        by_derived = {pc.id: pc for pc in derived}
        differ = [pc.id for pc in coverage.partitions if pc.id in by_derived and by_derived[pc.id] != pc]
        for pid in differ[:5]:
            a, b = by_id[pid], by_derived[pid]
            out.append((pid, f"partition {pid}'s outcome is not the one its work and rows give: data {a.data}/{b.data}, "
                             f"geometry {a.geometry}/{b.geometry}, reason {a.reason}/{b.reason}, rows {a.rows}/{b.rows}, "
                             f"without boundaries {a.rows_without_geometry}/{b.rows_without_geometry}"))
        if len(differ) > 5:
            out.append((None, f"and {len(differ) - 5} more partitions whose outcome is not the one their work and rows give"))
    return tuple(out[:MAX_PROBLEMS])


def _piece_problems(result: Any) -> list:
    """A piece that runs outside its segment, or two pieces (of any sets)
    that share rows of one segment."""
    out: list = []
    ranges: dict = {}
    for i, s in enumerate(result.sets):
        for piece in s.segments:
            segment = getattr(piece, "segment", piece)
            first = getattr(piece, "first", 0)
            if first < 0 or piece.n_rows < 0 or first + piece.n_rows > segment.n_rows:
                out.append((piece.partition, f"set {i}: the rows of {piece.partition} run outside their segment"))
                continue
            ranges.setdefault(id(segment), []).append((first, first + piece.n_rows, piece.partition))
    for spans in ranges.values():
        spans.sort()
        for (_a, stop, pid), (start, _b, other) in zip(spans, spans[1:]):
            if start < stop:
                out.append((other, f"the rows of {pid} and {other} overlap in one segment"))
                break
    return out


class _FeatureIds:
    """The identifiers a set holds boundaries for, as ``in`` asks."""

    __slots__ = ("geometry",)

    def __init__(self, geometry: Any) -> None:
        self.geometry = geometry

    def __contains__(self, geoid: Any) -> bool:
        return isinstance(geoid, str) and self.geometry.feature(geoid) is not None


_IMPLIED = {"GEO_ID": "geoid", "NAME": "name"}


def _type_problems(i: int, columns: Optional[Sequence], segments: Sequence) -> list:
    """A column read as a number whose cells are not all numbers. A measure
    declared ``int`` is read as ``int`` or ``float`` exactly as
    :func:`~cendat.engine.store.whole_number_type` decides from its cells."""
    out = []
    for c in columns or ():
        if c.effective_type == "string":
            continue
        if c.role == "measure" and c.declared_type == "int" and c.effective_type in ("int", "float"):
            decided, decimal, other, too_large = whole_number_type(segments, c.index)
            if decided != c.effective_type:
                out.append(f"set {i}: column {c.name} is read as {c.effective_type}, but its cells make it {decided} "
                           f"({decimal} decimal, {other} not numbers, {too_large} whole numbers too large to read exactly)")
            continue
        if c.role != "measure" or c.effective_type != c.declared_type:
            out.append(f"set {i}: column {c.name} is read as {c.effective_type}, which only a measure declared so may be")
            continue
        bad = sum(seg.type_errors(c.index, c.effective_type) for seg in segments)
        if bad:
            out.append(f"set {i}: column {c.name} is read as {c.effective_type}, but {bad} of its cells are not")
    return out


def _fragment_problems(f: Any, i: int, target: Any, by_id: Mapping, records: Mapping, decisions: Mapping, names_of: Mapping,
                       unique: bool) -> list:
    pc = by_id.get(f.partition)
    if pc is None or not pc.is_leaf or pc.partition.target != i or pc.data != "unresolved":
        return [(f.partition if pc is not None else None, f"fragment {f.id} belongs to {f.partition}, which is not an unresolved leaf of set {i}")]
    chunk = records.get(f.work_id)
    if f.id != fragment_id(f.work_id):
        return [(f.partition, f"fragment {f.id} is not named for {f.work_id}, the reply it says it holds")]
    if (chunk is None or chunk.work.kind != "data" or tuple(chunk.work.partitions) != (f.partition,)
            or chunk.state not in ("answered", "empty")):
        return [(f.partition, f"fragment {f.id} comes from {f.work_id}, which is not a chunk on record that succeeded for {f.partition}")]
    names = tuple(c.name for c in f.columns)
    if names != tuple(chunk.work.expects.columns):
        return [(f.partition, f"fragment {f.id} has columns {list(names)[:6]}, not {list(chunk.work.expects.columns)[:6]}, "
                              f"those of {f.work_id} in order")]
    geography = set(target.level.hierarchy)
    for c in f.columns:
        role = "geography" if c.name in geography else _IMPLIED.get(c.name, "measure")
        if c.role != role or c.index != names.index(c.name):
            return [(f.partition, f"fragment {f.id}: column {c.name} is numbered or marked other than its place and name say")]
    if chunk.rows is not None and chunk.rows != f.n_rows:
        return [(f.partition, f"fragment {f.id} holds {f.n_rows} row(s), but {f.work_id} counted {chunk.rows}")]
    geo = [names.index(n) if n in names else None for n in target.level.hierarchy]
    if any(j is None for j in geo):
        return [(f.partition, f"fragment {f.id} lacks the geography columns to place its rows")]
    width = len(names_of.get(i, ())) + 1
    problem = _rows_in_extent(pc.partition, [f.segment], geo, width, unique=unique, complete=False)
    if not problem and (chunk.work.expects.path != pc.partition.path or chunk.work.expects.codes != pc.partition.codes):
        asked = set(check_addresses(chunk))
        if any(a not in asked for a in _addresses([f.segment], geo)):
            problem = f"the chunk holds rows outside the request of {f.work_id}"
    return [] if problem is None else [(f.partition, f"fragment {f.id}: {problem}")]


def _addresses(segments: Sequence, geo: Sequence) -> Any:
    """The full address of every row of ``segments`` (None for a row whose
    geography is incomplete)."""
    for point in _rows_of(segments, geo):
        yield None if any(c is None for c in point) else point


def _rows_in_extent(p: Partition, segments: Sequence, geo: Sequence, width: int, *, unique: bool = False,
                    complete: bool = True, shown: Optional[set] = None) -> Optional[str]:
    """Why the rows of ``segments`` do not fit partition ``p``'s own
    pattern: a row outside it, a place held twice where rows are
    ``unique``, and (when ``complete`` and ``p`` names codes) a code it asks
    for that no row holds."""
    bases = PatternIndex((pad(b, width), None) for b in p.bases())
    codes_seen: set = set()
    expected = set(p.expect) if shown is not None else set()
    places: set = set()
    count = sum(s.n_rows for s in segments) if unique else 0
    live = _publication.get()
    account = live[2] if live is not None else None
    # Small leaves can check uniqueness directly. Bound a large leaf's
    # working set even when the service orders its rows arbitrarily.
    with _Places.open(account, count, width) if count > 4096 else nullcontext() as index:
        for block in _blocks(_addresses(segments, geo)):
            # The first problem in the order of the rows: a place held twice
            # among those before the first row that does not fit.
            problem = None
            fitting: list = []
            for point in block:
                if point is None:
                    problem = f"partition {p.id} holds a row without a complete geography"
                elif not bases.any_superset(point):
                    problem = f"partition {p.id} holds a row outside its extent ({' '.join(point)})"
                else:
                    fitting.append(point)
                    continue
                break
            if unique:
                if index:
                    twice = index.claim(0, fitting)
                else:
                    twice = next((a for a in fitting if a in places or places.add(a)), None)
                if twice is not None:
                    return f"partition {p.id} holds the place {' '.join(twice)} twice, where rows are one per place"
            if problem is not None:
                return problem
            if shown is not None and expected:
                shown.update(expected.intersection(fitting))
            if complete and p.codes is not ALL:
                codes_seen.update(point[-1] for point in fitting)
    if complete and p.codes is not ALL and codes_seen != set(p.codes):
        lacking = sorted(set(p.codes) - codes_seen)
        return f"partition {p.id} asks for codes {', '.join(lacking[:5])} but holds no row for them"
    return None


def _leaf_rows_problem(p: Partition, decision: Optional[LeafDecision], by_work: Mapping, records: Mapping, geo: Sequence,
                       width: int, *, unique: bool, complete: bool) -> Optional[str]:
    """Why a leaf's rows do not agree with the work that produced them, or
    None. Each producer's rows are checked against what it asked for: the
    primary rows lie in the leaf's pattern. A check's rows lie among the
    places it asked for, none of which the primary showed. Where rows are
    one per place no place is held twice, whatever produced it. In an
    answered leaf the primary must show every expected place that has
    no check, and each answered check must show the places it settled."""
    primary = decision.work if decision is not None else None
    if primary not in records:
        # A leaf settled by its parent's reply: the rows of that reply.
        rows = [seg for segs in by_work.values() for seg in segs]
        return _rows_in_extent(p, rows, geo, width, unique=unique, complete=complete)
    mine = by_work.get(primary, ())
    shown: set = set()
    # A partial named batch can settle its other codes with checks of
    # this same leaf. Verify each of those addresses below.
    problem = _rows_in_extent(p, mine, geo, width, unique=unique, complete=complete and not decision.checks, shown=shown)
    if problem is not None:
        return problem
    owner: dict = {}
    for wid, segs in by_work.items():
        if wid == primary:
            continue
        asked = set(check_addresses(records[wid]))
        for point in _addresses(segs, geo):
            if point is None:
                return f"partition {p.id} holds a row without a complete geography"
            if point not in asked:
                return f"partition {p.id} holds a row of {wid} ({' '.join(point)}), which that check did not ask for"
            if point in shown:
                return f"partition {p.id} holds a row of {wid} for {' '.join(point)}, which its primary reply already showed"
            if point in owner:
                if unique:
                    return f"partition {p.id} holds the place {' '.join(point)} twice, where rows are one per place"
                if owner[point] != wid:
                    return f"partition {p.id} holds the place {' '.join(point)} from two different checks"
            owner[point] = wid
    if not p.expect or (p.codes is not ALL and not decision.checks):
        return None
    if decision.data == "unresolved" and not decision.checks:
        return None  # the primary did not settle: nothing is claimed of its places
    checked = dict(decision.checks)
    # A refused expansion has a single unsent check as its witness.
    # The remaining addresses stay unresolved until the leaf is replaced.
    refused = (decision.data == "unresolved" and decision.reason == "limit_exceeded"
               and any(wid is None for wid in checked.values()))
    for a in p.expect:
        if a not in checked and a not in shown and not refused:
            return (f"partition {p.id} expects {'/'.join(a)}, which its reply does not show and no check of it "
                    "was made")
        if a in checked and a in shown:
            return f"partition {p.id} checked {'/'.join(a)}, which its reply already showed"
    for a, wid in checked.items():
        if wid is None or wid not in records or records[wid].state not in ("answered", "expanded"):
            continue
        rows = set(x for x in _addresses(by_work.get(wid, ()), geo) if x is not None)
        if a not in rows:
            return f"partition {p.id}: {wid} answered, but holds no row for {'/'.join(a)}, which it settled"
    return None
