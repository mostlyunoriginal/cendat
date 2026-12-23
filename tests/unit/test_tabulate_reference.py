"""Reference tables for ``cendat.tabulate``, worked out by hand.

Each test builds a small result with chosen cells and compares the whole
tabulation with a table typed in as literals; the arithmetic is in the
comments. Every number in a tabulation is the exact value rounded once to
a float (counts without a weight, and sums of whole-number weights, are
exact integers), so a percentage written ``200 / 7`` below is the
correctly rounded value of 200/7.
"""

from __future__ import annotations

import pytest

from cendat.contracts import ConversionError, IncompleteResultError, QueryError, RunStateError, Tabulation
from cendat.contracts import errors as E
from cendat.contracts.filters import parse_where

from tabulate_kit import S, make  # noqa: F401  (make is a fixture)


def tabulate(*args, **kwargs):
    """``cendat.tabulate.tabulate``, imported when a test runs (so each test
    is collected, and fails, where the module is missing)."""
    from cendat.tabulate import tabulate as run

    return run(*args, **kwargs)


def left_out_code():
    from cendat.tabulate import LEFT_OUT_CODE

    return LEFT_OUT_CODE


COLS = ("n", "pct", "cumn", "cumpct")


def codes(exc_info):
    return exc_info.value.codes


# --------------------------------------------------------------------------
# Values: integer, float and text variables, in their effective types
# --------------------------------------------------------------------------


def test_an_integer_variable_is_counted_and_ordered_as_numbers(make):
    r = make(S("A:int", [(10,), (9,), (2,), (10,), (9,), (10,), (2,), (10,)]))
    t = tabulate(r, "A")
    assert isinstance(t, Tabulation)
    assert t.columns == ("A",) + COLS
    # 8 rows: 2 twice, 9 twice, 10 four times. As numbers 2 < 9 < 10 (as
    # text "10" would come first).
    # pct of 2: 2 of 8 = 25.0; of 10: 4 of 8 = 50.0. cumn 2, 4, 8.
    assert t.rows == (
        (2, 2, 25.0, 2, 25.0),
        (9, 2, 25.0, 4, 50.0),
        (10, 4, 50.0, 8, 100.0),
    )
    assert t.notices == () and t.excluded == () and t.sets == (0,) and t.digits == 1
    assert all(type(row[1]) is int and type(row[3]) is int for row in t.rows)


def test_a_text_variable_is_ordered_as_text(make):
    r = make(S("T:string", [("b",), ("a",), ("10",), ("9",), ("a",)]))
    t = tabulate(r, "T")
    # As text "10" < "9" < "a" < "b". N = 5: pct of "a" = 2 of 5 = 40.0.
    assert t.rows == (
        ("10", 1, 20.0, 1, 20.0),
        ("9", 1, 20.0, 2, 40.0),
        ("a", 2, 40.0, 4, 80.0),
        ("b", 1, 20.0, 5, 100.0),
    )


def test_a_float_variable_is_ordered_as_numbers(make):
    r = make(S("F:float", [(1.5,), (0.25,), (1.5,), (10.0,)]))
    t = tabulate(r, "F")
    # 0.25 < 1.5 < 10.0; N = 4: 1, 2, 1 -> 25, 50, 25.
    assert t.rows == (
        (0.25, 1, 25.0, 1, 25.0),
        (1.5, 2, 50.0, 3, 75.0),
        (10.0, 1, 25.0, 4, 100.0),
    )
    assert all(type(row[0]) is float for row in t.rows)


def test_minus_zero_and_zero_are_one_category_shown_as_zero(make):
    import math

    for rows in ([(-0.0,), (0.0,), (1.5,)], [(0.0,), (-0.0,), (1.5,)]):
        t = tabulate(make(S("F:float", rows)), "F")
        # 0.0 twice (2 of 3), 1.5 once (1 of 3)
        assert t.rows == ((0.0, 2, 200 / 3, 2, 200 / 3), (1.5, 1, 100 / 3, 3, 100.0))
        assert math.copysign(1.0, t.rows[0][0]) == 1.0


