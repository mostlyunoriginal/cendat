"""The known cases of a scope resolved wrongly, permanent and named.

Each test builds its case as small as it could be made, runs today's
engine over it (first run with the faults, then healthy retries, and a
fresh healthy run on another engine) and asserts through the independent
oracles of :mod:`.scope_oracles` (the places the scope means; the named
codes it obliges the client to confirm), by :func:`.scope_drive.convergence`:
the first run is a correct answer or a correct incomplete one, the first
healthy retry is complete and equal to the fresh run, and a second retry
sends nothing.

Each case that today's engine gets wrong is a strict expected failure
whose reason names the defect: when the rebuilt resolver fixes it, the test
passes, the strict marker fails the suite, and the marker comes off. The
join left empty is also pinned, by generated case numbers, in
test_acceptance_generated.py; here it is stated as its right outcome.
"""

from __future__ import annotations

import pytest

from cendat.engine import RunSettings
from cendat.contracts import PlanPolicy

from . import scope_drive as D
from . import scope_oracles as O

L3 = ("state", "county", "tract")
L4 = ("state", "county", "tract", "block group")


def _tracts(state: str, counties: dict) -> list:
    return [(state, c, f"{(k + 1) * 100:06d}") for c, n in sorted(counties.items()) for k in range(n)]


def _assert_right(out: D.Outcome, defect: str = "", **kw) -> str:
    """Assert that the scenario ended right. ``defect`` is the problem the
    known defect shows today: a failure without it is not the known defect,
    and fails the test outright instead of counting as the expected
    failure."""
    problems, summary = D.convergence(out, **kw)
    if problems and defect and not any(defect in p for p in problems):
        pytest.fail(f"not the known defect ({defect!r}): {summary}\n  " + "\n  ".join(problems))
    assert not problems, f"{summary}\n  " + "\n  ".join(problems)
    return summary


# --------------------------------------------------------------------------
# An assertion on a root that excludes its place: everything, one county,
# one tract anywhere; the state listing fails and the wildcard replies leave
# that tract out. Right: the retry holds all 9 tracts.
# --------------------------------------------------------------------------

def an_assertion_on_a_root_that_excludes_its_place():
    tree = O.Tree(L3, _tracts("44", {"001": 3, "003": 4, "005": 2}))
    case = D.TreeCase(tree, [{}, {"state": "44", "county": "001"}, {"tract": "000100"}])
    faults = D.Faults(listings={("state", ()): "fail"}, drop=frozenset(p for p in tree.places if p[2] == "000100"))
    return case, faults


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "the named tract 000100 under 44/001 is asserted on a root that excludes 44/001, so the failed "
    "state listing then a wildcard reply without that tract ends 8 of 9 complete after a healthy retry"))
def test_an_assertion_on_a_root_that_excludes_its_place():
    case, faults = an_assertion_on_a_root_that_excludes_its_place()
    _assert_right(D.run_case(case, faults), defect="retry: complete, but missing [('44', '001', '000100')]")


# --------------------------------------------------------------------------
# Three clauses over four levels leave a hole: tract 000100 anywhere, block
# group 1 of state 44, all of county 44/001; the listings answer failed,
# empty, failed. Right: the retry holds all 4 block groups.
# --------------------------------------------------------------------------

def three_clauses_leave_a_hole():
    tree = O.Tree(L4, [("44", "001", t, b) for t in ("000100", "000200") for b in ("1", "2")])
    case = D.TreeCase(tree, [{"tract": "000100"}, {"state": "44", "block group": "1"}, {"state": "44", "county": "001"}])
    # the listings in the order sent: states, counties of 44, tracts of 44/001
    return case, D.Faults(sequence=("fail", "empty", "fail"))


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "after failed, empty, failed listings every root excludes 44/001/000100/1, so a healthy retry "
    "discards that row and reports 3 of 4 block groups complete"))
def test_three_clauses_over_four_levels_leave_a_hole():
    case, faults = three_clauses_leave_a_hole()
    _assert_right(D.run_case(case, faults), defect="retry: complete, but missing [('44', '001', '000100', '1')]")


