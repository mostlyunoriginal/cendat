"""The scope oracles tested on their own: hand-worked examples,
a deliberately wrong oracle that the examples reject, properties of the
oracles over generated worlds, and their independence from the code that
resolves a scope today.
"""

from __future__ import annotations

import ast
import os
import random
from pathlib import Path

import pytest

from . import scope_oracles as O
from . import scope_worlds as W

HERE = Path(__file__).parent
L3 = ("state", "county", "tract")

#: The world of the hand-worked examples. County 001 exists under two
#: states; tract 000100 under three counties; county 44/005 exists and has
#: no tracts. State 99, county 10/005, tracts 000300 and 000900 do not exist.
WORLD = O.Tree(
    L3,
    [("10", "001", "000100"), ("10", "001", "000200"), ("10", "003", "000100"), ("44", "001", "000100")],
    extra=[("44", "005")],
)

#: (clauses, places of the scope, named obligations), worked by hand.
EXAMPLES = [
    # two clauses that do not meet: a union, not an intersection
    (
        [{"state": "10", "county": "001"}, {"county": "003"}],
        {("10", "001", "000100"), ("10", "001", "000200"), ("10", "003", "000100")},
        set(),
    ),
    # a county code under two states, a tract that does not exist, a parent
    # with no children, a state that does not exist (open below it, and named
    # below it)
    (
        [
            {"county": "001", "tract": ["000100", "000900"]},
            {"state": "44", "county": "005", "tract": "000300"},
            {"state": "99", "tract": "000100"},
            {"state": "99", "county": "001", "tract": "000100"},
        ],
        {("10", "001", "000100"), ("44", "001", "000100")},
        {
            ("10", "001", "000100"), ("10", "001", "000900"),  # county 001 of state 10
            ("44", "001", "000100"), ("44", "001", "000900"),  # county 001 of state 44
            ("44", "005", "000300"),  # a named code under a parent with no children
            ("99", "001", "000100"),  # every level named: owed although nothing exists
        },
    ),
    # everything, and one tract anywhere: the tract is owed under every
    # county that exists, the childless county 44/005 included
    (
        [{}, {"tract": "000200"}],
        set(WORLD.places),
        {("10", "001", "000200"), ("10", "003", "000200"), ("44", "001", "000200"), ("44", "005", "000200")},
    ),
    # a county that exists only without tracts, the same code named where it
    # does not exist, and a tract named in every county of a state
    (
        [{"county": "005"}, {"state": "10", "county": "005", "tract": "000100"}, {"state": "44", "tract": "000100"}],
        {("44", "001", "000100")},
        {("10", "005", "000100"), ("44", "001", "000100"), ("44", "005", "000100")},
    ),
]


def check_oracle(oracle) -> None:
    for clauses, places, obligations in EXAMPLES:
        assert oracle.places(WORLD, clauses) == frozenset(places), clauses
        assert oracle.obligations(WORLD, clauses) == frozenset(obligations), clauses


def test_the_oracles_on_hand_worked_examples():
    check_oracle(O.RightOracle)


def test_a_wrong_oracle_that_intersects_clauses_fails_the_examples():
    with pytest.raises(AssertionError):
        check_oracle(O.IntersectionOracle)
    # and it is wrong on each example that has more than one clause naming
    # what it asks
    wrong = [(c, p, o) for c, p, o in EXAMPLES
             if O.IntersectionOracle.places(WORLD, c) != frozenset(p)
             or O.IntersectionOracle.obligations(WORLD, c) != frozenset(o)]
    assert len(wrong) == len(EXAMPLES)


def test_the_world_of_the_examples():
    assert WORLD.children(()) == ("10", "44")
    assert WORLD.children(("44",)) == ("001", "005")
    assert WORLD.children(("44", "005")) == ()
    assert WORLD.children(("99",)) == ()
    assert WORLD.exists(("44", "005")) and not WORLD.exists(("10", "005"))


def test_what_meets_an_obligation():
    a, b, c = ("10", "001", "000100"), ("10", "001", "000900"), ("99", "001", "000100")
    owed = {c}.__contains__
    # a row, a negative answer for exactly that place, or owed while incomplete
    assert O.unmet_obligations([a, b, c], rows=[a], answered_none=[b], complete=False, owed=owed) == []
    # a complete result cannot lean on what it says it still owes
    assert O.unmet_obligations([a, b, c], rows=[a], answered_none=[b], complete=True, owed=owed) == [c]
    assert O.unmet_obligations([a, b, c], rows=[], answered_none=[], complete=False, owed=owed) == [a, b]


