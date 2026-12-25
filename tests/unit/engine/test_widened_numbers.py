"""A measure declared a whole number and served with decimals is read as
decimal numbers, with a notice, through the whole engine: its pages, its
records, its CSV, its frames, a weighted tabulation, a saved copy and a
retry; in every reader it behaves as a column declared decimal. A cell
that is not a number at all, or a whole number a float cannot hold
exactly, still makes the column text."""

import csv
import json

import pytest

from cendat.contracts import CendatError, Column, QueryFileError, RunState
from cendat.engine import ledger as L
from cendat.engine import load_result
from cendat.engine.archive import ARCHIVE_SCHEMA
from cendat.engine.store import Segment, encode_column
from cendat.testing import ReferenceEngine, Retryable, Rows, Scenario, county_case, set_columns
from cendat.testing.builders import COUNTY

HEADER = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")
STATES = {"10": ["001", "003"], "44": ["001", "003"]}
DELAWARE = (("912.0584", "12", "C1", "0500000US10001", "10", "001"),
            ("1500.25", "7", "C3", "0500000US10003", "10", "003"))
RHODE_ISLAND = (("40", "5", "C1", "0500000US44001", "44", "001"),
                ("0.5", "5", "C3", "0500000US44003", "44", "003"))
WEIGHTS = (912.0584, 1500.25, 40.0, 0.5)


@pytest.fixture
def make(key):
    engines = []

    def build(case):
        e = ReferenceEngine(Scenario(case), key)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


def served(case, delaware=DELAWARE, rhode_island=RHODE_ISLAND):
    case.on("data", Rows(HEADER, delaware), where={"state": "10"})
    case.on("data", Rows(HEADER, rhode_island), where={"state": "44"})
    return case


def run_once(make, case=None):
    case = case or served(county_case(STATES))
    e = make(case)
    run = e.start(case.query)
    assert run.wait(10) and run.state == RunState.COMPLETED
    return e, case, run.result(timeout=5)


def test_a_whole_number_measure_with_decimals_is_read_as_decimal_with_one_notice(make):
    _, _, r = run_once(make)
    assert [c.effective_type for c in r[0].columns[:2]] == ["float", "int"]
    assert [c.declared_type for c in r[0].columns[:2]] == ["int", "int"]
    assert [n.code for n in r.notices] == ["type.widened"]
    notice = r.notices[0]
    assert notice.message == ("Column B01001_001E of set 0 is declared a whole number and is served with decimals: read as "
                              "decimal numbers. 3 cell(s) have a fractional part or an exponent.")
    assert notice.value is not None and "B01001_001E" in notice.value
    assert L._type_problems(0, r[0].columns, r[0].segments) == []


def test_every_reading_of_a_widened_column_gives_numbers(make, tmp_path):
    _, _, r = run_once(make)
    page = r[0].page(0, 4, typed=True)
    assert tuple(row[0] for row in page.rows) == WEIGHTS and all(type(row[0]) is float for row in page.rows)
    assert tuple(row[1] for row in page.rows) == (12, 7, 5, 5)
    assert r[0].page(0, 1).rows[0][0] == "912.0584"  # the text is kept as served
    records = list(r.to_records())
    assert tuple(x["B01001_001E"] for x in records) == WEIGHTS
    path = tmp_path / "out.csv"
    r.to_csv(path)
    with open(path, newline="", encoding="utf-8") as f:
        written = list(csv.DictReader(f))
    assert tuple(float(x["B01001_001E"]) for x in written) == WEIGHTS
    t = r.tabulate("B01001_002E", weight_var="B01001_001E")
    assert sum(row[1] for row in t.rows) == pytest.approx(sum(WEIGHTS))
    assert {row[0]: row[1] for row in t.rows} == pytest.approx({12: 912.0584, 7: 1500.25, 5: 40.5})


def test_a_widened_column_converts_to_polars_as_decimal_numbers(make):
    pl = pytest.importorskip("polars")
    _, _, r = run_once(make)
    frame = r.to_polars(concat=True)
    assert frame["B01001_001E"].dtype == pl.Float64 and tuple(frame["B01001_001E"].to_list()) == WEIGHTS
    assert frame["B01001_002E"].dtype == pl.Int64


def test_a_widened_column_converts_to_pandas_as_decimal_numbers(make):
    pytest.importorskip("pandas")
    _, _, r = run_once(make)
    frame = r.to_pandas(concat=True)
    assert frame["B01001_001E"].dtype.kind == "f" and tuple(frame["B01001_001E"].tolist()) == WEIGHTS


def test_a_cell_that_is_not_a_number_still_makes_the_column_text(make):
    case = served(county_case(STATES), rhode_island=(("n/a", "5", "C1", "0500000US44001", "44", "001"),
                                                      ("0.5", "5", "C3", "0500000US44003", "44", "003")))
    _, _, r = run_once(make, case)
    assert r[0].columns[0].effective_type == "string"
    assert [n.code for n in r.notices] == ["type.fallback_text"]
    assert r.notices[0].message == "Column B01001_001E of set 0 is read as text: 1 cell(s) are not numbers."


