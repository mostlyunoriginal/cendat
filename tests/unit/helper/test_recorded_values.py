"""Values on real replies, through the helper and the production engine
over the recorded real metadata and replies.

* Delaware's county populations and the tracts of New Castle County, as
  the API gave them (the figures are the recorded replies' own).
* Typed columns in ``to_polars()`` and ``to_pandas()`` (each skipped when
  its package is not installed); identifiers and names when asked.
* The README's quick start, as a user would paste it.
* Microdata: a PUMS selection by the level's name within a state, a
  monthly basic CPS selection over two years, and weighted ``tabulate``.

A test whose requests were never recorded is skipped, naming each such
request in full (without the key). No reply is ever made up.
"""

from __future__ import annotations

import pytest

import cendat.helper as helper_module
from cendat.contracts import Tabulation
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY

from .recorded import (
    CPS_VARIABLES,
    SHAPES,
    MissingFromCatalog,
    Replay,
    missing_for,
    planned_urls,
    select,
    unrecorded_message,
)

#: ACS 5-year 2023 total population (B01001_001E) of Delaware's counties,
#: as the API gave it.
DE_COUNTY_POP = {"001": "185043", "003": "573030", "005": "247799"}
POP = "B01001_001E"
ACS5_2023 = "acs/acs5@2023"


@pytest.fixture
def replayed():
    made = Replay()
    yield made
    made.close()


@pytest.fixture
def helper(replayed):
    h = CenDatHelper(years=2023, key=TEST_KEY, engine=replayed.engine(), reporter=None)
    yield h
    h.close()


def fetch(replayed, helper, **run):
    """``helper.get_data(**run)``, or a skip naming the requests that were
    never recorded."""
    missing = missing_for(replayed, helper.plan(**run))
    if missing:
        pytest.skip(unrecorded_message(missing))
    result = helper.get_data(**run)
    replayed.check()
    return result


def rows_of(result):
    """Every row of every set, as dictionaries of the API's text, by column
    name."""
    out = []
    for s in result.sets:
        names = [c.name for c in s.columns]
        out.extend(dict(zip(names, row)) for row in s.page(0, s.n_rows).rows)
    return out


# --------------------------------------------------------------------------
# The values the API gave
# --------------------------------------------------------------------------


def test_the_counties_of_delaware_have_the_populations_the_api_gave(replayed, helper):
    helper.set_products(ACS5_2023).set_geos("050").set_variables([POP])
    result = fetch(replayed, helper, within={"state": "10"})
    assert result.complete
    assert result.column_names == (POP, "state", "county")
    rows = rows_of(result)
    assert {r["county"]: r[POP] for r in rows} == DE_COUNTY_POP
    assert {r["state"] for r in rows} == {"10"}
    assert len(rows) == 3


def test_the_tracts_of_new_castle_county_sum_to_the_county_and_two_are_unpopulated(replayed, helper):
    """New Castle County, Delaware: 145 tracts, two of them (9801, 9901)
    unpopulated, summing to the county's total."""
    helper.set_products(ACS5_2023).set_geos("140").set_variables([POP])
    result = fetch(replayed, helper, within={"state": "10", "county": "003"})
    assert result.complete
    rows = rows_of(result)
    tracts = [r["tract"] for r in rows]
    assert len(rows) == 145 and len(set(tracts)) == 145
    assert {r["county"] for r in rows} == {"003"}
    assert min(tracts) == "000200" and max(tracts) == "990100"
    population = {r["tract"]: int(r[POP]) for r in rows}
    assert sum(population.values()) == int(DE_COUNTY_POP["003"])
    assert sorted(t for t, n in population.items() if n == 0) == ["980100", "990100"]


def test_a_tract_query_sends_the_one_request_the_plan_names(replayed, helper):
    helper.set_products(ACS5_2023).set_geos("140").set_variables([POP])
    plan = helper.plan(within={"state": "10", "county": "003"})
    fetch(replayed, helper, within={"state": "10", "county": "003"})
    assert replayed.data_urls() == planned_urls(plan) == (
        "https://api.census.gov/data/2023/acs/acs5?get=B01001_001E&for=tract:*&in=state:10%20county:003",)


# --------------------------------------------------------------------------
# Typed columns
# --------------------------------------------------------------------------


def test_to_polars_types_the_estimate_as_an_integer_and_keeps_codes_as_text(replayed, helper):
    pl = pytest.importorskip("polars")
    helper.set_products(ACS5_2023).set_geos("050").set_variables([POP])
    df = fetch(replayed, helper, within={"state": "10"}).to_polars(concat=True)
    assert isinstance(df, pl.DataFrame)
    assert df.columns == ["product", "vintage", "sumlev", "desc", POP, "state", "county"]
    assert df.schema[POP] == pl.Int64
    assert df.schema["state"] == pl.String and df.schema["county"] == pl.String
    assert df.schema["vintage"] == pl.Int64
    assert dict(zip(df["county"], df[POP])) == {c: int(v) for c, v in DE_COUNTY_POP.items()}
    assert set(df["product"]) == {"acs/acs5"} and set(df["vintage"]) == {2023}
    assert set(df["sumlev"]) == {"050"} and set(df["desc"]) == {"county"}