def test_two_variables(make):
    rows = [(1, "x"), (2, "x"), (1, "y"), (2, "x"), (1, "x"), (2, "y"), (1, "y"), (2, "x")]
    r = make(S("A:int T:string", rows))
    t = tabulate(r, "A", "T")
    assert t.columns == ("A", "T") + COLS
    # (1,x) 2, (1,y) 2, (2,x) 3, (2,y) 1; N = 8.
    # pct: 2/8 = 25.0, 2/8 = 25.0, 3/8 = 37.5, 1/8 = 12.5.
    # cumn 2, 4, 7, 8; cumpct 25, 50, 87.5, 100.
    assert t.rows == (
        (1, "x", 2, 25.0, 2, 25.0),
        (1, "y", 2, 25.0, 4, 50.0),
        (2, "x", 3, 37.5, 7, 87.5),
        (2, "y", 1, 12.5, 8, 100.0),
    )


def test_three_variables(make):
    rows = [(1, "x", 0.5), (2, "y", 0.5), (1, "x", 1.5), (1, "x", 0.5)]
    r = make(S("A:int T:string F:float", rows))
    t = tabulate(r, "A", "T", "F")
    # (1,x,0.5) 2, (1,x,1.5) 1, (2,y,0.5) 1; N = 4 -> 50, 25, 25.
    assert t.rows == (
        (1, "x", 0.5, 2, 50.0, 2, 50.0),
        (1, "x", 1.5, 1, 25.0, 3, 75.0),
        (2, "y", 0.5, 1, 25.0, 4, 100.0),
    )


# --------------------------------------------------------------------------
# Strata
# --------------------------------------------------------------------------


def test_a_stratum_comes_first_and_percentages_are_within_it(make):
    rows = [("s2", 3), ("s1", 1), ("s1", 2), ("s2", 1), ("s1", 2), ("s1", 1), ("s2", 3), ("s1", 2),
            ("s1", 2), ("s2", 3), ("s1", 1), ("s1", 2)]
    r = make(S("G:string A:int", rows))
    t = tabulate(r, "A", strat_by="G")
    assert t.columns == ("G", "A") + COLS
    # s1: A=1 three times, A=2 five times (N = 8): 3/8 = 37.5, 5/8 = 62.5.
    # s2: A=1 once, A=3 three times (N = 4): 1/4 = 25.0, 3/4 = 75.0.
    assert t.rows == (
        ("s1", 1, 3, 37.5, 3, 37.5),
        ("s1", 2, 5, 62.5, 8, 100.0),
        ("s2", 1, 1, 25.0, 1, 25.0),
        ("s2", 3, 3, 75.0, 4, 100.0),
    )


def test_a_null_stratum_is_a_stratum_of_its_own_sorted_last(make):
    r = make(S("G:string A:int", [(None, 1), ("s", 1), (None, 2), ("s", 1)]))
    t = tabulate(r, "A", strat_by="G")
    # s: A=1 twice (N = 2). null: A=1 once, A=2 once (N = 2).
    assert t.rows == (
        ("s", 1, 2, 100.0, 2, 100.0),
        (None, 1, 1, 50.0, 1, 50.0),
        (None, 2, 1, 50.0, 2, 100.0),
    )


# --------------------------------------------------------------------------
# Weights
# --------------------------------------------------------------------------


def test_weights_with_a_null_a_negative_and_fractional_values(make):
    rows = [("a", 2.5), ("b", None), ("a", 1.5), ("b", -1.0), ("c", 0.5), ("b", 3.0), ("c", 1.5)]
    r = make(S("T:string W:float", rows))
    t = tabulate(r, "T", weight_var="W")
    # a: 2.5 + 1.5 = 4.0; b: -1.0 + 3.0 = 2.0 (the null weight leaves its
    # row out); c: 0.5 + 1.5 = 2.0. Total 8.0.
    # pct 4/8 = 50.0, 2/8 = 25.0, 2/8 = 25.0; cumn 4.0, 6.0, 8.0.
    assert t.rows == (
        ("a", 4.0, 50.0, 4.0, 50.0),
        ("b", 2.0, 25.0, 6.0, 75.0),
        ("c", 2.0, 25.0, 8.0, 100.0),
    )
    assert t.excluded == (("null_weight", 1),)


