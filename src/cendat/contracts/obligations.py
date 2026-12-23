"""What a query owes, computed from the query and the resolver's evidence.

One function, :func:`obligations`, says what a result owes: the intents
(:func:`~.plan.intents_for`), each target's walk of its geography
(:func:`~.scope_walk.walk`, replayed with a lookup that answers from the
listings recorded as :class:`~.scope_walk.Discovery` records, which must
reproduce every recorded listing and use each), its root partitions (one
per leaf of the walk, :func:`leaf_partitions`), and whether boundaries are
owed. Nothing else defines what is owed: not a stored ledger, and not a
saved result's own account of itself.

:class:`Resolution` is the rest of that evidence: what the resolver saw of
each target (the parents its level lets stay a wildcard; whether its
product's rows are one per place; whether boundaries are available; the
members, attributes and identifiers resolved) and the version of the
resolver that made it. A result keeps it, and an archive saves it, so the
computation can be repeated offline.

:func:`obligation_problems` compares a ledger with the computation: the
roots are exactly the computed roots (ids aside); every split follows its
rule; the leaves cover the roots exactly once; every request was made for
its target's product and level; and every recorded listing names the
lookup on record that made it, with the same outcome.
:func:`column_problems` says whether a set's columns are the ones its query
asks for, in order, with the roles their names imply.

Pure functions over contract values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from . import errors as E
from ._json import BAD, Reader
from .ids import ALL, is_level_name, partition_id
from .ledger_rules import (
    MAX_PROBLEMS,
    bounded,
    check_conservation,
    predicates,
)
from .plan import Partition, intents_for
from .query import Group, Query, planned_columns
from .records import LevelRecord
from .scope_walk import Discovery, ScopeWalk, walk

__all__ = [
    "RESOLVER_VERSION",
    "ObligationError",
    "Obligations",
    "Resolution",
    "column_problems",
    "leaf_partitions",
    "obligation_problems",
    "obligations",
    "read_resolution",
]

#: The version of the rule that resolves a scope (the walk of the
#: geography, :mod:`.scope_walk`). Recorded on every result; a retry of a
#: result made under another version is refused.
RESOLVER_VERSION = 1
#: The bound on what replaying the walk may build. A result's ledger was
#: built within its run's budget; a replay that would need more cannot be
#: what made it.
REPLAY_BUDGET = 1_000_000


class ObligationError(ValueError):
    """The evidence cannot give what the query owes: a listing the replay
    needs is not on record, a recorded listing was not needed or does not
    agree with the replay, or the evidence does not fit the query."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True, slots=True, kw_only=True)
