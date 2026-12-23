"""``BoundFilter.select``, the batch path of a bound filter, means exactly
what ``BoundFilter.evaluate`` on each row in turn means: the same rows pass,
and the same error is raised, over generated conditions and rows."""

import random

import pytest

from cendat.contracts import ColumnRef, Condition, Constant, ConversionError, Filter, Ratio
from cendat.contracts import filters as F
from cendat.contracts.filters import BoundFilter

TYPES = {"I": "int", "J": "int", "X": "float", "S": "string", "U": "string"}
NUMERIC = ("I", "J", "X")
TEXT = ("S", "U")
OPS = (">", "<", ">=", "<=", "==", "!=")
#: Where each column is in a generated row (rows carry an extra column first).
POSITIONS = {"I": 1, "J": 2, "X": 3, "S": 4, "U": 5}


def number(rng):
    return rng.choice([0, 1, -1, 2, 3, 7, 10, 2**53 + 1, -(2**60), 10**40, 0.5, -0.25, 1.5, 2.0, 0.1, 1e300, -0.0])


def text(rng):
    return rng.choice(["", "a", "ab", "b", "abc", "B", "\u00e9", "10", "9"])


def condition(rng):
    form = rng.randrange(5)
    if form == 0:  # numeric column op literal
        column = ColumnRef(name=rng.choice(NUMERIC))
        if rng.random() < 0.3:
            return Condition(left=column, op=rng.choice(("in", "not in")),
                             right=Constant(value=tuple(number(rng) for _ in range(rng.randint(0, 4)))))
        return Condition(left=column, op=rng.choice(OPS), right=Constant(value=number(rng)))
    if form == 1:  # text column op literal
        column = ColumnRef(name=rng.choice(TEXT))
        if rng.random() < 0.3:
            return Condition(left=column, op=rng.choice(("in", "not in")),
                             right=Constant(value=tuple(text(rng) for _ in range(rng.randint(0, 4)))))
        return Condition(left=column, op=rng.choice(OPS), right=Constant(value=text(rng)))
    if form == 2:  # literal op column
        if rng.random() < 0.5:
            return Condition(left=Constant(value=text(rng)), op=rng.choice(OPS + ("in", "not in")),
                             right=ColumnRef(name=rng.choice(TEXT)))
        return Condition(left=Constant(value=number(rng)), op=rng.choice(OPS), right=ColumnRef(name=rng.choice(NUMERIC)))
    ratio = Ratio(numerator=ColumnRef(name=rng.choice(NUMERIC)), denominator=ColumnRef(name=rng.choice(NUMERIC)))
    if rng.random() < 0.3:
        return Condition(left=ratio, op=rng.choice(("in", "not in")),
                         right=Constant(value=tuple(number(rng) for _ in range(rng.randint(0, 4)))))
    return Condition(left=ratio, op=rng.choice(OPS), right=Constant(value=number(rng)))


def value(rng, name, wrong):
    if rng.random() < 0.15:
        return None
    if wrong and rng.random() < 0.05:  # a value of another type than the column's
        return rng.choice([True, "7", 7, 1.5, b"x", ["a"]])
    return text(rng) if TYPES[name] == "string" else number(rng)


def row(rng, wrong):
    return ("extra",) + tuple(value(rng, name, wrong) for name in POSITIONS)


def outcome(fn):
    try:
        return ("ok", fn())
    except ConversionError as exc:
        return ("error", type(exc), exc.codes, str(exc))
    except Exception as exc:  # noqa: BLE001 - any error must be the same one
        return ("error", type(exc))


def by_rows(bound, rows, positions):
    return [r for r in rows if bound.evaluate([r[p] for p in positions])]


@pytest.mark.parametrize("seed", range(300))
def test_select_means_exactly_what_evaluate_means(seed):
    rng = random.Random(seed)
    conditions = tuple(condition(rng) for _ in range(rng.randint(0, 3)))
    f = Filter(conditions=conditions, logic=rng.choice(("all", "any")))
    bound = f.bind(TYPES)
    positions = [POSITIONS[name] for name in bound.columns]
    wrong = seed % 3 == 0
    rows = [row(rng, wrong) for _ in range(rng.randint(0, 40))]
    expected = outcome(lambda: by_rows(bound, rows, positions))
    assert outcome(lambda: bound.select(rows, positions)) == expected
    assert outcome(lambda: bound.select(iter(rows), positions)) == expected


def test_a_batch_of_the_bound_types_is_not_evaluated_row_by_row(monkeypatch):
    bound = F.parse_where(["I > 1", "S in ['a', 'b']", "I / X >= 0.5", "'a' in U"], "any").bind(TYPES)
    positions = [POSITIONS[name] for name in bound.columns]
    rows = [("e", 2, 0, 1.0, "a", "ab"), ("e", None, 1, 0.0, "c", "zz"), ("e", 1, 1, 4.0, None, None)]
    expected = by_rows(bound, rows, positions)
    monkeypatch.setattr(BoundFilter, "evaluate", lambda self, values: pytest.fail("evaluated row by row"))
    assert bound.select(rows, positions) == expected == rows[:1]


def test_a_batch_with_a_value_of_another_type_raises_as_evaluate_does():
    bound = F.parse_where("I > 1").bind(TYPES)
    rows = [("e", 2, 0, 0.0, "a", "b"), ("e", "2", 0, 0.0, "a", "b")]
    with pytest.raises(ConversionError) as info:
        bound.select(rows, [1])
    assert info.value.codes == ("convert.type_mismatch",)
    with pytest.raises(ConversionError):  # a bool is not a number here either
        bound.select([("e", True)], [1])


def test_a_binding_made_by_hand_that_bind_would_refuse_is_evaluated_row_by_row():
    condition = F.parse_condition("A > 1")
    inconsistent = BoundFilter(filter=Filter(conditions=(condition,)), columns=("A",), types=("string",))
    rows = [("x",)]
    assert outcome(lambda: inconsistent.select(rows, [0])) == outcome(lambda: by_rows(inconsistent, rows, [0]))
    unknown = BoundFilter(filter=Filter(conditions=(condition,)), columns=("A",), types=("decimal",))
    assert outcome(lambda: unknown.select([(5,)], [0])) == outcome(lambda: by_rows(unknown, [(5,)], [0]))
    unbound = BoundFilter(filter=Filter(conditions=(condition,)), columns=("B",), types=("int",))
    assert outcome(lambda: unbound.select([(5,)], [0])) == outcome(lambda: by_rows(unbound, [(5,)], [0]))
    short = BoundFilter(filter=Filter(conditions=(condition,)), columns=("A",), types=())
    assert outcome(lambda: short.select([(5,)], [0])) == outcome(lambda: by_rows(short, [(5,)], [0]))


def test_rows_too_short_raise_as_reading_them_one_by_one_does():
    bound = F.parse_where("I > 1").bind(TYPES)
    assert outcome(lambda: bound.select([("e",)], [1])) == outcome(lambda: by_rows(bound, [("e",)], [1]))


def test_positions_must_match_the_bound_columns():
    bound = F.parse_where("I > 1").bind(TYPES)
    with pytest.raises(ValueError):
        bound.select([], [1, 2])
    with pytest.raises(ValueError):
        bound.select([], [True])


def test_no_condition_passes_every_row():
    bound = Filter(conditions=()).bind(TYPES)
    rows = [("a",), ("b",)]
    assert bound.select(rows, []) == rows and bound.select(iter(rows), []) == rows