def test_whole_number_weights_give_whole_number_counts(make):
    r = make(S("T:string W:int", [("x", 10), ("y", 30), ("x", None)]))
    t = tabulate(r, "T", weight_var="W")
    # x 10, y 30; N = 40: 10/40 = 25.0, 30/40 = 75.0.
    assert t.rows == (("x", 10, 25.0, 10, 25.0), ("y", 30, 75.0, 40, 100.0))
    assert all(type(row[1]) is int for row in t.rows)
    assert t.excluded == (("null_weight", 1),)


def test_weight_div_divides_the_counts_and_not_the_percentages(make):
    r = make(S("T:string W:int", [("x", 10), ("y", 30)]))
    t = tabulate(r, "T", weight_var="W", weight_div=2)
    # n: 10/2 = 5.0, 30/2 = 15.0; cumn 5.0, 20.0. pct still 10/40, 30/40.
    assert t.rows == (("x", 5.0, 25.0, 5.0, 25.0), ("y", 15.0, 75.0, 20.0, 100.0))
    t = tabulate(r, "T", weight_var="W", weight_div=0.5)
    # 10 / 0.5 = 20.0, 30 / 0.5 = 60.0, cumn 80.0.
    assert t.rows == (("x", 20.0, 25.0, 20.0, 25.0), ("y", 60.0, 75.0, 80.0, 100.0))


def test_a_stratum_whose_total_is_zero_has_null_percentages(make):
    rows = [("s1", "x", 2), ("s1", "y", -2), ("s2", "x", 1), ("s2", "x", 3)]
    r = make(S("G:string T:string W:int", rows))
    t = tabulate(r, "T", strat_by="G", weight_var="W")
    # s1: x 2, y -2, total 0: no percentage. s2: x 4 of 4 = 100.
    assert t.rows == (
        ("s1", "x", 2, None, 2, None),
        ("s1", "y", -2, None, 0, None),
        ("s2", "x", 4, 100.0, 4, 100.0),
    )
    assert t.excluded == (("null_weight", 0),)


@pytest.mark.parametrize("bad", [0, -1, -0.5, float("nan"), float("inf"), "2", True])
def test_a_weight_div_that_is_not_a_positive_number_is_refused(make, bad):
    r = make(S("T:string W:int", [("x", 1)]))
    with pytest.raises(ConversionError) as info:
        tabulate(r, "T", weight_var="W", weight_div=bad)
    assert codes(info) == (E.CONVERT_FAILED,)


def test_a_weight_div_without_a_weight_is_refused(make):
    r = make(S("T:string W:int", [("x", 1)]))
    with pytest.raises(ConversionError) as info:
        tabulate(r, "T", weight_div=2)
    assert codes(info) == (E.CONVERT_FAILED,)


def test_a_text_weight_is_refused(make):
    r = make(S("T:string W:string", [("x", "heavy")]))
    with pytest.raises(ConversionError) as info:
        tabulate(r, "T", weight_var="W")
    assert codes(info) == (E.CONVERT_TYPE_MISMATCH,)


# --------------------------------------------------------------------------
# Nulls in a variable
# --------------------------------------------------------------------------


def test_nulls_in_a_variable_are_a_category_sorted_last(make):
    r = make(S("A:int", [(1,), (None,), (2,), (None,), (1,)]))
    t = tabulate(r, "A")
    # 1 twice, 2 once, null twice; N = 5: 40.0, 20.0, 40.0.
    assert t.rows == (
        (1, 2, 40.0, 2, 40.0),
        (2, 1, 20.0, 3, 60.0),
        (None, 2, 40.0, 5, 100.0),
    )


def test_a_null_sorts_last_within_each_earlier_value(make):
    r = make(S("A:int T:string", [(None, "x"), (1, None), (1, "x"), (None, None)]))
    t = tabulate(r, "A", "T")
    # (1,x), (1,null), (null,x), (null,null): one each, 25.0.
    assert [row[:2] for row in t.rows] == [(1, "x"), (1, None), (None, "x"), (None, None)]
    assert [row[3] for row in t.rows] == [25.0] * 4


