"""Operations on the ledger of partitions, as pure functions. Internal to
engines: front ends read a result's coverage and its retry answer instead.

The ledger is every partition of every target: the ones the resolver made
and the children made by splitting them at run time. Together, the leaves of
a target cover what the query asked of it exactly once. Every function here
returns new values and leaves its inputs alone, and every one preserves that
invariant, which :func:`cendat.contracts.check_conservation` tests.

* :func:`number_partitions`: order draft partitions and give them ids.
* :func:`split_explicit`, :func:`split_wildcard`, :func:`split_refined`:
  the three kinds of split (an explicit split of codes, a carve-out, and a
  refinement on a recorded lookup's authority);
  :func:`split_for_batches` makes one leaf per request batch.
* :func:`decide_leaves`, :func:`derive_partitions`, :func:`build_coverage`:
  each partition's data and geometry outcome, from the work records and
  what was stored.
* :func:`carry_settled`, :func:`retry_needs`: the starting ledger of a retry,
  and what the retry must still do.
* :func:`rows_problems`: whether a result's stored rows agree with its
  ledger.

Outcomes are derived, never stored by hand. A leaf's data outcome comes from
its own current work, the latest run's (see :func:`decide_leaves`).
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional, Sequence

from cendat.contracts import (
    ALL,
    Coverage,
    Intent,
    Issue,
    Partition,
    PartitionCoverage,
    QueryError,
    RetrySelector,
    WorkRecord,
    child_partition_id,
    partition_id,
)
from cendat.contracts.coverage import MISSING_GEOIDS_CAP
from cendat.contracts.ids import code_sort_key
from cendat.contracts.ledger_rules import deciding_work, listing_leaves_nothing, outermost, pad, run_order, target_names
from cendat.contracts.retry import NOT_RETRYABLE as _NOT_RETRYABLE
from cendat.contracts.retry import retry_eligibility
from cendat.contracts.patterns import (
    PatternIndex,
    is_pattern,
    is_prefix_pattern,
    pattern_contains,
    pattern_intersection,
)

DATA_KINDS = ("data", "confirm", "join")
GEOMETRY_KINDS = ("geometry_count", "geometry_page", "geometry_join")

#: Reasons that trying again cannot change: the branch cannot be listed, or
#: the boundaries are not available (a refused key is decided by
#: :func:`~cendat.contracts.retry.retry_eligibility`).
NOT_RETRYABLE = _NOT_RETRYABLE


# --------------------------------------------------------------------------
# Order and identity
# --------------------------------------------------------------------------


def _child_key(pid: str) -> tuple:
    return tuple(int(x) for x in pid[1:].split("."))


def ledger_order(partitions: Iterable[Partition]) -> tuple:
    """The partitions with every split child placed after its parent, in
    child order, and the roots in the order given."""
    items = list(partitions)
    children: dict = {}
    roots = []
    known = {p.id for p in items}
    for p in items:
        if p.split_from is not None and p.split_from in known:
            children.setdefault(p.split_from, []).append(p)
        else:
            roots.append(p)
    out: list = []

    def visit(p: Partition) -> None:
        out.append(p)
        for c in sorted(children.get(p.id, ()), key=lambda x: _child_key(x.id)):
            visit(c)

    for root in roots:
        visit(root)
    return tuple(out)


def parents_of(partitions: Iterable[Partition]) -> frozenset:
    """The ids of partitions that have been split."""
    return frozenset(p.split_from for p in partitions if p.split_from is not None)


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


def intended_regions(partitions: Iterable[Partition]) -> dict:
    """The regions the ledger's root partitions cover, by target, in the form
    :func:`~cendat.contracts.check_conservation` takes. Splitting, retrying,
    saving and loading must keep a ledger conserved against these."""
    out: dict = {}
    for p in partitions:
        if p.split_from is None:
            out.setdefault(p.target, []).append((p.path, p.codes))
    return out


# --------------------------------------------------------------------------
# Splitting
# --------------------------------------------------------------------------


def _inherit(partition: Partition, bases: Sequence, width: int) -> tuple:
    """(excluding, asserted) of a child whose bases are ``bases``: the
    parent's exclusions that fall inside them (as the part inside), and the
    parent's assertions that lie inside them without being one of them."""
    excl = PatternIndex((pad(e, width), None) for e in partition.excluding)
    out_e = set()
    for b in bases:
        for e, _ in excl.intersecting(b):
            out_e.add(pattern_intersection(e, b))
    out_a = set()
    for a in partition.asserted:
        a = pad(a, width)
        if any(pattern_contains(b, a) and a != b for b in bases):
            out_a.add(a)
    return tuple(out_e), tuple(out_a)


