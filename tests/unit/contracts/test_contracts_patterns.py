"""Patterns and extents, the partition record and the explicit split rule."""

import dataclasses
import itertools
import random
import re

import pytest

from cendat.contracts import (
    ALL,
    Coverage,
    Intent,
    Issue,
    Partition,
    PartitionCoverage,
    PatternIndex,
    check_conservation,
    extent_contains,
    extent_is_empty,
    extent_overlap,
    extent_subtract,
    extents_divide,
    is_pattern,
    is_prefix_pattern,
    pattern_contains,
    pattern_intersection,
    patterns_disjoint,
    split_kind,
    split_problems,
)
from cendat.contracts.ledger_rules import MAX_OVERLAP_CANDIDATES
from cendat.contracts.patterns import show_pattern, uncovered

from .contracts_helpers import GROWTH_LIMIT, growth, supporting_work

A = ALL


# --------------------------------------------------------------------------
# The algebra, against brute force over a small alphabet plus a fresh code
# --------------------------------------------------------------------------

ALPHABET = ("1", "2", "3")


def places(pattern):
    """Every place of a pattern over the alphabet and one code no pattern
    names (standing for the codes a wildcard holds beyond those)."""
    choices = [ALPHABET + ("fresh",) if v is ALL else (v,) for v in pattern]
    return set(itertools.product(*choices))


def extent_places(bases, excluding):
    out = set()
    for b in bases:
        out |= places(b)
    for e in excluding:
        out -= places(e)
    return out


def random_pattern(rng, width=3):
    return tuple(rng.choice(ALPHABET + (ALL, ALL)) for _ in range(width))


def test_contains_intersection_and_disjointness_agree_with_brute_force():
    rng = random.Random(7)
    for _ in range(3000):
        a, b = random_pattern(rng), random_pattern(rng)
        assert pattern_contains(a, b) == (places(b) <= places(a))
        meet = pattern_intersection(a, b)
        assert (meet is None) == (not places(a) & places(b)) == patterns_disjoint(a, b)
        if meet is not None:
            assert places(meet) == places(a) & places(b)


def test_extent_questions_agree_with_brute_force():
    rng = random.Random(11)
    for _ in range(1500):
        bases = [random_pattern(rng) for _ in range(rng.randint(1, 3))]
        excl = [random_pattern(rng) for _ in range(rng.randint(0, 4))]
        here = extent_places(bases, excl)
        assert extent_is_empty(bases, excl) == (not here)
        p = random_pattern(rng)
        assert extent_contains(bases, excl, p) == (places(p) <= here)
        other_b = [random_pattern(rng) for _ in range(rng.randint(1, 2))]
        other_e = [random_pattern(rng) for _ in range(rng.randint(0, 2))]
        there = extent_places(other_b, other_e)
        w = extent_overlap((bases, excl), (other_b, other_e))
        assert (w is None) == (not here & there)
        if w is not None:
            assert places(w) & here & there


def test_children_divide_an_extent_exactly_or_say_how_not():
    rng = random.Random(13)
    exact = 0
    for _ in range(1500):
        parent = ([random_pattern(rng)], [random_pattern(rng) for _ in range(rng.randint(0, 2))])
        kids = [([random_pattern(rng)], [random_pattern(rng) for _ in range(rng.randint(0, 2))]) for _ in range(rng.randint(1, 3))]
        want = extent_places(*parent)
        got = [extent_places(*k) for k in kids]
        ok = set().union(*got) == want and sum(len(g) for g in got) == len(set().union(*got))
        problems = extents_divide(parent, kids)
        assert (not problems) == ok, (parent, kids, problems)
        exact += ok
    # A carve-out divides exactly.
    whole = ("1", A, A)
    carved = [("1", "2", A), ("1", "3", "1")]
    assert extents_divide(([whole], []), [([whole], carved)] + [([c], []) for c in carved]) == []
    assert exact > 0


def test_subtraction_and_the_index():
    bases, excl = extent_subtract([("1", A)], [], [("1", "2")])
    assert excl == (("1", "2"),) and not extent_contains(bases, excl, ("1", "2"))
    with pytest.raises(ValueError):
        extent_subtract([("1", A)], [], [("2", "1")])
    index = PatternIndex([(("1", A, A), "a"), (("1", "2", A), "b"), ((A, "2", "3"), "c"), (("2", "1", "1"), "d")])
    assert len(index) == 4
    assert sorted(v for _, v in index.supersets(("1", "2", "3"))) == ["a", "b", "c"]
    assert sorted(v for _, v in index.intersecting((A, "2", A))) == ["a", "b", "c"]
    assert index.any_superset(("1", "3", "3")) and not index.any_superset(("3", "3", "3"))
    index.add(("3", A, A), "e")
    assert [v for _, v in index.supersets(("3", "3", "3"))] == ["e"]
    with pytest.raises(ValueError):
        index.add(("1",), "short")
    assert PatternIndex().supersets(("1",)) == [] and PatternIndex().intersecting(("1",)) == []
    assert not PatternIndex().any_superset(("1",))


