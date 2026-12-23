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
* :func:`shown_codes`, :func:`mark_conflicts`: a listing that rows held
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

The checks that read stored rows (:func:`shown_codes`,
:func:`geometry_facts`, :func:`rows_problems`) step the pacer of a save or
a load running in their context (:func:`cendat.engine.store.current_pacer`)
every :data:`~cendat.engine.store.PACE_ROWS` rows they read, so that a
cancel stops them and their reading is counted; with no pacer they read as
they always did.
"""

from __future__ import annotations

import dataclasses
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
from cendat.contracts.coverage import MISSING_GEOIDS_CAP
from cendat.contracts.ids import code_sort_key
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
)
from cendat.contracts.scope_walk import Discovery
from cendat.contracts.retry import NOT_RETRYABLE as _NOT_RETRYABLE
from cendat.contracts.retry import retry_eligibility
from cendat.contracts.patterns import PatternIndex

from .store import PACE_ROWS, current_pacer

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
    for p in ordered:
        work_ids = tuple(serving.get(p.id, ()))
        if p.id in split:
            out.append(PartitionCoverage(partition=p, data="split", geometry="split", work=work_ids))
            continue
        decision = decisions[p.id]
        data, reason, columns = decision.data, decision.reason, decision.columns
        if p.id in broken:
            data, reason, columns = "unresolved", broken[p.id], ()
        n = int(rows.get(p.id, 0)) if data != "empty" else 0
        if not owed.get(p.target, False) or data == "empty":
            geo, without, missing = "not_owed", 0, ()
        elif data == "unresolved":
            geo, without, missing = "unresolved", n, ()
        else:
            facts = geometry.get(p.id)
            if facts is None:
                facts = GeometryFacts(kind="not_attempted")
            if facts.rows_without is None:
                without = n if facts.kind is not None else 0
            else:
                without = min(n, facts.rows_without)
            if without == 0:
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
    problems = obligation_problems(owed, partitions, work)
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


def _rows_of(segments: Sequence, columns: Sequence) -> Iterator[tuple]:
    """The cells of ``columns`` of every row of ``segments`` (pieces, or
    anything whose ``cells(column)`` gives a column's cells), one tuple a
    row, in order. While a save or a load is paced, a step of its pacer
    before each piece and after every :data:`PACE_ROWS` rows, counting a
    read of each column of each row."""
    pacer = current_pacer()
    for seg in segments:
        cells = [seg.cells(j) for j in columns]
        if pacer is None or not cells:
            yield from zip(*cells)
            continue
        pacer.step()
        n = len(cells[0])
        width = len(cells)
        for a in range(0, n, PACE_ROWS):
            b = min(n, a + PACE_ROWS)
            pacer.rows((b - a) * width)
            yield from zip(*[c[a:b] for c in cells])


def _cells_of(segments: Sequence, j: int) -> Iterator[Any]:
    """Every cell of column ``j`` of ``segments``, in order, paced as
    :func:`_rows_of` paces."""
    pacer = current_pacer()
    for seg in segments:
        cells = seg.cells(j)
        if pacer is None:
            yield from cells
            continue
        pacer.step()
        n = len(cells)
        for a in range(0, n, PACE_ROWS):
            b = min(n, a + PACE_ROWS)
            pacer.rows(b - a)
            yield from cells[a:b]


# --------------------------------------------------------------------------
# Listings the data contradicts
# --------------------------------------------------------------------------


def shown_codes(sets: Sequence, query: Any, discoveries: Sequence[Discovery], *, listings: bool = True) -> dict:
    """Index positive evidence by product, hierarchy through the listed
    level and exact parent codes. Two targets may have different measures
    or different depths. Only matching geographic prefixes can corroborate
    one another. Read the pieces and each fragment with its own columns."""
    wanted: dict = {}
    for d in discoveries:
        if d.target < len(query.targets):
            product = query.targets[d.target].product
            wanted.setdefault((product, d.parents[:len(d.prefix) + 1]), {}).setdefault(d.prefix, set())

    def collect(product: Any, names: tuple, address: tuple) -> None:
        for k, code in enumerate(address):
            known = wanted.get((product, names[:k + 1]), {}).get(address[:k])
            if known is not None and code is not None:
                known.add(code)

    for d in discoveries if listings else ():
        if not d.found or d.target >= len(query.targets):
            continue
        product = query.targets[d.target].product
        collect(product, d.parents, d.prefix)
        wanted[product, d.parents[:len(d.prefix) + 1]][d.prefix].update(d.found)

    for s, target in zip(sets, query.targets):
        hierarchy = target.level.hierarchy
        depths = [(k, wanted[target.product, hierarchy[:k + 1]]) for k in range(len(hierarchy))
                  if (target.product, hierarchy[:k + 1]) in wanted]
        if not depths:
            continue
        parts = [(s.columns, s.segments)] + [(f.columns, (f.segment,)) for f in getattr(s, "fragments", ())]
        for columns, pieces in parts:
            indices = {c.name: c.index for c in columns or () if c.role == "geography"}
            names = hierarchy[:depths[-1][0] + 1]
            if any(name not in indices for name in names):
                continue
            for address in _rows_of(pieces, [indices[name] for name in names]):
                for k, prefixes in depths:
                    codes = prefixes.get(address[:k])
                    if codes is not None and address[k] is not None:
                        codes.add(address[k])
    return {(d.target, d.prefix): wanted[query.targets[d.target].product, d.parents[:len(d.prefix) + 1]][d.prefix]
            for d in discoveries if d.target < len(query.targets)}


def inherit_evidence(parent: Any, sets: Sequence, discoveries: Sequence[Discovery], walked: set) -> tuple:
    """Reconcile earlier proof with the *finished* fresh walk. A path
    absent from this walk cannot supply a root, but its children remain
    evidence. Attach them to the closest listing still reachable until the
    walk can visit that prefix again. Keep one witness per child."""
    previous = parent.coverage.discoveries
    wanted = tuple(discoveries) + tuple(previous)
    rows = shown_codes(sets, parent.query, wanted, listings=False)
    listed = shown_codes((), parent.query, previous)
    # Index previous discoveries by geographic identity, including those
    # made for another target of this product.
    proof: dict = {}
    targets = parent.query.targets
    for d in wanted:
        product = targets[d.target].product
        names = d.parents[:len(d.prefix) + 1]
        known = proof.setdefault((product, names, d.prefix), {})
        for code in rows[d.target, d.prefix]:
            known[code] = (parent.run_id, "rows")
    for d in previous:
        product = targets[d.target].product
        names = d.parents[:len(d.prefix) + 1]
        for code in listed[d.target, d.prefix]:
            proof[product, names, d.prefix].setdefault(code, (parent.run_id, "listing"))
        for entry in d.evidence + d.history:
            prefix = d.prefix + entry[:-3]
            names = d.parents[:len(prefix) + 1]
            proof.setdefault((product, names, prefix), {})[entry[-3]] = (entry[-2], "carried")

    by_level: dict = {}
    by_product: dict = {}
    for d in discoveries:
        by_product.setdefault(targets[d.target].product, set()).add(d.target)
        for depth in range(len(d.prefix) + 1, len(d.parents) + 1):
            by_level.setdefault((targets[d.target].product, d.parents[:depth]), {})[d.target, d.prefix] = d
    history: dict = {}
    conflicts: dict = {}
    for (product, names, prefix), known in proof.items():
        if not known:
            continue
        # Indexing destinations by prefix avoids comparing every pair of
        # counties when the same state contains thousands of listings.
        destinations = by_level.get((product, names), {})
        for target in by_product.get(product, ()):
            for k in range(len(prefix), -1, -1):
                key = target, prefix[:k]
                if key in destinations:
                    break
            else:
                continue
            current = destinations[key]
            if current.target not in walked and (k != len(prefix) or current.outcome != "conflict"):
                continue
            if k != len(prefix) or current.outcome not in ("found", "empty", "conflict"):
                history.setdefault(key, []).extend(prefix[k:] + (c, run, kind) for c, (run, kind) in known.items())
            else:
                found = set(current.found)
                conflicts[key] = tuple((c, run, kind) for c, (run, kind) in known.items() if c not in found)
    result = []
    for d in discoveries:
        key = d.target, d.prefix
        evidence = conflicts.get(key, ())
        if evidence:
            if d.target not in walked:
                recorded = {e[0] for e in d.evidence}
                evidence = d.evidence + tuple(e for e in evidence if e[0] not in recorded)
            d = dataclasses.replace(d, outcome="conflict", reason="listing_conflict", evidence=evidence)
        if key in history:
            d = dataclasses.replace(d, history=tuple(history[key]))
        result.append(d)
    return tuple(result)


def contradicted(d: Discovery, shown: Mapping) -> tuple:
    """The codes the rows show under a listing that its answer left out."""
    if d.outcome not in ("found", "empty", "conflict"):
        return ()
    found = set(d.found)
    return tuple(sorted(c for c in shown.get((d.target, tuple(d.prefix)), ()) if c not in found))


def mark_conflicts(discoveries: Sequence[Discovery], shown: Mapping) -> tuple:
    """The listings with every one the rows contradict (:func:`contradicted`)
    marked ``conflict``, its answer kept; a listing already marked keeps its
    mark and its evidence."""
    out = []
    for d in discoveries:
        if d.outcome in ("found", "empty") and contradicted(d, shown):
            d = dataclasses.replace(d, outcome="conflict", reason="listing_conflict")
        out.append(d)
    return tuple(out)


def conflict_problems(discoveries: Sequence[Discovery], shown: Mapping) -> list:
    """Why the listings' marks disagree with the rows held: a listing the
    rows contradict that is not marked ``conflict``, and one marked
    ``conflict`` that neither the rows nor its recorded evidence show."""
    out = []
    for d in discoveries:
        codes = contradicted(d, shown)
        where = "/".join(d.prefix) or "the top"
        if codes and d.outcome != "conflict":
            out.append(f"the listing of {d.listed} under {where} left out {', '.join(codes[:5])}, which rows held show, "
                       "but it is not marked as contradicted")
        elif d.outcome == "conflict" and not codes and not d.evidence:
            out.append(f"the listing of {d.listed} under {where} is marked as contradicted, but nothing shows a code it left out")
    return out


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


@dataclass(frozen=True)
class RetryNeeds:
    """What a retry must do, by leaf partition id, in ledger order.

    * ``walk``: the targets whose geography is listed and walked afresh
      (each with data owed the selector covers: an unresolved leaf, or a
      listing still owed);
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
      and none is marked so without evidence (:func:`conflict_problems`);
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
    decisions = decide_leaves(partitions, work)
    owed = owed_by(result)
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
        for pc in own_leaves:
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
    if discoveries:
        shown = shown_codes(result.sets, result.query, discoveries)
        out.extend((None, m) for m in conflict_problems(discoveries, shown))
    for pc in coverage.partitions:
        if pc.partition.target >= len(result.sets):
            out.append((pc.id, f"partition {pc.id} belongs to target {pc.partition.target}, which has no set"))
    # Every outcome is the one the shared derivation gives.
    rows = {pid: sum(seg.n_rows for seg in segs) for pid, segs in stored_segments.items()}
    facts = geometry_facts(coverage.intents, partitions, work, stored_segments, features, geoid_columns, available)
    broken = {pc.id: "exception" for pc in coverage.partitions
              if pc.is_leaf and pc.data == "unresolved" and pc.reason == "exception" and decisions.get(pc.id) is not None
              and decisions[pc.id].data != "unresolved"}
    try:
        if owed is not None:
            derived = derive_coverage(owed, partitions, work, rows=rows, geometry=facts, broken=broken).partitions
        else:
            derived = derive_partitions(coverage.intents, partitions, work, rows=rows, geometry=facts, broken=broken)
    except ValueError as exc:
        out.append((None, f"the coverage's outcomes cannot be derived: {exc}"))
        derived = ()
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
    """A column read as a number whose cells are not all numbers."""
    out = []
    for c in columns or ():
        if c.effective_type == "string":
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
    return [] if problem is None else [(f.partition, f"fragment {f.id}: {problem}")]


def _addresses(segments: Sequence, geo: Sequence) -> Any:
    """The full address of every row of ``segments`` (None for a row whose
    geography is incomplete)."""
    for point in _rows_of(segments, geo):
        yield None if any(c is None for c in point) else point


def _rows_in_extent(p: Partition, segments: Sequence, geo: Sequence, width: int, *, unique: bool = False,
                    complete: bool = True) -> Optional[str]:
    """Why the rows of ``segments`` do not fit partition ``p``'s own
    pattern: a row outside it, a place held twice where rows are
    ``unique``, and (when ``complete`` and ``p`` names codes) a code it asks
    for that no row holds."""
    bases = PatternIndex((pad(b, width), None) for b in p.bases())
    codes_seen: set = set()
    places: set = set()
    for point in _addresses(segments, geo):
        if point is None:
            return f"partition {p.id} holds a row without a complete geography"
        if not bases.any_superset(point):
            return f"partition {p.id} holds a row outside its extent ({' '.join(point)})"
        if unique:
            if point in places:
                return f"partition {p.id} holds the place {' '.join(point)} twice, where rows are one per place"
            places.add(point)
        codes_seen.add(point[-1])
    if complete and p.codes is not ALL and codes_seen != set(p.codes):
        lacking = sorted(set(p.codes) - codes_seen)
        return f"partition {p.id} asks for codes {', '.join(lacking[:5])} but holds no row for them"
    return None


def _leaf_rows_problem(p: Partition, decision: Optional[LeafDecision], by_work: Mapping, records: Mapping, geo: Sequence,
                       width: int, *, unique: bool, complete: bool) -> Optional[str]:
    """Why a leaf's rows do not agree with the work that produced them, or
    None. Each producer's rows are checked against what it asked for: the
    primary's lie in the leaf's pattern (and, when the leaf is answered and
    names codes, hold each); a check's lie among the places it asked for,
    none of which the primary showed. Where rows are one per place no place
    is held twice, whatever produced it. On a wildcard leaf every expected
    place no check covers is a row of the primary, and every place a check
    that answered settled is a row of that check."""
    primary = decision.work if decision is not None else None
    if primary not in records:
        # A leaf settled by its parent's reply: the rows of that reply.
        rows = [seg for segs in by_work.values() for seg in segs]
        return _rows_in_extent(p, rows, geo, width, unique=unique, complete=complete)
    mine = by_work.get(primary, ())
    problem = _rows_in_extent(p, mine, geo, width, unique=unique, complete=complete)
    if problem is not None:
        return problem
    shown = set(a for a in _addresses(mine, geo) if a is not None)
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
    if decision is None or p.codes is not ALL or not p.expect:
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