@pytest.mark.parametrize(
    "cells, words",
    [
        (("n/a", "9" * 25), "1 cell(s) are not numbers and 1 are whole numbers too large to read exactly."),
        (("9" * 25, "9" * 30), "2 cell(s) are whole numbers too large to read exactly."),
        ((str(2**53 + 1), "0.5"), "1 cell(s) are whole numbers too large to read exactly."),
    ],
    ids=["not-a-number-and-too-large", "too-large-only", "inexact-beside-a-decimal"],
)
def test_a_text_notice_says_what_it_counts(make, cells, words):
    case = served(county_case(STATES), rhode_island=((cells[0], "5", "C1", "0500000US44001", "44", "001"),
                                                      (cells[1], "5", "C3", "0500000US44003", "44", "003")))
    _, _, r = run_once(make, case)
    assert r[0].columns[0].effective_type == "string" and r[0].column(0)[2:] == cells  # no cell changes
    assert [n.code for n in r.notices] == ["type.fallback_text"]
    assert r.notices[0].message == "Column B01001_001E of set 0 is read as text: " + words


def test_a_widened_result_saves_and_loads_and_passes_its_check(make, tmp_path):
    _, _, r = run_once(make)
    folder = tmp_path / "saved"
    r.save(folder)
    loaded = load_result(folder)
    try:
        assert [c.effective_type for c in loaded[0].columns[:2]] == ["float", "int"]
        assert loaded[0].column(0, typed=True) == WEIGHTS
        assert [n.code for n in loaded.notices] == ["type.widened"]
        assert L._type_problems(0, loaded[0].columns, loaded[0].segments) == []
    finally:
        loaded.close()
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == ARCHIVE_SCHEMA == 6  # the set of types a column may have is the same
    (column,) = [c for c in manifest["sets"][0]["columns"] if c["name"] == "B01001_001E"]
    assert (column["declared_type"], column["effective_type"]) == ("int", "float")


def test_a_saved_result_that_claims_decimal_over_text_is_refused(make, tmp_path):
    from .fixtures.archives.editing import Edit

    case = served(county_case(STATES), rhode_island=(("n/a", "5", "C1", "0500000US44001", "44", "001"),
                                                      ("0.5", "5", "C3", "0500000US44003", "44", "003")))
    _, _, r = run_once(make, case)
    folder = tmp_path / "saved"
    r.save(folder)
    load_result(folder).close()
    with Edit(folder) as e:
        (column,) = [c for c in e.manifest["sets"][0]["columns"] if c["name"] == "B01001_001E"]
        assert column["effective_type"] == "string"
        column["effective_type"] = "float"
    with pytest.raises(QueryFileError) as info:
        load_result(folder)
    assert info.value.codes == ("file.damaged",) and "B01001_001E" in str(info.value)


@pytest.mark.parametrize(
    "rhode_island, name",
    [
        (RHODE_ISLAND, "B01001_002E"),  # all whole numbers: a fresh run reads them as int
        (((str(2**53 + 1), "5", "C1", "0500000US44001", "44", "001"), ("0.5", "5", "C3", "0500000US44003", "44", "003")),
         "B01001_001E"),  # 2**53 + 1 beside a decimal: text
    ],
    ids=["all-whole", "inexact-beside-a-decimal"],
)
def test_a_saved_result_that_claims_decimal_where_a_run_would_not_is_refused(make, tmp_path, rhode_island, name):
    from .fixtures.archives.editing import Edit

    _, _, r = run_once(make, served(county_case(STATES), rhode_island=rhode_island))
    folder = tmp_path / "saved"
    r.save(folder)
    load_result(folder).close()
    with Edit(folder) as e:
        (column,) = [c for c in e.manifest["sets"][0]["columns"] if c["name"] == name]
        assert column["effective_type"] in ("int", "string")
        column["effective_type"] = "float"
    with pytest.raises(QueryFileError) as info:
        load_result(folder)
    assert info.value.codes == ("file.damaged",) and name in str(info.value)


def test_a_retry_of_a_widened_result_says_so_once_with_every_cell_counted(make):
    case = served(county_case(STATES), rhode_island=())
    case.rules.clear()
    case.on("data", Rows(HEADER, DELAWARE), where={"state": "10"})
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    run = e.start(case.query)
    assert run.wait(10)
    first = run.result(timeout=5)
    assert not first.complete and first[0].columns[0].effective_type == "float"
    assert [(n.code, "2 cell(s)" in n.message) for n in first.notices if n.code.startswith("type.")] == [("type.widened", True)]
    case.on("data", Rows(HEADER, RHODE_ISLAND), where={"state": "44"})
    again = e.retry(first)
    assert again.wait(10)
    r = again.result(timeout=5)
    assert r.complete and r[0].columns[0].effective_type == "float"
    widened = [n for n in r.notices if n.code.startswith("type.")]
    assert [n.code for n in widened] == ["type.widened"] and "3 cell(s)" in widened[0].message
    assert r[0].column(0, typed=True) == WEIGHTS


