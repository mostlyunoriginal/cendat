"""The text and the data frames of a tabulation.

``format_tabulation`` writes the table 0.9's ``CenDatResponse.tabulate``
printed (a polars frame under fixed display options). Where 0.9 and 1.0
agree on the numbers the text is compared with 0.9's output itself, kept
below as the exact text 0.9 printed for the same rows; where the rules
differ (nulls sort last now), the layout is compared with polars printing
the same table under 0.9's options.
"""

from __future__ import annotations

import io
import sys

import pytest

from cendat.contracts import ConversionError, Tabulation
from cendat.contracts import errors as E

from tabulate_kit import S, make  # noqa: F401  (make is a fixture)


def tab():
    import cendat.tabulate as module

    return module


# What 0.9's ``CenDatResponse.tabulate`` printed for the rows of the tests
# below (each row given as API text, in a set of ACS 5-year 2023 counties),
# captured by running 0.9 and kept verbatim.

OLD_ONE_INTEGER = """\
shape: (3, 5)
┌────┬───┬──────┬──────┬────────┐
│  A ┆ n ┆  pct ┆ cumn ┆ cumpct │
╞════╪═══╪══════╪══════╪════════╡
│  2 ┆ 2 ┆ 25.0 ┆    2 ┆   25.0 │
│  9 ┆ 2 ┆ 25.0 ┆    4 ┆   50.0 │
│ 10 ┆ 4 ┆ 50.0 ┆    8 ┆  100.0 │
└────┴───┴──────┴──────┴────────┘
"""

OLD_STRATUM_AND_TWO_VARIABLES = """\
shape: (5, 7)
┌────┬───┬───┬───┬───────┬──────┬────────┐
│  G ┆ A ┆ T ┆ n ┆   pct ┆ cumn ┆ cumpct │
╞════╪═══╪═══╪═══╪═══════╪══════╪════════╡
│ s1 ┆ 1 ┆ y ┆ 2 ┆ 40.00 ┆    2 ┆  40.00 │
│ s1 ┆ 2 ┆ x ┆ 2 ┆ 40.00 ┆    4 ┆  80.00 │
│ s1 ┆ 2 ┆ y ┆ 1 ┆ 20.00 ┆    5 ┆ 100.00 │
│ s2 ┆ 1 ┆ x ┆ 1 ┆ 33.33 ┆    1 ┆  33.33 │
│ s2 ┆ 3 ┆ x ┆ 2 ┆ 66.67 ┆    3 ┆ 100.00 │
└────┴───┴───┴───┴───────┴──────┴────────┘
"""

OLD_WEIGHTS = """\
shape: (3, 5)
┌───┬───────────────┬────────┬───────────────┬─────────┐
│ T ┆             n ┆    pct ┆          cumn ┆  cumpct │
╞═══╪═══════════════╪════════╪═══════════════╪═════════╡
│ a ┆ 1,235,567.500 ┆ 92.512 ┆ 1,235,567.500 ┆  92.512 │
│ b ┆         2.250 ┆  0.000 ┆ 1,235,569.750 ┆  92.513 │
│ c ┆    99,999.750 ┆  7.487 ┆ 1,335,569.500 ┆ 100.000 │
└───┴───────────────┴────────┴───────────────┴─────────┘
"""

OLD_WHOLE_NUMBER_WEIGHTS = """\
shape: (2, 5)
┌───┬───────┬─────┬───────┬────────┐
│ T ┆     n ┆ pct ┆  cumn ┆ cumpct │
╞═══╪═══════╪═════╪═══════╪════════╡
│ a ┆ 2,500 ┆  50 ┆ 2,500 ┆     50 │
│ b ┆ 2,500 ┆  50 ┆ 5,000 ┆    100 │
└───┴───────┴─────┴───────┴────────┘
"""

