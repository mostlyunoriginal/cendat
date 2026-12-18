"""Regression tests for WP2.4, query integrity guards, fixed in 0.8.2.

* F20, stale state: a failed setter, or a query with no geographies, left the
  previous query in place and ``get_data`` ran it. Unknown names in a mixed
  list were dropped without a word.
* F19, scope: a ``within`` string other than ``"us"`` or a ``within`` key that
  is not a geography level became an unrestricted query; repeated codes and
  the nationwide geometry expansion planned the same call more than once.
* F07: replies were stacked by position under the first reply's header;
  attribute names were requested in set order.
* F26 (part): batch retries could raise the worker count above the caller's
  ``max_workers``; ``max_workers=None`` raised ``TypeError``.
* F21 (rest): a query that could not be planned, and geometry refused at
  planning time, still gave a response marked complete.

All tests are offline. Planned data calls and geometry tasks are captured the
way ``test_planned_calls.py`` does, by wrapping the two fetchers.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from cendat import CenDatHelper

from conftest import HELPER_MODULE
from test_hotfix_failure_visibility import (
    ACS5,
    ACS5_URL,
    FAKE_KEY,
    SERVICES_URL,
    FakeAPI,
    acs5_helper,
    assert_failures_clean,
    data_reply,
    is_data_call,
    rows,
)

PUMS = r"/acs/acs1/pums\)$"
PUMS_URL = "https://api.census.gov/data/2022/acs/acs1/pums"
DE = {"state": "10"}
RI = {"state": "44"}
UNIT_DIR = Path(__file__).parent
SRC_DIR = UNIT_DIR.parents[1] / "src"

# The 52 codes cendat uses for a nationwide geometry query (50 states, DC, PR).
NATIONWIDE_STATES = sorted(
    "53 10 11 55 54 15 12 56 72 34 35 48 22 37 38 31 47 36 42 02 32 33 51 08 06 "
    "01 05 50 17 13 18 19 25 04 16 09 23 24 40 39 49 29 27 26 44 20 30 28 45 21 "
    "41 46".split()
)


# --- Capturing the plan ------------------------------------------------------------


@pytest.fixture
def plan(monkeypatch):
    """Record what get_data hands to its two fetchers.

    ``plan["data"]`` holds ``(url, params, sumlev)`` per planned data call and
    ``plan["geometry"]`` the geometry tasks with ``sumlev`` in place of the
    param index. With ``plan["fetch"]`` true (the default) the real fetchers
    then run; otherwise nothing is fetched.
    """
    captured = {"data": [], "geometry": [], "fetch": True}
    real_data = CenDatHelper._data_fetching
    real_geometry = CenDatHelper._geometry_fetching

    def data_fetching(self, tasks=None, *args, **kwargs):
        for url, params, context in tasks:
            sumlev = self.params[context["param_index"]]["sumlev"]
            captured["data"].append((url, dict(params), sumlev))
        if captured["fetch"]:
            return real_data(self, tasks, *args, **kwargs)
        for param in self.params:
            param["data"] = []

    def geometry_fetching(self, tasks, *args, **kwargs):
        for task in tasks:
            task = dict(task)
            task["sumlev"] = self.params[task.pop("param_index")]["sumlev"]
            captured["geometry"].append(task)
        if captured["fetch"]:
            return real_geometry(self, tasks, *args, **kwargs)

    monkeypatch.setattr(CenDatHelper, "_data_fetching", data_fetching)
    monkeypatch.setattr(CenDatHelper, "_geometry_fetching", geometry_fetching)
    return captured


def as_multiset(calls):
    """Planned data calls in a canonical order, duplicates kept."""
    return sorted(json.dumps(call, sort_keys=True) for call in calls)


def call(get, for_, in_=None, sumlev="050", url=ACS5_URL):
    params = {"get": get, "for": for_}
    if in_ is not None:
        params["in"] = in_
    return (url, params, sumlev)


def counties_in(state, get="B01001_001E"):
    return call(get, "county:*", f"state:{state}")


def answer_data(base, params):
    return data_reply(params) if is_data_call(base, params) else None


def data_calls_sent(api, url=ACS5_URL):
    return [p for b, p, _ in api.sent if b == url and p.get("get") != "NAME"]


def planning_failures(response):
    return [f for f in response.failures if f["stage"] == "planning"]


# --- F20: stale state ---------------------------------------------------------------


def test_no_geographies_after_a_valid_preview_runs_nothing(monkeypatch, plan, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.get_data(within=DE, preview_only=True)
    assert cdh.n_calls == 1

    cdh.set_products()  # same product again: geographies are cleared
    cdh.set_variables("B01001_001E")
    capsys.readouterr()
    response = cdh.get_data(within=DE)
    out = capsys.readouterr().out

    assert plan["data"] == []
    assert data_calls_sent(api) == []
    assert rows(response) == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"
    assert "Geographies must be set" in out
    assert_failures_clean(response.failures)


FAILING_SETTER = {
    "set_products": lambda cdh: cdh.set_products("No such product (2099/none/none)"),
    "set_geos": lambda cdh: cdh.set_geos("999"),
    "set_groups": lambda cdh: cdh.set_groups("NOSUCHGROUP"),
    "set_variables": lambda cdh: cdh.set_variables("NOSUCH_001E"),
}


def _recover(cdh, setter, title):
    """Make the failed setter succeed again with a new selection; return the
    data call the new selection should plan."""
    if setter == "set_products":
        cdh.set_products(title)
        cdh.set_geos("040")
        cdh.set_variables("B01001_001E")
        return call("B01001_001E", "state:10", sumlev="040")
    if setter == "set_geos":
        cdh.set_geos("040")
        return call("B01001_001E", "state:10", sumlev="040")
    if setter == "set_groups":
        cdh.set_groups("B19013")
        return counties_in("10", get="group(B19013)")
    cdh.set_variables("B19013_001E")
    return counties_in("10", get="B19013_001E")


@pytest.mark.parametrize("setter", sorted(FAILING_SETTER))
def test_get_data_refuses_after_a_failed_setter(monkeypatch, plan, capsys, setter):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    title = cdh.products[0]["title"]
    first = cdh.get_data(within=DE)
    assert first.complete is True
    assert plan["data"] == [counties_in("10")]

    FAILING_SETTER[setter](cdh)
    sent_before = len(data_calls_sent(api))
    capsys.readouterr()
    refused = cdh.get_data(within=DE)
    out = capsys.readouterr().out

    assert plan["data"] == [counties_in("10")]  # nothing new planned
    assert len(data_calls_sent(api)) == sent_before
    assert rows(refused) == []
    assert refused.complete is False
    [failure] = refused.failures
    assert failure["stage"] == "planning"
    assert failure["kind"] == "failed_selection"
    assert setter in failure["reason"]
    assert setter in out

    # Still refused on a second attempt: only the same setter clears it.
    assert cdh.get_data(within=DE).complete is False
    assert len(plan["data"]) == 1

    expected = _recover(cdh, setter, title)
    response = cdh.get_data(within=DE)
    assert plan["data"][1:] == [expected]
    assert response.complete is True
    assert len(rows(response)) == 1


def test_failed_set_variables_after_set_groups_does_not_fetch_the_group(monkeypatch, plan, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_groups("B19013")
    cdh.set_variables("NOSUCH_001E")
    response = cdh.get_data(within=DE)

    assert plan["data"] == []
    assert data_calls_sent(api) == []
    assert response.complete is False
    [failure] = planning_failures(response)
    assert "set_variables" in failure["reason"]


@pytest.mark.parametrize(
    "setter, given, known, unknown",
    [
        ("set_geos", ["050", "999"], ["050"], "999"),
        ("set_groups", ["B19013", "NOSUCHGROUP"], ["B19013"], "NOSUCHGROUP"),
        ("set_variables", ["B01001_001E", "NOSUCH_001E"], ["B01001_001E"], "NOSUCH_001E"),
        ("set_products", None, None, "No such product (2099/none/none)"),
    ],
)
def test_unknown_names_in_a_mixed_list_are_named(monkeypatch, capsys, setter, given, known, unknown):
    FakeAPI(monkeypatch)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    if setter == "set_products":
        given = [cdh.products[0]["title"], unknown]
        known = [cdh.products[0]["title"]]
    capsys.readouterr()
    getattr(cdh, setter)(given)
    out = capsys.readouterr().out

    warnings = [line for line in out.splitlines() if line.startswith("⚠️")]
    assert any(unknown in line for line in warnings), out
    assert not any(name in line for line in warnings for name in known)
    if setter == "set_geos":
        assert sorted({g["sumlev"] for g in cdh.geos}) == known
    elif setter == "set_groups":
        assert sorted({g["name"] for g in cdh.groups}) == known
    elif setter == "set_variables":
        assert [n for v in cdh.variables for n in v["names"]] == known
    else:
        assert [p["title"] for p in cdh.products] == known


def test_failed_set_variables_is_cleared_by_set_groups(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.set_variables("NOSUCH_001E")
    capsys.readouterr()
    refused = cdh.get_data(within=DE)
    out = capsys.readouterr().out
    assert refused.complete is False and plan["data"] == []
    assert "`set_groups()`" in out and "`set_products()`" in out  # says what clears it

    cdh.set_groups("B19013")
    response = cdh.get_data(within=DE)
    assert plan["data"] == [counties_in("10", get="group(B19013)")]
    assert response.complete is True


def test_failed_set_geos_is_cleared_by_set_products(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.set_geos("999")
    cdh.set_products()  # resets geographies, groups and variables
    cdh.set_variables("B01001_001E")
    capsys.readouterr()
    response = cdh.get_data(within=DE)
    out = capsys.readouterr().out

    assert plan["data"] == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"
    assert failure["kind"] == "no_parameters"
    assert "no geographies are set" in failure["reason"]
    assert "failed" not in failure["reason"]
    assert "Geographies must be set" in out


def test_failed_set_groups_is_cleared_by_set_variables(monkeypatch, plan, capsys):
    """A failed set_groups clears the group selection (F20; review finding 8),
    so it cannot affect a later, successful query for named variables: that
    query runs, as it did in 0.8.1."""
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.set_groups("NOSUCHGROUP")
    assert cdh.groups == []
    refused = cdh.get_data(within=DE)
    assert plan["data"] == []
    [failure] = refused.failures
    assert failure["kind"] == "failed_selection"
    assert "set_groups" in failure["reason"]

    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within=DE)
    assert plan["data"] == [counties_in("10")]
    assert response.complete is True


# --- F19: scope ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "within, expected, n_bad",
    [
        ("08", [], 1),
        ("US", [call("B01001_001E", "county:*")], 0),
        ({"stats": "08"}, [], 1),
        ([{"stats": "08"}, DE], [counties_in("10")], 1),
        (["08", DE], [counties_in("10")], 1),
        ([{"state": "10", "stats": "08"}, RI], [counties_in("44")], 1),
    ],
    ids=["string-08", "string-US", "key-stats", "bad-and-good", "string-and-good", "mixed-keys"],
)
def test_within_is_never_silently_broadened(monkeypatch, plan, capsys, within, expected, n_bad):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=within)
    out = capsys.readouterr().out

    assert as_multiset(plan["data"]) == as_multiset(expected)
    bad = planning_failures(response)
    assert len(bad) == n_bad
    assert response.complete is (n_bad == 0)
    assert len(rows(response)) == len(expected)
    for failure in bad:
        assert failure["kind"] == "invalid_scope"
        assert "state" in failure["reason"]  # the recognized names are given
        assert "county" in failure["reason"]
    errors = [line for line in out.splitlines() if line.startswith("❌ Error: `within`")]
    assert len(errors) == n_bad
    for line in errors:
        assert line.endswith("Names that apply to the selected geographies: county, state.")
    if n_bad:
        assert "could not be planned" in out
    assert_failures_clean(response.failures)


def test_a_real_level_not_needed_by_one_selected_level_is_ignored_for_it(monkeypatch, plan, capsys):
    """Regions do not nest in states: the state code restricts the counties and
    is ignored for the regions, as before, but no longer silently (WP2.7): one
    note names the key and the level it does not restrict."""
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(["020", "050"])
    plan["fetch"] = False
    capsys.readouterr()
    response = cdh.get_data(within=DE)
    out = capsys.readouterr().out

    assert as_multiset(plan["data"]) == as_multiset(
        [call("B01001_001E", "region:*", sumlev="020"), counties_in("10")]
    )
    assert response.failures == []
    notes = [line for line in out.splitlines() if "does not restrict" in line]
    assert len(notes) == 1 and "'state'" in notes[0] and "region" in notes[0]


@pytest.mark.parametrize(
    "geos, within, expected, n_bad",
    [
        ("050", {"region": "1"}, [], 1),
        ("050", DE, [counties_in("10")], 0),
        (
            ["040", "050"],
            {"state": "10", "county": "003"},
            [call("B01001_001E", "state:10", sumlev="040"),
             call("B01001_001E", "county:003", "state:10")],
            0,
        ),
        (
            ["020", "040"],
            DE,
            [call("B01001_001E", "region:*", sumlev="020"),
             call("B01001_001E", "state:10", sumlev="040")],
            0,
        ),
    ],
    ids=["counties-region", "counties-state", "states-counties", "regions-states"],
)
def test_within_keys_must_apply_to_a_selected_level(monkeypatch, plan, capsys, geos, within, expected, n_bad):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(geos)
    capsys.readouterr()
    response = cdh.get_data(within=within)
    out = capsys.readouterr().out

    assert as_multiset(plan["data"]) == as_multiset(expected)
    assert len(data_calls_sent(api)) == len(expected)
    bad = planning_failures(response)
    assert len(bad) == n_bad
    if n_bad:
        assert "'region'" in bad[0]["reason"]
        assert "Names that apply to the selected geographies: county, state." in out


def test_repeated_codes_plan_one_call_and_return_each_geography_once(monkeypatch, plan, capsys):
    api = FakeAPI(monkeypatch)  # the recorded Delaware counties
    cdh = acs5_helper("050")
    response = cdh.get_data(within={"state": ["10", "10"]})

    assert plan["data"] == [counties_in("10")]
    assert len(data_calls_sent(api)) == 1
    counties = [row[-1] for row in rows(response)]
    assert sorted(counties) == ["001", "003", "005"]
    assert response.complete is True


def test_repeated_clauses_plan_one_call(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    plan["fetch"] = False
    response = cdh.get_data(within=[DE, {"state": "10"}, RI])
    assert as_multiset(plan["data"]) == as_multiset([counties_in("10"), counties_in("44")])
    assert response.failures == []


def test_nationwide_geometry_does_not_replay_other_levels(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch)
    cdh = acs5_helper(["020", "040"])
    plan["fetch"] = False
    response = cdh.get_data(within="us", include_geometry=True)

    expected_data = [call("GEO_ID,B01001_001E", "region:*", sumlev="020")] + [
        call("GEO_ID,B01001_001E", f"state:{s}", sumlev="040") for s in NATIONWIDE_STATES
    ]
    assert as_multiset(plan["data"]) == as_multiset(expected_data)

    server = "TIGERweb/tigerWMS_ACS2023"
    expected_geometry = [
        {"layer_id": 62, "map_server": server, "where_clause": "1=1", "sumlev": "020"}
    ] + [
        {"layer_id": 80, "map_server": server, "where_clause": f"STATE IN ('{s}')", "sumlev": "040"}
        for s in NATIONWIDE_STATES
    ]
    assert as_multiset(plan["geometry"]) == as_multiset(expected_geometry)
    assert response.failures == []


# --- F07: stacking by column name, fixed attribute order ------------------------------------


def _two_state_replies(rhode_island_header):
    def route(base, params):
        if not is_data_call(base, params):
            return None
        if params["in"] == "state:10":
            return 200, [["B01001_001E", "state", "county"], ["1000", "10", "001"]]
        values = {"B01001_001E": "4444", "state": "44", "county": "007", "NAME": "Providence"}
        return 200, [rhode_island_header, [values[c] for c in rhode_island_header]]

    return route


def test_reordered_header_is_realigned_by_column_name(monkeypatch, capsys):
    FakeAPI(monkeypatch, _two_state_replies(["county", "state", "B01001_001E"]))
    cdh = acs5_helper("050")
    response = cdh.get_data(within=[DE, RI])

    [item] = response._data
    records = sorted(dict(zip(item["schema"], row))["state"] + ":" + json.dumps(
        dict(zip(item["schema"], row)), sort_keys=True) for row in item["data"])
    assert sorted(item["schema"]) == ["B01001_001E", "county", "state"]
    assert records == [
        "10:" + json.dumps({"B01001_001E": "1000", "county": "001", "state": "10"}, sort_keys=True),
        "44:" + json.dumps({"B01001_001E": "4444", "county": "007", "state": "44"}, sort_keys=True),
    ]
    assert response.complete is True


def test_reply_with_different_columns_is_recorded_not_stacked(monkeypatch, capsys):
    FakeAPI(monkeypatch, _two_state_replies(["B01001_001E", "NAME", "state", "county"]))
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=[DE, RI], max_workers=1)
    out = capsys.readouterr().out

    [item] = response._data
    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["kind"] == "schema_mismatch"
    assert "columns" in failure["reason"]
    stacked_state = {dict(zip(item["schema"], row))["state"] for row in item["data"]}
    failed_state = failure["params"]["in"].split(":")[1]
    assert len(item["data"]) == 1
    assert stacked_state == {"10", "44"} - {failed_state}
    assert all(len(row) == len(item["schema"]) for row in item["data"])
    assert response.complete is False
    assert "columns" in out


_ATTRIBUTE_SCRIPT = textwrap.dedent(
    """
    import sys
    sys.path[:0] = [{unit!r}, {src!r}]
    import replay
    import cendat
    from cendat import CenDatHelper
    module = sys.modules["cendat.CenDatHelper"]
    module.requests.get = replay.Recordings().get
    module.print = lambda *a, **k: None
    seen = []
    def fake(self, tasks=None, *a, **k):
        seen.extend(p["get"] for _, p, _ in tasks)
        for param in self.params:
            param["data"] = []
    CenDatHelper._data_fetching = fake
    cdh = CenDatHelper()
    cdh.list_products(years=2023, patterns=r"/acs/acs5\\)$")
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    cdh.get_data(within={{"state": "10"}}, include_attributes=True)
    sys.stdout.write(seen[0])
    """
)


def test_attribute_order_is_fixed_across_hash_seeds():
    script = _ATTRIBUTE_SCRIPT.format(unit=str(UNIT_DIR), src=str(SRC_DIR))
    gets = set()
    for seed in ("0", "1", "2", "3", "4", "5", "6", "7"):
        env = {k: v for k, v in os.environ.items() if k != "CENSUS_API_KEY"}
        env["PYTHONHASHSEED"] = seed
        result = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
        )
        assert result.returncode == 0, result.stderr
        gets.add(result.stdout)
    assert gets == {"B01001_001E,B01001_001EA,B01001_001M,B01001_001MA"}


# --- F26: retries respect max_workers --------------------------------------------------------


def _always_503(base, params):
    return (503, "Service Unavailable") if is_data_call(base, params) else None


@pytest.fixture
def pool_sizes(monkeypatch):
    """max_workers of every thread pool _data_fetching creates."""
    sizes = []
    real = HELPER_MODULE.ThreadPoolExecutor

    def pool(*args, **kwargs):
        if sys._getframe(1).f_code.co_name == "_data_fetching":
            sizes.append(kwargs.get("max_workers", args[0] if args else None))
        return real(*args, **kwargs)

    monkeypatch.setattr(HELPER_MODULE, "ThreadPoolExecutor", pool)
    return sizes


def test_retries_never_exceed_max_workers(monkeypatch, capsys, pool_sizes):
    FakeAPI(monkeypatch, _always_503)
    cdh = acs5_helper("050")
    response = cdh.get_data(within=[DE, RI, {"state": "24"}], max_workers=1, max_retries=2)

    assert pool_sizes == [1, 1, 1]
    assert len(response.failures) == 3
    assert {f["kind"] for f in response.failures} == {"server_error"}


def test_retries_with_max_workers_none_do_not_crash(monkeypatch, capsys, pool_sizes):
    FakeAPI(monkeypatch, _always_503)
    cdh = acs5_helper("050")
    response = cdh.get_data(within=[DE, RI, {"state": "24"}], max_workers=None, max_retries=2)
    out = capsys.readouterr().out

    assert "TypeError" not in out
    assert len(pool_sizes) == 3
    assert len(response.failures) == 3
    assert {f["kind"] for f in response.failures} == {"server_error"}
    default = min(32, (os.cpu_count() or 1) + 4)
    assert all(size is None or size <= default for size in pool_sizes)


# --- F21: completeness of what could not be planned --------------------------------------------


def test_geometry_for_an_unsupported_summary_level_is_recorded(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("170")  # consolidated city
    response = cdh.get_data(within=DE, include_geometry=True)

    assert plan["data"] == [call("GEO_ID,B01001_001E", "consolidated city:*", "state:10", "170")]
    assert len(rows(response)) == 1
    assert plan["geometry"] == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"
    assert failure["sumlev"] == "170"
    assert "geometry" in failure["reason"]


def test_geometry_for_microdata_is_recorded(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, lambda base, params: data_reply(params) if base == PUMS_URL else None)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2022, patterns=PUMS)
    cdh.set_products()
    cdh.set_geos("795")
    cdh.set_variables(["AGEP", "SEX"])
    response = cdh.get_data(
        within={"state": "10", "public use microdata area": "*"}, include_geometry=True
    )

    assert len(rows(response)) == 1
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"
    assert "microdata" in failure["reason"]


def test_geometry_with_the_services_list_unavailable_is_recorded(monkeypatch, plan, capsys):
    def route(base, params):
        if base == SERVICES_URL:
            return 503, "Service Unavailable"
        return answer_data(base, params)

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)
    assert len(rows(response)) == 1
    assert response.complete is False
    assert {f["stage"] for f in response.failures} <= {"planning", "geometry"}
    assert len(response.failures) == 1


def test_geometry_with_the_map_server_missing_is_recorded(monkeypatch, plan, capsys):
    def route(base, params):
        if base == SERVICES_URL:
            return 200, {"services": [{"name": "TIGERweb/tigerWMS_Current", "type": "MapServer"}]}
        return answer_data(base, params)

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)
    assert len(rows(response)) == 1
    assert plan["geometry"] == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"
    assert "tigerWMS_ACS2023" in failure["reason"]


def test_no_api_calls_determined_is_incomplete(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    response = cdh.get_data(within=[])
    assert plan["data"] == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"


def test_no_variables_or_groups_is_incomplete(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    response = cdh.get_data(within=DE)
    assert plan["data"] == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"
    assert "set_variables" in failure["reason"] or "variables" in failure["reason"]


def test_missing_geometry_libraries_is_incomplete(monkeypatch, plan, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    real_find_spec = HELPER_MODULE.find_spec
    monkeypatch.setattr(
        HELPER_MODULE, "find_spec", lambda name: None if name == "geopandas" else real_find_spec(name)
    )
    response = cdh.get_data(within=DE, include_geometry=True)
    assert plan["data"] == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "planning"
    assert "geopandas" in failure["reason"].lower()


# --- Unchanged when the query is valid -------------------------------------------------------------


def test_preview_of_a_valid_query_is_unchanged(replay_http, capsys):
    cdh = acs5_helper("050", key=None)
    capsys.readouterr()
    response = cdh.get_data(within=DE, preview_only=True)
    out = capsys.readouterr().out
    assert out == (
        "✅ Parameters created for 1 geo-variable/group combinations.\n"
        "ℹ️ Preview: this will yield 1 API call(s).\n"
        "  - Call 1: https://api.census.gov/data/2023/acs/acs5?get=B01001_001E"
        "&for=county:*&in=state:10\n"
    )
    assert response.failures == []
    assert response.complete is True


def test_valid_geometry_query_prints_what_it_printed_before(replay_http, capsys):
    cdh = acs5_helper("050", key=None)
    capsys.readouterr()
    response = cdh.get_data(within=DE, include_geometry=True)
    out = capsys.readouterr().out
    assert out == (
        "✅ Parameters created for 1 geo-variable/group combinations.\n"
        "✅ Data fetching complete. Stacking results.\n"
        "✅ Geometry fetching complete. Stacking results.\n"
    ) or out == (
        "✅ Parameters created for 1 geo-variable/group combinations.\n"
        "✅ Geometry fetching complete. Stacking results.\n"
        "✅ Data fetching complete. Stacking results.\n"
    )
    assert response.failures == []
    assert response.complete is True
    assert len(rows(response)) == 3


def test_valid_multi_clause_query_prints_what_it_printed_before(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=[DE, RI])
    out = capsys.readouterr().out
    assert out == (
        "✅ Parameters created for 1 geo-variable/group combinations.\n"
        "✅ Data fetching complete. Stacking results.\n"
    )
    assert response.complete is True
    assert len(rows(response)) == 2
