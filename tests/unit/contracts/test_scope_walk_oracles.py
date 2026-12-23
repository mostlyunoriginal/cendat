"""The walk of a scope against the two independent oracles, over generated
worlds (three to seven levels, up to nine clauses, irregular trees, random
wildcard permissions), with every pattern of listings: all truthful; some
failed; some short, leaving out a child a clause names there or one no
clause names; some answering that there is nothing; and all of these mixed.

For every world: the places the leaves hold are exactly oracle A's,
restricted to what the listings let be discovered; every obligation of
oracle B is an expectation of exactly one leaf, or lies under a listing
still owed (or one that left its parent out); with truthful listings the
expectations are exactly oracle B; no two leaves overlap. A failing world
is shrunk and printed.
"""

from __future__ import annotations

import os

import pytest

from . import walk_support as S

#: Worlds per pattern; set CENDAT_WALK_WORLDS to run more (3000 for the
#: full comparison).
WORLDS = max(1, int(os.environ.get("CENDAT_WALK_WORLDS", "400")))


@pytest.mark.parametrize("pattern", S.PATTERNS)
def test_the_walk_agrees_with_the_oracles(pattern):
    count, faulted, owed, places, bad, leaves = S.sweep(pattern, WORLDS)
    print(f"{pattern}: worlds={count} faulted listings={faulted} owed listings={owed} places held={places} "
          f"leaves={leaves} disagreements={len(bad)}")
    assert count == WORLDS
    if pattern != "truthful":
        assert faulted > WORLDS // 2, "the pattern faults too few listings to mean anything"
    assert not bad, "\n".join(f"world {n}: {d}\n    " + "\n    ".join(p) for n, d, p in bad[:5])


def test_the_sweep_includes_wildcard_stops_and_owed_listings():
    """The generated worlds exercise what the comparison is about: leaves
    that stop above the target, leaves for every code, explicit leaves,
    and listings still owed."""
    stops = whole = explicit = owed = 0
    for n in range(400):
        spec, faults = S.make(0, "mixed", n)
        w, _ = S.run_walk(spec.tree, spec.clauses, spec.wildcards, faults)
        stops += sum(len(x.prefix) < len(x.parents) for x in w.leaves)
        whole += sum(x.codes is S.ALL for x in w.leaves)
        explicit += sum(x.codes is not S.ALL for x in w.leaves)
        owed += len(w.owed())
    assert min(stops, whole, explicit, owed) > 20, (stops, whole, explicit, owed)


# --------------------------------------------------------------------------
# The comparison has teeth: it rejects a walk that expects too much
# --------------------------------------------------------------------------


def _adding(expectation, prefix):
    """A wrong walk: the real one, with ``expectation`` added to the leaf
    at ``prefix`` (and, for an explicit leaf, its code to the codes)."""
    import dataclasses

    def walker(tree, clauses, wildcards, faults):
        w, lookup = S.run_walk(tree, clauses, wildcards, faults)
        changed = []
        for x in w.leaves:
            if x.prefix == prefix:
                codes = x.codes if x.codes is S.ALL else x.codes + (expectation[-1],)
                x = dataclasses.replace(x, codes=codes, expect=x.expect + (expectation,))
            changed.append(x)
        return dataclasses.replace(w, leaves=tuple(changed)), lookup

    return walker


L3 = ("state", "county", "tract")


def test_the_comparison_rejects_a_target_code_borrowed_from_a_sibling_branch():
    tree = S.O.Tree(L3, [("10", "001", "01"), ("44", "001", "02")])
    clauses = [{"state": "10", "county": "001", "tract": "01"}, {"state": "44", "county": "001", "tract": "02"}]
    assert S.check_world(tree, clauses) == []
    problems = S.check_world(tree, clauses, walker=_adding(("10", "001", "02"), ("10", "001")))
    assert any("('10', '001', '02'), which oracle B does not owe" in p for p in problems), problems


def test_the_comparison_rejects_a_wrong_target_code_under_an_omitted_named_child():
    tree = S.O.Tree(L3, [], extra=[("02",)])
    clauses = [{"state": "02"}, {"county": "09", "tract": "09"}]
    short = {("state", ()): ("02",)}
    assert S.check_world(tree, clauses, (), short) == []  # (02, 09, 09) is excused: 02 is named
    problems = S.check_world(tree, clauses, (), short, walker=_adding(("02", "09", "07"), ("02", "09")))
    assert any("('02', '09', '07'), which oracle B does not owe" in p for p in problems), problems