OLD_FOUR_DIGIT_INTEGERS = """\
shape: (3, 5)
┌────────┬───┬──────┬──────┬────────┐
│      Y ┆ n ┆  pct ┆ cumn ┆ cumpct │
╞════════╪═══╪══════╪══════╪════════╡
│  1,990 ┆ 2 ┆ 50.0 ┆    2 ┆   50.0 │
│  2,001 ┆ 1 ┆ 25.0 ┆    3 ┆   75.0 │
│ 12,345 ┆ 1 ┆ 25.0 ┆    4 ┆  100.0 │
└────────┴───┴──────┴──────┴────────┘
"""


def polars_print(t):
    """The table printed by polars under 0.9's display options."""
    pl = pytest.importorskip("polars")
    with pl.Config(float_precision=t.digits, set_tbl_rows=-1, set_tbl_cols=-1, set_tbl_width_chars=-1,
                   set_thousands_separator=",", set_tbl_hide_column_data_types=True, set_tbl_cell_alignment="RIGHT"):
        return str(tab().tabulation_to_polars(t))


# --------------------------------------------------------------------------
# The text matches 0.9's
# --------------------------------------------------------------------------


def test_one_integer_variable_prints_as_0_9_printed_it(make):
    data = [(10,), (9,), (2,), (10,), (9,), (10,), (2,), (10,)]
    t = tab().tabulate(make(S("A:int", data)), "A")
    expected = OLD_ONE_INTEGER
    assert tab().format_tabulation(t) + "\n" == expected
    assert expected.startswith("shape: (3, 5)\n")


def test_a_stratum_and_two_variables_print_as_0_9_printed_them(make):
    data = [("s2", 3, "x"), ("s1", 1, "y"), ("s1", 2, "x"), ("s2", 1, "x"), ("s1", 2, "y"), ("s1", 1, "y"),
            ("s2", 3, "x"), ("s1", 2, "x")]
    t = tab().tabulate(make(S("G:string A:int T:string", data)), "A", "T", strat_by="G", digits=2)
    expected = OLD_STRATUM_AND_TWO_VARIABLES
    assert tab().format_tabulation(t) + "\n" == expected


def test_weights_and_thousands_separators_print_as_0_9_printed_them(make):
    data = [("a", 1234567.5), ("b", 2.25), ("a", 1000.0), ("c", 99999.75)]
    t = tab().tabulate(make(S("T:string W:float", data)), "T", weight_var="W", digits=3)
    expected = OLD_WEIGHTS
    assert tab().format_tabulation(t) + "\n" == expected
    assert "1,235,567.500" in expected


def test_whole_number_weights_and_no_decimals_print_as_0_9_printed_them(make):
    data = [("a", 1500), ("b", 2500), ("a", 1000)]
    t = tab().tabulate(make(S("T:string W:int", data)), "T", weight_var="W", digits=0)
    expected = OLD_WHOLE_NUMBER_WEIGHTS
    assert tab().format_tabulation(t) + "\n" == expected


# --------------------------------------------------------------------------
# The layout matches polars' under 0.9's options where 1.0's rules differ
# --------------------------------------------------------------------------


def test_nulls_and_null_percentages_are_laid_out_as_polars_lays_them_out(make):
    data = [("s1", "x", 2), ("s1", None, -2), (None, "x", 1), ("s2", "y", 3)]
    t = tab().tabulate(make(S("G:string T:string W:int", data)), "T", strat_by="G", weight_var="W")
    assert any(row[3] is None for row in t.rows) and t.rows[-1][0] is None
    assert tab().format_tabulation(t) == polars_print(t)


def test_an_empty_table_is_laid_out_as_polars_lays_it_out(make):
    t = tab().tabulate(make(S("A:int", [(1,)])), "A", where="A > 5")
    text = tab().format_tabulation(t)
    assert text.splitlines()[0] == "shape: (0, 5)" and len(text.splitlines()) == 5
    pl = pytest.importorskip("polars")
    with pl.Config(set_tbl_hide_column_data_types=True, set_tbl_cell_alignment="RIGHT"):
        frame = pl.DataFrame({c: [] for c in t.columns})
        assert text == str(frame)