# --------------------------------------------------------------------------
# A named county left out of a wildcard reply: everything, county 10/003,
# county 001 anywhere; the state listing fails and the wildcard reply leaves
# 10/003 out. Right: the retry holds both counties.
# --------------------------------------------------------------------------

def a_named_county_left_out_of_a_wildcard_reply():
    tree = O.Tree(("state", "county"), [("10", "001"), ("10", "003")])
    case = D.TreeCase(tree, [{}, {"state": "10", "county": "003"}, {"county": "001"}], wildcards=("state",))
    return case, D.Faults(listings={("state", ()): "fail"}, drop=frozenset({("10", "003")}))


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "filtering exclusions leaves the wildcard leaf empty and it is settled empty past its assertion "
    "for county 003, so a healthy retry reports 1 of 2 counties complete"))
def test_a_named_county_left_out_of_a_wildcard_reply():
    case, faults = a_named_county_left_out_of_a_wildcard_reply()
    _assert_right(D.run_case(case, faults), defect="retry: complete, but missing [('10', '003')]")


# --------------------------------------------------------------------------
# Two overlap cases that end in an internal error today. Right: a correct
# incomplete first result, which a healthy retry completes.
# --------------------------------------------------------------------------

def overlapping_partitions_after_empty_listings():
    tree = O.Tree(L4, [("44", "001", t, b) for t in ("000100", "000200") for b in ("1", "2")])
    case = D.TreeCase(tree, [{"tract": "000100", "block group": "1"}, {"state": "44", "county": "001"}, {"state": "44"}])
    # the listings in the order sent: states (empty), tracts of 44/001 (empty), counties of 44 (failed)
    return case, D.Faults(sequence=("empty", "empty", "fail"))


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "empty state and tract listings and a failed county listing make overlapping partitions; the "
    "ledger refuses them and the run publishes an empty internal-error result instead of a correct incomplete one"))
def test_overlapping_partitions_after_empty_listings_and_a_failed_county_listing():
    case, faults = overlapping_partitions_after_empty_listings()
    _assert_right(D.run_case(case, faults), defect="first run: the run ended in an internal error")


def intersecting_children_on_retry():
    tree = O.Tree(L4, [("44", c, t, b) for c in ("001", "003") for t in ("000100", "000200") for b in ("1", "2")])
    case = D.TreeCase(tree, [{}, {"tract": "000100"}, {"block group": "1"}])
    return case, D.Faults(listings={("state", ()): "fail"})


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "after the state listing fails, the healthy retry requests intersecting children, the ledger "
    "refuses the overlap and the retry publishes an empty internal-error result; only a second retry recovers"))
def test_intersecting_children_on_the_retry_after_a_failed_state_listing():
    case, faults = intersecting_children_on_retry()
    _assert_right(D.run_case(case, faults), defect="retry: the run ended in an internal error")


# --------------------------------------------------------------------------
# Disjoint clauses and a short county listing: {state 10, tract 000100} and
# {state 10, county 003, tract 000200}; the county listing leaves out 003,
# every data reply truthful. Right: all 4 tracts.
# --------------------------------------------------------------------------

def disjoint_clauses_and_a_short_listing():
    tree = O.Tree(L3, [("10", c, t) for c in ("001", "003", "005") for t in ("000100", "000200")])
    case = D.TreeCase(tree, [{"state": "10", "tract": "000100"}, {"state": "10", "county": "003", "tract": "000200"}])
    return case, D.Faults(listings={("county", ("10",)): ("003",)})


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "each clause is resolved on its own, so county 003, which the second clause names, "
    "is never given the first clause's tract 000100 when the county listing leaves it out: 3 of 4 complete, "
    "and the retry sends nothing"))
def test_disjoint_clauses_and_a_short_county_listing():
    case, faults = disjoint_clauses_and_a_short_listing()
    _assert_right(D.run_case(case, faults), defect="first run: complete, but missing [('10', '003', '000100')]")


