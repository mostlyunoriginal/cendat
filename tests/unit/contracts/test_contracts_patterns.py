"""Patterns and extents, the split rules, and the scope merge."""

import dataclasses
import itertools
import random
import re

import pytest

from cendat.contracts import (
    ALL,
    Clause,
    Coverage,
    Intent,
    Issue,
    LevelRecord,
    Partition,
    PartitionCoverage,
    PatternIndex,
    PlanLimitError,
    check_conservation,
    extent_contains,
    extent_is_empty,
    extent_overlap,
    extent_subtract,
    extents_divide,
    is_pattern,
    is_prefix_pattern,
    merge_scope,
    pattern_contains,
    pattern_intersection,
    patterns_disjoint,
    scope_count,
    split_kind,
    split_problems,
)
from cendat.contracts.ledger_rules import MAX_OVERLAP_CANDIDATES
from cendat.contracts.patterns import show_pattern, uncovered

from .contracts_helpers import ACS5, COUNTY, GROWTH_LIMIT, TRACT, growth, supporting_work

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


def test_exclusions_are_kept_sorted_and_written_only_when_set():
    p = P("p000001", (("state", "10"),), excluding=[("10", "003"), ("10", "001")])
    assert p.excluding == (("10", "001"), ("10", "003"))
    assert p.to_json()["excluding"] == [["10", "001"], ["10", "003"]]
    assert "excluding" not in P("p000002", (("state", "10"),)).to_json()
    from cendat.contracts.coverage import read_partition_coverage  # noqa: F401
    from cendat.contracts._json import Reader
    from cendat.contracts.plan import _read_partition

    r = Reader()
    assert r.finish(_read_partition(r, p.to_json(), ())) == p


@pytest.mark.parametrize(
    "kw",
    [
        {"excluding": (("10",),)},  # width
        {"excluding": (("44", "001"),)},  # outside the path
        {"excluding": (("10", A),)},  # all of it
        {"codes": ("001",), "excluding": (("10", "003"),)},  # outside the codes
        {"codes": ("001",), "excluding": (("10", "001"),)},  # all of it
        {"excluding": (("10", 5),)},
    ],
)
def test_exclusion_rules(kw):
    with pytest.raises(ValueError):
        P("p000001", (("state", "10"),), **kw)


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
    w = P("p000002", (("state", "10"),))
    assert split_kind(w, [P("p000002.1", (("state", "10"),), split_from="p000002", found_by="w000001")]) == "refinement"
    assert split_kind(w, [P("p000002.1", (("state", "10"),), split_from="p000002")]) == "carve-out"


def test_split_rule_messages():
    p = P("p000001", (("state", "10"),), codes=("001", "003"), asserted=(("10", "001"),))
    kid = P("p000001.1", (("state", "10"),), codes=("001",), split_from="p000001")
    other = P("p000001.2", (("state", "44"),), codes=("003",), split_from="p000001")
    wrong_clause = Partition(id="p000001.3", target=0, clauses=(1,), path=(("state", "10"),), codes=("003",), split_from="p000001")
    found = split_problems(p, [kid, other, wrong_clause], names=NAMES)
    text = "\n".join(found)
    # An assertion that is one of a child's own codes is that code itself.
    assert "drops the assertion" not in text
    assert "not part of an explicit split" in text
    assert "names clauses [1]" in text
    excl = P("p000004", (("state", "10"),), excluding=(("10", "009"),))
    rest = [P("p000004.1", (("state", "10"),), split_from="p000004", excluding=(("10", "001"),)),
            P("p000004.2", (("state", "10"),), codes=("001",), split_from="p000004")]
    assert any("does not exclude state=10 <target>=009" in m for m in split_problems(excl, rest, names=NAMES))
    w = P("p000002", (("state", "10"),), asserted=(("10", "001"),))
    two_rest = [P("p000002.1", (("state", "10"),), split_from="p000002"), P("p000002.2", (("state", "10"),), split_from="p000002")]
    assert any("2 remainders" in m for m in split_problems(w, two_rest, names=NAMES))
    multi = [P("p000002.1", (("state", "10"),), split_from="p000002", excluding=(("10", "001"),), asserted=(("10", "001"),)),
             P("p000002.2", (("state", "10"),), codes=("001", "003"), split_from="p000002")]
    text = "\n".join(split_problems(w, multi, names=NAMES))
    assert "carved out with 2 codes" in text
    whole = [P("p000002.1", (("state", "10"),), split_from="p000002", asserted=(("10", "001"),), excluding=(("10", "005"),)),
             P("p000002.2", (("state", "10"),), codes=("005",), split_from="p000002", asserted=(("10", "005"),))]
    text = "\n".join(split_problems(w, whole, names=NAMES))
    assert "asserts state=10 <target>=005" in text