class Resolution:
    """What the resolver resolved, kept so what is owed can be computed
    again: not a catalog snapshot, only what this query used. The listings
    it made are the coverage's discoveries.

    ``wildcards`` holds, per target, the parents its level lets stay a
    wildcard (the level record's ``wildcard``), or is None when the
    resolution never finished (cancelled, or stopped by an error, before
    the plan was fixed): such a result settles no geography, and a retry of
    it resolves afresh. ``unique_rows``: per target, whether its product's
    rows are one per place (aggregate data; microdata repeats rows).
    ``geometry``: per target, whether boundaries are available for it.
    ``members``: per target, the ordered members of the group it names (None
    for a target of variables); ``attributes``: per target, the attribute
    columns the expansion of its variables gave, in order;
    ``identifiers``: per target, the identifier columns (``NAME``,
    ``GEO_ID``) its product offered. Each per-target tuple is empty or has
    one entry per target. ``resolver``: the :data:`RESOLVER_VERSION` that
    made it."""

    wildcards: Optional[tuple] = None
    unique_rows: tuple = ()
    geometry: tuple = ()
    members: tuple = ()
    attributes: tuple = ()
    identifiers: tuple = ()
    resolver: int = RESOLVER_VERSION

    def __post_init__(self) -> None:
        if self.wildcards is not None:
            wild = tuple(tuple(w) for w in self.wildcards)
            _require(all(is_level_name(n) for w in wild for n in w), "Resolution.wildcards holds level names")
            object.__setattr__(self, "wildcards", wild)
        for name in ("unique_rows", "geometry"):
            value = tuple(getattr(self, name))
            _require(all(isinstance(v, bool) for v in value), f"Resolution.{name} holds booleans")
            object.__setattr__(self, name, value)
        members = tuple(None if m is None else tuple(m) for m in self.members)
        _require(all(m is None or all(isinstance(n, str) and n for n in m) for m in members), "Resolution.members holds names or None")
        object.__setattr__(self, "members", members)
        for name in ("attributes", "identifiers"):
            value = tuple(tuple(v) for v in getattr(self, name))
            _require(all(isinstance(n, str) and n for v in value for n in v), f"Resolution.{name} holds names")
            object.__setattr__(self, name, value)
        _require(all(n in ("NAME", "GEO_ID") for v in self.identifiers for n in v), "Resolution.identifiers names NAME or GEO_ID")
        _require(isinstance(self.resolver, int) and not isinstance(self.resolver, bool) and self.resolver >= 1,
                 "Resolution.resolver is a positive int")

    @property
    def finished(self) -> bool:
        return self.wildcards is not None

    def unique(self, target: int) -> bool:
        return self.unique_rows[target] if target < len(self.unique_rows) else True

    def boundaries(self, target: int) -> bool:
        return self.geometry[target] if target < len(self.geometry) else True

    def to_json(self) -> dict:
        return {
            "wildcards": None if self.wildcards is None else [list(w) for w in self.wildcards],
            "unique_rows": list(self.unique_rows),
            "geometry": list(self.geometry),
            "members": [None if m is None else list(m) for m in self.members],
            "attributes": [list(a) for a in self.attributes],
            "identifiers": [list(i) for i in self.identifiers],
            "resolver": self.resolver,
        }


def read_resolution(r: Reader, value: Any, path: tuple) -> Any:
    """Read a :class:`Resolution` from parsed, untrusted JSON."""
    o = r.obj(value, path, ("wildcards", "unique_rows", "geometry", "members", "attributes", "identifiers", "resolver"))
    if o is BAD:
        return BAD
    wildcards = o["wildcards"]
    names = lambda v, p: r.array(v, p, r.text)  # noqa: E731
    return r.build(
        path,
        Resolution,
        wildcards=None if wildcards is None else r.array(wildcards, path + ("wildcards",),
                                                         lambda v, p: r.array(v, p, r.text)),
        unique_rows=r.array(o["unique_rows"], path + ("unique_rows",), r.boolean),
        geometry=r.array(o["geometry"], path + ("geometry",), r.boolean),
        members=r.array(o["members"], path + ("members",), lambda v, p: None if v is None else names(v, p)),
        attributes=r.array(o["attributes"], path + ("attributes",), names),
        identifiers=r.array(o["identifiers"], path + ("identifiers",), names),
        resolver=r.integer(o["resolver"], path + ("resolver",)),
    )


# --------------------------------------------------------------------------
# The computation
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Obligations:
    """What a query owes (see the module docstring). ``walks`` holds each
    target's :class:`~.scope_walk.ScopeWalk` (replayed); ``roots`` every
    target's root partitions, one per leaf, in ledger order
    (:func:`leaf_partitions`); ``discoveries`` the recorded listings the
    replay used; ``geometry`` whether each target owes boundaries;
    ``columns`` per target its columns in order, as ``(name, added_for)``
    pairs (:func:`~.query.planned_columns` from the query and the members
    and attributes the resolver resolved), or None where the evidence does
    not say; ``finished`` whether the resolution finished (else nothing is
    computed beyond the intents, and nothing may be settled)."""

    query: Query
    resolution: Resolution
    intents: tuple
    roots: tuple
    geometry: tuple
    finished: bool
    columns: tuple = ()
    walks: tuple = ()
    discoveries: tuple = ()

    def roots_of(self, target: int) -> tuple:
        return tuple(p for p in self.roots if p.target == target)


