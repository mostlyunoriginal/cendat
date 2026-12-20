"""The where grammar on hostile and awkward input: numbers of any length,
bounds, the leading-zero rule, column names that need quoting, and filters
bound to a table before any row is read."""

import json
import random

import pytest

from cendat.contracts import (
    ColumnRef,
    Condition,
    Constant,
    ConversionError,
    Filter,
    QueryError,
    QueryFileError,
    Ratio,
    parse_condition,
    parse_where,
)
from cendat.contracts import filters as F


def refused(text):
    with pytest.raises(QueryError) as info:
        parse_condition(text)
    assert info.value.codes == ("query.bad_filter",)


# --------------------------------------------------------------------------
# Numbers of any length
# --------------------------------------------------------------------------


@pytest.mark.parametrize("digits", [F.MAX_LITERAL_DIGITS + 1, 400, 5000])
def test_a_whole_number_too_long_is_refused_with_the_filter_code(digits):
    refused("A > " + "9" * digits)
    refused("A in [1, -" + "9" * digits + "]")
    refused("9" * digits + " < A")


def test_the_longest_whole_number_is_read_exactly():
    text = "9" * F.MAX_LITERAL_DIGITS
    c = parse_condition(f"A > -{text}")
    assert c.right.value == -int(text) and parse_condition(str(c)) == c
    assert Condition.from_json(json.dumps(c.to_json())) == c


@pytest.mark.parametrize("text", ["A > 1" + "0" * 400 + ".5", "A > 1e400", "A < -9" * 1 + "9" * 500 + ".0"])
def test_a_float_that_overflows_is_refused(text):
    refused(text)


@pytest.mark.parametrize("value", [10**400, -(10**F.MAX_LITERAL_DIGITS), [1, 10**400]])
def test_the_json_reader_refuses_long_numbers_with_its_own_error(value):
    doc = parse_where("A in [1]" if isinstance(value, list) else "A > 1").to_json()
    doc["conditions"][0]["right"]["value"] = value
    for data in (doc, json.dumps(doc)):
        with pytest.raises(QueryFileError):
            Filter.from_json(data)
        with pytest.raises(QueryFileError):
            Condition.from_json(doc["conditions"][0] if data is doc else json.dumps(doc["conditions"][0]))


def test_json_text_with_a_number_python_will_not_read_is_refused():
    text = '{"kind": "condition", "left": {"kind": "column", "name": "A"}, "op": ">", "right": {"kind": "constant", "value": ' + "9" * 5000 + "}}"
    with pytest.raises(QueryFileError):
        Condition.from_json(text)


def test_constants_agree_with_the_parser():
    with pytest.raises(QueryError):
        Constant(value=10**F.MAX_LITERAL_DIGITS)
    with pytest.raises(QueryError):
        Constant(value="text\ud800")
    ok = Constant(value=10**F.MAX_LITERAL_DIGITS - 1)
    c = Condition(left=ColumnRef(name="A"), op="==", right=ok)
    assert parse_condition(str(c)) == c


# --------------------------------------------------------------------------
# Bounds
# --------------------------------------------------------------------------


def test_the_number_of_conditions_is_bounded():
    with pytest.raises(QueryError):
        parse_where(["A > 1"] * (F.MAX_CONDITIONS + 1))
    with pytest.raises(QueryError):
        Filter(conditions=(parse_condition("A > 1"),) * (F.MAX_CONDITIONS + 1))
    doc = Filter(conditions=(parse_condition("A > 1"),)).to_json()
    doc["conditions"] = doc["conditions"] * (F.MAX_CONDITIONS + 1)
    with pytest.raises(QueryFileError):
        Filter.from_json(doc)
    assert len(parse_where(["A > 1"] * F.MAX_CONDITIONS).conditions) == F.MAX_CONDITIONS


def test_a_list_is_bounded():
    with pytest.raises(QueryError):
        Constant(value=tuple(range(F.MAX_LIST_ITEMS + 1)))
    doc = parse_where("A in [1]").to_json()
    doc["conditions"][0]["right"]["value"] = list(range(F.MAX_LIST_ITEMS + 1))
    with pytest.raises(QueryFileError):
        Filter.from_json(doc)


