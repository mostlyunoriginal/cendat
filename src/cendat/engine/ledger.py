"""Operations on the ledger of partitions, as pure functions.

The ledger is every partition of every target: the ones the resolver made
and the children made by splitting them at run time. Together, the leaves of
a target cover what the query asked of it exactly once. Every function here
returns new values and leaves its inputs alone, and every one preserves that
invariant, which :func:`cendat.contracts.check_conservation` tests.

* :func:`number_partitions`: order draft partitions and give them ids.
* :func:`split_explicit`, :func:`split_wildcard`, :func:`split_refined`:
  split one partition (the last refines a branch a lookup could not list
  before).
* :func:`derive_partitions`, :func:`build_coverage`: each partition's data
  and geometry outcome, from the work records and what was stored.
* :func:`carry_settled`, :func:`retry_needs`: the starting ledger of a retry,
  and what the retry must still do.

Outcomes are derived, never stored by hand. A leaf's data outcome comes from
the work that decides it: its own data work if it has any (the last join
when it came in chunks, else the last item), otherwise the work of the
nearest ancestor whose reply covered it.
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

DATA_KINDS = ("data", "confirm", "join")
GEOMETRY_KINDS = ("geometry_count", "geometry_page", "geometry_join")

#: Reasons that trying again cannot change: the branch cannot be listed, the
#: boundaries are not available, or the key was refused (unless replaced).
NOT_RETRYABLE = ("parent_not_listable", "scope.parent_not_listable", "geometry_unsupported", "geometry.unsupported")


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


def split_explicit(partition: Partition, groups: Sequence[Sequence[str]]) -> tuple:
    """Split a partition with explicit codes into children whose codes are
    the given groups, in order. The groups must be non-empty, disjoint, at
    least two, and together exactly the partition's codes. Each child keeps
    the asserted entries that fall inside its codes."""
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
        keep = tuple(a for a in partition.asserted if a[-1] in codes)
        children.append(
            Partition(
                id=child_partition_id(partition.id, k),
                target=partition.target,
                clauses=partition.clauses,
                path=partition.path,
                codes=codes,
                asserted=keep,
                split_from=partition.id,
                state="resolved",
            )
        )
    return tuple(children)


def split_wildcard(partition: Partition, carve: Sequence[Any]) -> tuple:
    """Split a wildcard partition into a remainder and carved children.

    ``carve`` holds, for each carved child, either a code at the target
    level (a child with that code under the partition's own path, which must
    then be explicit) or one of the partition's ``asserted`` entries (a child
    for that full path and code). The first child returned is the remainder:
    the same path, ``ALL``, meaning everything under the path except its
    carved siblings. It keeps the asserted entries that were not carved.
    """
    if partition.codes is not ALL:
        raise ValueError(f"{partition.id} has explicit codes; use split_explicit")
    if not carve:
        raise ValueError("a wildcard split carves out at least one child")
    explicit_path = all(c is not ALL for _, c in partition.path)
    names = tuple(n for n, _ in partition.path)
    carved: list = []
    carved_entries: set = set()
    seen: set = set()
    for item in carve:
        if isinstance(item, str):
            if not explicit_path:
                raise ValueError("a code can be carved only from a partition whose path is explicit")
            path, codes = partition.path, (item,)
            entry = tuple(c for _, c in partition.path) + (item,)
        else:
            entry = tuple(item)
            if entry not in partition.asserted:
                raise ValueError(f"{entry!r} is not asserted by {partition.id}")
            if any(c is ALL for c in entry[:-1]) or entry[-1] is ALL:
                raise ValueError("a carved asserted entry is explicit at every position")
            path, codes = tuple(zip(names, entry[:-1])), (entry[-1],)
        if entry in seen:
            raise ValueError(f"{entry!r} is carved twice")
        seen.add(entry)
        carved_entries.add(entry)
        carved.append((path, codes))
    remainder = Partition(
        id=child_partition_id(partition.id, 1),
        target=partition.target,
        clauses=partition.clauses,
        path=partition.path,
        codes=ALL,
        asserted=tuple(a for a in partition.asserted if a not in carved_entries),
        split_from=partition.id,
        state="resolved",
    )
    children = [remainder]
    for k, (path, codes) in enumerate(carved, start=2):
        children.append(
            Partition(
                id=child_partition_id(partition.id, k),
                target=partition.target,
                clauses=partition.clauses,
                path=path,
                codes=codes,
                split_from=partition.id,
                state="resolved",
            )
        )
    return tuple(children)


def split_refined(partition: Partition, level: str, found: Sequence[str], found_by: str, *,
                  codes: Any = None) -> tuple:
    """Refine a partition whose branch could not be listed, once a lookup
    lists it: one child per code in ``found`` at the parent position
    ``level`` (the partition's first position that is not an explicit code),
    each with the partition's explicit path extended by that one position,
    ``codes`` at the target level (the partition's own by default) and
    ``found_by`` the lookup's work id. The children stand for the partition
    on the lookup's authority. A lookup that finds nothing settles the
    partition as empty instead: there is nothing to split."""
    if partition.codes is not ALL:
        raise ValueError(f"{partition.id} has explicit codes; only a wildcard branch is refined")
    found = list(found)
    if not found:
        raise ValueError("a refinement needs at least one code found")
    if len(set(found)) != len(found):
        raise ValueError("a lookup lists each code once")
    explicit = []
    for name, code in partition.path:
        if code is ALL:
            if name != level:
                raise ValueError(f"{level!r} is not the first wildcard position of {partition.id}")
            break
        explicit.append((name, code))
    if any(name == level for name, _ in explicit):
        raise ValueError(f"{level!r} is already explicit in {partition.id}")
    path = tuple(explicit)
    return tuple(
        Partition(
            id=child_partition_id(partition.id, k),
            target=partition.target,
            clauses=partition.clauses,
            path=path + ((level, code),),
            codes=partition.codes if codes is None else codes,
            split_from=partition.id,
            state="resolved",
            found_by=found_by,
        )
        for k, code in enumerate(sorted(found), start=1)
    )


# --------------------------------------------------------------------------
# Outcomes
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GeometryFacts:
    """What reconciling one leaf's rows with boundaries found.

    ``kind`` is set when the boundaries could not be fetched at all (the
    failure kind, ``cancelled`` or ``not_attempted``); then every row lacks
    geometry. Otherwise ``rows_without`` rows lack a usable feature and
    ``missing_geoids`` names some of them.
    """

    rows_without: int = 0
    missing_geoids: tuple = ()
    kind: Optional[str] = None


def _work_index(work: Iterable[WorkRecord]) -> tuple:
    records = {}
    data: dict = {}
    lookups: dict = {}
    serving: dict = {}
    for record in work:
        w = record.work
        records[w.id] = record
        for pid in w.partitions:
            serving.setdefault(pid, []).append(w.id)
            if w.kind in DATA_KINDS:
                data.setdefault(pid, []).append(record)
            elif w.kind == "lookup":
                lookups.setdefault(pid, []).append(record)
    return records, data, lookups, serving


def _work_key(record: WorkRecord) -> int:
    return int(record.work.id[1:])


def _unresolved_kind(record: WorkRecord) -> str:
    if record.failure is not None:
        return record.failure.kind
    return record.state


def _decide(own: Sequence[WorkRecord], records: Mapping) -> tuple:
    """(data outcome, reason, unresolved columns) from the work that decides
    a partition."""
    joins = [r for r in own if r.work.kind == "join"]
    if joins:
        join = max(joins, key=_work_key)
        if join.state in ("answered", "expanded"):
            return "answered", None, ()
        if join.state == "empty":
            return "empty", None, ()
        chunks = [records[d] for d in join.work.depends_on if d in records]
        failed = [c for c in chunks if c.state not in ("answered", "empty", "expanded")]
        if join.state == "not_attempted" and failed:
            arrived = {n for c in chunks if c not in failed for n in c.work.expects.columns}
            columns = tuple(dict.fromkeys(n for c in failed for n in c.work.expects.columns if n not in arrived))
            return "unresolved", _unresolved_kind(failed[0]), columns
        return "unresolved", _unresolved_kind(join), ()
    last = max(own, key=_work_key)
    if last.state in ("answered", "expanded"):
        return "answered", None, ()
    if last.state == "empty":
        return "empty", None, ()
    return "unresolved", _unresolved_kind(last), ()


def _reason_of(partition: Partition) -> str:
    code = partition.reason.code if partition.reason is not None else "not_attempted"
    return code[len("failure."):] if code.startswith("failure.") else code


def derive_partitions(
    intents: Sequence[Intent],
    partitions: Iterable[Partition],
    work: Iterable[WorkRecord],
    *,
    rows: Optional[Mapping[str, int]] = None,
    geometry: Optional[Mapping[str, GeometryFacts]] = None,
) -> tuple:
    """Every partition's outcome, in ledger order.

    ``rows`` gives the rows stored for each leaf; ``geometry`` what
    reconciling them with boundaries found. A partition that has been split
    is ``split``. For a leaf:

    * data is decided by its own data work; or, when its last lookup found
      nothing or failed, by that lookup; or else by the nearest ancestor's
      data work: answered (or expanded, for a reply that covered it),
      empty, or unresolved with the failure kind of the deciding work; a
      chunked partition is decided by its last join, and when chunks were
      missing the join names the first failed chunk's kind and the columns
      that did not arrive;
    * without any work, by the state the resolver gave it;
    * geometry is ``not_owed`` when the query did not ask for it or the data
      is empty; ``unresolved`` (with the data's reason) when the data is;
      otherwise ``answered`` when every row has a feature and
      ``unresolved`` when some row has none.
    """
    rows = rows or {}
    geometry = geometry or {}
    owed = {i.target: i.geometry for i in intents}
    ordered = ledger_order(partitions)
    by_id = {p.id: p for p in ordered}
    split = parents_of(ordered)
    records, data_work, lookup_work, serving = _work_index(work)
    out = []
    for p in ordered:
        work_ids = tuple(serving.get(p.id, ()))
        if p.id in split:
            out.append(PartitionCoverage(partition=p, data="split", geometry="split", work=work_ids))
            continue
        own = data_work.get(p.id)
        looked = lookup_work.get(p.id)
        if own:
            data, reason, columns = _decide(own, records)
        elif looked and max(looked, key=_work_key).state != "answered":
            data, reason, columns = _decide(looked, records)
        else:
            data, reason, columns = None, None, ()
            ancestor = p.split_from
            while ancestor is not None and ancestor in by_id:
                inherited = data_work.get(ancestor)
                if inherited:
                    data, reason, columns = _decide(inherited, records)
                    columns = ()
                    break
                ancestor = by_id[ancestor].split_from
            if data is None:
                if p.state == "empty":
                    data = "empty"
                elif p.state == "unresolved":
                    data, reason = "unresolved", _reason_of(p)
                else:
                    data, reason = "unresolved", "not_attempted"
        n = int(rows.get(p.id, 0)) if data != "empty" else 0
        if not owed.get(p.target, False) or data == "empty":
            geo, without, missing = "not_owed", 0, ()
        elif data == "unresolved":
            geo, without, missing = "unresolved", n, ()
        else:
            facts = geometry.get(p.id)
            if facts is None:
                facts = GeometryFacts(kind="not_attempted")
            if facts.kind is not None:
                geo, without, missing, reason = "unresolved", n, (), facts.kind
            elif facts.rows_without == 0:
                geo, without, missing = "answered", 0, ()
            else:
                without = min(n, facts.rows_without)
                geo, missing, reason = "unresolved", tuple(facts.missing_geoids)[: min(MISSING_GEOIDS_CAP, without)], "incomplete_geometry"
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
) -> Coverage:
    """A :class:`~cendat.contracts.Coverage` from the ledger and the work
    records, with every outcome derived by :func:`derive_partitions`. Work
    records keep their order."""
    work = tuple(work)
    return Coverage(
        intents=tuple(intents),
        partitions=derive_partitions(intents, partitions, work, rows=rows, geometry=geometry),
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
    * ``relookup``: those of ``data`` whose lookup failed, so their branch is
      listed again first and refined (:func:`split_refined`) into the
      children the retry then fetches;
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
    stack = list(selector.partitions)
    while stack:
        pid = stack.pop()
        if pid in children:
            stack.extend(children[pid])
        else:
            chosen.add(pid)
    return chosen


def retry_needs(coverage: Coverage, selector: RetrySelector = RetrySelector(), *, key_replaced: bool = True) -> RetryNeeds:
    """What a retry of a result with this coverage must do for ``selector``.

    Partitions already answered or confirmed empty are never requested
    again. Unresolved leaves whose reason trying again cannot change
    (:data:`NOT_RETRYABLE`, and ``invalid_key`` unless the key has been
    replaced since) are ``left``. ``selector.what`` narrows the kind of
    obligation retried: ``"data"`` retries unresolved data (boundaries for
    the rows it recovers are still owed), ``"geometry"`` only boundaries of
    rows already held, ``"all"`` both.
    """
    if not isinstance(selector, RetrySelector):
        raise TypeError("retry_needs takes a RetrySelector")
    chosen = _selector_leaves(coverage, selector)
    stuck = set(NOT_RETRYABLE) | (set() if key_replaced else {"invalid_key"})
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
        if pc.reason in stuck:
            left.append((pc.id, pc.reason))
            continue
        if pc.data == "unresolved":
            if selector.what in ("all", "data"):
                data.append(pc.id)
                if pc.reason == "lookup_failed":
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
