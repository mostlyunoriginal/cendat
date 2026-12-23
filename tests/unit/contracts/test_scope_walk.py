"""The walk of a scope: its records, the cases worked out by hand, the
wildcard stop, listings that fail, the budget, and what does not depend on
the order of the clauses.

Each hand-worked case writes out the leaves and the listings the walk must
build, as ``(prefix, codes, expectations, clauses, listings)`` and
``(level listed, prefix, clauses, outcome, found)``; the worlds and their
listings are those of the known cases of the engine's scope tests.
"""

from __future__ import annotations

import json
import random
import time
import tracemalloc

import pytest

import cendat.contracts as contracts
from cendat.contracts import ALL, Clause, Discovery, Issue, Leaf, LevelRef, PlanLimitError, QueryFileError, ScopeWalk, walk
from cendat.contracts import scope_walk as SW
from cendat.contracts.records import LevelRecord

from engine import scope_oracles as O
from engine import scope_worlds as W

from . import walk_support as S
from .contracts_helpers import ACS5

L3 = ("state", "county", "tract")
L4 = ("state", "county", "tract", "block group")


def leaves(w):
    return [(x.prefix, x.codes if x.codes is ALL else x.codes, x.expect, x.clauses, x.listings) for x in w.leaves]


def listings(w):
    return [(d.listed, d.prefix, d.clauses, d.outcome, d.found) for d in w.discoveries]


def serves(w):
    return [d.serves for d in w.discoveries]


def tracts(state, counties):
    return [(state, c, f"{(k + 1) * 100:06d}") for c, n in sorted(counties.items()) for k in range(n)]


# --------------------------------------------------------------------------
# The package exports the walk
# --------------------------------------------------------------------------


def test_the_package_exports_the_walk_and_its_records():
    for name in ("walk", "ScopeWalk", "Leaf", "Discovery", "DISCOVERY_OUTCOMES", "OWED_OUTCOMES", "DiscoveryRetry",
                 "discovery_failure", "DISCOVERY_FAILURE_KINDS"):
        assert name in contracts.__all__ and hasattr(contracts, name), name
    assert contracts.walk is SW.walk


# --------------------------------------------------------------------------
# The known cases, worked out by hand at the level of the walk
# --------------------------------------------------------------------------


def test_an_assertion_on_a_root_that_excludes_its_place():
    """Everything, one county, one tract anywhere; the state listing fails.
    State 44, which a clause names, is walked: all three counties are
    listed and asked for whole; "which other states" stays owed. Tract
    000100 is named by a clause that left the state open: under state 44,
    which a clause names, it is owed a check in every county, whatever the
    failed listing of states; under any other state it lies under the owed
    listing."""
    tree = O.Tree(L3, tracts("44", {"001": 3, "003": 4, "005": 2}))
    w, lookup = S.run_walk(tree, [{}, {"state": "44", "county": "001"}, {"tract": "000100"}],
                           faults={("state", ()): "fail"})
    assert leaves(w) == [
        (("44", "001"), ALL, (("44", "001", "000100"),), (0, 1, 2), ("state", "county")),
        (("44", "003"), ALL, (("44", "003", "000100"),), (0, 2), ("state", "county")),
        (("44", "005"), ALL, (("44", "005", "000100"),), (0, 2), ("state", "county")),
    ]
    assert listings(w) == [
        ("state", (), (0, 2), "failed", ()),
        ("county", ("44",), (0, 2), "found", ("001", "003", "005")),
    ]
    assert [d.listed for d in w.owed()] == ["state"]
    assert lookup.calls == [("state", ()), ("county", ("44",))]
    # with the listing healthy the tract is owed a check in every county
    healthy, _ = S.run_walk(tree, [{}, {"state": "44", "county": "001"}, {"tract": "000100"}])
    assert healthy.expectations() == (("44", "001", "000100"), ("44", "003", "000100"), ("44", "005", "000100"))


def test_three_clauses_over_four_levels_leave_no_hole():
    """Tract 000100 anywhere, block group 1 of state 44, all of county
    44/001; the listings of states and of tracts fail and the counties of
    44 answer "none". The named county 001 and the named tract 000100 are
    still walked with every clause, so block groups 1 and 2 of
    44/001/000100 are asked for whole, and block group 1 there (named under
    state 44 by a clause that left the county and tract open) is owed a
    check; the other tracts stay owed."""
    tree = O.Tree(L4, [("44", "001", t, b) for t in ("000100", "000200") for b in ("1", "2")])
    clauses = [{"tract": "000100"}, {"state": "44", "block group": "1"}, {"state": "44", "county": "001"}]
    w, _ = S.run_walk(tree, clauses, faults={("state", ()): "fail", ("county", ("44",)): "empty",
                                             ("tract", ("44", "001")): "fail"})
    assert leaves(w) == [(("44", "001", "000100"), ALL, (("44", "001", "000100", "1"),), (0, 1, 2), ("state", "county", "tract"))]
    assert listings(w) == [
        ("state", (), (0,), "failed", ()),
        ("county", ("44",), (0, 1), "empty", ()),
        ("tract", ("44", "001"), (1, 2), "failed", ()),
    ]


