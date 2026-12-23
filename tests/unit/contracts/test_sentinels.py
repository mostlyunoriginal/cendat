"""The Census Bureau's "no figure" codes and the products that have them."""

import pytest

from cendat.contracts.sentinels import SENTINELS, Sentinel, is_sentinel, sentinels_for

TABLE = {
    -666666666: "-",
    -999999999: "N",
    -888888888: "(X)",
    -222222222: "**",
    -333333333: "***",
    -555555555: "*****",
}


def test_the_table_is_exactly_the_six_acs_codes():
    assert isinstance(SENTINELS, tuple) and len(SENTINELS) == 6
    assert {s.value: s.symbol for s in SENTINELS} == TABLE
    for s in SENTINELS:
        assert isinstance(s, Sentinel) and isinstance(s.value, int) and s.meaning
        value, symbol, meaning = s  # a record of three fields
        assert (value, symbol, meaning) == (s.value, s.symbol, s.meaning)


@pytest.mark.parametrize("path", ["acs/acs5", "acs/acs1", "acs/acs5/subject", "acs/acs1/profile", "acs/acs5/cprofile",
                                  "ACS/ACS5", " acs/acs5 "])
def test_acs_aggregate_products_have_them(path):
    assert sentinels_for(path) == frozenset(TABLE)


@pytest.mark.parametrize("path", ["acs/acs1/pums", "acs/acs5/pums", "acs/acs1/pumspr", "dec/pl", "dec/dhc", "pep/population",
                                  "timeseries/eits", "cbp", "acs", "", "xacs/acs5"])
def test_every_other_product_has_none(path):
    assert sentinels_for(path) == frozenset()


def test_a_product_path_is_text():
    with pytest.raises(TypeError):
        sentinels_for(None)


@pytest.mark.parametrize("value", [*TABLE, *(float(v) for v in TABLE)])
def test_an_int_or_a_float_equal_to_a_code_is_a_sentinel(value):
    assert is_sentinel(value) and is_sentinel(value, "acs/acs5")
    assert not is_sentinel(value, "dec/pl") and not is_sentinel(value, "acs/acs1/pums")


@pytest.mark.parametrize("value", [True, False, "-666666666", None, -666666666.5, 0, -1, float("nan"), b"-666666666",
                                   -666666667])
def test_anything_else_is_not(value):
    assert not is_sentinel(value) and not is_sentinel(value, "acs/acs5")