def test_the_total_text_is_bounded():
    one = "A > " + "1" * 90 + " " * 9000
    with pytest.raises(QueryError) as info:
        parse_where([one] * (F.MAX_WHERE_LENGTH // len(one) + 1))
    assert info.value.codes == ("query.bad_filter",)


def test_membership_goes_through_a_set_and_keeps_its_meaning():
    c = Condition(left=ColumnRef(name="A"), op="in", right=Constant(value=tuple(range(F.MAX_LIST_ITEMS))))
    assert isinstance(c.right._members[0], frozenset)
    assert c.evaluate({"A": 9_999}) and c.evaluate({"A": 5.0}) and not c.evaluate({"A": 10_000})
    mixed = parse_condition("A in [1, -0.0, 'x']")
    with pytest.raises(ConversionError):
        mixed.evaluate({"A": 1})
    assert parse_condition("A not in [0]").evaluate({"A": -0.0}) is False
    assert parse_condition("A in []").evaluate({"A": "x"}) is False


# --------------------------------------------------------------------------
# The leading-zero rule
# --------------------------------------------------------------------------


@pytest.mark.parametrize("number", ["00", "000", "0_0", "0_0_0", "00_1", "0_1", "01", "00.5", "007.5", "00e3"])
def test_every_spelling_of_a_zero_prefixed_number_is_refused(number):
    refused(f"A == {number}")
    refused(f"A in [{number}]")


@pytest.mark.parametrize("number, value", [("0", 0), ("0.5", 0.5), ("0e3", 0.0), ("10_0", 100), (".5", 0.5), ("1_0.0_5", 10.05)])
def test_numbers_that_do_not_start_with_a_needless_zero_are_read(number, value):
    assert parse_condition(f"A == {number}").right.value == value


# --------------------------------------------------------------------------
# Column names that are not plain identifiers
# --------------------------------------------------------------------------

AWKWARD = [
    "county subdivision",
    "metropolitan statistical area/micropolitan statistical area",
    "state (or part)",
    "123",
    "1_000",
    "1e5",
    "in",
    "not",
    "a`b",
    "back\\slash",
    "`",
    "trailing ",
    "é",
]


@pytest.mark.parametrize("name", AWKWARD)
def test_awkward_column_names_round_trip_in_every_form(name):
    col = ColumnRef(name=name)
    assert str(col).startswith("`") and str(col).endswith("`")
    for c in (
        Condition(left=col, op="==", right=Constant(value="001")),
        Condition(left=col, op="in", right=Constant(value=(1, "x"))),
        Condition(left=Constant(value="CDP"), op="not in", right=col),
        Condition(left=Constant(value=5), op="<", right=col),
        Condition(left=Ratio(numerator=col, denominator=col), op=">=", right=Constant(value=0.5)),
    ):
        assert parse_condition(str(c)) == c
        assert Condition.from_json(json.dumps(c.to_json())) == c


@pytest.mark.parametrize("name", ["NAME", "B01001_001E", "2020_POP", "001E", "notes", "index", "x1e"])
def test_plain_names_are_written_bare(name):
    assert str(ColumnRef(name=name)) == name
    assert parse_condition(f"{name} > 1").left == ColumnRef(name=name)


def test_quoted_names_parse_and_cannot_be_mistaken_for_text():
    c = parse_condition("`county subdivision` == 'county subdivision'")
    assert c.left == ColumnRef(name="county subdivision") and c.right == Constant(value="county subdivision")
    assert parse_condition("'x' in `my col`").right == ColumnRef(name="my col")
    assert parse_condition("`a` / `b c` > 1").left == Ratio(numerator=ColumnRef(name="a"), denominator=ColumnRef(name="b c"))
    for bad in ("`open > 1", "`a\\q` > 1", "`` > 1", "`a\nb` > 1"):
        refused(bad)


def test_every_representable_name_round_trips():
    rng = random.Random(20261219)
    alphabet = "aZ09_ `\\/().,'\"-é"
    for _ in range(1500):
        name = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 8)))
        c = Condition(left=ColumnRef(name=name), op=rng.choice(F.OPERATORS[:6]), right=Constant(value=rng.choice([1, "t", 2.5])))
        assert parse_condition(str(c)) == c


# --------------------------------------------------------------------------
# Binding a filter to a table
# --------------------------------------------------------------------------

TYPES = {"AGEP": "int", "NAME": "string", "A": "float", "B": "int", "county subdivision": "string"}


def test_binding_checks_names_and_types_before_any_row():
    f = parse_where(["AGEP > 17", "'CDP' not in NAME", "A / B >= 0.5", "`county subdivision` == '001'"])
    bound = f.bind(TYPES)
    assert bound.columns == ("AGEP", "NAME", "A", "B", "county subdivision")
    assert bound.evaluate((30, "Dover city", 1.0, 2, "001")) is True
    assert bound.evaluate((None, None, None, None, None)) is False


def test_binding_reports_every_missing_column_and_mismatch_at_once():
    f = parse_where(["AGEP > 17", "MISSING == 1", "NAME > 3", "X / NAME > 1"])
    with pytest.raises(ConversionError) as info:
        f.bind(TYPES)
    assert info.value.codes == ("convert.failed", "convert.type_mismatch", "convert.failed")
    assert [i.path[:2] for i in info.value.issues] == [("where", 1), ("where", 2), ("where", 3)]


def test_a_bound_filter_never_meets_a_missing_column_or_a_mismatch_part_way():
    rng = random.Random(7)
    f = parse_where(["AGEP > 17", "'x' in NAME", "A / B in [0.5, 2]"], logic="any")
    bound = f.bind(TYPES)
    for _ in range(500):
        row = (rng.choice([None, rng.randint(0, 99)]), rng.choice([None, "x", "y"]), rng.choice([None, 1.0, 2.5]),
               rng.choice([None, 0, 2]))
        bound.evaluate(row)  # never raises
    with pytest.raises(ConversionError) as info:
        bound.evaluate(("30", "x", 1.0, 2))  # not a row of the bound types
    assert info.value.codes == ("convert.type_mismatch",)
    with pytest.raises(ValueError):
        bound.evaluate((1, 2))


def test_binding_needs_a_mapping_of_known_types():
    with pytest.raises(QueryError):
        parse_where("A > 1").bind({"A": "decimal"})
    with pytest.raises(QueryError):
        parse_where("A > 1").bind(["A"])


@pytest.mark.parametrize("logic, row", [("all", {"A": 0}), ("any", {"A": 5})])
def test_short_circuit_does_not_hide_a_missing_column(logic, row):
    f = parse_where(["A > 1", "B > 1"], logic=logic)
    with pytest.raises(ConversionError) as info:
        f.evaluate(row)
    assert info.value.codes == ("convert.failed",)