def test_a_named_county_is_an_expectation_of_the_wildcard_leaf_that_covers_it():
    """Everything, county 10/003, county 001 anywhere; the state may be a
    wildcard and a clause covers everything, so one leaf asks for every
    county of every state. County 10/003 is confirmed on its own, and so is
    county 001 of state 10, which a clause names; county 001 under any
    other state needs the states listed, for expectations only, and that
    listing fails: it stays owed (the data is incomplete), and the leaf
    still asks for everything."""
    tree = O.Tree(("state", "county"), [("10", "001"), ("10", "003")])
    w, _ = S.run_walk(tree, [{}, {"state": "10", "county": "003"}, {"county": "001"}], ("state",),
                      faults={("state", ()): "fail"})
    assert leaves(w) == [((), ALL, (("10", "001"), ("10", "003")), (0, 1, 2), ())]
    assert listings(w) == [("state", (), (2,), "failed", ())] and serves(w) == ["expectations"]
    assert [d.listed for d in w.owed()] == ["state"]
    assert {p for p in tree.places if w.leaf_for(p)} == set(tree.places)


def test_overlapping_clauses_after_empty_listings_and_a_failed_county_listing():
    """Tract 000100 block group 1 anywhere, county 44/001, state 44; states
    answer "none", the counties of 44 fail, the tracts of 44/001 answer
    "none". One leaf, for every block group of 44/001/000100, owing block
    group 1 there a check (each parent named by a clause); nothing
    overlaps."""
    tree = O.Tree(L4, [("44", "001", t, b) for t in ("000100", "000200") for b in ("1", "2")])
    clauses = [{"tract": "000100", "block group": "1"}, {"state": "44", "county": "001"}, {"state": "44"}]
    w, _ = S.run_walk(tree, clauses, faults={("state", ()): "empty", ("county", ("44",)): "fail",
                                             ("tract", ("44", "001")): "empty"})
    assert leaves(w) == [(("44", "001", "000100"), ALL, (("44", "001", "000100", "1"),), (0, 1, 2), ("state", "county", "tract"))]
    assert listings(w) == [
        ("state", (), (0,), "empty", ()),
        ("county", ("44",), (0, 2), "failed", ()),
        ("tract", ("44", "001"), (1, 2), "empty", ()),
    ]


def test_clauses_that_name_nothing_above_the_target_wait_for_the_state_listing():
    """Everything, tract 000100 anywhere, block group 1 anywhere; the state
    listing fails. No clause names a state, so nothing is asked for and the
    one listing stays owed: a retry walks again."""
    tree = O.Tree(L4, [("44", c, t, b) for c in ("001", "003") for t in ("000100", "000200") for b in ("1", "2")])
    w, lookup = S.run_walk(tree, [{}, {"tract": "000100"}, {"block group": "1"}], faults={("state", ()): "fail"})
    assert leaves(w) == []
    assert listings(w) == [("state", (), (0, 1, 2), "failed", ())]
    assert lookup.calls == [("state", ())]
    again, _ = S.run_walk(tree, [{}, {"tract": "000100"}, {"block group": "1"}])
    assert len(again.leaves) == 4 and not again.owed()


def test_disjoint_clauses_and_a_short_county_listing():
    """{state 10, tract 000100} and {state 10, county 003, tract 000200};
    the county listing leaves 003 out. County 003, which the second clause
    names, is walked with the first clause too: all four tracts are asked
    for, and tract 000100 of 10/003 is owed a check like the second
    clause's 000200 there: county 003 is named, whatever the listing
    said."""
    tree = O.Tree(L3, [("10", c, t) for c in ("001", "003", "005") for t in ("000100", "000200")])
    clauses = [{"state": "10", "tract": "000100"}, {"state": "10", "county": "003", "tract": "000200"}]
    w, _ = S.run_walk(tree, clauses, faults={("county", ("10",)): ("003",)})
    assert leaves(w) == [
        (("10", "001"), ("000100",), (("10", "001", "000100"),), (0,), ("county",)),
        (("10", "003"), ("000100", "000200"), (("10", "003", "000100"), ("10", "003", "000200")), (0, 1), ("county",)),
        (("10", "005"), ("000100",), (("10", "005", "000100"),), (0,), ("county",)),
    ]
    assert listings(w) == [("county", ("10",), (0,), "found", ("001", "005"))]
    held = {p for p in tree.places if w.leaf_for(p)}
    assert held == O.places_in_scope(tree, clauses) - {("10", "001", "000200"), ("10", "005", "000200")}
    assert ("10", "003", "000100") in held