def level_record(query: Query, resolution: Resolution, target: int) -> LevelRecord:
    """Target ``target``'s level record as the resolver saw it."""
    t = query.targets[target]
    wildcard = resolution.wildcards[target]
    try:
        return LevelRecord(product=t.product, level=t.level, wildcard=wildcard)
    except ValueError as exc:
        raise ObligationError(f"target {target}: the resolver's wildcard parents do not fit its level ({exc})") from None


def leaf_path(leaf: Any) -> tuple:
    """A leaf's prefix as a partition's path: its explicit codes, then a
    wildcard for every remaining parent."""
    rest = len(leaf.parents) - len(leaf.prefix)
    return tuple(zip(leaf.parents, tuple(leaf.prefix) + (ALL,) * rest))


def leaf_partition(leaf: Any, pid: str) -> Partition:
    """The root partition of one leaf of a walk, with id ``pid``."""
    return Partition(id=pid, target=leaf.target, clauses=leaf.clauses, path=leaf_path(leaf), codes=leaf.codes,
                     expect=leaf.expect)


def leaf_partitions(walks: Sequence[ScopeWalk], first: int = 1) -> tuple:
    """The root partitions of the leaves of ``walks``, one each, in walk
    order (target, then prefix), numbered from ``first``."""
    leaves = [x for w in walks for x in w.leaves]
    return tuple(leaf_partition(x, partition_id(first + k)) for k, x in enumerate(leaves))


def root_key(p: Partition) -> tuple:
    """What identifies a root partition apart from its id."""
    reason = None if p.reason is None else p.reason.code
    return (p.target, tuple(p.clauses), tuple(p.path), p.codes, tuple(p.expect), p.state, reason, p.split_from)


def _answer(d: Optional[Discovery]) -> Any:
    if d.outcome in ("found", "conflict") or d.backing:
        return d.found
    if d.outcome == "empty":
        return ()
    if d.outcome == "unlistable":
        return E.Issue(code=d.reason, message="This branch cannot be listed; supply its codes in the scope.", field="within")
    return None


def agrees(recorded: Discovery, replayed: Discovery) -> bool:
    """Whether a recorded listing is the one the replay made: the same
    prefix, level listed, clauses, purpose and codes, and the same outcome
    (a ``conflict`` stands for the outcome its codes give; ``pending`` for a
    failure)."""
    same = (recorded.prefix, recorded.listed, recorded.clauses, recorded.serves, recorded.target, recorded.found) == (
        replayed.prefix, replayed.listed, replayed.clauses, replayed.serves, replayed.target, replayed.found)
    if not same or recorded.level != replayed.level or recorded.parents != replayed.parents:
        return False
    if recorded.backing:
        return recorded.outcome == "failed" and replayed.outcome == "found"
    if recorded.outcome == "conflict":
        return replayed.outcome in ("found", "empty")
    if recorded.outcome == "pending":
        return replayed.outcome == "failed"
    return recorded.outcome == replayed.outcome and recorded.reason == replayed.reason


