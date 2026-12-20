"""What a query owes, computed from the query and the resolver's evidence.

One function, :func:`obligations`, says what a result owes: the intents
(:func:`~.plan.intents_for`), each target's root partitions (the shared
scope merge, :func:`~.scope_merge.merge_scope`, replayed with a lookup that
answers from the listings the resolver recorded), the patterns the clauses
name that must be confirmed, and whether boundaries are owed. Nothing else
defines what is owed: not a stored ledger, and not a saved result's own
account of itself.

:class:`Resolution` is that evidence: what the resolver saw of each target
(the parents its level lets stay a wildcard; whether its product's rows are
one per place; whether boundaries are available) and every listing it made
while resolving, with what came of it. A result keeps it, and an archive
saves it, so the computation can be repeated offline.

:func:`obligation_problems` compares a ledger with the computation: the
roots are exactly the computed roots; every pattern the clauses name is
held by a root; every split follows its rule on evidence matched to the
exact request that produced it; the leaves cover the roots exactly once;
every request was made for its target's product and level; and the
resolver's listings agree with the lookup records. :func:`column_problems`
says whether a set's columns are the ones its query asks for, in order,
with the roles their names imply.

Pure functions over contract values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from . import errors as E
from ._json import BAD, Reader
from .ids import ALL, is_code, is_level_name, partition_id
from .ledger_rules import (
    MAX_PROBLEMS,
    _View,
    bounded,
    check_conservation,
    hold_problems,
    pad,
    predicates,
    show_pattern,
)
from .plan import Partition, intents_for
from .query import Group, Query, planned_columns
from .records import LevelRecord
from .scope_merge import merge_scope

__all__ = [
    "LISTING_OUTCOMES",
    "ResolutionListing",
    "ObligationError",
    "Obligations",
    "Resolution",
    "column_problems",
    "obligation_problems",
    "obligations",
    "read_resolution",
]

#: What came of a listing: codes found, nothing found, a failure, or a
#: branch that cannot be listed.
LISTING_OUTCOMES = ("found", "empty", "failed", "unlistable")
#: The bound on what replaying the scope merge may build. A result's ledger
#: was built within its run's budget; a replay that would need more cannot
#: be what made it.
REPLAY_BUDGET = 1_000_000


class ObligationError(ValueError):
    """The evidence cannot give what the query owes: a listing the replay
    needs is not on record, a recorded listing was not needed, or the
    evidence does not fit the query."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _path(value: Any) -> tuple:
    value = tuple(tuple(p) for p in value)
    _require(all(len(p) == 2 and is_level_name(p[0]) and is_code(p[1]) for p in value),
             "ResolutionListing.path holds (level name, code) pairs")
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolutionListing:
    """One listing the resolver made: of ``level`` under ``path`` (explicit
    ``(name, code)`` pairs) for target ``target``; ``outcome`` is one of
    :data:`LISTING_OUTCOMES`; ``found`` the codes found; ``work`` the lookup
    work that made it (None for a branch that cannot be listed);
    ``reason`` the issue code of a branch that cannot be listed."""

    target: int
    level: str
    path: tuple = ()
    outcome: str = "found"
    found: tuple = ()
    work: Optional[str] = None
    reason: Optional[str] = None

    def __post_init__(self) -> None:
        _require(isinstance(self.target, int) and not isinstance(self.target, bool) and self.target >= 0,
                 "ResolutionListing.target is a non-negative int")
        _require(is_level_name(self.level), "ResolutionListing.level is a level name")
        object.__setattr__(self, "path", _path(self.path))
        _require(self.outcome in LISTING_OUTCOMES, f"ResolutionListing.outcome is one of {LISTING_OUTCOMES}")
        found = tuple(self.found)
        _require(all(is_code(c) for c in found) and len(set(found)) == len(found), "ResolutionListing.found holds codes, each once")
        _require(bool(found) == (self.outcome == "found"), "a listing has codes exactly when it found some")
        _require((self.work is None) == (self.outcome == "unlistable"), "a listing names its lookup unless it could not be made")
        _require((self.reason is None) == (self.outcome != "unlistable"), "only an unlistable branch has a reason")
        _require(self.reason is None or self.reason in E.ISSUE_CODES, "ResolutionListing.reason is an issue code")
        object.__setattr__(self, "found", tuple(sorted(found)))

    @property
    def key(self) -> tuple:
        return (self.target, self.level, self.path)

    def to_json(self) -> dict:
        out = {"target": self.target, "level": self.level, "path": [[n, c] for n, c in self.path],
               "outcome": self.outcome, "found": list(self.found), "work": self.work}
        if self.reason is not None:
            out["reason"] = self.reason
        return out


