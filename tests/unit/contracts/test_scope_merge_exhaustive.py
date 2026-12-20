"""The scope merge, checked exhaustively on a small world, by enumeration.

The world: two parent levels (``state``, ``county``) and a target level
(``tract``), three codes each (``01``, ``02``, ``03``): 27 places. A clause
names, at each position, one code (``01``), a list of two (``01``, ``02``)
or every code: 27 clauses. Each listing the merge asks for answers one of
five ways: every code, some codes (``01`` and ``03``), nothing, a failure,
or "cannot be listed". Two level records: no parent may stay a wildcard,
or the county may.

For every case, by brute-force enumeration of places (never the pattern
algebra):

* the roots partition the places the clauses name that the listings did
  not exclude (a listing excludes a place only where the clause leaves the
  position to every code; a code a clause names stays owed until a reply
  confirms it): each such place lies in exactly one root that is not
  empty; no place lies in two roots; a root holds no other place, except
  a place some clause names that a listing made for another clause
  excluded at a position where the root is a wildcard (the codes a
  listing did not find cannot be written as finite patterns; a reply, or
  refining the root, settles them);
* every pattern a clause names (its explicit codes spread, every code
  where it names none) is held by a root, as its own pattern or an
  assertion, or accounted for by a listing: spread over the codes a
  listing found, each piece held in turn; nothing to confirm where a
  listing found nothing;
* :func:`cendat.contracts.obligations` reproduces the same roots from the
  recorded listings.

**Bounded.** By default, deterministic: every scope of one clause, every
sixteenth scope of two clauses (of 351) and every 128th scope of three (of
2,925), each under every outcome of every listing it needs, for both level
records: 6,696 cases, a few seconds. With ``CENDAT_MERGE_EXHAUSTIVE=1``:
every scope of up to three clauses under every outcome of every listing
it needs, for both level records (434,662 cases, several minutes).
"""

from __future__ import annotations

import itertools
import os

import pytest

from cendat.contracts import (
    ALL,
    Clause,
    Issue,
    LevelRecord,
    LevelRef,
    Options,
    ProductRef,
    Query,
    Resolution,
    ResolutionListing,
    Target,
    Variables,
    merge_scope,
    obligations,
)

PRODUCT = ProductRef(dataset="acs/acs5", vintage=2023)
LEVEL = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
NAMES = ("state", "county", "tract")
CODES = ("01", "02", "03")
SOME = ("01", "03")
VALUES = (None, ("01",), ("01", "02"))  # every code, one code, a list of two
CLAUSES = [Clause(where={n: list(v) for n, v in zip(NAMES, vals) if v is not None} or ())
           for vals in itertools.product(VALUES, repeat=3)]
OUTCOMES = ("all", "some", "empty", "failed", "unlistable")
WILDCARDS = ((), ("county",))
EXHAUSTIVE = os.environ.get("CENDAT_MERGE_EXHAUSTIVE") == "1"
PLACES = list(itertools.product(CODES, repeat=3))


class _Need(Exception):
    """The merge asked for a listing this case has not given an outcome."""


def _answer(outcome):
    return {"all": CODES, "some": SOME, "empty": (), "failed": None,
            "unlistable": Issue(code="scope.parent_not_listable", message="cannot be listed")}[outcome]


def _merge(level, clauses, assign):
    def lookup(name, path):
        key = (name, tuple(path))
        if key not in assign:
            raise _Need(key)
        return _answer(assign[key])

    return merge_scope(level, clauses, lookup, budget=10_000)


def _cases(level, clauses, outcomes):
    """Every assignment of ``outcomes`` to the listings the merge asks for
    (depth first; a listing is only asked for if earlier answers lead to
    it), with the merge it gives."""
    stack = [{}]
    while stack:
        assign = stack.pop()
        try:
            yield assign, _merge(level, clauses, assign)
        except _Need as need:
            stack.extend({**assign, need.args[0]: o} for o in outcomes)


def _uniform(level, clauses):
    for outcome in OUTCOMES:
        assign: dict = {}
        while True:
            try:
                yield assign, _merge(level, clauses, assign)
                break
            except _Need as need:
                assign = {**assign, need.args[0]: outcome}


# -- the brute-force reference ------------------------------------------------


def _values(clause):
    w = clause.where_map
    return tuple(w.get(n, ALL) for n in NAMES)


def _listed_positions(values, wild):
    """The parent positions the API makes the resolver list for a clause
    (B2's table): a parent left every code is listed unless it may stay a
    wildcard with only wildcards below it and every target code."""
    keep = 2
    if values[-1] is ALL:
        while keep > 0 and values[keep - 1] is ALL and NAMES[keep - 1] in wild:
            keep -= 1
    return [i for i in range(keep) if values[i] is ALL]


def _found(outcome):
    return {"all": CODES, "some": SOME, "empty": ()}.get(outcome)


