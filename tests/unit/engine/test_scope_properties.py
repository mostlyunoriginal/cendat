"""Properties of resolving a scope, over generated worlds.

Each property runs a fixed number of seeded cases (see
:mod:`.scope_worlds`; case ``n`` is the same however many are run). The
sweep of a property skips nothing silently: it counts the cases it ran and
those today's engine got right, and asserts that the failing case numbers
among the default ones equal the pinned list, so a new failure, or a fixed
one, is noticed. For each property today's engine violates, the smallest
failing case found by shrinking is a strict expected failure of its own.

Every run of the engine is bounded (:data:`.scope_drive.RUN_TIMEOUT`); a
world has at most :data:`.scope_worlds.MAX_PLACES` places.

``CENDAT_SCOPE_SWEEP=<factor>`` multiplies every count (the default factor
1 runs 460 cases in about 16 seconds); the cases beyond the default ones
are reported as a warning, with their failing numbers.
Every failing case is put in a family by :func:`.scope_worlds.classify`
(a: a named code settled by an empty wildcard reply; b: a listing left out a
child a clause names; c: a named code lost after a failed listing, which a
fresh run keeps; d: an internal-error placeholder; e: a join left empty);
the sweep prints the count of each, and fails on a failure of no family.
The pins depend on one open rule, :data:`.scope_drive.EMPTY_WILDCARD_SETTLES_NAMED`.
``CENDAT_SCOPE_SEED`` changes the seed; the pinned lists hold only for the
default seed, so with another seed any failing case fails the sweep.

What no test here demands: a listing that falsely answers "nothing here"
(or leaves out a child no clause names), with no later reply to contradict
it, cannot be detected by any client; the same holds for a data reply that
leaves out a place no clause names. The fault models that include them
(:func:`~.scope_worlds.check_contradiction`,
:func:`~.scope_worlds.check_dropped_from_wildcards`) demand only what a
client can know.
"""

from __future__ import annotations

import os
import random
import time
import warnings

import pytest

from . import scope_drive as D
from . import scope_oracles as O
from . import scope_worlds as W

DEFAULT_SEED = 20261220
SEED = int(os.environ.get("CENDAT_SCOPE_SEED", str(DEFAULT_SEED)))
FACTOR = max(1, int(os.environ.get("CENDAT_SCOPE_SWEEP", "1")))

#: Cases per property at the default factor.
COUNTS = {
    "healthy": 60,
    "healthy_named": 60,
    "reorder": 40,
    "monotone": 40,
    "failed_listings": 100,
    "short_named_listings": 40,
    "contradiction": 40,
    "dropped_from_wildcards": 40,
    "named_never_complete_unmet": 40,
}

#: The failing case numbers of the default seed among the default cases,
#: on commit 026a951, under each value of the open rule
#: :data:`.scope_drive.EMPTY_WILDCARD_SETTLES_NAMED`. A property absent here
#: has none. The cases that differ between the two fail only because an empty
#: wildcard reply is not taken as an answer for a named place (family a, with
#: every row right); the rest fail under either rule.
PINNED_BY_RULE = {
    False: {
        "healthy_named": [10, 15, 18, 33, 49, 55],
        "failed_listings": [72, 99],
        "short_named_listings": [2, 4, 5, 7, 8, 9, 12, 18, 19, 20, 22, 30, 32, 38],
        "dropped_from_wildcards": [17, 35],
        "named_never_complete_unmet": [3, 7, 8, 16, 18, 24, 25, 30, 32],
    },
    True: {
        "failed_listings": [72, 99],
        "short_named_listings": [2, 4, 5, 7, 8, 9, 12, 18, 19, 20, 22, 30, 32, 38],
        "dropped_from_wildcards": [17, 35],
        "named_never_complete_unmet": [7, 8, 24, 25, 32],
    },
}
PINNED = PINNED_BY_RULE[D.EMPTY_WILDCARD_SETTLES_NAMED]


@pytest.mark.parametrize("prop", list(COUNTS))
def test_property_sweep(prop):
    default = COUNTS[prop]
    total = default * FACTOR
    started = time.monotonic()
    failing = []
    first_problem = {}
    families: dict = {}
    unexplained = []
    for n in range(total):
        spec, problems, _ = W.run_case_number(SEED, prop, n)
        if problems:
            failing.append(n)
            first_problem.setdefault(n, (spec.describe(), problems[0]))
            for family in W.case_families(problems):
                families[family] = families.get(family, 0) + 1
                if family == W.OTHER:
                    unexplained.append((n, spec.describe(), problems[:3]))
    elapsed = time.monotonic() - started
    counts = ", ".join(f"{f[:1]}={families[f]}" for f in W.FAMILIES if f in families) or "none"
    report = (f"{prop}: seed {SEED}, {total} cases, {total - len(failing)} right, {elapsed:.1f}s; "
              f"families {counts}; failing {failing}")
    print(report)
    if unexplained:
        detail = "\n".join(f"  case {n}: {d}\n    {p}" for n, d, p in unexplained[:5])
        pytest.fail(f"{report}\n  {len(unexplained)} failures of no known family (a new family?):\n{detail}")
    if total > default:
        beyond = [n for n in failing if n >= default]
        warnings.warn(f"{report}; beyond the default {default}: {beyond}", stacklevel=1)
    within = [n for n in failing if n < default]
    pinned = PINNED.get(prop, []) if SEED == DEFAULT_SEED else []
    if within != pinned:
        new = [n for n in within if n not in pinned]
        fixed = [n for n in pinned if n not in within]
        detail = "\n".join(f"  case {n}: {first_problem[n][0]}\n    {first_problem[n][1]}" for n in new[:5])
        pytest.fail(f"{report}\n  pinned {pinned}; new failures {new}; now passing {fixed}\n{detail}")