def test_refinement_evidence_is_checked_field_by_field():
    from cendat.contracts import Attempt, Expectation, Request, Work, WorkRecord

    reason = Issue(code="failure.lookup_failed", message="x")
    p = P("p000001", (("state", A),), state="unresolved", reason=reason)
    kids = [P("p000001.1", (("state", "10"),), split_from="p000001", found_by="w000002")]

    def record(kind="lookup", state="answered", found=("10",), partitions=("p000001",), level="state", path=()):
        work = Work(id="w000002", kind=kind, partitions=partitions,
                    request=Request(endpoint="data", product=ACS5, get=("NAME",), for_=(level, A), in_=tuple((n, (c,)) for n, c in path)),
                    expects=Expectation(path=path))
        attempts = (Attempt(n=1, at=0, seconds=0, outcome="ok"),)
        failure = None
        if state == "failed":
            from cendat.contracts import FailureRecord

            failure = FailureRecord(stage="discovery", kind="lookup_failed", reason="r", work_id="w000002")
        return WorkRecord(work=work, state=state, attempts=attempts, found=found if state == "answered" and kind == "lookup" else (),
                          failure=failure)

    assert split_problems(p, kids, names=NAMES, lookups={"w000002": record()}) == []
    for bad, words in [
        (record(kind="data"), "not a lookup"),
        (record(state="failed"), "not an answered lookup"),
        (record(partitions=("p000009",)), "not made for it"),
        (record(level="county"), "did not list state under the whole nation"),
        (record(found=("44",)), "which lookup w000002 did not find"),
    ]:
        assert any(words in m for m in split_problems(p, kids, names=NAMES, lookups={"w000002": bad})), words
    explicit = P("p000003", (("state", "10"),), codes=("001",))
    assert any("no wildcard parent position" in m for m in split_problems(
        explicit, [P("p000003.1", (("state", "10"),), codes=("001",), split_from="p000003", found_by="w000002")],
        names=NAMES, lookups={"w000002": record(partitions=("p000003",))}))


# --------------------------------------------------------------------------
# The scope merge
# --------------------------------------------------------------------------

COUNTIES = LevelRecord(product=ACS5, level=COUNTY, wildcard=("state",))
TRACTS = LevelRecord(product=ACS5, level=TRACT, wildcard=("county",))
LISTED = LevelRecord(product=ACS5, level=TRACT, wildcard=())
GEO = {"10": ["001", "003"], "44": ["001", "005", "007"]}


def answers(fail=(), empty=(), unlistable=()):
    calls = []

    def lookup(level, path):
        calls.append((level, path))
        key = tuple(c for _, c in path)
        if key in fail:
            return None
        if key in unlistable:
            return Issue(code="scope.parent_not_listable", message="no")
        if key in empty:
            return ()
        if level == "state":
            return sorted(GEO)
        return GEO.get(key[0], [])

    return lookup, calls


def test_lists_spread_into_paths_and_the_same_path_unites_its_codes():
    lookup, calls = answers()
    m = merge_scope(COUNTIES, [(0, Clause(where={"state": ["10", "44"], "county": ["001"]})),
                               (1, Clause(where={"state": "10", "county": ["003"]}))], lookup, budget=100)
    assert [(p.path, p.codes, p.clauses) for p in m.partitions] == [
        ((("state", "10"),), ("001", "003"), (0, 1)),
        ((("state", "44"),), ("001",), (0,)),
    ]
    assert calls == [] and m.lookups == ()