def test_a_short_listing_that_leaves_out_a_county_a_clause_names():
    """{state 10, tract 000100} and {county 003}; the county listing of
    state 10 leaves out 003, its only county. 003 is walked because a clause
    names it, with both clauses: the one tract is asked for and owed a
    check."""
    tree = O.Tree(L3, [("10", "003", "000100")])
    w, _ = S.run_walk(tree, [{"state": "10", "tract": "000100"}, {"county": "003"}], faults={("county", ("10",)): ("003",)})
    assert leaves(w) == [(("10", "003"), ALL, (("10", "003", "000100"),), (0, 1), ("state", "county"))]
    assert listings(w) == [("state", (), (1,), "found", ("10",)), ("county", ("10",), (0,), "empty", ())]
    assert w.leaf_for(("10", "003", "000100")) is not None


def test_one_tract_everything_and_a_named_tract():
    """One tract; clauses {} and {tract 01}. The leaf that asks for every
    tract lists 01/01/01 as a place to confirm on its own, so an empty reply
    to the wildcard cannot settle it: under 01/01 where no parent may be a
    wildcard, and at the top where both may (the states and counties are
    then listed for that expectation only)."""
    tree = O.Tree(L3, [("01", "01", "01")])
    w, _ = S.run_walk(tree, [{}, {"tract": "01"}], ())
    assert leaves(w) == [(("01", "01"), ALL, (("01", "01", "01"),), (0, 1), ("state", "county"))]
    assert listings(w) == [("state", (), (0, 1), "found", ("01",)), ("county", ("01",), (0, 1), "found", ("01",))]
    assert serves(w) == ["children", "children"]
    w, _ = S.run_walk(tree, [{}, {"tract": "01"}], ("state", "county"))
    assert leaves(w) == [((), ALL, (("01", "01", "01"),), (0, 1), ())]
    assert listings(w) == [("state", (), (1,), "found", ("01",)), ("county", ("01",), (1,), "found", ("01",))]
    assert serves(w) == ["expectations", "expectations"]


# --------------------------------------------------------------------------
# Wildcards on the wire
# --------------------------------------------------------------------------

COUNTIES = O.Tree(L3, tracts("44", {"001": 2, "003": 1}))


def test_a_concrete_named_place_is_checked_against_a_wildcard_reply():
    """State 44, and 44/001/000100: the reply for 44/*/* shows the named
    tract, so the walk stops at 44 without listing the counties."""
    w, lookup = S.run_walk(COUNTIES, [{"state": "44"}, {"state": "44", "county": "001", "tract": "000100"}], ("county",))
    assert leaves(w) == [(("44",), ALL, (("44", "001", "000100"),), (0, 1), ())]
    assert listings(w) == [] and lookup.calls == []


def test_a_named_place_under_an_open_parent_lists_the_parent_for_expectations_only():
    """State 44, and tract 000100 under any county of 44: one leaf asks for
    44/*/*; the counties of 44 are listed for the second clause's sake only,
    and each county found gives one tract to confirm on that leaf."""
    w, lookup = S.run_walk(COUNTIES, [{"state": "44"}, {"state": "44", "tract": "000100"}], ("county",))
    assert leaves(w) == [(("44",), ALL, (("44", "001", "000100"), ("44", "003", "000100")), (0, 1), ())]
    assert listings(w) == [("county", ("44",), (1,), "found", ("001", "003"))] and serves(w) == ["expectations"]
    assert lookup.calls == [("county", (("44",)))]


