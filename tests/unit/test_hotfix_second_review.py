"""Regression tests for fixes from the second independent review of this release (0.9.0).

These close the seven new findings of that review:

* S1: completeness followed the most recent metadata fetch, not the selection:
  a product that dropped out while a setter ran was forgotten once a later
  listing succeeded, and a failed exploratory listing marked a whole result
  incomplete. Empty ``{"variables": {}}`` and HTTP 206 metadata were accepted.
* S2: a group call accepted a reply holding none of the requested data, and a
  reply for another state (or with no geography columns) was used as data.
* S3: false-valued and non-string scope codes became wildcards or raised
  ``TypeError``; a key ignored by one selected level was ignored silently.
* S4: a partly percent-encoded or case-changed key escaped redaction, and a
  key echoed in geography metadata reached a failure's ``sumlev``.
* S5: geometry counted unusable features (no ``GEOID``, null geometry, another
  state's identifiers, a missing layer) as complete.
* S6: ``get_data`` called again from inside its own run deadlocked.
* S7: listings were cleared at the wrong moments: a valid PUMS recovery
  sequence failed, a superseded variable listing was reused, a listing whose
  ``logic`` callable raised survived, and ``params`` outlived a failed setter.

All tests are offline: ``FakeAPI`` serves the recordings under
``tests/unit/fixtures/`` unless a route answers a request itself.
"""

import json
import threading
from urllib.parse import unquote

import pytest

from cendat import CenDatHelper

from conftest import HELPER_MODULE
from test_hotfix_failure_visibility import (
    ACS5,
    ACS5_URL,
    FAKE_KEY,
    FakeAPI,
    acs5_helper,
    assert_failures_clean,
    data_reply,
    rows,
)

ACS5_2022_URL = "https://api.census.gov/data/2022/acs/acs5"
ACS5_URLS = (ACS5_2022_URL, ACS5_URL)
PUMS = r"/acs/acs1/pums\)$"
PUMS_URL = "https://api.census.gov/data/2022/acs/acs1/pums"
PUMA = "public use microdata area"
DE = {"state": "10"}
RI = {"state": "44"}
TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"
LAYERS_URL = f"{TIGER}/tigerWMS_ACS2023/MapServer"
COUNTY_QUERY = f"{LAYERS_URL}/82/query"
WATCHDOG_SECONDS = 10


# --- Helpers ------------------------------------------------------------------------


def is_data(base, params, urls=ACS5_URLS):
    return base in urls and "get" in params and params.get("get") != "NAME"


def answer_data(base, params):
    return data_reply(params) if is_data(base, params) else None


def data_calls(api, urls=ACS5_URLS):
    return [p for b, p, _ in api.sent if is_data(b, p, urls)]


def vintages_with_rows(items):
    return sorted({item["vintage"][0] for item in items if item.get("data")})


def kinds(failures):
    return sorted(f["kind"] for f in failures)


def key_free(text):
    lowered = unquote(unquote(text)).lower()
    return FAKE_KEY.lower() not in lowered and FAKE_KEY.lower() not in text.lower()


class Switch:
    """A route that answers one metadata URL with `reply` while `on` is true."""

    def __init__(self, url, reply=(503, "Service Unavailable"), on=False, fallback=answer_data):
        self.url = url
        self.reply = reply
        self.on = on
        self.fallback = fallback

    def __call__(self, base, params):
        if self.on and base == self.url:
            return self.reply
        return self.fallback(base, params)


def two_vintages(switch, failing_setter=None, group=None, variables="B01001_001E"):
    """Select ACS5 2022 and 2023, counties, and named variables (or a group),
    with `switch` on only while `failing_setter` runs."""
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=[2022, 2023], patterns=ACS5)
    cdh.set_products()
    assert len(cdh.products) == 2
    switch.on = failing_setter == "set_geos"
    cdh.set_geos("050")
    switch.on = failing_setter in ("set_variables", "set_groups")
    if group is not None:
        cdh.set_groups(group)
    else:
        cdh.set_variables(variables)
    switch.on = False
    return cdh


def run_mode(cdh, mode, within=DE):
    """Run get_data as `mode`; return (failures, result items)."""
    if mode == "in_place":
        assert cdh.get_data(within=within, in_place=True) is None
        return cdh.failures, cdh.params
    response = cdh.get_data(within=within, preview_only=(mode == "preview"))
    assert response.complete is (response.failures == [])
    return response.failures, response._data


def with_watchdog(target):
    """Run `target` in a daemon thread; True if it finished in time."""
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(WATCHDOG_SECONDS)
    return not thread.is_alive()


# --- S1: completeness follows the selection -------------------------------------------