def split_explicit(partition: Partition, groups: Sequence[Sequence[str]]) -> tuple:
    """Split a partition with explicit codes into children whose codes are
    the given groups, in order. The groups must be non-empty, disjoint, at
    least two, and together exactly the partition's codes. Each child keeps
    the exclusions and assertions that fall inside its codes."""
    if partition.codes is ALL:
        raise ValueError(f"{partition.id} is a wildcard partition; use split_wildcard")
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
        mine = set(codes)
        children.append(
            Partition(
                id=child_partition_id(partition.id, k),
                target=partition.target,
                clauses=partition.clauses,
                path=partition.path,
                codes=codes,
                asserted=tuple(a for a in partition.asserted if a[-1] in mine),
                excluding=tuple(e for e in partition.excluding if e[-1] in mine),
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


def split_wildcard(partition: Partition, carve: Sequence[Any]) -> tuple:
    """Carve patterns out of a wildcard partition: a remainder and one child
    per carved pattern.

    ``carve`` holds, for each carved child, a code at the target level (the
    pattern of that code under the partition's path) or a pattern (one value
    per path position and one for the target, wildcards innermost, so the
    child can be requested). Each must lie inside the partition's extent,
    not already be carved out or excluded, and be apart from the others; a
    carved pattern may be a wildcard itself, such as one state with every
    county. The first child returned is the remainder: the partition's
    pattern, excluding what the partition excluded and every carved
    pattern. Children keep the exclusions and assertions inside them.
    """
    if partition.codes is not ALL:
        raise ValueError(f"{partition.id} has explicit codes; use split_explicit")
    if not carve:
        raise ValueError("a carve-out carves out at least one pattern")
    width = len(partition.path) + 1
    names = partition.names
    whole = partition.bases()[0]
    excluded = PatternIndex((e, None) for e in partition.excluding)
    patterns: list = []
    seen = PatternIndex()
    for item in carve:
        if isinstance(item, str):
            q = tuple(c for _, c in partition.path) + (item,)
        else:
            q = tuple(item)
        if len(q) != width or not is_pattern(q):
            raise ValueError(f"{item!r} is not a code or a pattern of {partition.id}'s width")
        if not is_prefix_pattern(q):
            raise ValueError(f"{item!r} has an explicit code below a wildcard; a carved child must be requestable")
        if not pattern_contains(whole, q) or q == whole:
            raise ValueError(f"{item!r} does not lie strictly inside {partition.id}")
        if excluded.any_superset(q):
            raise ValueError(f"{item!r} is already carved out of {partition.id} or excluded from it")
        if seen.intersecting(q):
            raise ValueError(f"{item!r} is carved twice or overlaps another carved pattern")
        seen.add(q, None)
        patterns.append(q)
    remainder = Partition(
        id=child_partition_id(partition.id, 1),
        target=partition.target,
        clauses=partition.clauses,
        path=partition.path,
        codes=ALL,
        asserted=tuple(a for a in partition.asserted if not seen.any_superset(a)),
        excluding=tuple(partition.excluding) + tuple(patterns),
        split_from=partition.id,
        state="resolved",
    )
    children = [remainder]
    for k, q in enumerate(patterns, start=2):
        excl, asserted = _inherit(partition, (q,), width)
        children.append(
            Partition(
                id=child_partition_id(partition.id, k),
                target=partition.target,
                clauses=partition.clauses,
                path=tuple(zip(names, q[:-1])),
                codes=ALL if q[-1] is ALL else (q[-1],),
                asserted=asserted,
                excluding=excl,
                split_from=partition.id,
                state="resolved",
            )
        )
    return tuple(children)


_NOT_LISTED = Issue(code="failure.not_attempted", message="This branch must be listed further before it can be requested.")


def split_refined(partition: Partition, lookup: WorkRecord) -> tuple:
    """Refine a partition on the authority of a recorded lookup.

    ``lookup`` must be an answered lookup made for this partition, listing
    the level at its first wildcard parent position under its explicit path
    above it; its ``found`` codes are the only codes used. One child per
    code found (less the codes excluded there entirely), each with the
    partition's target codes, deeper wildcards and deeper codes, and the
    exclusions and assertions inside it (a target code excluded there
    entirely is left out of it); then one carved child per assertion whose
    code there was not found, owed a confirmation. Children
    whose shape still cannot be requested are ``unresolved`` until listed
    further. A lookup that leaves nothing returns no children: the branch is
    empty on its authority.
    """
    if not isinstance(lookup, WorkRecord):
        raise TypeError("a refinement is made from the lookup's work record")
    w = lookup.work
    if w.kind != "lookup" or lookup.state != "answered" or not lookup.found:
        raise ValueError(f"{w.id} is not an answered lookup with the codes it found")
    if partition.id not in w.partitions:
        raise ValueError(f"{w.id} was not made for {partition.id}")
    values = tuple(c for _, c in partition.path)
    k = next((i for i, v in enumerate(values) if v is ALL), len(values))
    if w.request is None or w.request.for_ is None or w.request.for_[1] is not ALL:
        raise ValueError(f"{w.id} does not list a level")
    level = w.request.for_[0]
    if k < len(values) and partition.path[k][0] != level:
        raise ValueError(f"{w.id} lists {level!r}, not the first wildcard position of {partition.id}")
    if any(name == level for name, _ in partition.path[:k]):
        raise ValueError(f"{level!r} is already explicit in {partition.id}")
    if tuple(w.expects.path) != tuple(partition.path[:k]):
        raise ValueError(f"{w.id} was not made under the path of {partition.id}")
    if k == len(values) and partition.codes is not ALL:
        raise ValueError(f"{partition.id} names explicit codes under an explicit path; it has nothing to list")
    names = partition.names if k < len(values) else partition.names + (level,)
    width = len(names) + 1
    bases = tuple(pad(b, width) for b in partition.bases())
    excluded = PatternIndex((pad(e, width), None) for e in partition.excluding)
    found = set(lookup.found)
    drafts: list = []
    for code in sorted(found):
        kids = tuple(b[:k] + (code,) + b[k + 1:] for b in bases if not excluded.any_superset(b[:k] + (code,) + b[k + 1:]))
        if not kids:
            continue  # excluded there entirely: it is covered elsewhere
        drafts.append((kids, partition.codes if partition.codes is ALL else tuple(b[-1] for b in kids)))
    asserted = [pad(a, width) for a in partition.asserted]
    unfound = [a for a in asserted if a[k] is not ALL and a[k] not in found and not excluded.any_superset(a)]
    for a in outermost(sorted(unfound, key=lambda x: tuple(code_sort_key(c) for c in x))):
        drafts.append(((a,), ALL if a[-1] is ALL else (a[-1],)))
    widened = Partition(
        id=partition.id, target=partition.target, clauses=partition.clauses,
        path=tuple(zip(names, bases[0][:-1])), codes=partition.codes,
        asserted=tuple(asserted), excluding=tuple(pad(e, width) for e in partition.excluding),
        state="unresolved", reason=_NOT_LISTED,
    )
    children = []
    for n, (kids, codes) in enumerate(drafts, start=1):
        excl, kept = _inherit(widened, kids, width)
        path = tuple(zip(names, kids[0][:-1]))
        shape_ok = all(is_prefix_pattern(b) for b in kids)
        children.append(
            Partition(
                id=child_partition_id(partition.id, n),
                target=partition.target,
                clauses=partition.clauses,
                path=path,
                codes=codes,
                asserted=kept,
                excluding=excl,
                split_from=partition.id,
                state="resolved" if shape_ok else "unresolved",
                reason=None if shape_ok else _NOT_LISTED,
                found_by=w.id,
            )
        )
    return tuple(children)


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


def _unresolved_kind(record: WorkRecord) -> str:
    if record.failure is not None:
        return record.failure.kind
    return record.state


def _decide(decider: WorkRecord, records: Mapping) -> tuple:
    """(data outcome, reason, unresolved columns) from the work that decides
    a leaf."""
    if decider.work.kind == "join":
        if decider.state in ("answered", "expanded"):
            return "answered", None, ()
        if decider.state == "empty":
            return "empty", None, ()
        chunks = [records[d] for d in decider.work.depends_on if d in records]
        failed = [c for c in chunks if c.state not in ("answered", "empty", "expanded")]
        if decider.state in ("not_attempted", "cancelled") and failed:
            arrived = {n for c in chunks if c not in failed for n in c.work.expects.columns}
            columns = tuple(dict.fromkeys(n for c in failed for n in c.work.expects.columns if n not in arrived))
            return "unresolved", _unresolved_kind(failed[0]), columns
        return "unresolved", _unresolved_kind(decider), ()
    if decider.state in ("answered", "expanded"):
        return "answered", None, ()
    if decider.state == "empty":
        return "empty", None, ()
    return "unresolved", _unresolved_kind(decider), ()


def _lists_first_wildcard(record: WorkRecord, p: Partition) -> bool:
    values = tuple(c for _, c in p.path)
    k = next((i for i, v in enumerate(values) if v is ALL), len(values))
    request = record.work.request
    if request is None or request.for_ is None:
        return False
    return tuple(record.work.expects.path) == tuple(p.path[:k]) and (k == len(values) or p.path[k][0] == request.for_[0])


def _reason_of(partition: Partition) -> str:
    code = partition.reason.code if partition.reason is not None else "not_attempted"
    return code[len("failure."):] if code.startswith("failure.") else code


@dataclass(frozen=True)
class LeafDecision:
    """How a leaf's data outcome was decided: the outcome, its reason, the
    columns still missing, and the work whose reply holds its rows."""

    data: str
    reason: Optional[str] = None
    columns: tuple = ()
    settled_by: Optional[str] = None


def decide_leaves(partitions: Iterable[Partition], work: Iterable[WorkRecord]) -> dict:
    """Each leaf's :class:`LeafDecision`, by id.

    A leaf is decided by its own current work: the latest run's data or
    confirmation item, or that run's join when its data came in chunks.
    Without data work of its own, a branch that waits for a lookup (not
    ``resolved``) is decided by its latest lookup when that did not answer
    (or answered and left it nothing); a leaf whose shape could be asked for
    but which the engine listed anyway is empty when that listing left
    nothing of it (:func:`~cendat.contracts.ledger_rules.listing_leaves_nothing`).
    A leaf made when its parent's
    reply arrived without some codes is the one child left without work of
    its own: that reply settled it. A sibling's work, or an older run's,
    never decides a leaf. Otherwise the state the resolver gave it.
    """
    ordered = ledger_order(partitions)
    by_id = {p.id: p for p in ordered}
    split = parents_of(ordered)
    work = tuple(work)
    records = {r.work.id: r for r in work}
    order = run_order(work)
    data: dict = {}
    looked: dict = {}
    for r in work:
        if r.work.kind in DATA_KINDS and len(r.work.partitions) == 1:
            data.setdefault(r.work.partitions[0], []).append(r)
        elif r.work.kind == "lookup":
            for pid in r.work.partitions:
                looked.setdefault(pid, []).append(r)
    children: dict = {}
    for p in ordered:
        if p.split_from is not None:
            children.setdefault(p.split_from, []).append(p.id)
    out: dict = {}
    names_of: dict = {}
    for p in ordered:
        if p.id in split:
            continue
        own = data.get(p.id)
        decider = deciding_work(own, order)[0] if own else None
        if decider is not None:
            d, reason, columns = _decide(decider, records)
            out[p.id] = LeafDecision(d, reason, columns, decider.work.id if d == "answered" else None)
            continue
        lookups = looked.get(p.id)
        if lookups and p.state == "resolved":
            # A requestable leaf is decided by data work, unless the engine
            # had to list it (the API would not take its wildcard) and the
            # listing left nothing of it.
            names = names_of.setdefault(p.target, target_names([q for q in ordered if q.target == p.target]))
            if isinstance(names, tuple) and listing_leaves_nothing(p, lookups[-1], names=names):
                out[p.id] = LeafDecision("empty")
                continue
            lookups = None
        if lookups:
            latest = lookups[-1]
            if latest.state != "answered":
                d, reason, columns = _decide(latest, records)
                out[p.id] = LeafDecision(d, reason, ())
                continue
            if _lists_first_wildcard(latest, p):
                out[p.id] = LeafDecision("empty")  # listed, and nothing of it was left
                continue
        parent = p.split_from
        if parent is not None and parent in by_id:
            pdec = deciding_work(data.get(parent, ()), order)[0] if data.get(parent) else None
            if pdec is not None and pdec.state == "expanded":
                idle = [k for k in children.get(parent, ()) if k not in data and k not in looked]
                if idle == [p.id]:
                    out[p.id] = LeafDecision("answered", None, (), pdec.work.id)
                    continue
        if p.state == "empty":
            out[p.id] = LeafDecision("empty")
        elif p.state == "unresolved":
            out[p.id] = LeafDecision("unresolved", _reason_of(p))
        else:
            out[p.id] = LeafDecision("unresolved", "not_attempted")
    return out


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
) -> Coverage:
    """A :class:`~cendat.contracts.Coverage` from the ledger and the work
    records, with every outcome derived by :func:`derive_partitions`. Work
    records keep their order."""
    work = tuple(work)
    return Coverage(
        intents=tuple(intents),
        partitions=derive_partitions(intents, partitions, work, rows=rows, geometry=geometry, broken=broken),
        work=work,
    )


# --------------------------------------------------------------------------
# Retry
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CarriedLedger:
    """An earlier result's ledger as a retry starts from it: the same
    partitions with the same ids and splits, the earlier work records (so
    the new result carries every earlier attempt), which leaves are settled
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


@dataclass(frozen=True)
class RetryNeeds:
    """What a retry must do, by leaf partition id, in ledger order.

    * ``data``: leaves whose data is requested again;
    * ``relookup``: those of ``data`` whose lookup failed or whose shape
      cannot be requested as it is, so their branch is listed again first
      and refined (:func:`split_refined`) into the children the retry then
      fetches;
    * ``rejoin``: those of ``data`` whose chunks partly arrived; only the
      missing chunks are requested, then joined with the kept fragments;
    * ``geometry``: leaves whose data is answered and whose boundaries are
      requested again;
    * ``left``: ``(id, reason)`` of unresolved leaves that trying again
      cannot change; they stay as they are and are reported;
    * ``excluded``: unresolved leaves the selector left out;
    * ``carried``: settled leaves, whose rows are shared.
    """

    data: tuple = ()
    relookup: tuple = ()
    rejoin: tuple = ()
    geometry: tuple = ()
    left: tuple = ()
    excluded: tuple = ()
    carried: tuple = ()

    @property
    def empty(self) -> bool:
        return not (self.data or self.geometry)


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


def retry_needs(coverage: Coverage, selector: RetrySelector = RetrySelector(), *, key_replaced: bool = True) -> RetryNeeds:
    """What a retry of a result with this coverage must do for ``selector``.

    Partitions already answered or confirmed empty are never requested
    again. Unresolved leaves that trying again cannot help, by
    :func:`~cendat.contracts.retry.retry_eligibility` (``no``, and
    ``after_new_key`` unless the key has been replaced since), are
    ``left``, with the reason. ``selector.what`` narrows the kind of
    obligation retried: ``"data"`` retries unresolved data (boundaries for
    the rows it recovers are still owed), ``"geometry"`` only boundaries of
    rows already held, ``"all"`` both.
    """
    if not isinstance(selector, RetrySelector):
        raise TypeError("retry_needs takes a RetrySelector")
    chosen = _selector_leaves(coverage, selector)
    answers = {p.partition: p for p in retry_eligibility(coverage).partitions}
    data, relookup, rejoin, geometry, left, excluded, carried = [], [], [], [], [], [], []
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
        if answer.answer == "no" or (answer.answer == "after_new_key" and not key_replaced):
            left.append((pc.id, answer.reason))
            continue
        if pc.data == "unresolved":
            if selector.what in ("all", "data"):
                data.append(pc.id)
                if pc.reason == "lookup_failed" or not pc.partition.requestable:
                    relookup.append(pc.id)
                elif pc.columns_unresolved:
                    rejoin.append(pc.id)
            else:
                excluded.append(pc.id)
        elif selector.what in ("all", "geometry"):
            geometry.append(pc.id)
        else:
            excluded.append(pc.id)
    return RetryNeeds(
        data=tuple(data),
        relookup=tuple(relookup),
        rejoin=tuple(rejoin),
        geometry=tuple(geometry),
        left=tuple(left),
        excluded=tuple(excluded),
        carried=tuple(carried),
    )


# --------------------------------------------------------------------------
# Rows agree with the ledger
# --------------------------------------------------------------------------


def _column(columns: Sequence, name: str, role: Optional[str] = None) -> Optional[int]:
    for c in columns:
        if c.name == name and (role is None or c.role == role):
            return c.index
    return None


def rows_problems(result: Any) -> tuple:
    """Whether a result's stored rows, fragments and boundaries agree with
    its coverage: ``(partition id or None, problem)`` for each disagreement,
    empty when they agree.

    An answered leaf has rows, all from the reply that settled it; with
    explicit codes its rows hold exactly those codes under its path, and a
    wildcard leaf's rows lie inside its extent and include every code
    asserted of it; an empty or unresolved leaf, and a split partition, has
    no rows; each leaf's row count is the ledger's; a set's rows are its
    leaves' rows; fragments belong to unresolved leaves and to work that
    served them; boundaries are held exactly where they are owed, and every
    row of a leaf whose geometry is answered has its feature.
    """
    coverage = result.coverage
    out: list = []
    by_id = {pc.id: pc for pc in coverage.partitions}
    partitions = [pc.partition for pc in coverage.partitions]
    decisions = decide_leaves(partitions, coverage.work)
    served: dict = {}
    for r in coverage.work:
        for pid in r.work.partitions:
            served.setdefault(pid, set()).add(r.work.id)
    owed = {i.target: i.geometry for i in coverage.intents}
    names_of: dict = {}
    for pc in coverage.partitions:
        names_of.setdefault(pc.partition.target, []).append(pc.partition)
    names_of = {t: max((p.names for p in ps), key=len) for t, ps in names_of.items()}
    for i, s in enumerate(result.sets):
        target = result.query.targets[i]
        leaves = [pc for pc in coverage.partitions if pc.partition.target == i and pc.is_leaf]
        segs: dict = {}
        for seg in s.segments:
            segs.setdefault(seg.partition, []).append(seg)
        for pid in segs:
            pc = by_id.get(pid)
            if pc is None or pc.partition.target != i:
                out.append((None, f"set {i} holds rows for {pid}, which is not a partition of its target"))
            elif not pc.is_leaf:
                out.append((pid, f"partition {pid} is split but holds rows of its own"))
        total = 0
        columns = s.columns or ()
        hierarchy = target.level.hierarchy
        geo = [_column(columns, n, "geography") for n in hierarchy]
        geoid = _column(columns, "GEO_ID", "geoid")
        features = s.geometry
        if s.columns is None and segs:
            out.append((None, f"set {i} holds rows but its columns were never learned"))
            continue
        if owed.get(i, False) and s.columns is not None and features is None:
            out.append((None, f"set {i} owes boundaries but holds none"))
        if not owed.get(i, False) and features is not None:
            out.append((None, f"set {i} holds boundaries the query did not ask for"))
        width = len(names_of.get(i, ())) + 1
        for pc in leaves:
            p = pc.partition
            mine = segs.get(p.id, [])
            n = sum(seg.n_rows for seg in mine)
            total += n
            decision = decisions.get(p.id)
            if pc.data in ("empty", "unresolved"):
                if mine:
                    out.append((p.id, f"partition {p.id} is {pc.data} but holds {n} row(s)"))
                continue
            if n != pc.rows:
                out.append((p.id, f"partition {p.id} holds {n} row(s), but the ledger says {pc.rows}"))
            if n == 0:
                out.append((p.id, f"partition {p.id} is answered but holds no rows"))
                continue
            settled_by = decision.settled_by if decision is not None else None
            for seg in mine:
                if seg.work != settled_by:
                    out.append((p.id, f"partition {p.id} holds rows from {seg.work}, not from {settled_by}, the reply that settled it"))
                    break
            if any(j is None for j in geo):
                out.append((p.id, f"set {i} lacks the geography columns to place the rows of {p.id}"))
                continue
            problem = _rows_in_extent(p, mine, geo, width)
            if problem is not None:
                out.append((p.id, problem))
            if pc.geometry == "answered" and features is not None and geoid is not None:
                for seg in mine:
                    ids = seg.columns[geoid].cells(0, seg.n_rows)
                    lacking = sum(1 for g in ids if g is None or features.feature(g) is None)
                    if lacking:
                        out.append((p.id, f"partition {p.id} has answered geometry, but {lacking} of its rows have no boundary"))
                        break
        if total != s.n_rows:
            out.append((None, f"set {i} holds {s.n_rows} row(s), but its leaves hold {total}"))
        for f in s.fragments:
            pc = by_id.get(f.partition)
            if pc is None or not pc.is_leaf or pc.partition.target != i or pc.data != "unresolved":
                out.append((f.partition if pc is not None else None, f"fragment {f.id} belongs to {f.partition}, which is not an unresolved leaf of set {i}"))
            elif f.work_id not in served.get(f.partition, ()):
                out.append((f.partition, f"fragment {f.id} comes from {f.work_id}, which did not serve {f.partition}"))
    for pc in coverage.partitions:
        if pc.partition.target >= len(result.sets):
            out.append((pc.id, f"partition {pc.id} belongs to target {pc.partition.target}, which has no set"))
    return tuple(out)


def _rows_in_extent(p: Partition, segments: Sequence, geo: Sequence, width: int) -> Optional[str]:
    bases = [pad(b, width) for b in p.bases()]
    excluded = PatternIndex((pad(e, width), None) for e in p.excluding)
    asserted = {pad(a, width) for a in p.asserted}
    asserted_index = PatternIndex((a, None) for a in asserted)
    explicit = p.codes is not ALL
    codes_seen: set = set()
    hit: set = set()
    for seg in segments:
        cells = [seg.columns[j].cells(0, seg.n_rows) for j in geo]
        for point in zip(*cells):
            if any(c is None for c in point):
                return f"partition {p.id} holds a row without a complete geography"
            if not any(pattern_contains(b, point) for b in bases) or excluded.any_superset(point):
                return f"partition {p.id} holds a row outside its extent ({' '.join(point)})"
            codes_seen.add(point[-1])
            if asserted and len(hit) < len(asserted):
                hit.update(a for a, _ in asserted_index.supersets(point))
    if explicit and codes_seen != set(p.codes):
        lacking = sorted(set(p.codes) - codes_seen)
        return f"partition {p.id} asks for codes {', '.join(lacking)} but holds no row for them"
    lacking = sorted(asserted - hit, key=lambda a: tuple(code_sort_key(c) for c in a))
    if lacking:
        return f"partition {p.id} holds no row for its assertion {'/'.join('*' if c is ALL else c for c in lacking[0])}"
    return None