# --------------------------------------------------------------------------
# A short listing against a wildcard reply: all of state 44 and tract 000100
# anywhere in it, county wildcard allowed; the county listing leaves out 005
# and the wildcard reply leaves out only 005/000100. Right: all 9 tracts.
# --------------------------------------------------------------------------

def a_short_listing_against_a_wildcard_reply():
    tree = O.Tree(L3, _tracts("44", {"001": 3, "003": 4, "005": 2}))
    case = D.TreeCase(tree, [{"state": "44"}, {"state": "44", "tract": "000100"}], wildcards=("county",))
    return case, D.Faults(listings={("county", ("44",)): ("005",)}, drop=frozenset({("44", "005", "000100")}))


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "the named tract 000100 is checked only under the counties the short listing gave; "
    "the wildcard reply shows county 005 (its tract 000200) yet nothing confirms 005/000100: 8 of 9 complete"))
def test_a_short_county_listing_and_a_wildcard_reply_without_one_named_tract():
    case, faults = a_short_listing_against_a_wildcard_reply()
    _assert_right(D.run_case(case, faults), defect="first run: complete, but missing [('44', '005', '000100')]")


# --------------------------------------------------------------------------
# A join left empty: a wide tract query (two measures and the identifier,
# two columns to a request), everything plus two named tracts, the state
# listing fails, then a retry. Right: the retry holds both tracts.
# --------------------------------------------------------------------------

WIDE = RunSettings(retries=0, max_workers=4, plan=PlanPolicy(max_columns=2))


def a_join_left_empty():
    tree = O.Tree(L3, [("10", "001", "000100"), ("10", "001", "000200")])
    case = D.TreeCase(tree, [{}, {"tract": ["000100", "000200"]}], measures=2, geoids=True)
    return case, D.Faults(listings={("state", ()): "fail"})


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "a join left empty after its rows were set aside for carve-outs is refused by the ledger, and the healthy "
    "retry publishes an empty internal-error result instead of the two tracts"))
def test_a_wide_query_whose_join_is_left_empty_on_the_retry():
    case, faults = a_join_left_empty()
    _assert_right(D.run_case(case, faults, settings=WIDE), defect="retry: the run ended in an internal error")


def test_a_join_left_empty_control_the_same_query_in_one_request_per_partition_is_right():
    """The same case without column chunks: today's engine gets it right,
    which places the defect of the wide case in the join."""
    case, faults = a_join_left_empty()
    _assert_right(D.run_case(case, faults))


#: Every known case, for the test of each one's world with nothing wrong.
KNOWN = {
    "an_assertion_on_a_root_that_excludes_its_place": (an_assertion_on_a_root_that_excludes_its_place, None),
    "three_clauses_leave_a_hole": (three_clauses_leave_a_hole, None),
    "a_named_county_left_out_of_a_wildcard_reply": (a_named_county_left_out_of_a_wildcard_reply, None),
    "overlapping_partitions_after_empty_listings": (overlapping_partitions_after_empty_listings, None),
    "intersecting_children_on_retry": (intersecting_children_on_retry, None),
    "disjoint_clauses_and_a_short_listing": (disjoint_clauses_and_a_short_listing, None),
    "a_short_listing_against_a_wildcard_reply": (a_short_listing_against_a_wildcard_reply, None),
    "a_join_left_empty": (a_join_left_empty, WIDE),
}


@pytest.mark.parametrize("name", sorted(KNOWN))
def test_known_cases_fresh_healthy_run_matches_the_oracles(name):
    """Each known world and scope, with nothing wrong: today's engine is
    complete and equal to the oracles, so each known case's failure lies in
    the faults, not in the world."""
    make, settings = KNOWN[name]
    case, _ = make()
    out = D.run_case(case, D.Faults(), retries=0, settings=settings, fresh=False)
    v = D.compare(case, out.first, phases=("first",), error=out.errors.get("first"))
    assert v.ok and v.complete, (v.summary(len(O.places_in_scope(case.tree, case.oracle_clauses))), v.problems)