# --------------------------------------------------------------------------
# where
# --------------------------------------------------------------------------

#: Eight rows for the conditions. Ratios A / B:
#: r1 1/2 = 0.5, r2 2/2 = 1, r3 3/0 (zero denominator), r4 4/null,
#: r5 null/4, r6 5/10 = 0.5, r7 6/3 = 2, r8 2/8 = 0.25.
WHERE_ROWS = [
    (1, 2, "ax"),
    (2, 2, "bx"),
    (3, 0, "ay"),
    (4, None, "by"),
    (None, 4, "ax"),
    (5, 10, "cz"),
    (6, 3, None),
    (2, 8, "az"),
]


@pytest.fixture
def where_result(make):
    return make(S("A:int B:int T:string", WHERE_ROWS))


def quarters(*values):
    """One row each of four values: 25.0 each, cumulative 25 to 100."""
    return tuple((v, 1, 25.0, k + 1, 25.0 * (k + 1)) for k, v in enumerate(values))


def test_where_column_op_literal(where_result):
    t = tabulate(where_result, "T", where="A > 2")
    # A > 2: r3, r4, r6, r7 (r5's null A never satisfies): ay, by, cz, null.
    assert t.rows == quarters("ay", "by", "cz", None)


def test_where_literal_op_column(where_result):
    t = tabulate(where_result, "T", where="'a' in T")
    # T contains "a": r1 ax, r3 ay, r5 ax, r8 az; N = 4.
    assert t.rows == (("ax", 2, 50.0, 2, 50.0), ("ay", 1, 25.0, 3, 75.0), ("az", 1, 25.0, 4, 100.0))
    assert tabulate(where_result, "T", where="2 < A").rows == quarters("ay", "by", "cz", None)


def test_where_a_ratio(where_result):
    t = tabulate(where_result, "T", where="A / B >= 0.5")
    # r1 0.5, r2 1, r6 0.5, r7 2 pass; r3 (zero denominator), r4 and r5
    # (null) are false; r8 0.25 fails.
    assert t.rows == quarters("ax", "bx", "cz", None)


def test_a_ratio_whose_denominator_is_zero_or_null_is_false(where_result):
    t = tabulate(where_result, "T", where="A / B > 0")
    # r3 would be 3/0: false. r4, r5 null: false. Left: r1 ax, r2 bx,
    # r6 cz, r7 null, r8 az; N = 5, each 20.0.
    assert t.rows == (
        ("ax", 1, 20.0, 1, 20.0),
        ("az", 1, 20.0, 2, 40.0),
        ("bx", 1, 20.0, 3, 60.0),
        ("cz", 1, 20.0, 4, 80.0),
        (None, 1, 20.0, 5, 100.0),
    )


def test_where_in_lists_with_all_and_any(where_result):
    # any: A in {1, 5} gives r1, r6; T in {by, ay} gives r3, r4.
    t = tabulate(where_result, "T", where=["A in [1, 5]", "T in ['by', 'ay']"], logic="any")
    assert t.rows == quarters("ax", "ay", "by", "cz")
    # all: A not in {2} gives r1, r3, r4, r6, r7 (null A fails); T not in
    # {cz, ax} gives r2, r3, r4, r8 (a null T fails). Both: r3 ay, r4 by.
    t = tabulate(where_result, "T", where=["A not in [2]", "T not in ['cz', 'ax']"], logic="all")
    assert t.rows == (("ay", 1, 50.0, 1, 50.0), ("by", 1, 50.0, 2, 100.0))
    # the built-in functions all and any are accepted, as in 0.9
    assert tabulate(where_result, "T", where=["A in [1, 5]", "T in ['by', 'ay']"], logic=any).rows == quarters("ax", "ay", "by", "cz")