def test_pattern_helpers():
    assert is_pattern(("10", A)) and not is_pattern(()) and not is_pattern(("10", 3)) and not is_pattern(["10"])
    assert is_pattern(("10", A), 2) and not is_pattern(("10", A), 3)
    assert is_prefix_pattern(("10", A, A)) and not is_prefix_pattern((A, "001"))
    assert show_pattern(("state",), ("10", A)) == "state=10 <target>=*"
    assert show_pattern((), ("10", A)) == "#0=10 <target>=*"
    with pytest.raises(ValueError):
        pattern_contains(("1",), ("1", "2"))
    with pytest.raises(ValueError):
        pattern_intersection(("1",), ("1", "2"))
    regions = PatternIndex()
    assert uncovered(("1", A), regions) == ("1", A)


def test_a_search_past_its_limit_counts_as_uncovered():
    class R:
        excluding = ()
        index = PatternIndex([(("1", "1"), None)])

    regions = PatternIndex([(("1", A), R())])
    assert uncovered(("1", A), regions, limit=1) == ("1", "1")


# --------------------------------------------------------------------------
# Partitions with exclusions
# --------------------------------------------------------------------------


def P(pid, path, codes=A, **kw):
    return Partition(id=pid, target=0, clauses=(0,), path=path, codes=codes, **kw)


def test_expected_places_are_kept_sorted_and_read_back():
    p = P("p000001", (("state", "10"), ("county", A)), expect=[("10", "003", "x1"), ("10", "001", "x1")])
    assert p.expect == (("10", "001", "x1"), ("10", "003", "x1"))
    assert p.to_json()["expect"] == [["10", "001", "x1"], ["10", "003", "x1"]]
    assert "excluding" not in p.to_json() and "asserted" not in p.to_json() and "found_by" not in p.to_json()
    from cendat.contracts._json import Reader
    from cendat.contracts.plan import _read_partition

    r = Reader()
    assert r.finish(_read_partition(r, p.to_json(), ())) == p


@pytest.mark.parametrize(
    "kw",
    [
        {"expect": (("10",),)},  # width
        {"expect": (("44", "001"),)},  # outside the path
        {"expect": (("10", A),)},  # a wildcard is not a place
        {"codes": ("001",), "expect": (("10", "003"),)},  # outside the codes
        {"expect": (("10", 5),)},
    ],
)
def test_expected_place_rules(kw):
    with pytest.raises(ValueError):
        P("p000001", (("state", "10"),), **kw)


def test_the_fields_of_the_retired_carve_outs_are_gone():
    for name in ("excluding", "asserted", "found_by"):
        with pytest.raises(TypeError):
            P("p000001", (("state", "10"),), **{name: ()})


def test_a_branch_waiting_for_a_lookup_may_keep_codes_below_a_wildcard():
    reason = Issue(code="failure.lookup_failed", message="x")
    p = P("p000001", (("state", A), ("county", "001")), codes=("000100",), state="unresolved", reason=reason)
    assert not p.requestable and p.bases() == ((A, "001", "000100"),)
    with pytest.raises(ValueError):
        P("p000001", (("state", A), ("county", "001")))


# --------------------------------------------------------------------------
# The split rules
# --------------------------------------------------------------------------


NAMES = ("state",)


def test_the_kind_of_a_split():
    p = P("p000001", (("state", "10"),), codes=("001", "003"))
    kids = [P("p000001.1", (("state", "10"),), codes=("001",), split_from="p000001"),
            P("p000001.2", (("state", "10"),), codes=("003",), split_from="p000001")]
    assert split_kind(p, kids) == "explicit" and split_problems(p, kids, names=NAMES) == []


def test_split_rule_messages():
    p = P("p000001", (("state", "10"),), codes=("001", "003"), expect=(("10", "001"),))
    kid = P("p000001.1", (("state", "10"),), codes=("001",), split_from="p000001", expect=(("10", "001"),))
    other = P("p000001.2", (("state", "44"),), codes=("003",), split_from="p000001")
    wrong_clause = Partition(id="p000001.3", target=0, clauses=(1,), path=(("state", "10"),), codes=("003",), split_from="p000001")
    text = "\n".join(split_problems(p, [kid, other, wrong_clause], names=NAMES))
    assert "not part of an explicit split" in text
    assert "names clauses [1]" in text
    # A child keeps exactly the expected places among its codes.
    lost = P("p000001.1", (("state", "10"),), codes=("001",), split_from="p000001")
    rest = P("p000001.2", (("state", "10"),), codes=("003",), split_from="p000001")
    assert any("not the places of its parent among its codes" in m for m in split_problems(p, [lost, rest], names=NAMES))
    one = [P("p000001.1", (("state", "10"),), codes=("001", "003"), split_from="p000001", expect=(("10", "001"),))]
    assert any("into 1 child" in m for m in split_problems(p, one, names=NAMES))
    twice = [kid, P("p000001.2", (("state", "10"),), codes=("001", "003"), split_from="p000001", expect=(("10", "001"),))]
    assert any("overlap" in m for m in split_problems(p, twice, names=NAMES))
    gap = [kid]
    assert any("none of its children" in m for m in split_problems(p, gap, names=NAMES))
    beyond = [kid, P("p000001.2", (("state", "10"),), codes=("003", "009"), split_from="p000001")]
    assert any("which its parent does not cover" in m for m in split_problems(p, beyond, names=NAMES))
    # A wildcard partition is never split.
    w = P("p000002", (("state", "10"),))
    assert any("only explicit codes are split" in m for m in split_problems(
        w, [P("p000002.1", (("state", "10"),), codes=("001",), split_from="p000002")], names=NAMES))