SELECTION_CASES = {
    # endpoint failing while the setter ran, the setter, the later listing, group
    "variables then list_variables": ("variables", "set_variables", "list_variables", None),
    "geography then list_geos": ("geography", "set_geos", "list_geos", None),
    "groups then list_groups (group mode)": ("groups", "set_groups", "list_groups", "B01001"),
}


@pytest.mark.parametrize("mode", ["run", "preview", "in_place"])
@pytest.mark.parametrize("case", list(SELECTION_CASES))
def test_product_dropped_by_a_setter_stays_missing_after_a_good_listing(monkeypatch, capsys, case, mode):
    endpoint, setter, listing, group = SELECTION_CASES[case]
    switch = Switch(f"{ACS5_2022_URL}/{endpoint}.json")
    FakeAPI(monkeypatch, switch)
    cdh = two_vintages(switch, setter, group=group)
    getattr(cdh, listing)()  # succeeds for both vintages now

    failures, items = run_mode(cdh, mode)
    if mode != "preview":
        assert vintages_with_rows(items) == [2023]
    else:
        assert cdh.n_calls == 1
    [missing] = [f for f in failures if f["kind"] == "product_not_covered"]
    assert missing["stage"] == "planning"
    assert missing["vintage"] == [2022]
    assert "2022/acs/acs5" in missing["product"]
    assert_failures_clean(failures)


@pytest.mark.parametrize("mode", ["run", "preview", "in_place"])
def test_failed_exploratory_listing_does_not_mark_a_whole_result(monkeypatch, capsys, mode):
    switch = Switch(f"{ACS5_2022_URL}/variables.json")
    FakeAPI(monkeypatch, switch)
    cdh = two_vintages(switch)
    switch.on = True
    cdh.list_variables()  # 2022 fails here, after the selection
    switch.on = False

    failures, items = run_mode(cdh, mode)
    assert failures == []
    if mode != "preview":
        assert vintages_with_rows(items) == [2022, 2023]
    else:
        assert cdh.n_calls == 2


@pytest.mark.parametrize(
    "reply",
    [
        (200, {"variables": {}}),
        (206, {"variables": {"B01001_001E": {"label": "Total", "group": "B01001"}}}),
    ],
    ids=["empty-variables", "http-206"],
)
def test_unusable_variable_metadata_leaves_the_product_uncovered(monkeypatch, capsys, reply):
    switch = Switch(f"{ACS5_2022_URL}/variables.json", reply=reply)
    FakeAPI(monkeypatch, switch)
    cdh = two_vintages(switch, "set_variables")
    response = cdh.get_data(within=DE)
    assert vintages_with_rows(response._data) == [2023]
    assert response.complete is False
    [missing] = [f for f in response.failures if f["kind"] == "product_not_covered"]
    assert missing["vintage"] == [2022]
    assert "variable" in missing["reason"]


def test_explicit_name_missing_from_one_product_is_recorded(monkeypatch, capsys):
    only_population = {"variables": {"B01001_001E": {"label": "Total", "group": "B01001"}}}
    switch = Switch(f"{ACS5_2022_URL}/variables.json", reply=(200, only_population), on=True)
    api = FakeAPI(monkeypatch, switch)
    cdh = two_vintages(switch, "set_variables", variables=["B01001_001E", "B19013_001E"])
    switch.on = True  # 2022 still lacks B19013_001E
    response = cdh.get_data(within=DE)

    assert vintages_with_rows(response._data) == [2022, 2023]
    assert {p["get"] for p in data_calls(api)} == {"B01001_001E", "B01001_001E,B19013_001E"}
    assert response.complete is False
    [missing] = response.failures
    assert missing["kind"] == "name_not_in_product"
    assert missing["vintage"] == [2022]
    assert "B19013_001E" in missing["reason"]


def test_argumentless_set_variables_is_exempt_from_the_name_check(monkeypatch, capsys):
    only_population = {"variables": {"B01001_001E": {"label": "Total", "group": "B01001"}}}
    switch = Switch(f"{ACS5_2022_URL}/variables.json", reply=(200, only_population), on=True)
    FakeAPI(monkeypatch, switch)
    cdh = two_vintages(switch, "set_variables", variables=["B01001_001E", "B19013_001E"])
    switch.on = True
    cdh.list_variables(patterns="^B(01001|19013)_001E$", match_in="name")
    cdh.set_variables()
    response = cdh.get_data(within=DE)
    assert response.failures == []


# --- S2: replies must hold what was asked for -----------------------------------------


def group_helper(group="B19013"):
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_groups(group)
    return cdh