def test_a_short_county_listing_cannot_lose_the_places_under_a_wildcard():
    """All of state 44 and tract 000100 anywhere in it, county wildcard
    allowed; the county listing leaves out 005. The one leaf 44/*/* still
    asks for county 005: the leaves hold exactly what the scope means. Only
    the expectation 44/005/000100 is missing, and nothing owed covers it: a
    reply showing county 005 contradicts the listing, which is the engine's
    to see."""
    tree = O.Tree(L3, tracts("44", {"001": 3, "003": 4, "005": 2}))
    clauses = [{"state": "44"}, {"state": "44", "tract": "000100"}]
    w, _ = S.run_walk(tree, clauses, ("county",), faults={("county", ("44",)): ("005",)})
    assert leaves(w) == [(("44",), ALL, (("44", "001", "000100"), ("44", "003", "000100")), (0, 1), ())]
    assert listings(w) == [("county", ("44",), (1,), "found", ("001", "003"))] and serves(w) == ["expectations"]
    assert {p for p in tree.places if w.leaf_for(p)} == O.places_in_scope(tree, clauses)
    assert not w.owed()


def test_a_failed_listing_for_expectations_is_owed_and_the_wildcard_leaf_stays():
    clauses = [{"state": "44"}, {"state": "44", "tract": "000100"}]
    w, _ = S.run_walk(COUNTIES, clauses, ("county",), faults={("county", ("44",)): "fail"})
    assert leaves(w) == [(("44",), ALL, (), (0, 1), ())]
    assert listings(w) == [("county", ("44",), (1,), "failed", ())] and serves(w) == ["expectations"]
    assert [d.reason for d in w.owed()] == ["lookup_failed"]
    assert {p for p in COUNTIES.places if w.leaf_for(p)} == O.places_in_scope(COUNTIES, clauses)
    none, _ = S.run_walk(COUNTIES, clauses, ("county",), faults={("county", ("44",)): "empty"})
    assert leaves(none) == [(("44",), ALL, (), (0, 1), ())] and not none.owed()


BLOCK_GROUPS = O.Tree(L4, [("44", "001", t, b) for t in ("000100", "000200") for b in ("1", "2")] + [("44", "003", "000100", "1")])


def test_two_open_levels_below_a_wildcard_are_listed_for_expectations():
    """State 44, and block group 1 under any county and tract of 44: one
    leaf 44/*/*/*; counties, then the tracts of each, are listed for the
    named block groups only."""
    w, _ = S.run_walk(BLOCK_GROUPS, [{"state": "44"}, {"state": "44", "block group": "1"}], ("county", "tract"))
    assert leaves(w) == [(("44",), ALL, (("44", "001", "000100", "1"), ("44", "001", "000200", "1"),
                                          ("44", "003", "000100", "1")), (0, 1), ())]
    assert listings(w) == [
        ("county", ("44",), (1,), "found", ("001", "003")),
        ("tract", ("44", "001"), (1,), "found", ("000100", "000200")),
        ("tract", ("44", "003"), (1,), "found", ("000100",)),
    ]
    assert serves(w) == ["expectations"] * 3


def test_a_clause_that_names_only_parents_is_covered_by_the_wildcard():
    """State 44, and every block group of tract 000100 under any county of
    44: nothing is named at the target, so nothing is listed or owed."""
    w, lookup = S.run_walk(BLOCK_GROUPS, [{"state": "44"}, {"state": "44", "tract": "000100"}], ("county", "tract"))
    assert leaves(w) == [(("44",), ALL, (), (0, 1), ())] and lookup.calls == []


def test_a_level_whose_wildcard_permissions_forbid_the_stop():
    """The first example on a level whose county may not be a wildcard: the
    counties are listed."""
    w, _ = S.run_walk(COUNTIES, [{"state": "44"}, {"state": "44", "county": "001", "tract": "000100"}], ())
    assert leaves(w) == [
        (("44", "001"), ALL, (("44", "001", "000100"),), (0, 1), ("county",)),
        (("44", "003"), ALL, (), (0,), ("county",)),
    ]
    assert listings(w) == [("county", ("44",), (0,), "found", ("001", "003"))]


def test_the_stop_needs_a_clause_that_covers_the_rest():
    """With every parent a wildcard but no clause open below the state, the
    walk does not stop: it asks for the named codes."""
    w, _ = S.run_walk(COUNTIES, [{"state": "44", "county": "001"}, {"state": "44", "tract": "000100"}], ("state", "county"))
    assert [x.prefix for x in w.leaves] == [("44", "001"), ("44", "003")]


def test_a_stop_at_the_top_asks_for_everything():
    w, lookup = S.run_walk(COUNTIES, [{}], ("state", "county"))
    assert leaves(w) == [((), ALL, (), (0,), ())] and lookup.calls == []


# --------------------------------------------------------------------------
# Listings that fail, cannot be made, or answer none
# --------------------------------------------------------------------------