def obligations(query: Query, resolution: Resolution, discoveries: Sequence[Discovery] = (), *,
                budget: int = REPLAY_BUDGET) -> Obligations:
    """What ``query`` owes, given the resolver's ``resolution`` and the
    listings recorded (``discoveries``).

    Raises :class:`ObligationError` when the evidence cannot give it: a
    target count that does not match, a listing the replay needs that is not
    on record, one on record that it did not need or that does not agree
    with the replay (:func:`agrees`), or more than ``budget`` records to
    build; and :class:`~.errors.ScopeError` when the query's scope does not
    fit its targets."""
    if not isinstance(query, Query) or not isinstance(resolution, Resolution):
        raise TypeError("obligations() takes a Query and a Resolution")
    discoveries = tuple(discoveries)
    if not all(isinstance(d, Discovery) for d in discoveries):
        raise TypeError("discoveries are Discovery records")
    intents = intents_for(query)
    n = len(query.targets)
    for name in ("unique_rows", "geometry", "members", "attributes", "identifiers"):
        if len(getattr(resolution, name)) not in (0, n):
            raise ObligationError(f"the resolution's {name} has {len(getattr(resolution, name))} entries for {n} targets")
    owed_geometry = tuple(i.geometry for i in intents)
    columns = tuple(_owed_columns(query, resolution, t) for t in range(n))
    if not resolution.finished:
        if discoveries:
            raise ObligationError("a resolution that did not finish records no listing")
        return Obligations(query=query, resolution=resolution, intents=intents, roots=(), geometry=owed_geometry,
                           finished=False, columns=columns)
    if len(resolution.wildcards) != n:
        raise ObligationError(f"the resolution describes {len(resolution.wildcards)} targets; the query has {n}")
    by_key: dict = {}
    for d in discoveries:
        key = (d.target, d.prefix)
        if key in by_key:
            raise ObligationError(f"target {d.target}: two listings of one prefix are recorded")
        by_key[key] = d
    used: set = set()
    walks: list = []
    for intent in intents:
        t = intent.target
        record = level_record(query, resolution, t)
        names = tuple(record.level.requires)

        def answer(level: str, path: tuple, t: int = t, names: tuple = names) -> Any:
            prefix = tuple(c for _, c in path)
            d = by_key.get((t, prefix))
            if d is None or d.listed != level:
                where = " ".join(f"{a}={b}" for a, b in path) or "the whole nation"
                raise ObligationError(f"target {t}: the resolution has no record of listing {level} under {where}")
            used.add((t, prefix))
            return _answer(d)

        try:
            w = walk(record, [(ci, query.scope[ci]) for ci in intent.clauses], answer, budget=budget, target=t)
        except E.PlanLimitError:
            raise ObligationError(f"target {t}: replaying the resolution would build more than {budget:,} records") from None
        for replayed in w.discoveries:
            recorded = by_key[(t, replayed.prefix)]
            if not agrees(recorded, replayed):
                raise ObligationError(f"target {t}: the recorded listing of {recorded.listed} under "
                                      f"{'/'.join(recorded.prefix) or 'the top'} is not the one resolving the query makes")
        walks.append(w)
    unused = [d for d in discoveries if (d.target, d.prefix) not in used]
    if unused:
        d = unused[0]
        raise ObligationError(f"target {d.target}: the resolution records a listing of {d.listed} that resolving the query does not make")
    return Obligations(query=query, resolution=resolution, intents=intents, roots=leaf_partitions(walks),
                       geometry=owed_geometry, finished=True, columns=columns, walks=tuple(walks), discoveries=discoveries)


def _owed_columns(query: Query, resolution: Resolution, target: int) -> Optional[tuple]:
    """Target ``target``'s columns in order, from the query and what the
    resolver resolved; None where the evidence does not hold its members
    and attributes."""
    if not resolution.members or not resolution.attributes:
        return None
    t = query.targets[target]
    members = resolution.members[target]
    if isinstance(t.measures, Group) != (members is not None):
        raise ObligationError(f"target {target}: the resolution's group members do not fit its measures")
    if resolution.identifiers:
        offered = set(resolution.identifiers[target])
        wanted = ({"NAME"} if query.options.names else set()) | ({"GEO_ID"} if query.options.geoids or query.options.geometry else set())
        if not isinstance(t.measures, Group) and not wanted <= offered:
            raise ObligationError(f"target {target}: the query asks for identifiers its product did not offer")
    return planned_columns(query, target, members=members, attributes=resolution.attributes[target])


# --------------------------------------------------------------------------
# A ledger against the computation
# --------------------------------------------------------------------------


def _describe(p: Partition) -> str:
    codes = "*" if p.codes is ALL else ",".join(p.codes)
    path = " ".join(f"{n}={'*' if c is ALL else c}" for n, c in p.path) or "(no path)"
    return f"{p.id} [{path} codes={codes} {p.state}]"


