"""The scope merge: from a target's clauses to its root partitions.

:func:`merge_scope` is the one shared, pure function the resolver runs per
target once metadata is read. It takes the target's level record (its
parents, and which of them the API lets stay a wildcard), the clauses that
apply with their indexes, a budget, and a callable that answers a lookup.
It counts before it builds, builds each clause's paths outermost first,
looking up a parent wherever the API needs its codes listed, and merges the
paths so that every place the clauses ask for is in exactly one partition:

* the same path asked twice is one partition, its codes united;
* a broader partition absorbs a narrower one and records what the narrower
  one named as an assertion;
* a branch whose lookup found nothing is ``empty``; one whose lookup failed
  is ``unresolved`` and keeps the clause's codes below the failed position,
  so a later refinement asks for exactly what was asked;
* an empty or unresolved branch inside a resolved partition is absorbed by
  it; one that only partly overlaps resolved or earlier branches excludes
  the overlap, so nothing is fetched twice when its lookup later succeeds.

The callable gets ``(level name, path)``, the path being the explicit
``(name, code)`` pairs above that level, and returns a sequence of codes
(possibly empty: nothing there), ``None`` (the lookup failed), or an
:class:`~.errors.Issue` (the branch cannot be listed; the issue is its
reason). It is called once per distinct lookup.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Sequence

from . import errors as E
from .ids import ALL, code_sort_key, partition_id
from .patterns import PatternIndex, is_prefix_pattern, pattern_intersection
from .plan import Partition
from .query import Clause
from .records import LevelRecord

__all__ = ["LookupCall", "ScopeMerge", "merge_scope", "scope_count"]


@dataclass(frozen=True, slots=True, kw_only=True)
class LookupCall:
    """One lookup the merge asked for: the level listed, the path it was
    listed under, what came of it (``found``, ``empty``, ``failed`` or
    ``unlistable``), the codes found, and the partitions it bears on."""

    level: str
    path: tuple
    outcome: str
    found: tuple = ()
    partitions: tuple = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class ScopeMerge:
    """The root partitions of one target, in ledger order, and the lookups
    that made them."""

    partitions: tuple
    lookups: tuple = ()


class _Atom:
    __slots__ = ("pattern", "state", "reason", "clauses", "sources", "asserted", "excluding")

    def __init__(self, pattern: tuple, state: str, reason: Any, clause: int, sources: tuple) -> None:
        self.pattern = pattern
        self.state = state
        self.reason = reason
        self.clauses = {clause}
        self.sources = set(sources)
        self.asserted: set = set()
        self.excluding: set = set()


def _too_large(budget: int, what: str) -> E.PlanLimitError:
    return E.PlanLimitError(
        E.Issue(code=E.PLAN_TOO_LARGE, message=f"The query would need more than {budget:,} partitions and assertions ({what}).")
    )


def _values(clause: Clause, level: LevelRecord) -> tuple:
    where = clause.where_map
    names = level.level.requires + (level.level.name,)
    return tuple(where.get(n, ALL) for n in names)


def scope_count(level: LevelRecord, clauses: Sequence) -> int:
    """The count made before anything is expanded: for each clause, the
    number of parent paths its explicit lists spread into, times the number
    of target codes it names (each a partition entry or an assertion)."""
    total = 0
    for _, clause in clauses:
        values = _values(clause, level)
        n = 1
        for v in values:
            if v is not ALL:
                n *= len(v)
        total += n
    return total


def merge_scope(level: LevelRecord, clauses: Sequence, lookup: Callable[[str, tuple], Any], *, budget: int,
                target: int = 0, first_id: int = 1) -> ScopeMerge:
    """The root partitions of one target (see the module docstring).

    ``clauses`` holds ``(index, Clause)`` pairs for the clauses that apply;
    each partition names the indexes of the clauses whose places it holds.
    ``budget`` bounds what is built: the count before any lookup
    (:func:`scope_count`), and after each lookup and at the end the
    partitions, assertions and exclusions built, raise
    :class:`~.errors.PlanLimitError` (``plan.too_large``) when over it.
    Partitions are numbered from ``first_id``.
    """
    if not isinstance(level, LevelRecord):
        raise TypeError("level is a LevelRecord")
    clauses = [(int(i), c) for i, c in clauses]
    if not all(isinstance(c, Clause) for _, c in clauses):
        raise TypeError("clauses are (index, Clause) pairs")
    if scope_count(level, clauses) > budget:
        raise _too_large(budget, "counted before any lookup")
    names = level.level.requires
    m = len(names)
    wild = set(level.wildcard)
    memo: dict = {}
    calls: list = []
    atoms: list = []

    def ask(i: int, prefix: tuple) -> int:
        key = (names[i], tuple(zip(names[:i], prefix)))
        if key not in memo:
            answer = lookup(*key)
            if isinstance(answer, E.Issue):
                calls.append([key, "unlistable", (), answer])
            elif answer is None:
                calls.append([key, "failed", (), None])
            else:
                found = tuple(sorted(set(answer)))
                calls.append([key, "found" if found else "empty", found, None])
            memo[key] = len(calls) - 1
            if len(atoms) > budget:
                raise _too_large(budget, "after a lookup")
        return memo[key]

    def spread(values: Sequence) -> list:
        out = [()]
        for v in values:
            out = [p + (c,) for p in out for c in ((ALL,) if v is ALL else v)]
        return out

    for ci, clause in clauses:
        values = _values(clause, level)
        explicit_target = values[-1] is not ALL
        keep = m
        if not explicit_target:
            while keep > 0 and values[keep - 1] is ALL and names[keep - 1] in wild:
                keep -= 1
        stack = [((), ())]
        while stack:
            prefix, sources = stack.pop()
            i = len(prefix)
            if i >= keep:
                for rest in spread(values[i:]):
                    atoms.append(_Atom(prefix + rest, "resolved", None, ci, sources))
                continue
            v = values[i]
            if v is not ALL:
                for code in reversed(v):
                    stack.append((prefix + (code,), sources))
                continue
            k = ask(i, prefix)
            _, outcome, found, issue = calls[k]
            if outcome == "found":
                for code in reversed(found):
                    stack.append((prefix + (code,), sources + (k,)))
                continue
            state = "empty" if outcome == "empty" else "unresolved"
            if outcome == "failed":
                reason = E.Issue(code=E.failure_code("lookup_failed"), message=f"The codes of {names[i]} could not be listed.", retryable=True)
            else:
                reason = issue
            for rest in spread(values[i + 1:]):
                atoms.append(_Atom(prefix + (ALL,) + rest, state, reason, ci, sources + (k,)))
        if len(atoms) > budget:
            raise _too_large(budget, "while building paths")

    partitions = _merge(atoms, names, level.level.name, target, first_id, budget)
    served: dict = {}
    for p, sources in partitions:
        for k in sources:
            served.setdefault(k, []).append(p.id)
    lookups = tuple(
        LookupCall(level=key[0], path=key[1], outcome=outcome, found=found, partitions=tuple(sorted(served.get(k, ()))))
        for k, (key, outcome, found, _) in enumerate(calls)
    )
    return ScopeMerge(partitions=tuple(p for p, _ in partitions), lookups=lookups)


def _pattern_key(pattern: tuple) -> tuple:
    return tuple(code_sort_key(c) for c in pattern)


def _merge(atoms: list, names: tuple, level_name: str, target: int, first_id: int, budget: int) -> list:
    # Identical places asked twice are one atom.
    resolved: dict = {}
    others: dict = {}
    for a in atoms:
        table = resolved if a.state == "resolved" else others
        key = (a.pattern, a.state) if a.state != "resolved" else a.pattern
        if key in table:
            table[key].clauses |= a.clauses
            table[key].sources |= a.sources
        else:
            table[key] = a
    # A broader resolved atom absorbs a narrower one (prefix patterns nest or
    # are apart), and records it as an assertion.
    index = PatternIndex((a.pattern, a) for a in resolved.values())
    survivors = []
    for a in sorted(resolved.values(), key=lambda x: _pattern_key(x.pattern)):
        above = [b for _, b in index.supersets(a.pattern) if b is not a]
        if not above:
            survivors.append(a)
            continue
        top = min(above, key=lambda b: sum(v is not ALL for v in b.pattern))
        top.asserted.add(a.pattern)
        top.clauses |= a.clauses
        top.sources |= a.sources
    survivor_index = PatternIndex((a.pattern, a) for a in survivors)
    # Empty branches first (a lookup answered there), broader first.
    order = sorted(
        others.values(),
        key=lambda a: (a.state != "empty", sum(v is not ALL for v in a.pattern), _pattern_key(a.pattern)),
    )
    kept: list = []
    kept_index = PatternIndex()
    for d in order:
        holder = next((s for _, s in survivor_index.supersets(d.pattern)), None)
        if holder is None:
            holder = next((k for _, k in kept_index.supersets(d.pattern)), None)
        if holder is not None:
            holder.clauses |= d.clauses
            holder.sources |= d.sources
            if is_prefix_pattern(d.pattern) and d.pattern != holder.pattern:
                holder.asserted.add(d.pattern)
            continue
        for q, s in survivor_index.intersecting(d.pattern):
            w = pattern_intersection(d.pattern, q)
            d.excluding.add(w)
            s.clauses |= d.clauses
            if is_prefix_pattern(w) and w != s.pattern:
                s.asserted.add(w)
        for q, k in kept_index.intersecting(d.pattern):
            d.excluding.add(pattern_intersection(d.pattern, q))
        kept.append(d)
        kept_index.add(d.pattern, d)
    # Atoms with one path, state and reason are one partition.
    groups: dict = {}
    for a in survivors + kept:
        key = (a.pattern[:-1], a.state, None if a.reason is None else a.reason.code)
        groups.setdefault(key, []).append(a)
    drafts = []
    built = 0
    for (path_values, state, _), members in groups.items():
        codes = ALL if any(a.pattern[-1] is ALL for a in members) else tuple(sorted({a.pattern[-1] for a in members}))
        clauses = sorted(set().union(*(a.clauses for a in members)))
        asserted = set().union(*(a.asserted for a in members))
        excluding = set().union(*(a.excluding for a in members))
        sources = set().union(*(a.sources for a in members))
        built += 1 + len(asserted) + len(excluding)
        drafts.append(
            (
                Partition(
                    id=partition_id(0),
                    target=target,
                    clauses=tuple(clauses),
                    path=tuple(zip(names, path_values)),
                    codes=codes,
                    asserted=tuple(asserted),
                    excluding=tuple(excluding),
                    state=state,
                    reason=members[0].reason,
                ),
                tuple(sorted(sources)),
            )
        )
    if built > budget:
        raise _too_large(budget, "after merging")
    drafts.sort(key=lambda d: (d[0].sort_key(), (1, ()) if d[0].codes is ALL else (0, d[0].codes), d[0].state))
    out = []
    for n, (p, sources) in enumerate(drafts):
        out.append((replace(p, id=partition_id(first_id + n)), sources))
    return out