def test_to_pandas_types_the_estimate_as_a_nullable_integer_and_keeps_codes_as_text(replayed, helper):
    pd = pytest.importorskip("pandas")
    helper.set_products(ACS5_2023).set_geos("050").set_variables([POP])
    df = fetch(replayed, helper, within={"state": "10"}).to_pandas(concat=True)
    assert isinstance(df, pd.DataFrame)
    assert list(df.columns) == ["product", "vintage", "sumlev", "desc", POP, "state", "county"]
    assert str(df[POP].dtype) == "Int64"
    assert str(df["county"].dtype) == "string" and str(df["state"].dtype) == "string"
    assert dict(zip(df["county"], df[POP])) == {c: int(v) for c, v in DE_COUNTY_POP.items()}


def test_an_identifier_selected_as_a_variable_comes_back_beside_the_estimate(replayed, helper):
    helper.set_products(ACS5_2023).set_geos("050").set_variables(["GEO_ID", POP])
    result = fetch(replayed, helper, within={"state": "10"})
    rows = rows_of(result)
    assert result.column_names == ("GEO_ID", POP, "state", "county")
    assert {r["GEO_ID"]: r[POP] for r in rows} == {f"0500000US10{c}": v for c, v in DE_COUNTY_POP.items()}


def test_names_and_identifiers_come_back_when_asked(replayed, helper):
    helper.set_products(ACS5_2023).set_geos("050").set_variables([POP])
    result = fetch(replayed, helper, within={"state": "10"}, include_names=True, include_geoids=True)
    assert result.column_names == (POP, "NAME", "GEO_ID", "state", "county")
    rows = rows_of(result)
    assert {r["GEO_ID"] for r in rows} == {f"0500000US10{c}" for c in DE_COUNTY_POP}
    assert all(r["NAME"].endswith(", Delaware") for r in rows)
    assert {r["county"]: r[POP] for r in rows} == DE_COUNTY_POP


# --------------------------------------------------------------------------
# The README's quick start
# --------------------------------------------------------------------------


def readme_class():
    """The helper as the README imports it (``from cendat import
    CenDatHelper``) once the package root exports the 1.0 helper; until
    then, the 1.0 helper from its module."""
    import cendat

    found = getattr(cendat, "CenDatHelper", None)
    if found is not None and found.__module__ == "cendat.helper":
        return found
    from cendat.helper import CenDatHelper as found

    return found


def test_the_readme_quick_start_runs_as_written(replayed, monkeypatch, capsys):
    pl = pytest.importorskip("polars")
    # The helper makes its own engine, as in the README: here, one over the
    # recordings, with a made-up key.
    monkeypatch.setattr(helper_module, "create_engine", replayed.engine)
    CenDatHelper = readme_class()  # noqa: N806  (stands for: from cendat import CenDatHelper)
    my_key = TEST_KEY

    # --- as in the README ---------------------------------------------------
    h = CenDatHelper(years=2023, key=my_key)
    products = h.list_products(patterns="5-Year Detailed Tables")
    h.set_products(products)                    # ACS 5-year detailed tables, 2023
    geos = h.list_geos(patterns="^county$")     # every level called "county"
    county = next(g for g in geos.records if g.level.requires == ("state",))
    h.set_geos(county)                          # counties within states
    variables = h.list_variables(patterns=r"^Estimate!!Total:$", groups="B01001")
    h.set_variables(variables)                  # total population
    result = h.get_data(within={"state": "10"})  # Delaware
    df = result.to_polars(concat=True)
    # ---------------------------------------------------------------------------

    try:
        assert [str(r.ref) for r in products.records] == [ACS5_2023]
        assert county.level.sumlev == "050"
        assert variables.names == (POP,)
        assert result.complete
        assert df.shape == (3, 7)
        assert df.columns == ["product", "vintage", "sumlev", "desc", POP, "state", "county"]
        assert df.schema[POP] == pl.Int64 and df.schema["county"] == pl.String
        assert dict(zip(df["county"], df[POP])) == {"001": 185043, "003": 573030, "005": 247799}
        printed = capsys.readouterr()
        assert printed.out, "the default reporter reports the run"
        assert my_key not in printed.out + printed.err
        replayed.check()
    finally:
        h.close()


# --------------------------------------------------------------------------
# Microdata, and a weighted tabulation
# --------------------------------------------------------------------------


@pytest.fixture
def pums(replayed):
    """A helper with a PUMS selection: the product found by listing, the
    level chosen by its name, a weight among the variables."""
    h = CenDatHelper(years=2022, key=TEST_KEY, engine=replayed.engine(), reporter=None)
    h.set_products(h.list_products(patterns="Public Use Microdata Sample"))
    h.set_geos("public use microdata area", by="desc")
    h.set_variables(["AGEP", "SEX", "PWGTP"])
    yield h
    h.close()