def test_a_null_never_satisfies_a_condition(where_result):
    t = tabulate(where_result, "T", where="T != 'zz'")
    # every row but r7 (null T): ax twice, ay, az, bx, by, cz; N = 7.
    assert t.rows == (
        ("ax", 2, 200 / 7, 2, 200 / 7),
        ("ay", 1, 100 / 7, 3, 300 / 7),
        ("az", 1, 100 / 7, 4, 400 / 7),
        ("bx", 1, 100 / 7, 5, 500 / 7),
        ("by", 1, 100 / 7, 6, 600 / 7),
        ("cz", 1, 100 / 7, 7, 100.0),
    )


def test_a_filter_object_is_accepted_in_place_of_text(where_result):
    f = parse_where(["A in [1, 5]", "T in ['by', 'ay']"], "any")
    assert tabulate(where_result, "T", where=f).rows == quarters("ax", "ay", "by", "cz")


def test_comparing_text_with_a_number_is_an_error_not_a_text_comparison(where_result):
    with pytest.raises(ConversionError) as info:
        tabulate(where_result, "T", where="T > 1")
    assert codes(info) == (E.CONVERT_TYPE_MISMATCH,)
    with pytest.raises(ConversionError):
        tabulate(where_result, "T", where="A == 'ax'")


def test_a_condition_is_parsed_never_run_as_code(where_result):
    with pytest.raises(QueryError) as info:
        tabulate(where_result, "T", where="__import__('os').getcwd() == 1")
    assert codes(info) == (E.QUERY_BAD_FILTER,)


def test_where_weights_and_strata_together(make):
    rows = [("s1", "x", 1, 4), ("s1", "y", 2, 4), ("s1", "x", 3, 8), ("s2", "y", 1, 6), ("s2", "y", 5, None),
            ("s2", "x", 5, 2)]
    r = make(S("G:string T:string A:int W:int", rows))
    t = tabulate(r, "T", strat_by="G", weight_var="W", where="A >= 2")
    # A >= 2: s1 y (4), s1 x (8), s2 y (null weight: left out, counted),
    # s2 x (2). s1: x 8, y 4, N = 12: 8/12, 4/12. s2: x 2 of 2.
    assert t.rows == (
        ("s1", "x", 8, 200 / 3, 8, 200 / 3),
        ("s1", "y", 4, 100 / 3, 12, 100.0),
        ("s2", "x", 2, 100.0, 2, 100.0),
    )
    assert t.excluded == (("null_weight", 1),)


# --------------------------------------------------------------------------
# Several vintages
# --------------------------------------------------------------------------


@pytest.fixture
def two_vintages(make):
    return make(S("A:int", [(1,), (1,), (2,), (2,)], vintage=2022), S("A:int", [(1,), (2,), (2,), (2,)], vintage=2023))


def test_two_vintages_are_pooled(two_vintages):
    t = tabulate(two_vintages, "A")
    # 1: 2 + 1 = 3, 2: 2 + 3 = 5; N = 8.
    assert t.rows == ((1, 3, 37.5, 3, 37.5), (2, 5, 62.5, 8, 100.0))
    assert t.sets == (0, 1) and t.notices == ()


def test_two_vintages_are_split_by_vintage_as_a_variable(two_vintages):
    t = tabulate(two_vintages, "vintage", "A")
    # (2022,1) 2, (2022,2) 2, (2023,1) 1, (2023,2) 3; N = 8.
    assert t.rows == (
        (2022, 1, 2, 25.0, 2, 25.0),
        (2022, 2, 2, 25.0, 4, 50.0),
        (2023, 1, 1, 12.5, 5, 62.5),
        (2023, 2, 3, 37.5, 8, 100.0),
    )


def test_two_vintages_are_split_by_vintage_as_the_stratum(two_vintages):
    t = tabulate(two_vintages, "A", strat_by="vintage")
    # 2022: 1 twice, 2 twice (N = 4). 2023: 1 once, 2 three times (N = 4).
    assert t.rows == (
        (2022, 1, 2, 50.0, 2, 50.0),
        (2022, 2, 2, 50.0, 4, 100.0),
        (2023, 1, 1, 25.0, 1, 25.0),
        (2023, 2, 3, 75.0, 4, 100.0),
    )