# --------------------------------------------------------------------------
# The ledger's check of a column's type
# --------------------------------------------------------------------------


def _check(declared, effective, cells):
    column = Column(index=0, name="W", declared_type=declared, effective_type=effective)
    return L._type_problems(0, (column,), [Segment((encode_column(list(cells)),), len(cells))])


def test_a_whole_number_read_as_decimal_is_consistent_only_when_a_run_would_read_it_so():
    assert _check("int", "float", ["1", "2.5", None, "1e3"]) == []
    assert _check("int", "float", [str(2**53), "0.5"]) == []
    (problem,) = _check("int", "float", ["1", "2"])
    assert problem == ("set 0: column W is read as float, but its cells make it int (0 decimal, 0 not numbers, "
                       "0 whole numbers too large to read exactly)")
    (problem,) = _check("int", "float", ["1", "2.5", "n/a"])
    assert "column W" in problem and "make it string" in problem and "1 not numbers" in problem
    (problem,) = _check("int", "float", ["2.5", "9" * 25])
    assert "1 whole numbers too large" in problem
    (problem,) = _check("int", "float", [str(2**53 + 1), "2.5"])
    assert "1 whole numbers too large" in problem
    (problem,) = _check("int", "int", ["1", "2.5"])
    assert "make it float" in problem
    assert _check("int", "int", [str(2**53 + 1), "2"]) == []
    assert _check("float", "int", ["1"]) != []
    assert _check(None, "float", ["1.5"]) != []
    assert _check("float", "float", ["1.5", "9" * 25]) == []
    assert _check("float", "float", ["1.5", "n/a"]) == ["set 0: column W is read as float, but 1 of its cells are not"]


# --------------------------------------------------------------------------
# A widened column behaves as a column declared decimal in every reader
# --------------------------------------------------------------------------

#: The first cell is a "no figure" value of the American Community Survey.
NO_FIGURE_ROWS = (("-666666666", "12", "C1", "0500000US10001", "10", "001"),
                  ("912.0584", "7", "C3", "0500000US10003", "10", "003"))


def _declared(declared):
    case = served(county_case(STATES), delaware=NO_FIGURE_ROWS)
    case.columns = (set_columns(COUNTY, ("B01001_001E", "B01001_002E"), names=True, geoids=True,
                                types={"B01001_001E": declared}),)
    return case


def _outcome(read):
    try:
        return "value", read()
    except CendatError as exc:
        return "refused", exc.codes


def _readings(r, tmp_path, tag):
    """What every reader gives for the column: the "no figure" cell is its
    first row."""
    out = {}
    out["records"] = _outcome(lambda: [x["B01001_001E"] for x in r.to_records()])
    path = tmp_path / f"{tag}.csv"
    r.to_csv(path)
    with open(path, newline="", encoding="utf-8") as f:
        out["csv"] = [x["B01001_001E"] for x in csv.DictReader(f)]
    out["tabulate"] = _outcome(lambda: r.tabulate("B01001_001E").rows)
    out["weighted"] = _outcome(lambda: r.tabulate("B01001_002E", weight_var="B01001_001E").rows)
    try:
        import polars  # noqa: F401
    except ImportError:
        pass
    else:
        for mode in ("keep", "null"):
            frame = r.to_polars(concat=True, sentinels=mode)
            out[f"polars-{mode}"] = (str(frame["B01001_001E"].dtype), frame["B01001_001E"].to_list())
    try:
        import pandas as pd
    except ImportError:
        pass
    else:
        for mode in ("keep", "null"):
            column = r.to_pandas(concat=True, sentinels=mode)["B01001_001E"]
            out[f"pandas-{mode}"] = (str(column.dtype), [None if pd.isna(x) else x for x in column.tolist()])
    return out


def test_a_widened_column_with_a_no_figure_value_reads_as_a_column_declared_decimal(make, tmp_path):
    _, _, widened = run_once(make, _declared("int"))
    _, _, decimal = run_once(make, _declared("float"))
    assert [(c.declared_type, c.effective_type) for c in (widened[0].columns[0], decimal[0].columns[0])] == [
        ("int", "float"), ("float", "float")]
    assert [n.code for n in widened.notices] == ["type.widened"] and decimal.notices == ()
    got, expected = _readings(widened, tmp_path, "widened"), _readings(decimal, tmp_path, "decimal")
    assert got == expected
    # What a declared decimal column gives, and so a widened one: the code as a number, kept unless asked.
    assert expected["records"] == ("value", [-666666666.0, 912.0584, 40.0, 0.5])
    if "polars-null" in expected:
        assert expected["polars-keep"][1][0] == -666666666.0 and expected["polars-null"][1][0] is None
    if "pandas-null" in expected:
        assert expected["pandas-keep"][1][0] == -666666666.0 and expected["pandas-null"][1][0] is None