def test_a_failed_listing_is_owed_and_the_named_state_proceeds():
    tree = O.Tree(L3, tracts("10", {"001": 1}) + tracts("12", {"001": 1}))
    w, _ = S.run_walk(tree, [{}, {"state": "10"}], ("county",), faults={("state", ()): "fail"})
    assert leaves(w) == [(("10",), ALL, (), (0, 1), ("state",))]
    assert listings(w) == [("state", (), (0,), "failed", ())]
    (d,) = w.owed()
    assert d.reason == "lookup_failed" and d.under(("12", "001", "000100"))
    assert w.leaf_for(("10", "001", "000100")) is not None and w.leaf_for(("12", "001", "000100")) is None


def test_a_listing_the_product_cannot_make_is_owed_as_unlistable():
    level = S.level_record(O.Tree(L3, [("10", "001", "000100")]))
    issue = Issue(code="scope.parent_not_listable", message="A parent of this branch cannot be listed.")
    w = walk(level, [(0, Clause(where={"state": "10"})), (1, Clause(where={"tract": "000100"}))],
             lambda name, path: issue if name == "county" else ("10",), budget=100)
    (d,) = w.owed()
    assert (d.listed, d.prefix, d.outcome, d.reason) == ("county", ("10",), "unlistable", "scope.parent_not_listable")
    assert leaves(w) == []


def test_a_listing_that_answered_none_settles_and_named_children_are_still_walked():
    tree = O.Tree(L3, [("10", "003", "000100")])
    w, _ = S.run_walk(tree, [{"state": "10"}, {"state": "10", "county": "003"}], faults={("county", ("10",)): "empty"})
    assert listings(w) == [("county", ("10",), (0,), "empty", ())]
    assert not w.owed()
    assert [x.prefix for x in w.leaves] == [("10", "003")]


# --------------------------------------------------------------------------
# The records
# --------------------------------------------------------------------------

PARENTS = ("state", "county")


def leaf(**kw):
    base = dict(level="tract", parents=PARENTS, prefix=("10", "001"), codes=("000100",), clauses=(0,))
    base.update(kw)
    return Leaf(**base)


def discovery(**kw):
    base = dict(level="tract", parents=PARENTS, prefix=("10",), listed="county", clauses=(0,), outcome="found", found=("001",))
    base.update(kw)
    return Discovery(**base)


@pytest.mark.parametrize("kw", [
    dict(prefix=("10",)),  # an explicit leaf without a full parent prefix
    dict(codes=()),
    dict(codes=("not a code!",)),
    dict(expect=(("10", "001"),)),  # not a full address
    dict(expect=(("10", "003", "000100"),)),  # outside the prefix
    dict(expect=(("10", "001", "000200"),)),  # not among the codes
    dict(clauses=()),
    dict(clauses=(-1,)),
    dict(listings=("tract",)),
    dict(level="state"),
    dict(prefix=("10", "001", "x")),
    dict(target=-1),
])
def test_a_leaf_that_breaks_its_rules_is_refused(kw):
    with pytest.raises(ValueError):
        leaf(**kw)


@pytest.mark.parametrize("kw", [
    dict(listed="state"),
    dict(prefix=("10", "001")),
    dict(outcome="maybe"),
    dict(outcome="empty"),  # found codes on an empty listing
    dict(outcome="failed", found=(), reason=None),
    dict(outcome="failed", found=(), reason="not a code of the library"),
    dict(outcome="pending", found=(), reason="lookup_failed"),
    dict(found=("x y z !",)),
    dict(clauses=()),
    dict(serves="leaves"),
])
def test_a_discovery_that_breaks_its_rules_is_refused(kw):
    with pytest.raises(ValueError):
        discovery(**kw)


def test_records_are_normalised_and_read_back():
    x = leaf(codes=("000200", "000100", "000100"), expect=[("10", "001", "000200"), ("10", "001", "000100")],
             clauses=[2, 0, 2], listings=("county", "state"))
    assert x.codes == ("000100", "000200") and x.clauses == (0, 2) and x.listings == ("state", "county")
    assert x.path == (("state", "10"), ("county", "001")) and x.holds(("10", "001", "000200")) and not x.holds(("10", "001"))
    assert x.expect == (("10", "001", "000100"), ("10", "001", "000200"))
    d = discovery(found=("003", "001"), clauses=(3, 1))
    assert d.found == ("001", "003") and d.clauses == (1, 3) and d.owed is False and d.path == (("state", "10"),)
    assert d.serves == "children" and discovery(serves="expectations").to_json()["serves"] == "expectations"
    wide = leaf(prefix=("10",), codes=ALL, expect=(("10", "003", "000100"),))
    w = ScopeWalk(level="tract", parents=PARENTS, leaves=(wide, leaf(prefix=("12", "001"))), discoveries=(d,))
    assert [x.prefix for x in w.leaves] == [("10",), ("12", "001")]
    text = json.dumps(w.to_json())
    assert ScopeWalk.from_json(text) == w and ScopeWalk.from_json(json.loads(text)) == w
    assert json.loads(text)["leaves"][0]["codes"] == "*"