def test_context_columns_can_be_used_anywhere(make):
    r = make(S("A:int", [(1,), (2,), (2,)], dataset="acs/acs5"), S("A:int", [(1,)], dataset="acs/acs1"))
    assert tabulate(r, "product").rows == (("acs/acs1", 1, 25.0, 1, 25.0), ("acs/acs5", 3, 75.0, 4, 100.0))
    assert tabulate(r, "A", where="product == 'acs/acs1'").rows == ((1, 1, 100.0, 1, 100.0),)
    assert tabulate(r, "sumlev", "desc").rows == (("050", "county", 4, 100.0, 4, 100.0),)
    # the context weight: vintage (2023) is a whole number
    assert tabulate(r, "A", weight_var="vintage").rows[0][1] == 2 * 2023


def test_a_data_column_named_like_a_context_column_keeps_its_name(make):
    r = make(S("vintage:string", [("x",), ("y",)]))
    assert tabulate(r, "vintage").rows == (("x", 1, 50.0, 1, 50.0), ("y", 1, 50.0, 2, 100.0))
    # the context column is renamed as the exports name it
    assert tabulate(r, "vintage_ctx").rows == ((2023, 2, 100.0, 2, 100.0),)


# --------------------------------------------------------------------------
# Which sets are used
# --------------------------------------------------------------------------


@pytest.fixture
def uneven(make):
    return make(S("A:int T:string", [(1, "x"), (2, "y")], vintage=2023), S("A:int", [(1,), (1,)], vintage=2022))


def test_a_set_lacking_a_column_is_left_out_with_a_notice(uneven):
    t = tabulate(uneven, "T")
    assert t.rows == (("x", 1, 50.0, 1, 50.0), ("y", 1, 50.0, 2, 100.0))
    assert t.sets == (0,)
    (notice,) = t.notices
    assert notice.code == left_out_code() and "Set 1" in notice.message and "T" in notice.message
    # A is in both: 1 three times, 2 once.
    t = tabulate(uneven, "A")
    assert t.sets == (0, 1) and t.notices == () and t.rows == ((1, 3, 75.0, 3, 75.0), (2, 1, 25.0, 4, 100.0))


def test_a_set_lacking_a_column_of_a_condition_is_left_out(uneven):
    t = tabulate(uneven, "A", where="T == 'x'")
    assert t.sets == (0,) and len(t.notices) == 1 and t.rows == ((1, 1, 100.0, 1, 100.0),)


def test_sets_restricts_the_candidates_first(uneven):
    t = tabulate(uneven, "A", sets=[1])
    assert t.sets == (1,) and t.rows == ((1, 2, 100.0, 2, 100.0),) and t.notices == ()
    with pytest.raises(ConversionError) as info:
        tabulate(uneven, "T", sets=[1])  # the only candidate lacks T
    assert codes(info) == (E.CONVERT_FAILED,)


def test_a_column_every_set_lacks_is_an_error(uneven):
    with pytest.raises(ConversionError) as info:
        tabulate(uneven, "Z")
    assert codes(info) == (E.CONVERT_FAILED,) and "Z" in str(info.value)


def test_no_set_with_every_column_is_an_error(make):
    r = make(S("A:int", [(1,)], vintage=2022), S("T:string", [("x",)], vintage=2023))
    with pytest.raises(ConversionError) as info:
        tabulate(r, "A", "T")
    assert codes(info) == (E.CONVERT_FAILED,)


def test_the_same_geography_twice_is_refused_until_one_set_is_chosen(make):
    r = make(S("A:int", [(1,), (2,)]), S("B:int", [(5,), (6,)]))
    # A and B are each in one set: nothing is counted twice.
    assert tabulate(r, "A").sets == (0,) and tabulate(r, "B").sets == (1,)
    # county is in both sets, which cover the same two counties
    with pytest.raises(ConversionError) as info:
        tabulate(r, "county")
    assert codes(info) == (E.CONVERT_FAILED,) and "sets=" in str(info.value)
    t = tabulate(r, "county", sets=[1])
    assert t.rows == (("001", 1, 50.0, 1, 50.0), ("002", 1, 50.0, 2, 100.0))