def test_long_text_is_cut_as_polars_cuts_it(make):
    long = "x" * 31
    data = [("x" * 30,), (long,), ("y",)]
    t = tab().tabulate(make(S("T:string", data)), "T")
    text = tab().format_tabulation(t)
    assert "x" * 30 + "\u2026" in text and long not in text
    assert text == polars_print(t)


def test_a_four_digit_integer_variable_differs_from_0_9_only_in_its_separator(make):
    # The one difference from 0.9: a category is printed plainly (1990), where
    # 0.9 printed it as a quantity (1,990). The layout and the count columns
    # are 0.9's.
    data = [(1990,), (2001,), (1990,), (12345,)]
    t = tab().tabulate(make(S("Y:int", data)), "Y")
    new = tab().format_tabulation(t).splitlines()
    old = OLD_FOUR_DIGIT_INTEGERS.splitlines()
    assert len(new) == len(old) and new[0] == old[0]
    for a, b in zip(new[4:-1], old[4:-1]):
        new_cells = [c.strip() for c in a.strip("\u2502").split("\u2506")]
        old_cells = [c.strip() for c in b.strip("\u2502").split("\u2506")]
        assert new_cells[1:] == old_cells[1:]  # n, pct, cumn, cumpct
        assert new_cells[0] == old_cells[0].replace(",", "")
    assert "1990" in new[4] and "12345" in new[6] and "1,990" in old[4]


def test_vintage_as_a_variable_and_as_the_stratum_prints_plainly(make):
    r = make(S("A:int", [(1,), (2,)], vintage=2022), S("A:int", [(1,)], vintage=2023))
    text = tab().format_tabulation(tab().tabulate(r, "vintage"))
    assert "2022" in text and "2023" in text and "2,02" not in text
    text = tab().format_tabulation(tab().tabulate(r, "A", strat_by="vintage"))
    assert "\u2502    2022 \u2506" in text and "2,02" not in text


def test_counts_keep_their_separators_and_float_categories_are_not_rounded(make):
    data = [(1234.0, 1500), (0.25, 2500)]
    t = tab().tabulate(make(S("F:float W:int", data)), "F", weight_var="W", digits=1)
    text = tab().format_tabulation(t)
    assert " 0.25 " in text and " 1234.0 " in text  # categories as written, not 0.2 or 1,234.0
    assert " 2,500 " in text and " 4,000 " in text  # n and cumn with separators


# --------------------------------------------------------------------------
# Decided display rules
# --------------------------------------------------------------------------


def table_of(rows, columns=("T",), digits=1):
    return Tabulation(columns=tuple(columns) + ("n", "pct", "cumn", "cumpct"), rows=rows, digits=digits)


def test_digits_rounds_only_the_display():
    t = table_of([("a", 1, 100 / 3, 1, 100 / 3)], digits=2)
    assert "33.33" in tab().format_tabulation(t) and t.rows[0][2] == 100 / 3


def test_a_control_character_is_an_escape_and_every_row_is_one_line():
    t = table_of([("a\nb\tc\u202e", 1, 100.0, 1, 100.0)])
    lines = tab().format_tabulation(t).splitlines()
    assert len(lines) == 6 and "a\\nb\\tc\\u202e" in lines[4]


def test_wide_characters_take_two_columns():
    t = table_of([("\u6f22\u5b57", 1, 50.0, 1, 50.0), ("ab", 1, 50.0, 2, 100.0)])
    lines = tab().format_tabulation(t).splitlines()
    # "漢字" is four columns wide, as wide as "ab" padded with two spaces
    assert lines[4].startswith("\u2502 \u6f22\u5b57 \u2506") and lines[5].startswith("\u2502   ab \u2506")