@dataclass(frozen=True, slots=True, kw_only=True)
class Resolution:
    """What the resolver resolved, kept so what is owed can be computed
    again: not a catalog snapshot, only what this query used.

    ``wildcards`` holds, per target, the parents its level lets stay a
    wildcard (the level record's ``wildcard``), or is None when the
    resolution never finished (cancelled, or stopped by an error, before
    the plan was fixed): such a result settles no geography, and a retry of
    it resolves afresh; ``listings`` then holds what was listed so far. ``unique_rows``: per target, whether its
    product's rows are one per place (aggregate data; microdata repeats
    rows). ``geometry``: per target, whether boundaries are available for
    it. ``listings``: every listing made while resolving, in order.
    ``members``: per target, the ordered members of the group it names (None
    for a target of variables); ``attributes``: per target, the attribute
    columns the expansion of its variables gave, in order;
    ``identifiers``: per target, the identifier columns (``NAME``,
    ``GEO_ID``) its product offered. Each per-target tuple is empty or has
    one entry per target."""

    wildcards: Optional[tuple] = None
    unique_rows: tuple = ()
    geometry: tuple = ()
    listings: tuple = ()
    members: tuple = ()
    attributes: tuple = ()
    identifiers: tuple = ()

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
        listings = tuple(self.listings)
        _require(all(isinstance(x, ResolutionListing) for x in listings), "Resolution.listings holds ResolutionListing")
        _require(len({x.key for x in listings}) == len(listings), "each listing is made once")
        object.__setattr__(self, "listings", listings)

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
            "listings": [x.to_json() for x in self.listings],
            "members": [None if m is None else list(m) for m in self.members],
            "attributes": [list(a) for a in self.attributes],
            "identifiers": [list(i) for i in self.identifiers],
        }


def _read_listing(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("target", "level", "path", "outcome", "found", "work"), ("reason",))
    if o is BAD:
        return BAD

    def pair(v: Any, p: tuple) -> Any:
        if not isinstance(v, list) or len(v) != 2:
            return r.fail(p, "A path entry is [level name, code].")
        return (r.text(v[0], p + (0,)), r.text(v[1], p + (1,)))

    return r.build(
        path,
        ResolutionListing,
        target=r.integer(o["target"], path + ("target",)),
        level=r.text(o["level"], path + ("level",)),
        path=r.array(o["path"], path + ("path",), pair),
        outcome=r.text(o["outcome"], path + ("outcome",)),
        found=r.array(o["found"], path + ("found",), r.text),
        work=r.text(o["work"], path + ("work",), nullable=True),
        reason=r.text(o.get("reason"), path + ("reason",), nullable=True),
    )


def read_resolution(r: Reader, value: Any, path: tuple) -> Any:
    """Read a :class:`Resolution` from parsed, untrusted JSON."""
    o = r.obj(value, path, ("wildcards", "unique_rows", "geometry", "listings", "members", "attributes", "identifiers"))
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
        listings=r.array(o["listings"], path + ("listings",), lambda v, p: _read_listing(r, v, p)),
        members=r.array(o["members"], path + ("members",), lambda v, p: None if v is None else names(v, p)),
        attributes=r.array(o["attributes"], path + ("attributes",), names),
        identifiers=r.array(o["identifiers"], path + ("identifiers",), names),
    )