# --------------------------------------------------------------------------
# Scale
# --------------------------------------------------------------------------


def _scale(n):
    """A ledger of ``n`` partitions: half the explicit split of one root
    into a child per code, half roots of their own; and the checker and the
    coverage constructor run over it."""
    codes = [f"{i:06d}" for i in range(n)]
    root = P("p000001", (("state", "10"),), codes=tuple(codes[: n // 2]))
    carved = [P(f"p000001.{k + 1}", (("state", "10"),), codes=(c,), split_from="p000001") for k, c in enumerate(codes[: n // 2])]
    others = [P(f"p{k + 2:06d}", (("state", f"{k % 89 + 11:02d}"),), codes=(c,)) for k, c in enumerate(codes[n // 2:])]
    ledger = [root, *carved, *others]
    intended = {0: [(root.path, root.codes)] + [(p.path, p.codes) for p in others]}
    parts = [PartitionCoverage(partition=root, data="split", geometry="split")] + [
        PartitionCoverage(partition=p, data="answered") for p in ledger[1:]
    ]
    work = supporting_work(parts)
    intents = (Intent(id="i0001", target=0, clauses=(0,)),)

    def run():
        assert check_conservation(intended, ledger) == ()
        assert Coverage(intents=intents, partitions=parts, work=work).complete

    return run


def test_coverage_and_the_checker_grow_near_linearly_with_the_number_of_partitions():
    # Four times the partitions takes well under sixteen times as long.
    ratio, small, large = growth(_scale, sizes=(8_000, 32_000))
    assert ratio < GROWTH_LIMIT, f"x{ratio:.1f} ({small:.2f} s at 8,000, {large:.2f} s at 32,000)"


def _crossing(n):
    """Half the leaves name a county in every state, half a state with every
    county: every pair across the halves shares a place."""
    reason = Issue(code="failure.lookup_failed", message="x")
    half = n // 2
    across = [P(f"p{k + 1:06d}", (("state", A),), codes=(f"{k:06d}",), state="unresolved", reason=reason) for k in range(half)]
    down = [P(f"p{half + k + 1:06d}", (("state", f"S{k:05d}"),)) for k in range(half)]
    return across, down


def _examined(problems):
    """The candidate pairs a stopped overlap pass says it examined."""
    stopped = [m for m in problems if "stopped after examining" in m]
    assert len(stopped) == 1, problems[:3]
    return int(re.search(r"examining ([0-9,]+) candidate pairs", stopped[0]).group(1).replace(",", ""))


def _hostile_check(n):
    across, down = _crossing(n)
    return lambda: check_conservation({0: [((("state", A),), A)]}, across + down)


def test_the_overlap_pass_stops_after_a_fixed_amount_of_work_on_a_hostile_ledger():
    n = 50_000  # every one of 625 million pairs across the halves shares a place
    problems = _hostile_check(n)()
    # The work done is bounded: the limit, plus at most one lookup's candidates.
    assert MAX_OVERLAP_CANDIDATES < _examined(problems) <= MAX_OVERLAP_CANDIDATES + n
    assert sum("overlap:" in m for m in problems) >= 1
    ratio, small, large = growth(_hostile_check, repeat=2)
    assert ratio < GROWTH_LIMIT, f"x{ratio:.1f} ({small:.2f} s, {large:.2f} s)"


def test_dividing_extents_stops_after_a_fixed_amount_of_work(monkeypatch):
    from cendat.contracts import patterns

    kids = [([(A, f"{k:05d}")], []) for k in range(3000)] + [([(f"S{k:05d}", A)], []) for k in range(3000)]
    seen = []
    real = patterns.PatternIndex.intersecting

    def counted(self, pattern):
        found = real(self, pattern)
        seen.append(len(found))
        return found

    monkeypatch.setattr(patterns.PatternIndex, "intersecting", counted)
    problems = extents_divide(([(A, A)], []), kids, limit=10_000)
    assert ("stopped", None, None, None) in problems
    # Nine million pairs share a place; the search looked at the limit, plus
    # at most one lookup's candidates.
    assert sum(seen) <= 10_000 + len(kids)