def test_a_set_whose_every_request_failed_is_incomplete(make):
    r = make(S("A:int", [(1,)], vintage=2023), S("A:int", [(2,)], vintage=2022, fail_all=True))
    assert r[1].state == "unresolved" and r[1].n_rows == 0
    with pytest.raises(IncompleteResultError):
        tabulate(r, "A")
    t = tabulate(r, "A", allow_incomplete=True)
    assert t.sets == (0, 1) and t.rows == ((1, 1, 100.0, 1, 100.0),)
    assert [n.code for n in t.notices] == [E.RESULT_INCOMPLETE]


# --------------------------------------------------------------------------
# Empty, incomplete, closed
# --------------------------------------------------------------------------


def test_no_row_left_is_an_empty_table_not_an_error(where_result):
    t = tabulate(where_result, "T", where="A > 100")
    assert t.rows == () and t.columns == ("T",) + COLS and t.sets == (0,)
    t = tabulate(where_result, "T", where="A > 100", weight_var="B")
    assert t.rows == () and t.excluded == (("null_weight", 0),)


def test_an_incomplete_set_is_refused_unless_acknowledged(make):
    r = make(S("A:int", [(1,), (2,)], lost=[(9,)]))
    assert r[0].state == "partial"
    with pytest.raises(IncompleteResultError) as info:
        tabulate(r, "A")
    assert codes(info) == (E.RESULT_INCOMPLETE,)
    t = tabulate(r, "A", allow_incomplete=True)
    # what arrived: 1 and 2; the lost row 9 is not there.
    assert t.rows == ((1, 1, 50.0, 1, 50.0), (2, 1, 50.0, 2, 100.0))
    (notice,) = t.notices
    assert notice.code == E.RESULT_INCOMPLETE and "0" in notice.message


def test_an_incomplete_set_that_is_left_out_does_not_count(make):
    r = make(S("A:int", [(1,)], vintage=2023), S("B:int", [(2,)], vintage=2022, lost=[(3,)]))
    assert tabulate(r, "A").sets == (0,)


def test_a_closed_result_is_refused(make):
    r = make(S("A:int", [(1,)]))
    r.close()
    with pytest.raises(RunStateError) as info:
        tabulate(r, "A")
    assert codes(info) == (E.RUN_BAD_STATE,)


# --------------------------------------------------------------------------
# digits and argument checks
# --------------------------------------------------------------------------


def test_digits_is_for_display_only(make):
    r = make(S("A:int", [(1,), (2,), (2,)]))
    t = tabulate(r, "A", digits=3)
    assert t.digits == 3
    # 1 of 3 = 33.333333333333336 (not rounded to 33.333)
    assert t.rows == ((1, 1, 100 / 3, 1, 100 / 3), (2, 2, 200 / 3, 3, 100.0))


@pytest.mark.parametrize("kwargs", [
    {},  # no variable
    {"variables": ("A", "A")},
    {"variables": ("A",), "strat_by": "A"},
    {"variables": ("",)},
    {"variables": (1,)},
    {"variables": ("n",)},
    {"variables": ("A",), "strat_by": "pct"},
    {"variables": ("A",), "digits": -1},
    {"variables": ("A",), "digits": 1.5},
    {"variables": ("A",), "digits": True},
    {"variables": ("A",), "allow_incomplete": "yes"},
    {"variables": ("A",), "sets": [5]},
    {"variables": ("A",), "sets": [0, 0]},
    {"variables": ("A",), "sets": "0"},
    {"variables": ("A",), "weight_var": 3},
    {"variables": ("A",), "progress": 3},
    {"variables": ("A",), "cancel": object()},
])
def test_arguments_are_checked(make, kwargs):
    r = make(S("A:int n:int", [(1, 1)]))
    variables = kwargs.pop("variables", ())
    with pytest.raises(ConversionError) as info:
        tabulate(r, *variables, **kwargs)
    assert codes(info)[0] == E.CONVERT_FAILED


def test_a_bad_logic_is_refused(make):
    r = make(S("A:int", [(1,)]))
    with pytest.raises(QueryError):
        tabulate(r, "A", where="A > 0", logic="most")
    with pytest.raises(ConversionError):
        tabulate(r, "A", where=parse_where("A > 0"), logic="any")