@pytest.mark.parametrize(
    "reply",
    [
        [["state", "county"], ["10", "001"]],
        [["NAME", "GEO_ID", "B01001_001E", "state", "county"],
         ["Kent", "0500000US10001", "5", "10", "001"]],
    ],
    ids=["no-requested-columns", "unrelated-measure"],
)
def test_group_reply_without_the_group_is_a_failure(monkeypatch, capsys, reply):
    def route(base, params):
        return (200, reply) if is_data(base, params) else None

    FakeAPI(monkeypatch, route)
    response = group_helper().get_data(within=DE, include_names=True, include_geoids=True)
    assert rows(response) == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["kind"] == "malformed_reply"


def test_reply_for_another_state_is_a_failure(monkeypatch, capsys):
    delaware = [["B01001_001E", "state", "county"],
                ["181851", "10", "001"], ["570719", "10", "003"], ["253302", "10", "005"]]

    def route(base, params):
        return (200, delaware) if is_data(base, params) else None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=[DE, RI])
    assert sorted(row[-1] for row in rows(response)) == ["001", "003", "005"]
    assert response.complete is False
    [failure] = response.failures
    assert failure["kind"] == "malformed_reply"
    assert failure["params"]["in"] == "state:44"


def test_reply_without_its_geography_column_is_a_failure(monkeypatch, capsys):
    def route(base, params):
        return (200, [["B01001_001E"], ["5"]]) if is_data(base, params) else None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE)
    assert rows(response) == []
    [failure] = response.failures
    assert failure["kind"] == "malformed_reply"


def test_reply_for_another_code_than_requested_is_a_failure(monkeypatch, capsys):
    def route(base, params):
        if is_data(base, params):
            return 200, [["B01001_001E", "state", "county"], ["5", "10", "005"]]
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within={"state": "10", "county": "001"})
    assert rows(response) == []
    assert [f["kind"] for f in response.failures] == ["malformed_reply"]


def test_reordered_header_with_repeated_names_is_realigned(monkeypatch, capsys):
    first = ["NAME", "GEO_ID", "B19013_001E", "GEO_ID", "NAME", "state", "county"]
    second = ["state", "NAME", "B19013_001E", "GEO_ID", "county", "NAME", "GEO_ID"]

    def route(base, params):
        if not is_data(base, params):
            return None
        state = params["in"].split(":")[1]
        values = {"NAME": f"name-{state}", "GEO_ID": f"0500000US{state}001",
                  "B19013_001E": f"5{state}", "state": state, "county": "001"}
        header = first if state == "10" else second
        return 200, [header, [values[c] for c in header]]

    FakeAPI(monkeypatch, route)
    response = group_helper().get_data(
        within=[DE, RI], include_names=True, include_geoids=True, max_workers=1
    )
    assert response.failures == []
    [item] = response._data
    schema = item["schema"]
    assert len(item["data"]) == 2
    for row in item["data"]:
        state = row[schema.index("state")]
        for i, column in enumerate(schema):
            expected = {"NAME": f"name-{state}", "GEO_ID": f"0500000US{state}001",
                        "B19013_001E": f"5{state}", "county": "001"}.get(column, state)
            assert row[i] == expected


# --- S3: scope codes are non-empty strings ---------------------------------------------


@pytest.mark.parametrize(
    "geos, within",
    [
        ("040", {"state": 0}),
        ("040", {"state": False}),
        ("050", {"state": "10", "county": 0}),
        ("040", {"state": 10}),
        ("040", {"state": 10.0}),
        ("040", {"state": {"code": "10"}}),
        ("040", {"state": ["10", 44]}),
    ],
    ids=["zero", "false", "county-zero", "int", "float", "dict", "list-with-int"],
)
def test_codes_that_are_not_text_are_rejected(monkeypatch, capsys, geos, within):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(geos)
    capsys.readouterr()
    response = cdh.get_data(within=within)  # TypeError before the fix, for some
    out = capsys.readouterr().out

    assert not [p for p in data_calls(api) if p["for"].endswith("*") and not p.get("in")]
    assert not [p for p in data_calls(api) if "state:10" not in p["for"] + p.get("in", "")]
    assert response.complete is False
    [bad] = [f for f in response.failures if f["kind"] == "invalid_scope"]
    assert "text" in bad["reason"] and '"08"' in bad["reason"]
    assert "❌" in out