def test_a_level_the_world_does_not_have_is_an_error_of_the_test():
    with pytest.raises(ValueError):
        O.places_in_scope(WORLD, [{"block group": "1"}])


# --------------------------------------------------------------------------
# Properties of the oracles themselves (pure Python, fast)
# --------------------------------------------------------------------------

ORACLE_CASES = int(os.environ.get("CENDAT_SCOPE_ORACLE_CASES", "1500"))


def test_reordering_or_repeating_clauses_changes_neither_oracle():
    for n in range(ORACLE_CASES):
        rng = W.rng_for(20261220, "oracle-reorder", n)
        spec = W.gen_spec(rng)
        other = W.reordered(rng, spec.clauses)
        assert O.places_in_scope(spec.tree, other) == O.places_in_scope(spec.tree, spec.clauses), n
        assert O.named_obligations(spec.tree, other) == O.named_obligations(spec.tree, spec.clauses), n


def test_adding_a_clause_never_removes_a_place_or_an_obligation():
    for n in range(ORACLE_CASES):
        rng = W.rng_for(20261220, "oracle-monotone", n)
        spec = W.gen_spec(rng)
        more = spec.clauses + [W.gen_clause(rng, spec.tree.levels)]
        assert O.places_in_scope(spec.tree, spec.clauses) <= O.places_in_scope(spec.tree, more), n
        assert O.named_obligations(spec.tree, spec.clauses) <= O.named_obligations(spec.tree, more), n


def test_every_named_place_that_exists_is_in_the_scope():
    """Oracle B against oracle A: an obligation that is a place of the
    world is a place of the scope (the clause naming it matches it)."""
    for n in range(ORACLE_CASES):
        spec = W.gen_spec(W.rng_for(20261220, "oracle-b-in-a", n))
        named = O.named_obligations(spec.tree, spec.clauses)
        assert named & spec.tree.places <= O.places_in_scope(spec.tree, spec.clauses), n


def test_generated_worlds_are_irregular():
    """The generator makes what the brief asks for, often enough: three to
    seven levels, parents with no children, one code under two parents,
    parents with different numbers of children, codes that do not exist."""
    seen = {"depths": set(), "childless": 0, "shared": 0, "uneven": 0, "absent": 0, "nine": 0}
    for n in range(400):
        spec = W.gen_spec(random.Random(f"irregular:{n}"))
        t = spec.tree
        seen["depths"].add(len(t.levels))
        seen["childless"] += bool(t.extra)
        by_level: dict = {}
        for node in t.nodes:
            by_level.setdefault(len(node), {}).setdefault(node[-1], set()).add(node[:-1])
        seen["shared"] += any(len(parents) > 1 for codes in by_level.values() for parents in codes.values())
        counts = {len(t.children(node)) for node in t.nodes if len(node) < len(t.levels)}
        seen["uneven"] += len(counts) > 1
        seen["absent"] += any(W.ABSENT in v for c in spec.clauses for v in c.values())
        seen["nine"] += len(spec.clauses) == 9
    assert seen["depths"] == {3, 4, 5, 6, 7}
    assert min(seen["childless"], seen["shared"], seen["uneven"], seen["absent"], seen["nine"]) >= 10, seen


# --------------------------------------------------------------------------
# Independence
# --------------------------------------------------------------------------

FORBIDDEN = ("cendat.contracts.scope_merge", "cendat.contracts.ledger_rules", "cendat.contracts.obligations",
             "cendat.contracts.patterns")


def _imports(path: Path, *, names: bool = True) -> set:
    """The modules a file imports; with ``names``, also ``module.name`` for
    each name imported from a module (``from cendat.contracts import
    scope_merge`` is ``cendat.contracts.scope_merge``)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
            if names:
                out |= {f"{node.module}.{a.name}" for a in node.names}
    return out


def test_the_oracles_import_nothing_of_cendat():
    assert not [m for m in _imports(HERE / "scope_oracles.py") if m.startswith("cendat")]


def test_no_helper_of_this_package_imports_the_resolver():
    for name in ("scope_oracles.py", "scope_drive.py", "scope_worlds.py"):
        found = [m for m in _imports(HERE / name) if m.startswith(FORBIDDEN) or m in FORBIDDEN]
        assert not found, (name, found)
    # the driver uses the engine only to run it, never a module that decides scope
    engine_modules = [m for m in _imports(HERE / "scope_drive.py", names=False) if m.startswith("cendat.engine.")]
    assert not engine_modules, engine_modules