def obligation_problems(owed: Obligations, ledger: Iterable, work: Iterable = ()) -> tuple:
    """Every way ``ledger`` (partitions, or partition coverage records,
    split children included) and its ``work`` records differ from what
    ``owed`` says the query owes; empty when they agree. At most
    :data:`~.ledger_rules.MAX_PROBLEMS` messages.

    * the roots (partitions not split from another) are exactly the
      computed roots, field for field but their ids (clauses, path, codes,
      expected places, state and reason), each once;
    * the leaves cover the roots exactly once, every split follows its rule
      and every partition has one outcome
      (:func:`~.ledger_rules.check_conservation` with the roots as what was
      intended);
    * every request was made for the product of the target whose
      partitions it serves, and a data or confirmation request for that
      target's level; a lookup serves no partition;
    * every listing recorded names the lookup on record that made it, for
      exactly that level and path of its target's product, with the same
      outcome.
    """
    query = owed.query
    items = list(ledger)
    partitions = [getattr(x, "partition", x) for x in items]
    work = tuple(work)
    out: list = []
    roots = [p for p in partitions if p.split_from is None]
    if not owed.finished:
        return tuple(bounded(_unfinished_problems(query, partitions, work), MAX_PROBLEMS))
    want: dict = {}
    for p in owed.roots:
        want.setdefault(root_key(p), []).append(p)
    have: dict = {}
    for p in roots:
        have.setdefault(root_key(p), []).append(p)
    for key in [k for k in want if len(have.get(k, ())) < len(want[k])][:20]:
        out.append(f"the query owes root {_describe(want[key][0])} with expected places {[list(a) for a in want[key][0].expect][:3]}, "
                   "which the ledger does not hold")
    for key in [k for k in have if len(want.get(k, ())) < len(have[k])][:20]:
        out.append(f"the ledger holds root {_describe(have[key][-1])} with expected places "
                   f"{[list(a) for a in have[key][-1].expect][:3]}, which the query does not owe")
    intended: dict = {}
    for p in roots:
        if root_key(p) in want:
            intended.setdefault(p.target, []).append(p)
    out.extend(check_conservation(intended, items))
    out.extend(_request_problems(query, partitions, work))
    out.extend(_discovery_work_problems(owed, work))
    return tuple(bounded(out, MAX_PROBLEMS))


def _unfinished_problems(query: Query, partitions: Sequence[Partition], work: tuple) -> list:
    """A result whose resolution did not finish settles no geography: one
    unresolved partition per target that names it, none split, and no work
    but the lookups made so far."""
    out = []
    targets = [p.target for p in partitions]
    if sorted(targets) != list(range(len(query.targets))):
        out.append("a result that did not finish resolving holds one partition per target, and only those")
    for p in partitions:
        if p.split_from is not None or p.state != "unresolved":
            out.append(f"partition {p.id}: a result that did not finish resolving settles nothing")
    for r in work:
        if r.work.kind != "lookup":
            out.append(f"work {r.work.id} ({r.work.kind}): a result that did not finish resolving made only lookups")
    return out[:20]


def _request_problems(query: Query, partitions: Sequence[Partition], work: tuple) -> list:
    target_of = {p.id: p.target for p in partitions}
    out = []
    for r in work:
        w = r.work
        if w.kind == "lookup":
            continue  # checked against the listing that names it
        targets = {target_of.get(pid) for pid in w.partitions}
        if None in targets or len(targets) != 1:
            if None not in targets:
                out.append(f"work {w.id} serves partitions of more than one target")
            continue
        t = targets.pop()
        if not 0 <= t < len(query.targets):
            out.append(f"work {w.id} serves target {t}, which the query does not have")
            continue
        target = query.targets[t]
        request = w.request
        if request is None or request.endpoint != "data":
            continue
        if request.product != target.product:
            out.append(f"work {w.id} asks {request.product} for target {t}, whose product is {target.product}")
        level = request.for_[0] if request.for_ is not None else None
        if level != target.level.name:
            out.append(f"work {w.id} asks for {level}, not {target.level.name}")
    return out


_LISTING_STATES = {"found": ("answered",), "empty": ("empty",), "failed": ("failed", "cancelled", "not_attempted", "limit_exceeded"),
                   "conflict": ("answered", "empty")}