def test_a_key_that_does_not_restrict_every_level_is_noted(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(["020", "050"])
    capsys.readouterr()
    response = cdh.get_data(within=DE)
    out = capsys.readouterr().out

    assert sorted((p["for"], p.get("in")) for p in data_calls(api)) == [
        ("county:*", "state:10"), ("region:*", None),
    ]
    assert response.complete is True and response.failures == []
    notes = [line for line in out.splitlines() if "does not restrict" in line]
    assert len(notes) == 1
    assert notes[0].startswith("ℹ️") and "'state'" in notes[0] and "region" in notes[0]


# --- S4: redaction ---------------------------------------------------------------------


def encode(text, lower=False):
    return "".join(("%{:02x}" if lower else "%{:02X}").format(b) for b in text.encode())


ECHOES = {
    "first character encoded": encode(FAKE_KEY[0]) + FAKE_KEY[1:],
    "every other character encoded": "".join(
        encode(c, lower=True) if i % 2 else c for i, c in enumerate(FAKE_KEY)
    ),
    "uppercased, fully encoded": encode(FAKE_KEY.upper()),
    "lowercased, last character encoded": FAKE_KEY.lower()[:-1] + encode(FAKE_KEY[-1].lower()),
}


@pytest.mark.parametrize("echo", list(ECHOES))
def test_partly_encoded_key_is_redacted(monkeypatch, capsys, echo):
    body = f"bad request: {ECHOES[echo]} is not valid"

    def route(base, params):
        return (400, body) if is_data(base, params) else None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE)
    out = capsys.readouterr().out
    [failure] = response.failures
    assert "bad request" in failure["reason"]
    assert key_free(out)
    assert key_free(json.dumps(response.failures))


def test_key_echoed_in_geography_metadata_is_not_stored(monkeypatch, capsys):
    geography = {"fips": [{"name": "county", "geoLevelDisplay": FAKE_KEY,
                           "requires": ["state"], "wildcard": ["state"],
                           "optionalWithWCFor": "state"}]}

    def route(base, params):
        if base == f"{ACS5_URL}/geography.json":
            return 200, geography
        if is_data(base, params):
            return 400, "error: unknown variable"
        return None

    FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("county", by="desc")
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within=DE)
    out = capsys.readouterr().out
    assert response.failures
    assert key_free(json.dumps(response.failures))
    assert key_free(out)


def test_every_failure_field_is_redacted():
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.params = [{"product": "p", "vintage": [2023, FAKE_KEY], "sumlev": FAKE_KEY}]
    cdh._record_failure("data", None, None, None, f"kind-{FAKE_KEY}", "reason", 0)
    cdh._record_failure(f"stage-{FAKE_KEY}", None, None, None, "x", "y", vintage=[FAKE_KEY])
    assert key_free(json.dumps(cdh.failures))


# --- S5: geometry coverage --------------------------------------------------------------


def feature(geoid, geometry=True):
    properties = {"NAME": "x"}
    if geoid is not ...:
        properties["GEOID"] = geoid
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-75.5, 39.0]} if geometry else None,
        "properties": properties,
    }


def collection(features):
    return {"type": "FeatureCollection", "features": features}


DE_COUNTIES = ("10001", "10003", "10005")

GEOMETRY_CASES = {
    "count 0": (0, []),
    "features without GEOID": (3, [feature(...) for _ in DE_COUNTIES]),
    "null GEOID": (3, [feature(None) for _ in DE_COUNTIES]),
    "null geometries": (3, [feature(g, geometry=False) for g in DE_COUNTIES]),
    "Rhode Island identifiers": (3, [feature(g) for g in ("44001", "44003", "44005")]),
}


@pytest.mark.parametrize("case", list(GEOMETRY_CASES))
def test_geometry_must_cover_every_data_row(monkeypatch, capsys, case):
    count, features = GEOMETRY_CASES[case]

    def route(base, params):
        if base == COUNTY_QUERY:
            if params.get("returnCountOnly") == "true":
                return 200, {"count": count}
            return 200, collection(features)
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)

    assert sorted(row[-1] for row in rows(response)) == ["001", "003", "005"]
    assert response.complete is False
    geometry_failures = [f for f in response.failures if f["stage"] == "geometry"]
    assert geometry_failures
    assert {f["kind"] for f in geometry_failures} == {"incomplete_geometry"}
    geometry = response._data[0]["geometry"]
    if len(geometry):
        assert geometry["GEOID"].notna().all()
        assert not (geometry.geometry.isna() | geometry.geometry.is_empty).any()
    assert_failures_clean(response.failures)


def test_uncovered_rows_are_counted_in_the_reason(monkeypatch, capsys):
    def route(base, params):
        if base == COUNTY_QUERY:
            if params.get("returnCountOnly") == "true":
                return 200, {"count": 0}
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)
    [failure] = response.failures
    assert failure["kind"] == "incomplete_geometry"
    assert "3 of 3" in failure["reason"]
    assert "10001" in failure["reason"]