def test_a_combining_mark_takes_no_column():
    t = table_of([("e\u0301", 1, 50.0, 1, 50.0), ("ab", 1, 50.0, 2, 100.0)])
    lines = tab().format_tabulation(t).splitlines()
    assert lines[4].startswith("\u2502  e\u0301 \u2506") and lines[5].startswith("\u2502 ab \u2506")


def test_not_a_number_and_infinities_are_written_as_polars_writes_them():
    t = table_of([("a", float("nan"), float("inf"), float("-inf"), 1.0)])
    line = tab().format_tabulation(t).splitlines()[4]
    assert " NaN " in line and " inf " in line and " -inf " in line


def test_numbers_are_fixed_point_with_thousands_separators():
    t = table_of([("a", 10**15, 1e16, -1234567, float("-0.0"))], digits=1)
    line = tab().format_tabulation(t).splitlines()[4]
    assert "1,000,000,000,000,000" in line and "10,000,000,000,000,000.0" in line and "-1,234,567" in line
    assert "-0.0" in line


def test_format_takes_a_tabulation():
    # a hand-made tabulation may hold text in a count column: shown as text
    assert " abc " in tab().format_tabulation(table_of([("a", "abc", 100.0, 1, 100.0)]))
    with pytest.raises(ConversionError):
        tab().format_tabulation("table")


# --------------------------------------------------------------------------
# Printing to a stream that cannot encode the text
# --------------------------------------------------------------------------


def test_text_the_stream_cannot_encode_is_replaced_not_raised():
    t = table_of([("\u6f22\u5b57 \u2705", 1, 100.0, 1, 100.0)])
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", newline="")
    tab().print_tabulation(t, file=stream)
    stream.flush()
    written = raw.getvalue().decode("cp1252")
    assert written.startswith("shape: (1, 5)\n") and "?" in written and written.endswith("\n")


def test_printing_goes_to_standard_output_by_default(capsys):
    t = table_of([("a", 1, 100.0, 1, 100.0)])
    tab().print_tabulation(t)
    assert capsys.readouterr().out == tab().format_tabulation(t) + "\n"


def test_printing_without_a_console_prints_nothing(monkeypatch):
    monkeypatch.setattr(sys, "stdout", None)
    tab().print_tabulation(table_of([("a", 1, 100.0, 1, 100.0)]))


def test_a_stream_with_an_unknown_encoding_falls_back_to_ascii():
    class Stream:
        encoding = "no-such-encoding"

        def __init__(self):
            self.parts = []

        def write(self, text):
            if any(ord(ch) > 127 for ch in text):
                raise UnicodeEncodeError("ascii", text, 0, 1, "cannot encode")
            self.parts.append(text)

    s = Stream()
    tab().print_tabulation(table_of([("a", 1, 100.0, 1, 100.0)]), file=s)
    assert len(s.parts) == 1 and s.parts[0].startswith("shape: (1, 5)\n")


# --------------------------------------------------------------------------
# Data frames
# --------------------------------------------------------------------------


def cells_of_pandas(frame):
    import pandas as pd

    return [tuple(None if v is pd.NA or (not isinstance(v, str) and pd.isna(v)) else v for v in row)
            for row in frame.itertuples(index=False)]


@pytest.fixture
def typed_table(make):
    """Integer, float and text categories, each with a null, a weighted
    count and a stratum whose total is zero (null percentages)."""
    data = [("s1", 1990, 0.5, "x", 2), ("s1", None, None, None, -2), ("s2", 2001, 1.5, "y", 3)]
    return tab().tabulate(make(S("G:string Y:int F:float T:string W:int", data)), "Y", "F", "T", strat_by="G",
                          weight_var="W")