# --------------------------------------------------------------------------
# The computation
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Obligations:
    """What a query owes (see the module docstring). ``roots`` are every
    target's root partitions, in ledger order; ``named`` holds, per target,
    the patterns its clauses name (each padded to the target's full
    width), which a root must hold; ``geometry`` whether each target owes
    boundaries; ``columns`` per target its columns in order, as
    ``(name, added_for)`` pairs (:func:`~.query.planned_columns` from the
    query and the members and attributes the resolver resolved), or None
    where the evidence does not say; ``finished`` whether the resolution
    finished (else nothing is computed beyond the intents, and nothing may
    be settled)."""

    query: Query
    resolution: Resolution
    intents: tuple
    roots: tuple
    named: tuple
    geometry: tuple
    finished: bool
    columns: tuple = ()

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


def obligations(query: Query, resolution: Resolution, *, budget: int = REPLAY_BUDGET) -> Obligations:
    """What ``query`` owes, given the resolver's ``resolution``.

    Raises :class:`ObligationError` when the evidence cannot give it: a
    target count that does not match, a listing the replay needs that is not
    on record (or one on record that it did not need), or more than
    ``budget`` partitions and assertions to build; and
    :class:`~.errors.ScopeError` when the query's scope does not fit its
    targets."""
    if not isinstance(query, Query) or not isinstance(resolution, Resolution):
        raise TypeError("obligations() takes a Query and a Resolution")
    intents = intents_for(query)
    n = len(query.targets)
    for name in ("unique_rows", "geometry"):
        if len(getattr(resolution, name)) not in (0, n):
            raise ObligationError(f"the resolution's {name} has {len(getattr(resolution, name))} entries for {n} targets")
    owed_geometry = tuple(i.geometry for i in intents)
    for name in ("members", "attributes", "identifiers"):
        if len(getattr(resolution, name)) not in (0, n):
            raise ObligationError(f"the resolution's {name} has {len(getattr(resolution, name))} entries for {n} targets")
    columns = tuple(_owed_columns(query, resolution, t) for t in range(n))
    if not resolution.finished:
        # Unfinished: nothing computed beyond the intents; nothing may be settled.
        return Obligations(query=query, resolution=resolution, intents=intents, roots=(), named=((),) * n,
                           geometry=owed_geometry, finished=False, columns=columns)
    if len(resolution.wildcards) != n:
        raise ObligationError(f"the resolution describes {len(resolution.wildcards)} targets; the query has {n}")
    by_key = {x.key: x for x in resolution.listings}
    used: set = set()
    roots: list = []
    named: list = []
    for intent in intents:
        t = intent.target
        record = level_record(query, resolution, t)
        width = len(record.level.requires) + 1

        def answer(level: str, path: tuple, t: int = t) -> Any:
            key = (t, level, tuple(path))
            listing = by_key.get(key)
            if listing is None:
                where = " ".join(f"{a}={b}" for a, b in path) or "the whole nation"
                raise ObligationError(f"target {t}: the resolution has no record of listing {level} under {where}")
            used.add(key)
            if listing.outcome == "found":
                return listing.found
            if listing.outcome == "empty":
                return ()
            if listing.outcome == "unlistable":
                return E.Issue(code=listing.reason, message="This branch cannot be listed; supply its codes in the scope.",
                               field="within")
            return None

        try:
            merged = merge_scope(record, [(ci, query.scope[ci]) for ci in intent.clauses], answer, budget=budget,
                                 target=t, first_id=len(roots) + 1)
        except E.PlanLimitError:
            raise ObligationError(f"target {t}: replaying the resolution would build more than {budget:,} partitions") from None
        roots.extend(merged.partitions)
        named.append(tuple(pad(x, width) for x in merged.named))
    unused = [x for x in resolution.listings if x.key not in used]
    if unused:
        x = unused[0]
        raise ObligationError(f"target {x.target}: the resolution records a listing of {x.level} that resolving the query does not make")
    return Obligations(query=query, resolution=resolution, intents=intents, roots=tuple(roots), named=tuple(named),
                       geometry=owed_geometry, finished=True, columns=columns)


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


