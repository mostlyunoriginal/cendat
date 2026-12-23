"""The walk: what a scope owes, worked out in one pass over the geography.

*What is owed under a place is a function of the query and that place's
explicit address; discovery only settles whether the set of places is
exhaustive.*

:func:`walk` resolves the clauses of one target level of one product. It
starts at the empty prefix and goes down the level's parents, outermost
first. At an explicit prefix ``p`` (one code for each of the first ``k``
parents):

* the **active** clauses are those whose restrictions match ``p``, computed
  from the query and ``p`` alone;
* if a wildcard may stand for the rest (see below), one wildcard leaf is
  emitted and no leaf is made below ``p``;
* otherwise ``N`` is the set of codes the active clauses name at the next
  level and, when an active clause leaves that level open, ``L`` is the
  listing of that level under exactly ``p`` (asked once); the walk descends
  once into every code of ``N ∪ L``, with every clause that matches it,
  those that left the level open included;
* at the target level, the codes the active clauses name are united into
  one explicit leaf, or, when an active clause leaves the target open, one
  leaf asks for every code.

Only the clauses that apply to the target are given; a clause key naming a
level outside the target's hierarchy is ignored, and the level record's
``optional_with_wildcard_for`` is not read (only ``wildcard``).

**A wildcard stop.** The walk emits one leaf for ``p`` followed by
wildcards when (i) an active clause leaves every remaining level open and
(ii) the level record lets every remaining parent be a wildcard. That leaf
asks for everything under ``p``, whatever the other active clauses name
inside it, so its data cannot be lost to a listing that leaves a child out.

**Expectations.** An expectation is a named place owed a check of its own:
a full address (one code per parent, then the target's) that some clause
names at the target level, under a parent path the walk descends into. A
clause that leaves a level open applies in full, descending and owing
alike, to every child the walk descends into there: the children the
listing found and the children any active clause names. A named child has
an explicit address, and what is owed under it is a function of the query
and that address: whether the place exists is for the service to say
through the answers under it, not for a sibling's listing to decide. (A
child neither listed nor named is never visited, so nothing is owed under
it.) Each expectation belongs to exactly the one leaf that asks for it
(:attr:`Leaf.expect`): on an explicit leaf every code a clause names is
one; on a wildcard leaf it is listed so that a reply for more than that
place cannot settle it. Below a wildcard stop the levels an owing clause leaves
open are listed for expectations only: ``44/*/000100`` beside a clause
covering 44 lists the counties of 44, and each county found gives
``44/<county>/000100`` to the one leaf ``44/*/*``; no leaf is made under
them. A clause that names nothing at the target owes nothing there.

**Two records.** A :class:`Leaf` is one request's worth of the scope: the
target level, an explicit prefix, sorted codes or ``ALL``, its expectations,
and the clauses and listings it came from. A :class:`Discovery` is one
listing: the target level, the prefix, the level listed, the clauses that
need it, what it serves (:data:`DISCOVERY_SERVES`: ``children``, the walk
descends into what it finds and leaves depend on it; ``expectations``, it
lies below a wildcard leaf and only that leaf's expectations depend on it)
and its outcome (:data:`DISCOVERY_OUTCOMES`). No leaf carries exclusions,
and no two leaves can ask for the same place.

**A listing that failed** (or that the product cannot make) leaves a
discovery owed under its prefix, and the data incomplete. Serving
children, the children the clauses name there are still walked with every
clause that applies to them; serving expectations, the wildcard leaf is
still emitted and asks for everything, but the named places under the
unlisted parents cannot be enumerated. A listing that answered "none" is
``empty`` and settles that there are no others (and no expectations
there).

**Bounded before it is built.** ``budget`` bounds the leaves, the
discoveries and the expectations together (an explicit leaf counts each
of its codes). Each is counted before it is built and the walk raises
:class:`~.errors.PlanLimitError` (``plan.too_large``) as soon as the count
would pass the budget: a clause naming every level is counted before
anything is listed, a set of children before any is visited, a listing
before it is asked, and a named place below a wildcard before it is added.

**The lookup.** ``lookup(level name, path)``, the path being the explicit
``(name, code)`` pairs above that level, returns the codes found (possibly
none), ``None`` (the listing failed) or an :class:`~.errors.Issue` (the
product cannot list that level; the issue is the reason). It is called
at most once for a prefix,
and never once the budget has refused. The walk holds no state between
calls: a retry walks again with fresh listings.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from . import errors as E
from ._json import BAD, Reader, check_schema, load_document
from .ids import ALL, RUN_ID_RE, WORK_ID_RE, code_sort_key, is_code, is_level_name
from .query import Clause
from .records import LevelRecord

__all__ = [
    "DISCOVERY_OUTCOMES",
    "DISCOVERY_SERVES",
    "Discovery",
    "Leaf",
    "OWED_OUTCOMES",
    "ScopeWalk",
    "walk",
]

#: What came of a listing: not yet asked; answered with codes; answered
#: with none; failed; the product cannot list that level; contradicted by
#: data (a reply showed a child the listing left out: the listing is owed
#: again, and nothing is listed again within the run).
DISCOVERY_OUTCOMES = ("pending", "found", "empty", "failed", "unlistable", "conflict")
#: The outcomes that leave a discovery owed: the set of places under its
#: prefix is not known to be exhaustive.
OWED_OUTCOMES = ("pending", "failed", "unlistable", "conflict")
#: What depends on a listing: the leaves below it, or only the named places
#: to confirm on the wildcard leaf above it.
DISCOVERY_SERVES = ("children", "expectations")
#: The largest walk document :meth:`ScopeWalk.from_json` reads.
MAX_WALK_JSON_BYTES = 256 * 1024 * 1024


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _tuple(value: Any, what: str) -> tuple:
    if isinstance(value, list):
        value = tuple(value)
    _require(isinstance(value, tuple), what + " is a tuple")
    return value


def _codes_key(codes: Sequence) -> tuple:
    return tuple(code_sort_key(c) for c in codes)


def _names(value: Any, what: str) -> tuple:
    names = _tuple(value, what)
    _require(all(is_level_name(n) for n in names), what + " holds level names")
    _require(len(set(names)) == len(names), what + " names each level once")
    return names


def _prefix(value: Any, parents: tuple, what: str) -> tuple:
    prefix = _tuple(value, what)
    _require(all(is_code(c) for c in prefix), what + " holds codes")
    _require(len(prefix) <= len(parents), what + " is no longer than the parents")
    return prefix


def _indexes(value: Any, what: str) -> tuple:
    out = _tuple(value, what)
    _require(all(_is_int(i) and i >= 0 for i in out), what + " holds clause indexes")
    _require(len(out) > 0, what + " names at least one clause")
    return tuple(sorted(set(out)))


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Leaf:
    """One request's worth of a scope.

    ``level`` is the target level and ``parents`` its parents, outermost
    first; ``prefix`` holds one code for each of the first parents (all of
    them when ``codes`` is explicit). ``codes`` is a sorted tuple of codes,
    or ``ALL``: every code of the target under ``prefix`` with the
    remaining parents left wildcards. ``expect`` lists the places a clause
    names that lie in it (full addresses: one code per parent, then the
    target's), each to be confirmed whatever a reply for more than that
    place says. On an explicit leaf they are its codes. ``clauses`` are the indexes of the clauses whose places
    it holds, ``listings`` the levels listed under its prefix on the way to
    it, and ``target`` the query's target index.
    """

    level: str
    parents: tuple
    prefix: tuple
    codes: Any
    expect: tuple = ()
    clauses: tuple
    listings: tuple = ()
    target: int = 0

    def __post_init__(self) -> None:
        _require(is_level_name(self.level), "Leaf.level is a level name")
        parents = _names(self.parents, "Leaf.parents")
        _require(self.level not in parents, "Leaf.level is not one of its parents")
        prefix = _prefix(self.prefix, parents, "Leaf.prefix")
        codes = self.codes
        if codes is not ALL:
            codes = _tuple(codes, "Leaf.codes")
            _require(len(codes) > 0, "an explicit leaf names at least one code")
            _require(all(is_code(c) for c in codes), "Leaf.codes holds codes")
            codes = tuple(sorted(set(codes)))
            _require(len(prefix) == len(parents), "an explicit leaf has a full parent prefix")
        expect = tuple(tuple(_tuple(a, "a Leaf.expect entry")) for a in _tuple(self.expect, "Leaf.expect"))
        depth = len(parents) + 1
        for address in expect:
            _require(len(address) == depth and all(is_code(c) for c in address), "a Leaf.expect entry is a full address")
            _require(address[: len(prefix)] == prefix, "a Leaf.expect entry lies under the leaf's prefix")
            _require(codes is ALL or address[-1] in codes, "an explicit leaf expects only codes it asks for")
        expect = tuple(sorted(set(expect), key=_codes_key))
        listings = _tuple(self.listings, "Leaf.listings")
        _require(all(n in parents[: len(prefix)] for n in listings), "Leaf.listings names parents within the prefix")
        listings = tuple(n for n in parents if n in set(listings))
        _require(_is_int(self.target) and self.target >= 0, "Leaf.target is a non-negative int")
        object.__setattr__(self, "parents", parents)
        object.__setattr__(self, "prefix", prefix)
        object.__setattr__(self, "codes", codes)
        object.__setattr__(self, "expect", expect)
        object.__setattr__(self, "clauses", _indexes(self.clauses, "Leaf.clauses"))
        object.__setattr__(self, "listings", listings)

    @property
    def path(self) -> tuple:
        """The prefix as ``(name, code)`` pairs."""
        return tuple(zip(self.parents, self.prefix))

    def expectations(self) -> tuple:
        """The named places this leaf must confirm, as full addresses."""
        return self.expect

    def holds(self, address: Sequence) -> bool:
        """Whether the place at ``address`` (one code per parent, then the
        target's) is one this leaf asks for."""
        address = tuple(address)
        if len(address) != len(self.parents) + 1 or address[: len(self.prefix)] != self.prefix:
            return False
        return self.codes is ALL or address[-1] in self.codes

    def sort_key(self) -> tuple:
        return (self.target, _codes_key(self.prefix))

    def to_json(self) -> dict:
        return {
            "level": self.level,
            "parents": list(self.parents),
            "prefix": list(self.prefix),
            "codes": "*" if self.codes is ALL else list(self.codes),
            "expect": [list(a) for a in self.expect],
            "clauses": list(self.clauses),
            "listings": list(self.listings),
            "target": self.target,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class Discovery:
    """One listing: the codes of ``listed`` (the parent after the prefix)
    under ``prefix``, for target level ``level`` with parents ``parents``.

    ``clauses`` are the indexes of the clauses that left ``listed`` open
    there and so need the listing. ``serves`` says what depends on it
    (:data:`DISCOVERY_SERVES`): ``children``, the walk descends into what it
    finds and leaves are made below it; ``expectations``, it lies below a
    wildcard leaf and only the named places to confirm on that leaf come
    from it (no leaf is made under what it finds). ``outcome`` is one of
    :data:`DISCOVERY_OUTCOMES`; ``found`` holds the codes a ``found``
    listing answered (sorted), and a ``conflict`` keeps the codes its
    listing answered (none included); ``reason`` is the failure kind or
    issue code of an owed outcome other than ``pending``. A discovery whose
    outcome is one of :data:`OWED_OUTCOMES` is owed: the places under its
    prefix are not known to be all there are. ``work`` is the id of the
    lookup that decided it, or None when nothing was sent (``unlistable``,
    ``pending``) or the walk was made without an engine. ``evidence``, on a
    ``conflict`` only, records earlier proof of omitted children as
    (code, run id, kind), derived from the result. The reserved field
    ``history`` stays empty. On a failed retry ``backing`` identifies
    the earlier lookup whose codes in ``found`` justify carried pieces
    in a ledger replay. They never supply a request.
    """

    level: str
    parents: tuple
    prefix: tuple
    listed: str
    clauses: tuple
    outcome: str
    found: tuple = ()
    reason: Optional[str] = None
    serves: str = "children"
    target: int = 0
    work: Optional[str] = None
    evidence: tuple = ()
    history: tuple = ()
    backing: Optional[str] = None

    def __post_init__(self) -> None:
        _require(is_level_name(self.level), "Discovery.level is a level name")
        _require(self.serves in DISCOVERY_SERVES, "Discovery.serves is one of " + ", ".join(DISCOVERY_SERVES))
        parents = _names(self.parents, "Discovery.parents")
        _require(self.level not in parents, "Discovery.level is not one of its parents")
        prefix = _prefix(self.prefix, parents, "Discovery.prefix")
        _require(len(prefix) < len(parents), "a Discovery lists a parent: its prefix is shorter than the parents")
        _require(self.listed == parents[len(prefix)], "Discovery.listed is the parent after the prefix")
        _require(self.outcome in DISCOVERY_OUTCOMES, "Discovery.outcome is one of " + ", ".join(DISCOVERY_OUTCOMES))
        found = _tuple(self.found, "Discovery.found")
        _require(all(is_code(c) for c in found), "Discovery.found holds codes")
        found = tuple(sorted(set(found)))
        if self.backing is not None:
            _require(self.outcome == "failed" and found and isinstance(self.backing, str)
                     and WORK_ID_RE.fullmatch(self.backing) is not None, "a failed listing may retain a previous answer")
        elif self.outcome != "conflict":
            # A contradicted listing keeps what it answered, none included.
            _require((self.outcome == "found") == bool(found), "a found discovery holds codes, and only a found one")
        reason = self.reason
        if self.outcome in ("failed", "unlistable", "conflict"):
            _require(isinstance(reason, str) and (reason in E.FAILURE_KINDS or reason in E.ISSUE_CODES),
                     "an owed discovery's reason is a failure kind or an issue code")
        else:
            _require(reason is None, "only a failed, unlistable or contradicted discovery has a reason")
        _require(_is_int(self.target) and self.target >= 0, "Discovery.target is a non-negative int")
        _require(self.work is None or (isinstance(self.work, str) and WORK_ID_RE.fullmatch(self.work) is not None),
                 "Discovery.work is a work id or None")
        _require(self.work is None or self.outcome not in ("pending", "unlistable"),
                 "a listing that was not sent names no lookup")
        evidence = tuple(tuple(e) for e in _tuple(self.evidence, "Discovery.evidence"))
        history = tuple(tuple(e) for e in _tuple(self.history, "Discovery.history"))
        _require(not history, "listing history is held by the result")
        for entry in evidence:
            _require(3 <= len(entry) <= len(parents) - len(prefix) + 2
                     and all(is_code(code) for code in entry[:-2])
                     and isinstance(entry[-2], str) and RUN_ID_RE.fullmatch(entry[-2]) is not None
                     and entry[-1] in ("rows", "listing", "carried"),
                     "a listing's evidence gives an address, run id and kind")
        _require(not evidence or self.outcome == "conflict", "only a contradicted listing keeps evidence of it")
        _require(all(len(e) == 3 and e[0] not in found for e in evidence),
                 "the evidence of a contradiction names codes the listing left out")
        object.__setattr__(self, "evidence", tuple(sorted(set(evidence), key=lambda e: (code_sort_key(e[0]), e[1:]))))
        object.__setattr__(self, "history", tuple(sorted(set(history))))
        object.__setattr__(self, "parents", parents)
        object.__setattr__(self, "prefix", prefix)
        object.__setattr__(self, "clauses", _indexes(self.clauses, "Discovery.clauses"))
        object.__setattr__(self, "found", found)

    @property
    def owed(self) -> bool:
        """Whether the places under the prefix are not known to be all."""
        return self.outcome in OWED_OUTCOMES

    @property
    def path(self) -> tuple:
        """The prefix as ``(name, code)`` pairs."""
        return tuple(zip(self.parents, self.prefix))

    def under(self, address: Sequence) -> bool:
        """Whether ``address`` (a full address or a prefix) lies under this
        discovery's prefix at a code its listing did not find."""
        address = tuple(address)
        k = len(self.prefix)
        return len(address) > k and address[:k] == self.prefix and address[k] not in self.found

    def sort_key(self) -> tuple:
        return (self.target, _codes_key(self.prefix))

    def to_json(self) -> dict:
        out = {
            "level": self.level,
            "parents": list(self.parents),
            "prefix": list(self.prefix),
            "listed": self.listed,
            "clauses": list(self.clauses),
            "outcome": self.outcome,
            "found": list(self.found),
            "reason": self.reason,
            "serves": self.serves,
            "target": self.target,
            "work": self.work,
        }
        if self.evidence:
            out["evidence"] = [list(e) for e in self.evidence]
        if self.backing:
            out["backing"] = self.backing
        return out


@dataclass(frozen=True, slots=True, kw_only=True)
class ScopeWalk:
    """What :func:`walk` worked out for one target: its leaves and its
    discoveries, each sorted by prefix. Construction checks that every
    record belongs to the same target and level, that no two leaves can
    ask for the same place, and that no two discoveries list the same
    prefix."""

    level: str
    parents: tuple
    leaves: tuple = ()
    discoveries: tuple = ()
    target: int = 0

    def __post_init__(self) -> None:
        _require(is_level_name(self.level), "ScopeWalk.level is a level name")
        parents = _names(self.parents, "ScopeWalk.parents")
        leaves = _tuple(self.leaves, "ScopeWalk.leaves")
        _require(all(isinstance(x, Leaf) for x in leaves), "ScopeWalk.leaves holds Leaf")
        found = _tuple(self.discoveries, "ScopeWalk.discoveries")
        _require(all(isinstance(x, Discovery) for x in found), "ScopeWalk.discoveries holds Discovery")
        _require(_is_int(self.target) and self.target >= 0, "ScopeWalk.target is a non-negative int")
        for x in leaves + found:
            _require((x.level, x.parents, x.target) == (self.level, parents, self.target),
                     "every record of a walk has the walk's level, parents and target")
        prefixes = {x.prefix for x in leaves}
        _require(len(prefixes) == len(leaves), "two leaves of a walk have the same prefix")
        _require(not any(x.prefix[:k] in prefixes for x in leaves for k in range(len(x.prefix))),
                 "a leaf of a walk lies inside another")
        _require(len({x.prefix for x in found}) == len(found), "two discoveries of a walk list the same prefix")
        object.__setattr__(self, "parents", parents)
        object.__setattr__(self, "leaves", tuple(sorted(leaves, key=Leaf.sort_key)))
        object.__setattr__(self, "discoveries", tuple(sorted(found, key=Discovery.sort_key)))

    def owed(self) -> tuple:
        """The discoveries still owed (:data:`OWED_OUTCOMES`)."""
        return tuple(d for d in self.discoveries if d.owed)

    def expectations(self) -> tuple:
        """Every named place the walk owes a check of its own, as full
        addresses, sorted: each is an expectation of exactly one leaf."""
        return tuple(sorted((a for x in self.leaves for a in x.expectations()), key=_codes_key))

    def leaf_for(self, address: Sequence) -> Optional[Leaf]:
        """The leaf that asks for the place at ``address``, or None."""
        address = tuple(address)
        for k in range(min(len(address), len(self.parents)) + 1):
            for x in self._by_prefix().get(address[:k], ()):
                if x.holds(address):
                    return x
        return None

    def _by_prefix(self) -> dict:
        out: dict = {}
        for x in self.leaves:
            out.setdefault(x.prefix, []).append(x)
        return out

    def to_json(self) -> dict:
        return {
            "level": self.level,
            "parents": list(self.parents),
            "schema": 2,
            "leaves": [x.to_json() for x in self.leaves],
            "discoveries": [d.to_json() for d in self.discoveries],
            "target": self.target,
        }

    @classmethod
    def from_json(cls, data: Any) -> "ScopeWalk":
        """Read a walk from JSON text, bytes or a mapping (untrusted).
        Problems raise :class:`~.errors.QueryFileError`."""
        document = load_document(data, limit_bytes=MAX_WALK_JSON_BYTES, what="scope walk")
        if "schema" not in document or document.get("schema") == 1:
            raise E.QueryFileError(E.Issue(code=E.FILE_MALFORMED, field="file", path=("schema",),
                                          message="This earlier scope walk was written by a development version of "
                                                  "cendat. This version cannot read it. Run the query again."))
        check_schema(document, current=2, migrations={}, what="scope walk")
        r = Reader()
        return r.finish(read_scope_walk(r, {k: v for k, v in document.items() if k != "schema"}, ()))


# --------------------------------------------------------------------------
# Reading JSON
# --------------------------------------------------------------------------


def _read_codes(r: Reader, value: Any, path: tuple) -> Any:
    return r.array(value, path, r.text)


def read_leaf(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("level", "parents", "prefix", "codes", "expect", "clauses", "listings", "target"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Leaf,
        level=r.text(o["level"], path + ("level",)),
        parents=_read_codes(r, o["parents"], path + ("parents",)),
        prefix=_read_codes(r, o["prefix"], path + ("prefix",)),
        codes=r.codes_or_all(o["codes"], path + ("codes",)),
        expect=r.array(o["expect"], path + ("expect",), lambda v, p: _read_codes(r, v, p)),
        clauses=r.array(o["clauses"], path + ("clauses",), r.integer),
        listings=_read_codes(r, o["listings"], path + ("listings",)),
        target=r.integer(o["target"], path + ("target",)),
    )


def read_discovery(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("level", "parents", "prefix", "listed", "clauses", "outcome", "found", "reason", "serves", "target",
                            "work"), ("evidence", "backing"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Discovery,
        level=r.text(o["level"], path + ("level",)),
        parents=_read_codes(r, o["parents"], path + ("parents",)),
        prefix=_read_codes(r, o["prefix"], path + ("prefix",)),
        listed=r.text(o["listed"], path + ("listed",)),
        clauses=r.array(o["clauses"], path + ("clauses",), r.integer),
        outcome=r.text(o["outcome"], path + ("outcome",)),
        found=_read_codes(r, o["found"], path + ("found",)),
        reason=r.text(o["reason"], path + ("reason",), nullable=True),
        serves=r.text(o["serves"], path + ("serves",)),
        target=r.integer(o["target"], path + ("target",)),
        work=r.text(o["work"], path + ("work",), nullable=True),
        evidence=r.array(o.get("evidence", []), path + ("evidence",), lambda v, p: _read_codes(r, v, p)),
        backing=r.text(o.get("backing"), path + ("backing",), nullable=True),
    )


def read_scope_walk(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("level", "parents", "leaves", "discoveries", "target"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        ScopeWalk,
        level=r.text(o["level"], path + ("level",)),
        parents=_read_codes(r, o["parents"], path + ("parents",)),
        leaves=r.array(o["leaves"], path + ("leaves",), lambda v, p: read_leaf(r, v, p)),
        discoveries=r.array(o["discoveries"], path + ("discoveries",), lambda v, p: read_discovery(r, v, p)),
        target=r.integer(o["target"], path + ("target",)),
    )


# --------------------------------------------------------------------------
# The walk
# --------------------------------------------------------------------------


def _too_large(budget: int, what: str) -> E.PlanLimitError:
    return E.PlanLimitError(
        E.Issue(code=E.PLAN_TOO_LARGE, message=f"The query would need more than {budget:,} leaves, listings and named places ({what}).")
    )


def _rules(level: LevelRecord, clauses: Sequence) -> list:
    """Each distinct restriction, as one entry per position (the parents,
    then the target: ``ALL`` or a sorted tuple of codes), with the indexes
    of the clauses that have it, in a fixed order."""
    names = level.level.requires + (level.level.name,)
    merged: dict = {}
    for index, clause in clauses:
        where = clause.where_map
        values = tuple(where.get(n, ALL) for n in names)
        merged.setdefault(values, set()).add(index)
    key = lambda v: tuple((1, ()) if x is ALL else (0, _codes_key(x)) for x in v)  # noqa: E731
    return [(tuple(sorted(merged[v])), v) for v in sorted(merged, key=key)]


def _product_size(values: Sequence, cap: int) -> int:
    """The number of addresses ``values`` (each a tuple of codes) spread
    into, or ``cap + 1`` once it passes ``cap``."""
    n = 1
    for v in values:
        n *= len(v)
        if n > cap:
            return cap + 1
    return n


class _Walk:
    """One walk's state: the count against the budget and the records
    built so far."""

    def __init__(self, level: LevelRecord, rules: list, lookup: Callable, budget: int, target: int) -> None:
        self.parents = tuple(level.level.requires)
        self.name = level.level.name
        self.m = len(self.parents)
        wild = set(level.wildcard)
        #: may_stop[k]: every parent from position k on may be a wildcard
        self.may_stop = tuple(all(n in wild for n in self.parents[k:]) for k in range(self.m + 1))
        self.rules = rules
        self.lookup = lookup
        self.budget = budget
        self.target = target
        self.built = 0
        self.leaves: list = []
        self.discoveries: list = []

    def count(self, n: int, what: str) -> None:
        """Count ``n`` records about to be built; refuse past the budget."""
        if self.built + n > self.budget:
            raise _too_large(self.budget, what)
        self.built += n

    def can_stop(self, k: int, active: list) -> bool:
        """Whether one wildcard leaf may ask for everything below the
        prefix: every remaining parent may be a wildcard, and an active
        clause covers the whole remaining subtree."""
        return self.may_stop[k] and any(all(x is ALL for x in v[k:]) for _, v in active)

    def explicit_cost(self, active: list, k: int = 0, *, covered: bool = False) -> int:
        """Count the walk with each required listing returning no codes.
        Group identical child subtrees and stop at a covering wildcard
        unless some clause still owes a place. Every visited child then
        costs at least one record, even if it only needs a listing."""
        if k == self.m:
            return int(not covered) + len({c for _, v in active if v[k] is not ALL for c in v[k]})
        stop = not covered and self.can_stop(k, active)
        covered = covered or stop
        owing = [v for _, v in active if not covered or v[-1] is not ALL]
        if not owing:
            return int(stop)
        listing = any(v[k] is ALL for v in owing)
        total = int(stop) + int(listing)
        # With an open obligation any named child is visited. Otherwise
        # only codes from the owing clauses are relevant.
        wanted = None if listing else {c for v in owing for c in v[k]}
        named: dict = {}
        open_ = []
        for i, (_, v) in enumerate(active):
            if v[k] is ALL:
                open_.append(i)
            else:
                for code in v[k]:
                    if wanted is None or code in wanted:
                        named.setdefault(code, []).append(i)
        if total + len(named) > self.budget:
            return total + len(named)
        counts: dict = {}
        for indices in named.values():
            key = tuple(indices)
            counts[key] = counts.get(key, 0) + 1
        for indices, count in counts.items():
            below = [active[i] for i in indices] + [active[i] for i in open_]
            total += count * self.explicit_cost(below, k + 1, covered=covered)
            if total > self.budget:
                break
        return total

    def visit(self, prefix: tuple, active: list, listed: tuple) -> None:
        k = len(prefix)
        if k == self.m:
            self.target_leaf(prefix, active, listed)
            return
        if self.can_stop(k, active):
            self.wildcard_leaf(prefix, active, listed)
            return
        named: set = set()
        open_: list = []
        for indexes, v in active:
            if v[k] is ALL:
                open_.extend(indexes)
            else:
                named.update(v[k])
        found: tuple = ()
        if open_:
            found = self.ask(prefix, open_)
            listed = listed + (self.parents[k],)
        children = sorted(named.union(found))
        # Every child yields at least one record (a leaf, a listing, or a
        # child of its own): refuse before visiting any.
        if self.built + len(children) > self.budget:
            raise _too_large(self.budget, "counted before descending")
        for code in children:
            # A clause that left this level open applies in full to every
            # child the walk descends into, listed or named: what is owed
            # under an explicit address is the query's, whatever a listing
            # of its siblings said.
            below = [(i, v) for i, v in active if v[k] is ALL or code in v[k]]
            self.visit(prefix + (code,), below, listed)

    def ask(self, prefix: tuple, clauses: list, serves: str = "children") -> tuple:
        """List the next parent under ``prefix``: its codes, or none when
        the listing failed or cannot be made (the discovery stays owed)."""
        self.count(1, "before a listing")
        k = len(prefix)
        listed = self.parents[k]
        answer = self.lookup(listed, tuple(zip(self.parents[:k], prefix)))
        found: tuple = ()
        reason = None
        if isinstance(answer, E.Issue):
            outcome, reason = "unlistable", answer.code
        elif answer is None:
            outcome, reason = "failed", "lookup_failed"
        else:
            found = tuple(sorted(set(answer)))
            outcome = "found" if found else "empty"
        self.discoveries.append(Discovery(level=self.name, parents=self.parents, prefix=prefix, listed=listed,
                                          clauses=tuple(clauses), outcome=outcome, found=found, reason=reason,
                                          serves=serves, target=self.target))
        return found

    def target_leaf(self, prefix: tuple, active: list, listed: tuple) -> None:
        named: set = set()
        whole = False
        for _, v in active:
            if v[-1] is ALL:
                whole = True
            else:
                named.update(v[-1])
        self.count(1 + len(named), "at a leaf")
        indexes = tuple(i for idx, _ in active for i in idx)
        self.leaves.append(Leaf(level=self.name, parents=self.parents, prefix=prefix, codes=ALL if whole else tuple(named),
                                expect=tuple(prefix + (c,) for c in named), clauses=indexes, listings=listed, target=self.target))

    def wildcard_leaf(self, prefix: tuple, active: list, listed: tuple) -> None:
        k = len(prefix)
        self.count(1, "at a wildcard leaf")
        # The clauses that owe named places below: those that name the
        # target. Those that name nothing at the target are covered by the
        # wildcard and owe nothing of their own.
        owing = [(i, v) for i, v in active if v[-1] is not ALL]
        room = self.budget - self.built
        # A clause that names every level below names at least its product
        # of places: refuse before spreading any of them.
        if any(all(x is not ALL for x in v[k:]) and _product_size(v[k:], room) > room for _, v in owing):
            raise _too_large(self.budget, "named places below a wildcard")
        expect: set = set()
        if owing:
            self.expectations_below(prefix, owing, expect, [v for _, v in active])
        indexes = tuple(i for idx, _ in active for i in idx)
        self.leaves.append(Leaf(level=self.name, parents=self.parents, prefix=prefix, codes=ALL, expect=tuple(expect),
                                clauses=indexes, listings=listed, target=self.target))

    def expectations_below(self, prefix: tuple, owing: list, expect: set, active: list) -> None:
        """Gather into ``expect`` the places ``owing`` names below a wildcard
        leaf: a level a clause names is taken as named; a level it leaves
        open is listed (once for a prefix, the discovery serving
        expectations only), and applies to every child descended into there:
        those the listing found and those any clause still active there
        (``active``, restrictions only) names. Each place is counted before
        it is added."""
        j = len(prefix)
        if j == self.m:
            for _, v in owing:
                for code in v[-1]:
                    address = prefix + (code,)
                    if address not in expect:
                        self.count(1, "named places below a wildcard")
                        expect.add(address)
            return
        named: set = set()
        open_: list = []
        for indexes, v in owing:
            if v[j] is ALL:
                open_.extend(indexes)
            else:
                named.update(v[j])
        found: tuple = ()
        if open_:
            found = self.ask(prefix, open_, "expectations")
            # A clause left open here owes under every child some active
            # clause names, listed or not.
            named.update(c for v in active if v[j] is not ALL for c in v[j])
        children = sorted(named.union(found))
        # Every child owes at least one place or one listing.
        if self.built + len(children) > self.budget:
            raise _too_large(self.budget, "named places below a wildcard")
        for code in children:
            below = [(i, v) for i, v in owing if v[j] is ALL or code in v[j]]
            still = [v for v in active if v[j] is ALL or code in v[j]]
            self.expectations_below(prefix + (code,), below, expect, still)


def explicit_cost(level: LevelRecord, clauses: Sequence, budget: int) -> int:
    """A lower bound on the walk's cost before its first lookup.

    The clauses are the indexed pairs accepted by walk(). Stop counting
    once the result exceeds the remaining partition budget.
    """
    rules = _rules(level, clauses)
    if not rules:
        return 0
    return _Walk(level, rules, lambda *_: (), budget, 0).explicit_cost(rules)


def walk(level: LevelRecord, clauses: Sequence, lookup: Callable[[str, tuple], Any], *, budget: int,
         target: int = 0) -> ScopeWalk:
    """Walk the geography of one target level (see the module docstring).

    ``clauses`` holds ``(index, Clause)`` pairs for the clauses that apply
    to the target; the records name clauses by these indexes. ``lookup``
    answers a listing (see the module docstring). ``budget``
    bounds the leaves, discoveries and expectations built together;
    :class:`~.errors.PlanLimitError` (``plan.too_large``) is raised before
    building past it. ``target`` is the query's index of the target, kept
    on every record.
    """
    if not isinstance(level, LevelRecord):
        raise TypeError("level is a LevelRecord")
    pairs = [(i, c) for i, c in clauses]
    if not all(_is_int(i) and i >= 0 and isinstance(c, Clause) for i, c in pairs):
        raise TypeError("clauses are (index, Clause) pairs")
    if not _is_int(budget) or budget < 0:
        raise TypeError("budget is a non-negative int")
    if not _is_int(target) or target < 0:
        raise TypeError("target is a non-negative int")
    rules = _rules(level, pairs)
    state = _Walk(level, rules, lookup, budget, target)
    # A clause that names every level owes each place it names a check of
    # its own, whatever the listings say: count it before anything is asked.
    for _, v in rules:
        if all(x is not ALL for x in v) and _product_size(v, budget) > budget:
            raise _too_large(budget, "counted before any listing")
    if rules and state.explicit_cost(rules) > budget:
        raise _too_large(budget, "counted before any listing")
    if rules:
        state.visit((), list(rules), ())
    return ScopeWalk(level=state.name, parents=state.parents, leaves=tuple(state.leaves),
                     discoveries=tuple(state.discoveries), target=target)