def test_to_pandas_keeps_each_column_s_type_and_nulls(typed_table):
    pd = pytest.importorskip("pandas")
    from pandas.api import types as pt

    t = typed_table
    assert t.rows[1][1] is None and t.rows[0][5] is None  # a null category, a null percentage
    frame = tab().tabulation_to_pandas(t)
    assert list(frame.columns) == list(t.columns)
    assert cells_of_pandas(frame) == list(t.rows)
    assert pt.is_string_dtype(frame["G"]) and pt.is_string_dtype(frame["T"])
    assert pt.is_integer_dtype(frame["Y"]) and pt.is_integer_dtype(frame["n"]) and pt.is_integer_dtype(frame["cumn"])
    assert pt.is_float_dtype(frame["F"]) and pt.is_float_dtype(frame["pct"]) and pt.is_float_dtype(frame["cumpct"])
    assert frame["Y"].isna().tolist() == [False, True, False] and frame["Y"].iloc[0] == 1990
    assert frame["pct"].isna().tolist() == [True, True, False]
    assert len(tab().tabulation_to_pandas(table_of(()))) == 0
    assert pd is not None


def test_to_polars_keeps_each_column_s_type_and_nulls(typed_table):
    pl = pytest.importorskip("polars")
    t = typed_table
    frame = tab().tabulation_to_polars(t)
    assert frame.columns == list(t.columns) and frame.rows() == list(t.rows)
    schema = frame.schema
    assert schema["G"] == pl.String and schema["T"] == pl.String
    assert schema["Y"].is_integer() and schema["n"].is_integer() and schema["cumn"].is_integer()
    assert schema["F"].is_float() and schema["pct"].is_float() and schema["cumpct"].is_float()
    empty = tab().tabulation_to_polars(table_of(()))
    assert empty.height == 0 and empty.columns == ["T", "n", "pct", "cumn", "cumpct"]


def test_fractional_counts_are_float_in_both_frames(make):
    t = tab().tabulate(make(S("T:string W:float", [("x", 0.5), ("y", 1.0)])), "T", weight_var="W")
    pl = pytest.importorskip("polars")
    pytest.importorskip("pandas")
    from pandas.api import types as pt

    assert tab().tabulation_to_polars(t).schema["n"].is_float()
    assert pt.is_float_dtype(tab().tabulation_to_pandas(t)["n"]) and pl is not None


def test_the_two_frames_agree_cell_for_cell(typed_table):
    pytest.importorskip("polars")
    pytest.importorskip("pandas")
    t = typed_table
    assert cells_of_pandas(tab().tabulation_to_pandas(t)) == tab().tabulation_to_polars(t).rows() == list(t.rows)


def test_a_column_of_nulls_only_is_text_and_a_mixed_column_is_refused():
    t = table_of([(None, 1, 100.0, 1, 100.0)])
    pytest.importorskip("pandas")
    from pandas.api import types as pt

    assert pt.is_string_dtype(tab().tabulation_to_pandas(t)["T"])
    mixed = table_of([("a", 1, 50.0, 1, 50.0), (2, 1, 50.0, 2, 100.0)])
    with pytest.raises(ConversionError):
        tab().tabulation_to_pandas(mixed)


@pytest.mark.parametrize("package, convert", [("polars", "tabulation_to_polars"), ("pandas", "tabulation_to_pandas")])
def test_a_missing_package_names_the_extra(monkeypatch, package, convert):
    monkeypatch.setitem(sys.modules, package, None)  # import now raises ImportError
    with pytest.raises(ConversionError) as info:
        getattr(tab(), convert)(table_of(()))
    assert info.value.codes == (E.CONVERT_MISSING_PACKAGE,) and f"cendat[{package}]" in str(info.value)


@pytest.mark.parametrize("convert", ["tabulation_to_polars", "tabulation_to_pandas"])
def test_conversions_take_a_tabulation(convert):
    with pytest.raises(ConversionError):
        getattr(tab(), convert)([("a", 1)])


def test_the_module_imports_no_data_frame_package():
    import subprocess

    code = ("import sys; import cendat.tabulate; "
            "bad = sorted(m for m in ('polars', 'pandas', 'cendat.engine') if m in sys.modules); print(bad)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