def _expected(clauses, wild, assign):
    """The places the clauses name that the listings did not exclude. A
    listing is evidence about the world whichever clause asked for it, at
    every position a clause leaves to every code: a place whose code there
    the listing did not find (or under which it found nothing) is not one
    that clause asks for. A code a clause names explicitly stays owed
    whatever a listing found (a reply confirms it, as B4a decides)."""
    out = set()
    for _, c in clauses:
        values = _values(c)
        for p in PLACES:
            if not all(v is ALL or x in v for v, x in zip(values, p)):
                continue
            excluded = False
            for i in range(2):
                if values[i] is not ALL:
                    continue
                found = _found(assign.get((NAMES[i], tuple(zip(NAMES[:i], p[:i])))))
                if found is not None and p[i] not in found:
                    excluded = True
            if not excluded:
                out.add(p)
    return out


def _matches(pattern, place):
    return all(v is ALL or v == x for v, x in zip(pattern, place))


def _bases(p):
    values = tuple(c for _, c in p.path) + (ALL,) * (2 - len(p.path))
    return [values + (ALL,)] if p.codes is ALL else [values + (c,) for c in p.codes]


def _in(p, place):
    return any(_matches(b, place) for b in _bases(p)) and not any(_matches(e, place) for e in p.excluding)


def _held_by_root(roots, n):
    for r in roots:
        if n in _bases(r) or n in r.asserted:
            return True
        if r.state == "empty" and any(_matches(b, x) for b in _bases(r) for x in PLACES if _matches(n, x)):
            return True
    return False


def _held(roots, n, listed, assign):
    if _held_by_root(roots, n):
        return True
    i = next((i for i in listed if n[i] is ALL and all(n[j] is not ALL for j in range(i))), None)
    if i is None:
        return False
    outcome = assign.get((NAMES[i], tuple(zip(NAMES[:i], n[:i]))))
    if outcome == "empty":
        return True  # nothing there: accounted for
    if outcome not in ("all", "some"):
        return False  # unknown: must be held as it is
    return all(_held(roots, n[:i] + (f,) + n[i + 1:], listed, assign) for f in _found(outcome))


def _named(clause):
    values = _values(clause)
    if all(v is ALL for v in values):
        return []
    return [tuple(x) for x in itertools.product(*[(ALL,) if v is ALL else v for v in values])]


def _key(p):
    return (p.id, p.target, p.clauses, p.path, p.codes, p.asserted, p.excluding, p.state,
            None if p.reason is None else p.reason.code)


def _check(wild, clauses, assign, merged):
    roots = merged.partitions
    where = f"wildcard {wild}, clauses {[dict(c.where_map) for _, c in clauses]}, listings {assign}"
    expected = _expected(clauses, wild, assign)
    for place in PLACES:
        holders = [r for r in roots if _in(r, place)]
        assert len(holders) <= 1, f"{where}: {place} is in {[r.id for r in holders]}"
        live = [r for r in holders if r.state != "empty"]
        if place in expected:
            assert live, f"{where}: {place} is named and not excluded, but no root that is not empty holds it"
        elif live:
            # A root may be coarser than the evidence only where it is a
            # wildcard at the position a listing (made for another clause)
            # excluded the place: the codes a listing did not find cannot be
            # written as finite patterns; a reply, or refining the root,
            # settles them. It must still be a place some clause names.
            r = live[0]
            named = any(all(v is ALL or x in v for v, x in zip(_values(c), place)) for _, c in clauses)
            wild_there = any(
                b[i] is ALL and _found(assign.get((NAMES[i], tuple(zip(NAMES[:i], place[:i]))))) is not None
                and place[i] not in _found(assign.get((NAMES[i], tuple(zip(NAMES[:i], place[:i])))))
                for b in _bases(r) if _matches(b, place) for i in range(2))
            assert named and wild_there, f"{where}: {place} is in {r.id}, but no clause names it or a listing excluded it"
    for _, c in clauses:
        listed = _listed_positions(_values(c), wild)
        for n in _named(c):
            assert _held(roots, n, listed, assign), f"{where}: {n} is named but neither held nor accounted for"
    query = Query(targets=(Target(product=PRODUCT, level=LEVEL, measures=Variables(names=("A",))),),
                  scope=tuple(c for _, c in clauses), options=Options())
    listings = tuple(
        ResolutionListing(target=0, level=call.level, path=call.path, outcome=call.outcome, found=call.found,
                          work=None if call.outcome == "unlistable" else f"w{k + 1:06d}",
                          reason="scope.parent_not_listable" if call.outcome == "unlistable" else None)
        for k, call in enumerate(merged.lookups)
    )
    owed = obligations(query, Resolution(wildcards=(wild,), listings=listings))
    assert [_key(p) for p in owed.roots] == [_key(p) for p in roots], where