def test_a_walk_refuses_overlapping_leaves_and_mixed_records():
    with pytest.raises(ValueError):
        ScopeWalk(level="tract", parents=PARENTS, leaves=(leaf(prefix=("10",), codes=ALL), leaf()))
    with pytest.raises(ValueError):
        ScopeWalk(level="tract", parents=PARENTS, leaves=(leaf(), leaf(codes=("000200",))))
    with pytest.raises(ValueError):
        ScopeWalk(level="tract", parents=PARENTS, leaves=(leaf(target=1),))
    with pytest.raises(ValueError):
        ScopeWalk(level="tract", parents=PARENTS, discoveries=(discovery(), discovery()))


def test_an_untrusted_walk_document_is_refused_with_a_file_error():
    good = ScopeWalk(level="tract", parents=PARENTS, leaves=(leaf(),)).to_json()
    for bad in ({**good, "extra": 1}, {**good, "leaves": [{**good["leaves"][0], "prefix": ["10"]}]},
                {**good, "leaves": "x"}, "[", {**good, "discoveries": [{"level": "tract"}]}, {**good, "discoveries": [1]},
                {**good, "leaves": [1]}):
        with pytest.raises(QueryFileError):
            ScopeWalk.from_json(bad)


def test_the_walk_checks_its_arguments():
    level = S.level_record(COUNTIES)
    with pytest.raises(TypeError):
        walk("tract", [], lambda *a: (), budget=1)
    with pytest.raises(TypeError):
        walk(level, [(-1, Clause())], lambda *a: (), budget=1)
    with pytest.raises(TypeError):
        walk(level, [(0, "everything")], lambda *a: (), budget=1)
    with pytest.raises(TypeError):
        walk(level, [(0, Clause())], lambda *a: (), budget=-1)
    with pytest.raises(TypeError):
        walk(level, [(0, Clause())], lambda *a: (), budget=1, target=True)
    assert walk(level, [], lambda *a: (), budget=0).leaves == ()


# --------------------------------------------------------------------------
# Leaves never overlap; the same answer whatever the order
# --------------------------------------------------------------------------

PROPERTY_WORLDS = 250