def test_a_broader_partition_absorbs_a_narrower_one_as_an_assertion():
    lookup, _ = answers()
    m = merge_scope(COUNTIES, [(0, Clause(where=())), (1, Clause(where={"state": "44"})), (2, Clause(where={"state": "10", "county": "003"}))],
                    lookup, budget=100)
    (p,) = m.partitions
    assert p.path == (("state", A),) and p.codes is A and p.clauses == (0, 1, 2)
    assert p.asserted == (("10", "003"), ("44", A))


def test_a_parent_that_cannot_be_a_wildcard_is_listed_once():
    lookup, calls = answers()
    m = merge_scope(TRACTS, [(0, Clause(where={"county": "001"})), (1, Clause(where={"county": "001", "tract": "000100"}))],
                    lookup, budget=100)
    assert calls == [("state", ())]
    assert [(p.path, p.codes, p.asserted) for p in m.partitions] == [
        ((("state", "10"), ("county", "001")), A, (("10", "001", "000100"),)),
        ((("state", "44"), ("county", "001")), A, (("44", "001", "000100"),)),
    ]
    assert m.lookups[0].outcome == "found" and m.lookups[0].partitions == ("p000001", "p000002")


def test_explicit_target_codes_need_every_parent_listed():
    lookup, calls = answers()
    m = merge_scope(TRACTS, [(0, Clause(where={"state": "44", "tract": ["000100"]}))], lookup, budget=100)
    assert calls == [("county", (("state", "44"),))]
    assert [p.path[1][1] for p in m.partitions] == ["001", "005", "007"] and all(p.codes == ("000100",) for p in m.partitions)


def test_a_failed_lookup_keeps_what_was_asked_below_it_and_excludes_what_others_hold():
    lookup, _ = answers(fail={()})
    m = merge_scope(TRACTS, [(0, Clause(where={"county": ["001", "003"], "tract": "000100"})),
                             (1, Clause(where={"state": "44", "county": "001"}))], lookup, budget=100)
    by = {(p.state, p.path): p for p in m.partitions}
    resolved = by[("resolved", (("state", "44"), ("county", "001")))]
    assert resolved.codes is A and resolved.asserted == (("44", "001", "000100"),) and resolved.clauses == (0, 1)
    pending = by[("unresolved", (("state", A), ("county", "001")))]
    assert pending.codes == ("000100",) and pending.excluding == (("44", "001", "000100"),)
    other = by[("unresolved", (("state", A), ("county", "003")))]
    assert other.codes == ("000100",) and other.excluding == () and other.reason.code == "failure.lookup_failed"
    assert m.lookups[0].outcome == "failed"


def test_empty_and_unlistable_branches():
    lookup, _ = answers(empty={("99",)}, unlistable={("98",)})
    m = merge_scope(LISTED, [(0, Clause(where={"state": ["98", "99"]}))], lookup, budget=100)
    by = {p.path[0][1]: p for p in m.partitions}
    assert by["99"].state == "empty" and by["98"].state == "unresolved" and by["98"].reason.code == "scope.parent_not_listable"
    assert [c.outcome for c in m.lookups] == ["unlistable", "empty"]


def test_a_narrower_empty_branch_is_excluded_from_a_broader_failed_one():
    lookup, _ = answers(fail={()}, empty={("44",)})
    m = merge_scope(LISTED, [(0, Clause(where=())), (1, Clause(where={"state": "44"}))], lookup, budget=100)
    by = {p.state: p for p in m.partitions}
    assert by["empty"].path == (("state", "44"), ("county", A))
    assert by["unresolved"].excluding == (("44", A, A),)
    intended = {0: [((("state", A), ("county", A)), A), ((("state", "44"), ("county", A)), A)]}
    assert check_conservation(intended, m.partitions) == ()