def test_a_pums_selection_by_level_name_plans_one_request_for_the_areas_of_the_state(replayed, pums):
    assert [str(p.ref) for p in pums.products] == ["acs/acs1/pums@2022"]
    assert [(g.level.name, g.level.sumlev, g.level.requires) for g in pums.geos] == [
        ("public use microdata area", "795", ("state",))]
    assert [(v.name, v.declared_type) for v in pums.variables] == [("AGEP", "int"), ("SEX", "int"), ("PWGTP", "int")]
    plan = pums.plan(within={"state": "10"})
    assert planned_urls(plan) == ("https://api.census.gov/data/2022/acs/acs1/pums"
                                  "?get=AGEP,SEX,PWGTP&for=public%20use%20microdata%20area:*&in=state:10",)
    assert plan.columns == (("AGEP", "SEX", "PWGTP", "state", "public use microdata area"),)
    replayed.check()


def test_pums_rows_are_records_and_a_weighted_tabulation_sums_their_weights(replayed, pums):
    result = fetch(replayed, pums, within={"state": "10"})
    rows = rows_of(result)
    areas = {r["public use microdata area"] for r in rows}
    # One row per person: many rows in each area, every one in Delaware.
    assert len(rows) > 10 * len(areas) > 0
    assert {r["state"] for r in rows} == {"10"}
    assert {r["SEX"] for r in rows} <= {"1", "2"}
    t = result.tabulate("SEX", weight_var="PWGTP")
    assert isinstance(t, Tabulation)
    assert t.columns == ("SEX", "n", "pct", "cumn", "cumpct")
    by_sex = {str(row[0]): row[1] for row in t.rows}
    for sex in by_sex:
        assert by_sex[sex] == sum(int(r["PWGTP"]) for r in rows if r["SEX"] == sex)
    assert t.rows[-1][3] == sum(int(r["PWGTP"]) for r in rows)


def test_a_weighted_tabulation_of_real_tracts_counts_the_county_population(replayed, helper):
    # What the recordings allow without microdata: a frequency table of the
    # tracts of New Castle County by county, weighted by their population.
    helper.set_products(ACS5_2023).set_geos("140").set_variables([POP])
    result = fetch(replayed, helper, within={"state": "10", "county": "003"})
    t = result.tabulate("county", weight_var=POP)
    assert t.columns == ("county", "n", "pct", "cumn", "cumpct")
    assert [(row[0], row[1], row[2]) for row in t.rows] == [("003", int(DE_COUNTY_POP["003"]), 100.0)]
    unweighted = result.tabulate("county")
    assert [(row[0], row[1]) for row in unweighted.rows] == [("003", 145)]


@pytest.fixture
def cps(replayed):
    """A helper with a selection over two years of one monthly basic CPS
    product: the dataset path taken in each year, states, a weight among
    the variables. Skipped, naming the requests, while its metadata is not
    recorded."""
    h = CenDatHelper(years=[2023, 2024], key=TEST_KEY, engine=replayed.engine(), reporter=None)
    try:
        select(h, SHAPES["cps_basic_monthly_of_one_state_in_two_years"])
    except MissingFromCatalog as missing:
        pytest.skip(str(missing))
    except Exception:
        if replayed.unrecorded:
            pytest.skip(unrecorded_message(replayed.unrecorded))
        raise
    yield h
    h.close()


def test_a_cps_selection_over_two_years_plans_one_request_per_year(replayed, cps):
    assert [str(p.ref) for p in cps.products] == ["cps/basic/mar@2023", "cps/basic/mar@2024"]
    plan = cps.plan(within={"state": "10"})
    assert len(planned_urls(plan)) == 2
    assert {t.product.vintage for t in plan.query.targets} == {2023, 2024}
    assert all(c[:3] == tuple(CPS_VARIABLES) for c in plan.columns)
    replayed.check()


def test_cps_rows_are_records_of_each_year_in_the_state(replayed, cps):
    result = fetch(replayed, cps, within={"state": "10"})
    assert result.complete and len(result.sets) == 2
    assert [s.n_rows for s in result.sets] == [1134, 1179]  # one row per person interviewed
    rows = rows_of(result)
    assert {r["state"] for r in rows} == {"10"}
    assert {r["PESEX"] for r in rows} == {"1", "2"}
    # Every person has a weight; those outside the universe weigh nothing.
    assert all(float(r["PWSSWGT"]) >= 0 for r in rows) and sum(float(r["PWSSWGT"]) for r in rows) > 0


@pytest.mark.xfail(strict=True, reason="a weight declared int but served with decimals is read as text, not as numbers")
def test_a_cps_weight_declared_int_but_served_with_decimals_tabulates_as_numbers(replayed, cps):
    # The service declares PWSSWGT an int and sends values such as
    # "912.0584"; the weight must still be a number.
    result = fetch(replayed, cps, within={"state": "10"})
    rows = rows_of(result)
    t = result.tabulate("PESEX", strat_by="vintage", weight_var="PWSSWGT")
    assert t.columns == ("vintage", "PESEX", "n", "pct", "cumn", "cumpct")
    assert {row[0] for row in t.rows} == {2023, 2024}
    assert sum(row[2] for row in t.rows) == pytest.approx(sum(float(r["PWSSWGT"]) for r in rows))
