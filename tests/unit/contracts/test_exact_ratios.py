"""A ratio of two whole numbers is compared exactly with a whole number,
whatever their size; with a decimal literal, by the rules of floating
point, as before."""

import pytest

from cendat.contracts import parse_where


def passes(text, row):
    return parse_where([text]).evaluate(row)


def bound_passes(text, a, b):
    bound = parse_where([text]).bind({"A": "int", "B": "int"})
    pick = {"A": a, "B": b}
    return bound.evaluate(tuple(pick[c] for c in bound.columns))


BIG = 2**53


@pytest.mark.parametrize(
    "text, a, b, expected",
    [
        ("A / B > 1", BIG + 1, BIG, True),  # (2**53 + 1) / 2**53 is more than 1, though a float says 1.0
        ("A / B == 1", BIG + 1, BIG, False),
        ("A / B != 1", BIG + 1, BIG, True),
        ("A / B <= 1", BIG + 1, BIG, False),
        ("A / B > 0", 1, 10**500, True),  # 1 / 10**500 is more than 0, though a float says 0.0
        ("A / B < 0", -1, 10**500, True),
        ("A / B >= 1", BIG, BIG, True),
        ("A / B < 1", BIG - 1, BIG, True),
        ("A / B > 2", 10**400 + 1, 5 * 10**399, True),  # too large for a float either way
        ("A / B == 2", 10**400, 5 * 10**399, True),
        ("A / B > 1", -(BIG + 1), -BIG, True),  # a negative denominator turns the comparison around
        ("A / B < -1", BIG + 1, -BIG, True),
        ("A / B in [1, 2]", BIG + 1, BIG, False),
        ("A / B in [1, 2]", 2 * BIG, BIG, True),
        ("A / B not in [1, 2]", BIG + 1, BIG, True),
        ("A / B in [1, 0.5]", 1, 2, True),  # a decimal member keeps float rules
        ("A / B in [0.1]", 1, 10, True),
        ("A / B > 0.5", 1, 2, False),
        ("A / B >= 0.5", 1, 2, True),
        ("A / B > 1", 3, 0, False),  # a zero denominator is false, as before
    ],
    ids=lambda v: f"{len(str(abs(v)))} digits" if isinstance(v, int) and abs(v) > 10**20 else str(v),
)
def test_a_ratio_of_whole_numbers_is_compared_exactly(text, a, b, expected):
    assert passes(text, {"A": a, "B": b}) is expected
    assert bound_passes(text, a, b) is expected


def test_a_ratio_with_a_decimal_operand_keeps_float_rules():
    assert passes("A / B == 0.1", {"A": 1.0, "B": 10}) is True
    assert passes("A / B > 1", {"A": float(BIG + 1), "B": BIG}) is False  # the float numerator is already 2**53


def test_text_is_still_refused():
    from cendat.contracts import CendatError, ConversionError

    with pytest.raises(CendatError):
        passes("A / B > 'x'", {"A": 1, "B": 2})
    with pytest.raises(ConversionError):
        passes("A / B > 1", {"A": "1", "B": 2})