def test_budgets_before_and_after_lookups():
    lookup, calls = answers()
    level = LevelRecord(product=ACS5, level=COUNTY, wildcard=("state",))
    clause = Clause(where={"state": ["10", "44"], "county": ["001", "003", "005"]})
    assert scope_count(level, [(0, clause)]) == 6
    with pytest.raises(PlanLimitError):
        merge_scope(level, [(0, clause)], lookup, budget=5)
    assert calls == []
    with pytest.raises(PlanLimitError):
        merge_scope(LISTED, [(0, Clause(where={"state": ["10", "44"]}))], lookup, budget=3)
    with pytest.raises(TypeError):
        merge_scope(COUNTY, [], lookup, budget=3)
    with pytest.raises(TypeError):
        merge_scope(TRACTS, [(0, "state=10")], lookup, budget=3)


def test_partitions_are_numbered_from_the_first_id_given():
    lookup, _ = answers()
    m = merge_scope(COUNTIES, [(0, Clause(where={"state": ["10", "44"]}))], lookup, budget=100, target=2, first_id=7)
    assert [p.id for p in m.partitions] == ["p000007", "p000008"] and {p.target for p in m.partitions} == {2}


# --------------------------------------------------------------------------
# Scale
# --------------------------------------------------------------------------


def _scale(n):
    """A ledger of ``n`` partitions: half carved out of one wildcard (its
    remainder excludes them all), half roots of their own; and the checker
    and the coverage constructor run over it."""
    codes = [f"{i:06d}" for i in range(n)]
    root = P("p000001", (("state", "10"),))
    rest = P("p000001.1", (("state", "10"),), split_from="p000001", excluding=tuple(("10", c) for c in codes[: n // 2]))
    carved = [P(f"p000001.{k + 2}", (("state", "10"),), codes=(c,), split_from="p000001") for k, c in enumerate(codes[: n // 2])]
    others = [P(f"p{k + 2:06d}", (("state", f"{k % 89 + 11:02d}"),), codes=(c,)) for k, c in enumerate(codes[n // 2:])]
    ledger = [root, rest, *carved, *others]
    intended = {0: [(root.path, A)] + [(p.path, p.codes) for p in others]}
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


def test_an_explicit_code_cannot_be_excluded_entirely():
    with pytest.raises(ValueError, match="nothing of one of its codes"):
        P("p000001", (("state", "10"),), codes=("001", "003"), excluding=(("10", "003"),))
    reason = Issue(code="failure.lookup_failed", message="x")
    kept = P("p000001", (("state", A),), codes=("001", "003"), excluding=(("10", "003"),), state="unresolved", reason=reason)
    assert kept.excluding == (("10", "003"),)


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


def _hostile_carve(n):
    across, down = _crossing(n)
    parent = P("p000000", (("state", A),))
    kids = [dataclasses.replace(p, id=f"p000000.{k + 2}", split_from="p000000", state="resolved", reason=None) for k, p in enumerate(down)]
    kids += [dataclasses.replace(p, id=f"p000000.{len(kids) + k + 2}", split_from="p000000") for k, p in enumerate(across)]
    rest = P("p000000.1", (("state", A),), split_from="p000000")
    return lambda: split_problems(parent, [rest, *kids], names=NAMES)


def test_the_overlap_pass_stops_after_a_fixed_amount_of_work_on_a_hostile_ledger():
    n = 50_000  # every one of 625 million pairs across the halves shares a place
    problems = _hostile_check(n)()
    # The work done is bounded: the limit, plus at most one lookup's candidates.
    assert MAX_OVERLAP_CANDIDATES < _examined(problems) <= MAX_OVERLAP_CANDIDATES + n
    assert sum("overlap:" in m for m in problems) >= 1
    ratio, small, large = growth(_hostile_check, repeat=2)
    assert ratio < GROWTH_LIMIT, f"x{ratio:.1f} ({small:.2f} s, {large:.2f} s)"


def test_a_hostile_carve_out_stops_after_a_fixed_amount_of_work():
    n = 50_000
    problems = _hostile_carve(n)()
    assert MAX_OVERLAP_CANDIDATES < _examined(problems) <= MAX_OVERLAP_CANDIDATES + n
    ratio, small, large = growth(_hostile_carve, repeat=2)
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