def test_place_layer_missing_from_the_layer_list_is_incomplete(monkeypatch, capsys):
    place_query = f"{LAYERS_URL}/28/query"

    def route(base, params):
        if base == LAYERS_URL:
            return 200, {"layers": [{"id": 28, "name": "Incorporated Places"}]}
        if base == place_query:
            if params.get("returnCountOnly") == "true":
                return 200, {"count": 1}
            return 200, collection([feature("1021200")])
        if is_data(base, params):
            header = params["get"].split(",") + ["state", "place"]
            return 200, [
                header,
                ["1600000US1021200", "5", "10", "21200"],
                ["1600000US1050000", "6", "10", "50000"],
            ]
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("160").get_data(within=DE, include_geometry=True)
    assert len(rows(response)) == 2
    assert response.complete is False
    [failure] = response.failures
    assert failure["kind"] == "incomplete_geometry"
    assert "1 of 2" in failure["reason"] and "1050000" in failure["reason"]


def test_tigerweb_page_with_http_206_is_a_failure(monkeypatch, capsys):
    def route(base, params):
        if base == COUNTY_QUERY and params.get("returnCountOnly") != "true":
            return 206, collection([feature(g) for g in DE_COUNTIES])
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)
    assert len(rows(response)) == 3
    assert response.complete is False
    # The refused page, then the coverage summary for the rows it left bare.
    assert [(f["stage"], f["kind"]) for f in response.failures] == [
        ("geometry", "unexpected_status"), ("geometry", "incomplete_geometry"),
    ]


# --- S6: a re-entrant get_data is refused, not deadlocked ---------------------------------