def test_no_place_is_asked_for_by_two_leaves():
    """Over generated worlds and every pattern of listings: every address
    (places and named places, existing or not) is held by at most one
    leaf."""
    for pattern in S.PATTERNS:
        for n in range(PROPERTY_WORLDS // 5):
            spec, faults = S.make(1, pattern, n)
            w, _ = S.run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
            addresses = set(spec.tree.places) | O.named_obligations(spec.tree, spec.clauses) | set(w.expectations())
            for a in addresses:
                n_held = sum(x.holds(a) for x in w.leaves)
                assert n_held <= 1, (a, S.describe(spec, faults))


def test_order_repetition_and_the_order_of_codes_change_nothing():
    for n in range(PROPERTY_WORLDS):
        spec, faults = S.make(2, "mixed", n)
        rng = random.Random(f"order:{n}")
        base, _ = S.run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
        other = list(spec.clauses) + [rng.choice(spec.clauses)]
        rng.shuffle(other)
        again, _ = S.run_walk(spec.tree, other, spec.wildcards, faults, reverse=True)
        assert S.canonical(again, other) == S.canonical(base, spec.clauses), S.describe(spec, faults)


def test_adding_a_clause_never_removes_a_place_or_an_expectation():
    for n in range(PROPERTY_WORLDS):
        spec, faults = S.make(3, "failed", n)
        rng = random.Random(f"more:{n}")
        more = list(spec.clauses) + [W.gen_clause(rng, spec.tree.levels)]
        a, _ = S.run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
        b, _ = S.run_walk(spec.tree, more, spec.wildcards, faults)
        lost = [p for p in spec.tree.places if a.leaf_for(p) and not b.leaf_for(p)]
        assert not lost, (lost, S.describe(spec, faults))
        assert set(a.expectations()) <= set(b.expectations()), S.describe(spec, faults)


def test_the_walk_is_deterministic_and_keeps_no_state():
    for n in range(50):
        spec, faults = S.make(4, "mixed", n)
        first, l1 = S.run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
        second, l2 = S.run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
        assert first == second and first.to_json() == second.to_json() and l1.calls == l2.calls
        healthy, _ = S.run_walk(spec.tree, spec.clauses, spec.wildcards)
        fresh, _ = S.run_walk(spec.tree, spec.clauses, spec.wildcards)
        assert healthy == fresh and not healthy.owed()


# --------------------------------------------------------------------------
# Bounded before it is built
# --------------------------------------------------------------------------

THOUSAND = tuple(f"{k:04d}" for k in range(1000))
LEVEL = LevelRecord(product=ACS5, level=LevelRef(name="tract", requires=PARENTS), wildcard=PARENTS)
NO_WILDCARDS = LevelRecord(product=ACS5, level=LevelRef(name="tract", requires=PARENTS))


class Counted:
    """Counts the calls of a lookup and the records the walk builds."""

    def __init__(self, monkeypatch, answer=THOUSAND):
        self.calls: list = []
        self.built = 0
        self.answer = answer
        for name in ("Leaf", "Discovery"):
            real = getattr(SW, name)

            def counting(*args, _real=real, **kw):
                self.built += 1
                return _real(*args, **kw)

            monkeypatch.setattr(SW, name, counting)

    #: More listings than any correct walk of these scopes makes: a walk
    #: that keeps going fails here instead of running without bound.
    LIMIT = 50

    def __call__(self, level, path):
        self.calls.append((level, path))
        assert len(self.calls) <= self.LIMIT, "the walk kept listing past any bound"
        return self.answer


def refused(level, clauses, lookup, budget):
    tracemalloc.start()
    t = time.perf_counter()
    try:
        with pytest.raises(PlanLimitError) as info:
            walk(level, list(enumerate(clauses)), lookup, budget=budget)
        seconds = time.perf_counter() - t
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert info.value.issues[0].code == "plan.too_large"
    return seconds, peak


MILLION_SCOPES = {
    # every level named: refused before anything is listed
    "named": (NO_WILDCARDS, [Clause(where={"state": THOUSAND, "county": THOUSAND, "tract": "000100"})]),
    # a million named places below one wildcard
    "below a wildcard": (LEVEL, [Clause(), Clause(where={"state": THOUSAND, "county": THOUSAND, "tract": "000100"})]),
    # a million leaves of named parents
    "leaves": (NO_WILDCARDS, [Clause(where={"state": THOUSAND, "county": THOUSAND})]),
    # a thousand states, each listed for a thousand counties
    "listed": (NO_WILDCARDS, [Clause(where={"state": THOUSAND, "tract": "000100"})]),
    # a million named places below a wildcard under each listed state
    "below a wildcard under a listed state": (
        LevelRecord(product=ACS5, level=LevelRef(name="tract", requires=PARENTS), wildcard=("county",)),
        [Clause(), Clause(where={"county": THOUSAND, "tract": THOUSAND})],
    ),
    # a tract named under every county of every state, both listed for
    # expectations only below one wildcard: a million named places
    "expectations through listings": (LEVEL, [Clause(), Clause(where={"tract": "000100"})]),
}


def test_named_places_below_a_wildcard_are_counted_together(monkeypatch):
    """Two clauses each name fewer places below one wildcard than the
    budget allows, together more: refused while they are gathered."""
    level = LevelRecord(product=ACS5, level=LevelRef(name="tract", requires=PARENTS), wildcard=("county",))
    halves = (THOUSAND[:500], THOUSAND[500:])
    clauses = [Clause(where={"state": "10"})] + [Clause(where={"state": "10", "county": h, "tract": THOUSAND[:10]}) for h in halves]
    lookup = Counted(monkeypatch)
    seconds, peak = refused(level, clauses, lookup, 6_000)
    assert lookup.calls == [] and lookup.built == 0 and peak < 16 * 1024 * 1024
    monkeypatch.undo()
    w = walk(level, list(enumerate(clauses)), lookup, budget=10_001)
    assert len(w.leaves) == 1 and len(w.expectations()) == 10_000


@pytest.mark.parametrize("name", sorted(MILLION_SCOPES))
def test_a_scope_of_a_million_places_is_refused_after_bounded_work(name, monkeypatch):
    level, clauses = MILLION_SCOPES[name]
    budget = 10_000
    lookup = Counted(monkeypatch)
    seconds, peak = refused(level, clauses, lookup, budget)
    assert len(lookup.calls) == len(set(lookup.calls)) <= Counted.LIMIT
    assert lookup.built <= budget
    assert peak < 16 * 1024 * 1024, peak
    assert seconds < 30


def test_the_budget_refuses_a_listing_before_it_is_asked(monkeypatch):
    clauses = [Clause()]
    lookup = Counted(monkeypatch, answer=("01", "02", "03"))
    refused(NO_WILDCARDS, clauses, lookup, 0)
    assert lookup.calls == [] and lookup.built == 0
    lookup = Counted(monkeypatch, answer=("01", "02", "03"))
    refused(NO_WILDCARDS, clauses, lookup, 2)  # one listing, then three states that do not fit
    assert lookup.calls == [("state", ())] and lookup.built == 1


def test_the_budget_counts_leaves_listings_and_expectations_together():
    tree = O.Tree(L3, tracts("44", {"001": 2, "003": 1}))
    clauses = [{"state": "44"}, {"state": "44", "tract": "000100"}]
    w, _ = S.run_walk(tree, clauses)
    total = len(w.leaves) + len(w.discoveries) + sum(len(x.expect) if x.codes is ALL else len(x.codes) for x in w.leaves)
    assert S.run_walk(tree, clauses, budget=total)[0] == w
    with pytest.raises(PlanLimitError):
        S.run_walk(tree, clauses, budget=total - 1)


def test_a_listing_is_asked_once_for_a_prefix():
    for n in range(100):
        spec, faults = S.make(5, "mixed", n)
        _, lookup = S.run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
        assert len(lookup.calls) == len(set(lookup.calls))


def test_a_contradicted_listing_reads_back_with_its_evidence():
    d = Discovery(level="county", parents=("state",), prefix=(), listed="state", clauses=(0,), outcome="conflict",
                  found=("10",), reason="listing_conflict", work="w000001", evidence=(("44", "r-0000000000000001", "rows"),))
    w = ScopeWalk(level="county", parents=("state",), discoveries=(d,))
    assert w.to_json()["discoveries"][0]["evidence"] == [["44", "r-0000000000000001", "rows"]]
    assert ScopeWalk.from_json(w.to_json()) == w


# --------------------------------------------------------------------------
# A named state with nothing under it, which the state listing leaves out
# --------------------------------------------------------------------------

#: State 02 exists and holds nothing; nothing else exists.
ONLY_02 = O.Tree(L3, [], extra=[("02",)])
NAMED_02 = [{"state": "02"}, {"county": "09", "tract": "09"}]
STATES_SHORT = {("state", ()): ("02",)}


@pytest.mark.parametrize("short", [False, True], ids=["truthful", "short"])
@pytest.mark.parametrize("wildcards", [(), ("state", "county")], ids=["listed", "wildcards"])
@pytest.mark.parametrize("cover", [False, True], ids=["two clauses", "and everything"])
def test_a_named_state_a_listing_leaves_out_still_owes_its_named_place(cover, wildcards, short):
    """{state 02} and {county 09, tract 09}, with and without a clause for
    everything; state 02 exists with nothing under it. Whether or not the
    state listing shows 02, the walk owes (02, 09, 09) a check: under a
    named state, a clause that left the state open applies in full.
    Adding a covering clause never erases evidence owed: with every parent
    a wildcard it is one leaf for everything, expecting that place."""
    clauses = NAMED_02 + ([{}] if cover else [])
    w, _ = S.run_walk(ONLY_02, clauses, wildcards, STATES_SHORT if short else None)
    states = ("state", (), (1, 2) if cover and not wildcards else (1,), "empty" if short else "found", () if short else ("02",))
    all_ = (0, 1, 2) if cover else (0, 1)
    if cover and wildcards:
        assert leaves(w) == [((), ALL, (("02", "09", "09"),), all_, ())]
        assert listings(w) == [states] and serves(w) == ["expectations"]
    elif wildcards:
        assert leaves(w) == [(("02",), ALL, (("02", "09", "09"),), all_, ("state",))]
        assert listings(w) == [states] and serves(w) == ["children"]
    else:
        assert leaves(w) == [(("02", "09"), ALL, (("02", "09", "09"),), all_, ("state", "county"))]
        counties = ("county", ("02",), (0, 2) if cover else (0,), "empty", ())
        assert listings(w) == [states, counties] and serves(w) == ["children", "children"]
    assert w.expectations() == (("02", "09", "09"),)
    assert S.check_world(ONLY_02, clauses, wildcards, STATES_SHORT if short else None) == []