def _discovery_work_problems(owed: Obligations, work: tuple) -> list:
    """Each recorded listing against the lookup it names: one on record,
    for exactly its level and path, of its target's product, ending as its
    outcome says (a conflict's lookup answered or found nothing)."""
    query = owed.query
    records = {r.work.id: r for r in work}
    out = []
    for d in owed.discoveries:
        if d.outcome in ("unlistable", "pending"):
            continue
        if d.work is None:
            out.append(f"the listing of {d.listed} under {'/'.join(d.prefix) or 'the top'} names no lookup")
            continue
        r = records.get(d.work)
        target = query.targets[d.target] if d.target < len(query.targets) else None
        if r is None or r.work.kind != "lookup" or target is None:
            out.append(f"the listing of {d.listed} names {d.work}, which is not a lookup on record")
            continue
        request = r.work.request
        if d.backing:
            previous = records.get(d.backing)
            if (previous is None or previous.work.kind != "lookup" or previous.work.request != request
                    or previous.state != "answered" or previous.found != d.found or previous.run == r.run):
                out.append(f"the retained listing of {d.listed} has no matching earlier lookup")
        if (request is None or request.product != target.product or request.for_ != (d.listed, ALL)
                or tuple(request.in_) != predicates(d.path)):
            out.append(f"the listing of {d.listed} names {d.work}, which asked for something else")
        elif r.state not in _LISTING_STATES[d.outcome] or (d.outcome in ("found", "conflict") and tuple(r.found) != d.found):
            out.append(f"the listing of {d.listed} by {d.work} came to {d.outcome}, but {d.work} ended {r.state}")
    return out


# --------------------------------------------------------------------------
# Columns
# --------------------------------------------------------------------------

_ROLES = {"GEO_ID": "geoid", "NAME": "name"}


def column_problems(query: Query, target: int, columns: Optional[Sequence], owed: Optional[Sequence] = None) -> list:
    """Why a set's ``columns`` are not those target ``target`` of ``query``
    is asked for: the names in order (:func:`~.query.planned_columns`,
    given the set's own group members and attribute columns, which come
    from the catalog), each column numbered in order, the role its name
    implies (the level's geography, ``GEO_ID``, ``NAME``, else a measure),
    and ``GEO_ID`` marked as fetched for boundaries exactly when only they
    asked for it. ``owed``, when given, is the target's columns as the
    query's obligations computed them from the resolver's evidence
    (``(name, added_for)`` pairs); else the members and attributes are read
    from ``columns`` themselves. ``None`` (never learned) has no problem."""
    if columns is None:
        return []
    t = query.targets[target]
    names = [c.name for c in columns]
    if owed is not None:
        planned = tuple(owed)
    else:
        members = None
        if isinstance(t.measures, Group):
            geo = set(t.level.hierarchy) | {"GEO_ID"}
            members = [c.name for c in columns if c.name not in geo or (c.name == "GEO_ID" and c.added_for is None)]
        attributes = [c.name for c in columns if c.attribute_of is not None]
        try:
            planned = planned_columns(query, target, members=members, attributes=attributes)
        except ValueError as exc:  # pragma: no cover - members are always given for a group
            return [f"set {target}: its columns cannot be planned ({exc})"]
    out = []
    if names != [n for n, _ in planned]:
        out.append(f"set {target}: its columns {names[:8]} are not those its query asks for, in order "
                   f"({[n for n, _ in planned][:8]})")
        return out
    geography = set(t.level.hierarchy)
    for k, (c, (name, added_for)) in enumerate(zip(columns, planned)):
        role = "geography" if name in geography else _ROLES.get(name, "measure")
        if c.index != k:
            out.append(f"set {target}: column {name} is numbered {c.index}, not {k}")
        if c.role != role:
            out.append(f"set {target}: column {name} has the role {c.role!r}, not {role!r}")
        if c.added_for != added_for:
            out.append(f"set {target}: column {name} is marked as fetched for {c.added_for!r}, not {added_for!r}")
    return out