def test_get_data_from_inside_its_own_planning_is_refused(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    inner = {}

    class Reentrant(CenDatHelper):
        armed = False

        def list_variables(self, *args, **kwargs):
            if self.armed:
                self.armed = False
                inner["response"] = self.get_data(preview_only=True)
            return super().list_variables(*args, **kwargs)

    cdh = Reentrant(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_groups("B19013")
    cdh.armed = True
    outer = {}
    assert with_watchdog(lambda: outer.setdefault("response", cdh.get_data(within=DE)))

    assert inner["response"].complete is False
    assert [f["kind"] for f in inner["response"].failures] == ["reentrant_call"]
    assert rows(inner["response"]) == []
    assert outer["response"].complete is True
    assert len(rows(outer["response"])) == 1


def test_get_data_from_a_worker_of_its_own_run_is_refused(monkeypatch, capsys):
    inner = {}
    holder = {}

    def route(base, params):
        if is_data(base, params):
            if "response" not in inner:
                inner["response"] = holder["cdh"].get_data(within=RI, preview_only=True)
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    cdh = holder["cdh"] = acs5_helper("050")
    outer = {}
    assert with_watchdog(lambda: outer.setdefault("response", cdh.get_data(within=DE)))

    assert [f["kind"] for f in inner["response"].failures] == ["reentrant_call"]
    assert outer["response"].complete is True
    assert outer["response"].failures == []
    assert len(rows(outer["response"])) == 1
    assert cdh.failures == []


# --- S7: listings belong to the selection they were made under -----------------------------


def test_pums_recovery_sequence_runs_the_query(monkeypatch, capsys):
    def route(base, params):
        return data_reply(params) if base == PUMS_URL and "for" in params else None

    api = FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2022, patterns=PUMS)
    cdh.set_products()
    cdh.set_geos("795")
    assert cdh.list_variables(patterns="^AGEP$", match_in="name")
    assert cdh.list_groups() == []
    cdh.set_groups()  # nothing to set: fails
    cdh.set_variables()  # the AGEP listing is still valid
    response = cdh.get_data(within={"state": "10", PUMA: "*"})

    assert [p["get"] for p in data_calls(api, (PUMS_URL,))] == ["AGEP"]
    assert response.complete is True
    assert len(rows(response)) == 1


def test_variable_listing_from_before_a_group_change_is_not_reused(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")  # B01001_001E set explicitly: that makes no listing
    cdh.set_groups("B19013")
    capsys.readouterr()
    cdh.set_variables()
    assert "No variables to set. Run `list_variables` first." in capsys.readouterr().out
    response = cdh.get_data(within=DE)
    assert not [p for p in data_calls(api) if "B01001_001E" in p["get"]]
    assert response.complete is False


def raising_logic(matches):
    raise RuntimeError("logic failed")


@pytest.mark.parametrize(
    "listing, setter",
    [
        (lambda cdh: cdh.list_products(years=2022, patterns=["acs", "5"], logic=raising_logic),
         "set_products"),
        (lambda cdh: cdh.list_geos(patterns=["a", "b"], logic=raising_logic), "set_geos"),
        (lambda cdh: cdh.list_groups(patterns=["a", "b"], logic=raising_logic), "set_groups"),
        (lambda cdh: cdh.list_variables(patterns=["a", "b"], logic=raising_logic),
         "set_variables"),
    ],
    ids=["products", "geos", "groups", "variables"],
)
def test_listing_whose_logic_raises_leaves_nothing_to_set(monkeypatch, capsys, listing, setter):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.list_geos()
    cdh.list_groups()
    cdh.list_variables()
    with pytest.raises(RuntimeError):
        listing(cdh)
    getattr(cdh, setter)()
    assert setter in cdh._failed_setters


def test_failed_setter_clears_params_of_an_in_place_run(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.get_data(within=DE, in_place=True)
    assert cdh.params and cdh.params[0]["data"]
    cdh.set_variables("NOSUCH_001E")
    assert cdh.params == []


# --- H: codes, retries ---------------------------------------------------------------------


@pytest.mark.parametrize("code", ["001-1", "ZZ_1", "A.B", "AB 1", "1", "A" * 20])
def test_widened_geography_codes_are_accepted(code):
    assert HELPER_MODULE._is_geo_code(code)


@pytest.mark.parametrize("code", ["-01", "'01", "0\\1", "0\n1", "A" * 21, "", " 1", 1])
def test_unsafe_geography_codes_are_refused(code):
    assert not HELPER_MODULE._is_geo_code(code)


def test_hyphenated_discovered_code_is_used(monkeypatch, capsys):
    def route(base, params):
        if base == ACS5_URL and params.get("get") == "NAME":
            return 200, [["NAME", "state", "place"], ["Somewhere", "10", "21-200"]]
        return answer_data(base, params)

    api = FakeAPI(monkeypatch, route)
    response = acs5_helper("155").get_data(within=DE)  # discovers places
    assert [p.get("in") for p in data_calls(api)] == ["state:10 place:21-200"]
    assert response.complete is True


def test_retried_request_that_then_fails_says_how_often_it_was_sent(monkeypatch, capsys):
    attempts = []

    def route(base, params):
        if is_data(base, params):
            attempts.append(1)
            return (503, "busy") if len(attempts) == 1 else (400, "error: bad")
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE)
    [failure] = response.failures
    assert failure["status"] == 400
    assert "sent 2 times" in failure["reason"]


# --- Valid queries stay complete and quiet -------------------------------------------------


def assert_quiet_and_complete(response, out):
    assert response.failures == [] and response.complete is True
    assert rows(response)
    for marker in ("❌", "⚠️", "does not restrict", "incomplete"):
        assert marker not in out, out


def test_valid_two_vintage_query_is_complete(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = two_vintages(Switch("nothing"))
    capsys.readouterr()
    response = cdh.get_data(within=[DE, RI])
    assert_quiet_and_complete(response, capsys.readouterr().out)
    assert vintages_with_rows(response._data) == [2022, 2023]


def test_valid_group_query_is_complete(monkeypatch, capsys):
    header = ["NAME", "B19013_001E", "B19013_001EA", "B19013_001M", "B19013_001MA",
              "GEO_ID", "NAME", "GEO_ID", "state", "county"]

    def route(base, params):
        if is_data(base, params):
            return 200, [header, ["Kent", "5", None, "1", None, "0500000US10001",
                                  "Kent", "0500000US10001", "10", "001"]]
        return None

    FakeAPI(monkeypatch, route)
    cdh = group_helper()
    capsys.readouterr()
    response = cdh.get_data(within=DE, include_names=True, include_geoids=True)
    assert_quiet_and_complete(response, capsys.readouterr().out)


def test_valid_microdata_query_is_complete(monkeypatch, capsys):
    def route(base, params):
        if base == PUMS_URL and "for" in params:
            header = params["get"].split(",") + ["state", PUMA]
            return 200, [header, ["30", "1", "10", "00101"], ["41", "2", "10", "00102"]]
        return None

    FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2022, patterns=PUMS)
    cdh.set_products()
    cdh.set_geos("795")
    cdh.set_variables(["AGEP", "SEX"])
    capsys.readouterr()
    response = cdh.get_data(within={"state": "10", PUMA: "*"})
    assert_quiet_and_complete(response, capsys.readouterr().out)
    assert len(rows(response)) == 2


def test_valid_geometry_query_is_complete(monkeypatch, capsys):
    FakeAPI(monkeypatch)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=DE, include_geometry=True)
    assert_quiet_and_complete(response, capsys.readouterr().out)
    assert len(response._data[0]["geometry"]) == 3


# --- Second fix round, follow-up: verification findings ----------------------------


CBP_VARIABLES = {
    name: {"label": name, "concept": "Business patterns", "group": "CB2100CBP",
           "predicateType": "int"}
    for name in ("EMP", "ESTAB", "PAYANN")
}


def cbp_route(reply_header=None):
    """ACS5 2023 metadata with a County Business Patterns-shaped group added:
    its variables do not contain the group's name (as in the real CBP and
    Economic Census products)."""
    recordings = {}

    def route(base, params):
        if base == f"{ACS5_URL}/groups.json":
            return 200, {"groups": [{"name": "CB2100CBP", "description": "CBP"}]}
        if base == f"{ACS5_URL}/variables.json":
            return 200, {"variables": dict(CBP_VARIABLES)}
        if is_data(base, params):
            recordings["get"] = params["get"]
            header = reply_header or ["EMP", "ESTAB", "PAYANN", "GEO_ID", "NAME",
                                      "state", "county"]
            values = {"GEO_ID": "0500000US10001", "NAME": "Kent", "state": "10",
                      "county": "001"}
            return 200, [header, [values.get(c, "5") for c in header]]
        return None

    return route, recordings


def test_group_whose_variables_lack_its_name_is_accepted(monkeypatch, capsys):
    route, recorded = cbp_route()
    FakeAPI(monkeypatch, route)
    response = group_helper("CB2100CBP").get_data(within=DE)
    assert recorded["get"] == "group(CB2100CBP)"
    assert response.failures == [] and response.complete is True
    assert len(rows(response)) == 1


def test_group_reply_without_any_of_its_variables_is_still_refused(monkeypatch, capsys):
    route, _ = cbp_route(reply_header=["B01001_001E", "state", "county"])
    FakeAPI(monkeypatch, route)
    response = group_helper("CB2100CBP").get_data(within=DE)
    assert rows(response) == []
    assert [f["kind"] for f in response.failures] == ["malformed_reply"]


@pytest.mark.parametrize(
    "setter, listing",
    [("set_geos", "list_geos"), ("set_groups", "list_groups"),
     ("set_variables", "list_variables")],
)
def test_listing_from_another_selection_is_named_as_such(monkeypatch, capsys, setter, listing):
    FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    assert getattr(cdh, listing)()
    cdh.list_products(years=2022, patterns=ACS5)
    cdh.set_products()  # another product: the listing no longer applies
    capsys.readouterr()
    getattr(cdh, setter)()
    out = capsys.readouterr().out
    assert f"The last `{listing}` result was made under a different product" in out
    assert f"Run `{listing}` again" in out
    assert "first." not in out
    assert setter in cdh._failed_setters


@pytest.mark.parametrize(
    "setter, listing",
    [("set_geos", "list_geos"), ("set_groups", "list_groups"),
     ("set_variables", "list_variables")],
)
def test_no_listing_at_all_keeps_the_first_message(monkeypatch, capsys, setter, listing):
    FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    capsys.readouterr()
    getattr(cdh, setter)()
    out = capsys.readouterr().out
    assert f"Run `{listing}` first." in out
    assert "different product" not in out


def set_names(cdh):
    return sorted(n for v in cdh.variables for n in v["names"])


def test_describe_groups_keeps_the_variables_listing(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    listed = cdh.list_variables(patterns="^B19013_00[12]E$", match_in="name", to_dicts=False)
    assert listed == ["B19013_001E", "B19013_002E"] or listed == ["B19013_001E"]
    cdh.describe_groups("B19013")
    cdh.set_variables()
    assert set_names(cdh) == sorted(listed)


def test_describe_groups_keeps_the_groups_listing(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    assert cdh.list_groups(patterns="^B19013$", match_in="name", to_dicts=False) == ["B19013"]
    cdh.describe_groups("B19013")
    cdh.set_groups()
    assert [g["name"] for g in cdh.groups] == ["B19013"]


def test_group_mode_planning_keeps_the_variables_listing(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.set_groups("B01001")
    listed = cdh.list_variables(patterns="^B01001_00[123]E$", match_in="name", to_dicts=False)
    assert len(listed) == 3
    cdh.get_data(within=DE, preview_only=True)  # group mode
    cdh.set_variables()
    assert set_names(cdh) == listed


class Unhashable(CenDatHelper):
    def __eq__(self, other):
        return self is other


def unhashable_helper():
    cdh = Unhashable(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    return cdh


@pytest.mark.parametrize("other", [False, True], ids=["same-helper", "second-helper"])
def test_nested_get_data_on_unhashable_helpers(monkeypatch, capsys, other):
    """Each helper object has its own lock: a nested call is refused on the
    same helper and runs on a second one."""
    inner = {}
    helpers = {}

    def route(base, params):
        if is_data(base, params) and "response" not in inner:
            target = helpers["second"] if other else helpers["first"]
            inner["response"] = target.get_data(within=RI, preview_only=True)
        return answer_data(base, params)

    FakeAPI(monkeypatch, route)
    helpers["first"] = unhashable_helper()
    helpers["second"] = unhashable_helper()
    outer = {}
    finished = threading.Thread(
        target=lambda: outer.setdefault("r", helpers["first"].get_data(within=DE)), daemon=True
    )
    finished.start()
    finished.join(5)
    assert not finished.is_alive()
    expected = [] if other else ["reentrant_call"]
    assert [f["kind"] for f in inner["response"].failures] == expected
    assert outer["r"].complete is True


def test_microdata_geometry_is_refused_once_per_parameter_set(monkeypatch, capsys):
    def route(base, params):
        if base == PUMS_URL and "for" in params:
            header = params["get"].split(",") + ["state", PUMA]
            return 200, [header, ["30", "1", "10", "00101"]]
        return None

    FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2022, patterns=PUMS)
    cdh.set_products()
    cdh.set_geos("795")
    cdh.set_variables(["AGEP", "SEX"])
    response = cdh.get_data(within={"state": "10", PUMA: "*"}, include_geometry=True)
    assert len(rows(response)) == 1
    assert [(f["stage"], f["kind"]) for f in response.failures] == [
        ("planning", "geometry_unsupported")
    ]


# --- Geometry coverage summary, always ----------------------------------------------
#
# Live TIGERweb (December 2026) answered the same query inconsistently: some
# counts came back 0 although the data had rows there, some pages came back
# empty although their count was positive. The summary must count every data
# row left without geometry, whatever the per-request failures say.

STATE_COUNTIES = {"10": ("001", "003"), "44": ("001", "003"), "24": ("001", "003")}


def flaky_tigerweb_route(counts, pages):
    """Counties of three states; TIGERweb answers state by state with
    `counts[state]` and the features listed in `pages[state]`."""

    def route(base, params):
        if is_data(base, params):
            state = params["in"].split(":")[1]
            header = params["get"].split(",") + ["state", "county"]
            return 200, [header] + [
                [f"0500000US{state}{c}" if n == "GEO_ID" else "5" for n in header[:-2]]
                + [state, c]
                for c in STATE_COUNTIES[state]
            ]
        if base == COUNTY_QUERY:
            state = params["where"].split("'")[1]
            if params.get("returnCountOnly") == "true":
                return 200, {"count": counts[state]}
            return 200, collection([feature(g) for g in pages[state]])
        return None

    return route


def test_summary_counts_every_row_without_geometry(monkeypatch, capsys):
    counts = {"10": 0, "44": 2, "24": 2}
    pages = {"10": [], "44": [], "24": ["24001", "24003"]}
    FakeAPI(monkeypatch, flaky_tigerweb_route(counts, pages))
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=[DE, RI, {"state": "24"}], include_geometry=True)
    out = capsys.readouterr().out

    assert len(rows(response)) == 6
    assert response.complete is False
    per_request = [f for f in response.failures if f["url"]]
    assert [f["kind"] for f in per_request] == ["incomplete_geometry"]
    assert "STATE IN ('44')" in per_request[0]["params"]["where"]
    [summary] = [f for f in response.failures if f["url"] is None]
    assert summary["kind"] == "incomplete_geometry"
    assert summary["reason"].startswith("4 of 6 data rows have no geometry")
    assert "running the query again" in summary["reason"]
    assert response.failures[-1] == summary
    geometry_lines = [line for line in out.splitlines() if line.startswith("❌")]
    assert "4 of 6 data rows" in geometry_lines[-1]


def test_summary_survives_many_distinct_request_reasons(monkeypatch, capsys):
    # Nine states, each with a different shortfall: more distinct reasons than
    # the report prints one by one; the summary is still printed.
    states = [f"{n:02d}" for n in (1, 2, 4, 5, 6, 8, 9, 10, 11)]
    for s in states:
        STATE_COUNTIES.setdefault(s, ("001", "003"))
    counts = {s: 3 + i for i, s in enumerate(states)}
    pages = {s: [] for s in states}
    FakeAPI(monkeypatch, flaky_tigerweb_route(counts, pages))
    capsys.readouterr()
    response = acs5_helper("050").get_data(
        within=[{"state": s} for s in states], include_geometry=True
    )
    out = capsys.readouterr().out
    assert "18 of 18 data rows have no geometry" in out
    assert response.complete is False


def test_no_summary_when_every_row_has_geometry(monkeypatch, capsys):
    counts = {"10": 2, "44": 2}
    pages = {"10": ["10001", "10003"], "44": ["44001", "44003"]}
    FakeAPI(monkeypatch, flaky_tigerweb_route(counts, pages))
    response = acs5_helper("050").get_data(within=[DE, RI], include_geometry=True)
    assert len(rows(response)) == 4
    assert response.failures == [] and response.complete is True