# --------------------------------------------------------------------------
# The smallest failing case of each property today's engine violates
# --------------------------------------------------------------------------


def _spec(levels, places, clauses, *, extra=(), wildcards=(), listings=None, drop=()):
    tree = O.Tree(levels, places, extra)
    return W.Spec(tree, clauses, tuple(wildcards), D.Faults(listings=dict(listings or {}), drop=frozenset(drop)))


L3 = ("state", "county", "tract")


def _assert_holds(prop, spec, defect):
    """Assert that the property holds; ``defect`` is the problem today's
    engine shows, and a failure without it fails the test outright."""
    problems, summary = W.check(prop, spec, random.Random(0))
    if problems and not any(defect in p for p in problems):
        pytest.fail(f"not the known defect ({defect!r}): {summary}\n  " + "\n  ".join(problems))
    assert not problems, f"{summary}\n  " + "\n  ".join(problems)


@pytest.mark.xfail(not D.EMPTY_WILDCARD_SETTLES_NAMED, strict=True, raises=AssertionError, reason=(
    "ONLY UNDER THE OPEN RULE EMPTY_WILDCARD_SETTLES_NAMED = False (rows right either way): "
    "an empty reply to a wildcard request settles a named code under a parent that has no children without "
    "asking for that place: nothing shows that tract 01 of 01/01 was ever asked for (a named expectation "
    "is to be checked even when the wildcard reply was empty)"))
def test_smallest_healthy_named_seed_20261220_case_10():
    """Truthful replies, nothing wrong. County 01 of state 01 exists and has
    no tracts; the scope is all of state 01, and tract 01 anywhere. The rows
    are right (none); the named place 01/01/01 is never asked for."""
    spec = _spec(L3, [("02", "03", "02")], [{"state": ("01",)}, {"tract": ("01",)}], extra=[("01", "01")])
    _assert_holds("healthy_named", spec, "named codes with no row, no negative answer and not owed: [('01', '01', '01')]")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "after a failed state listing the healthy retry does not confirm tract 02 under 03/01, named by a clause "
    "whose county a wider clause also covers, while a fresh run does (an assertion lost when roots are carved)"))
def test_smallest_failed_listings_seed_20261220_case_99():
    clauses = [{"state": ("03",), "county": ("01",)}, {}, {"county": ("01",), "tract": ("02",)}]
    spec = _spec(L3, [("03", "01", "03")], clauses, listings={("state", ()): "fail"})
    _assert_holds("failed_listings", spec, "retry: named codes unmet that the fresh run meets: [('03', '01', '02')]")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "each clause is resolved on its own: state 02, named by one clause and left out of the state listing, is "
    "never given the other clause's tract 02, which a fresh run confirms"))
def test_smallest_short_named_listings_seed_20261220_case_7():
    spec = _spec(L3, [("02", "02", "03")], [{"state": ("02",)}, {"tract": ("02",)}], listings={("state", ()): ("02",)})
    _assert_holds("short_named_listings", spec, "retry: named codes unmet that the fresh run meets: [('02', '02', '02')]")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "UNDER EITHER RULE (a real row is lost): a wildcard reply that comes back empty is taken as the answer for the tract a clause names there: the "
    "result is complete without the named tract 01 of 03/01 (a named place is to be confirmed even after an empty wildcard reply)"))
def test_smallest_dropped_from_wildcards_seed_20261220_case_17():
    """Case 17 shrunk, then one place fewer by hand: the only tract of
    county 03/01 is named by a clause and left out of the wildcard reply,
    which is then empty."""
    spec = _spec(L3, [("03", "01", "01")], [{}, {"tract": ("01",)}], drop=[("03", "01", "01")])
    _assert_holds("dropped_from_wildcards", spec, "first run: complete, but missing [('03', '01', '01')]")


@pytest.mark.xfail(not D.EMPTY_WILDCARD_SETTLES_NAMED, strict=True, raises=AssertionError, reason=(
    "ONLY UNDER THE OPEN RULE EMPTY_WILDCARD_SETTLES_NAMED = False (rows right either way): "
    "after a failed county listing, the healthy retry asks for the tracts of county 01/02, which has none, with "
    "a wildcard, and settles the named tract 02 there without asking for it; the result says complete"))
def test_smallest_named_never_complete_unmet_seed_20261220_case_3():
    spec = _spec(L3, [("01", "01", "02")], [{"tract": ("02",)}, {}], extra=[("01", "02")],
                 listings={("county", ("01",)): "fail"})
    _assert_holds("named_never_complete_unmet", spec, "retry1: complete with named codes unmet: [('01', '02', '02')]")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "each clause is resolved on its own: county 01/03, named by one clause and left out of the county listing, "
    "is never given the clause that asks for everything, so its tract is lost and the result says complete; a "
    "retry sends nothing (overlapping clauses, every reply truthful)"))
def test_smallest_short_named_listings_losing_a_row_seed_20261220_case_18():
    spec = _spec(L3, [("01", "03", "03")], [{}, {"county": ("03",), "tract": ("01",)}],
                 listings={("county", ("01",)): ("03",)})
    _assert_holds("short_named_listings", spec, "first run: complete, but missing [('01', '03', '03')]")