def _scopes(size, stride):
    """Every scope of ``size`` clauses, or every ``stride``-th of them in
    their fixed order."""
    for k, combo in enumerate(itertools.combinations(range(len(CLAUSES)), size)):
        if k % stride == 0:
            yield [(i, CLAUSES[c]) for i, c in enumerate(combo)]


#: Scopes of each size checked by default: every scope of one clause,
#: every sixteenth scope of two and every 128th of three; all of them
#: with the switch.
STRIDE = {1: 1, 2: 1 if EXHAUSTIVE else 16, 3: 1 if EXHAUSTIVE else 128}


@pytest.mark.parametrize("size", [1, 2, 3])
@pytest.mark.parametrize("wild", WILDCARDS, ids=["no-wildcard", "county-wildcard"])
def test_scopes_under_every_listing_outcome(wild, size):
    level = LevelRecord(product=PRODUCT, level=LEVEL, wildcard=wild)
    n = 0
    for clauses in _scopes(size, STRIDE[size]):
        for assign, merged in _cases(level, clauses, OUTCOMES):
            _check(wild, clauses, assign, merged)
            n += 1
    if not EXHAUSTIVE:
        assert n == CASES[(wild, size)], n
    print(f"{wild} {size} clause(s): {n} cases")


#: The cases each default run checks (deterministic).
CASES = {((), 1): 591, ((), 2): 1_074, ((), 3): 2_043,
         (("county",), 1): 415, (("county",), 2): 882, (("county",), 3): 1_691}


#: The cases the complete enumeration found wrong once, each checked in
#: full by default: (wildcard parents, clauses, listings).
FOUND = [
    # A code named at the position a listing found empty stays owed.
    ((), [{}, {"state": ["01"]}], {("state", ()): "empty", ("county", (("state", "01"),)): "unlistable"}),
    # Named codes inside a branch found empty become branches of their own.
    ((), [{}, {"county": ["01", "02"]}, {"state": ["01", "02"], "tract": ["01", "02"]}],
     {("state", ()): "unlistable", ("county", (("state", "01"),)): "unlistable", ("county", (("state", "02"),)): "empty"}),
    # A part another branch has given up already is not carved again.
    ((), [{"county": ["01"]}, {"state": ["01"], "tract": ["01"]}, {"county": ["01", "02"], "state": ["01"], "tract": ["01", "02"]}],
     {("state", ()): "unlistable", ("county", (("state", "01"),)): "empty"}),
    # A new piece leaves to a resolved partition what that partition holds.
    ((), [{"tract": ["01"]}, {"state": ["01"]}, {"county": ["01"], "state": ["01"], "tract": ["01"]}],
     {("state", ()): "empty", ("county", (("state", "01"),)): "unlistable"}),
    # A branch held whole does not exclude what another branch gave up.
    (("county",), [{}, {"state": ["01"]}, {"state": ["01"], "tract": ["01"]}],
     {("state", ()): "unlistable", ("county", (("state", "01"),)): "unlistable"}),
    # Members of one partition: what one gave up and another keeps is kept.
    ((), [{"tract": ["01"]}, {"state": ["01"]}], {("state", ()): "empty", ("county", (("state", "01"),)): "unlistable"}),
    # A piece whose parents are all named needs no listing, only a reply.
    ((), [{"state": ["01"]}, {"county": ["01"], "tract": ["01"]}],
     {("state", ()): "failed", ("county", (("state", "01"),)): "empty"}),
]


@pytest.mark.parametrize("wild, wheres, listings", FOUND)
def test_the_cases_the_enumeration_found(wild, wheres, listings):
    level = LevelRecord(product=PRODUCT, level=LEVEL, wildcard=wild)
    clauses = [(i, Clause(where={n: v for n, v in w.items()} or ())) for i, w in enumerate(wheres)]
    merged = _merge(level, clauses, listings)
    assert {(name, path) for name, path in ((c.level, c.path) for c in merged.lookups)} == set(listings)
    _check(wild, clauses, listings, merged)


def test_a_piece_whose_parents_are_all_named_is_resolved():
    wild, wheres, listings = FOUND[-1]
    level = LevelRecord(product=PRODUCT, level=LEVEL, wildcard=wild)
    clauses = [(i, Clause(where=w)) for i, w in enumerate(wheres)]
    roots = _merge(level, clauses, listings).partitions
    assert any(p.state == "resolved" and p.path == (("state", "01"), ("county", "01")) and p.codes == ("01",) for p in roots)


def test_the_budget_counts_what_the_listings_and_the_merge_build():
    from cendat.contracts import PlanLimitError

    level = LevelRecord(product=PRODUCT, level=LEVEL, wildcard=())
    clauses = [(0, Clause(where={"tract": ["01"]})), (1, Clause(where={"state": ["01", "02"]}))]
    with pytest.raises(PlanLimitError):
        merge_scope(level, clauses, lambda name, path: CODES, budget=3)
    with pytest.raises(PlanLimitError):
        merge_scope(level, clauses, lambda name, path: CODES, budget=12)