def _root_key(p: Partition, finished: bool) -> tuple:
    reason = None if p.reason is None else p.reason.code
    return (p.id, p.target, tuple(p.clauses), tuple(p.path), p.codes, tuple(p.asserted), tuple(p.excluding), p.state, reason,
            p.split_from, p.found_by)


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
      computed roots, field for field (ids, clauses, path, codes,
      assertions, exclusions, state and reason);
    * every pattern the clauses name is held by a root, as its own pattern
      or an assertion;
    * the leaves cover the roots exactly once, every split follows its rule
      on evidence matched to the exact request that produced it, and every
      partition has one outcome (:func:`~.ledger_rules.check_conservation`
      with the roots as what was intended);
    * every request was made for the product of the target whose
      partitions it serves, and a data, confirmation or listing request for
      that target's level or one of its parents;
    * every listing the resolver recorded is the lookup on record that it
      names, made for exactly that level and path, with the same outcome.
    """
    query = owed.query
    items = list(ledger)
    partitions = [getattr(x, "partition", x) for x in items]
    work = tuple(work)
    out: list = []
    roots = [p for p in partitions if p.split_from is None]
    if not owed.finished:
        return tuple(bounded(_unfinished_problems(query, partitions, work) + _listing_problems(owed, work), MAX_PROBLEMS))
    want = {p.id: p for p in owed.roots}
    have = {p.id: p for p in roots}
    for pid in sorted(set(want) - set(have))[:20]:
        out.append(f"the query owes root {_describe(want[pid])}, which the ledger does not hold")
    for pid in sorted(set(have) - set(want))[:20]:
        out.append(f"the ledger holds root {_describe(have[pid])}, which the query does not owe")
    for pid in sorted(set(have) & set(want)):
        if _root_key(have[pid], owed.finished) != _root_key(want[pid], owed.finished):
            out.append(f"root {pid} is {_describe(have[pid])} with assertions {list(have[pid].asserted)} and exclusions "
                       f"{list(have[pid].excluding)}; the query owes {_describe(want[pid])} with assertions "
                       f"{list(want[pid].asserted)} and exclusions {list(want[pid].excluding)}")
            if len(out) > 40:
                break
    # The patterns the clauses name, held by the ledger's roots.
    for t, named in enumerate(owed.named):
        if not named:
            continue
        names = tuple(query.targets[t].level.requires)
        views = [_View(p, len(names) + 1) for p in roots if p.target == t]
        out.extend(f"target {t}: {m}" for m in hold_problems(named, views, lambda x, names=names: show_pattern(names, x)))
    # Splits, evidence, gaps and overlaps against the owed roots.
    intended = {t: [p for p in owed.roots if p.target == t] for t in range(len(query.targets))}
    out.extend(check_conservation(intended, items, work=work))
    out.extend(_request_problems(query, partitions, work))
    out.extend(_listing_problems(owed, work))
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
        if w.kind == "lookup":
            if level not in target.level.requires:
                out.append(f"work {w.id} lists {level}, which is not a parent of {target.level.name}")
        elif level != target.level.name:
            out.append(f"work {w.id} asks for {level}, not {target.level.name}")
    return out


_LISTING_STATES = {"found": ("answered",), "empty": ("empty",), "failed": ("failed", "cancelled", "not_attempted", "limit_exceeded")}


def _listing_problems(owed: Obligations, work: tuple) -> list:
    query = owed.query
    records = {r.work.id: r for r in work}
    out = []
    for x in owed.resolution.listings:
        if x.work is None:
            continue
        r = records.get(x.work)
        target = query.targets[x.target] if x.target < len(query.targets) else None
        if r is None or r.work.kind != "lookup" or target is None:
            out.append(f"the resolver's listing of {x.level} names {x.work}, which is not a lookup on record")
            continue
        request = r.work.request
        if (request is None or request.product != target.product or request.for_ != (x.level, ALL)
                or tuple(request.in_) != predicates(x.path)):
            out.append(f"the resolver's listing of {x.level} names {x.work}, which asked for something else")
        elif r.state not in _LISTING_STATES[x.outcome] or (x.outcome == "found" and tuple(r.found) != x.found):
            out.append(f"the resolver's listing of {x.level} by {x.work} came to {x.outcome}, but {x.work} ended {r.state}")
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
