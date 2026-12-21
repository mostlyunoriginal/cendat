"""The fake Census API and TIGERweb: they answer from the world and the
request alone, as the recorded measurements found the real services
answering; and answers written out by hand agree with both the fake
services and the expected answers, so a mistake in the world's facts that
both share is seen."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from urllib.parse import quote

import pytest

from cendat.contracts import Clause, Group, Options, Query, Target, Variables
from cendat.testing import FakeCensusAPI, HttpRequest, World
from cendat.testing import fake_api as fake_module
from cendat.testing import world as world_module
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY, LISTED, MICRO, TRACT, expected_answer

API = "https://api.census.gov/data"
TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"
KEY = "&key=0123456789abcdef0123456789abcdef"


@pytest.fixture
def api():
    return FakeCensusAPI(World())


def get(api, url, key=True):
    return api(HttpRequest(url + (KEY if key and "?" in url and "api.census" in url else "")))


def table(response):
    assert response.status == 200, (response.status, response.body[:200])
    return json.loads(response.body)


def data(api, product, query, key=True):
    return get(api, f"{API}/{product.vintage}/{product.dataset}?{query}", key)


def error(response):
    return response.status, response.body.decode("utf-8")


# --------------------------------------------------------------------------
# The data API
# --------------------------------------------------------------------------


def test_codes_the_world_lacks_are_dropped_and_a_request_matching_nothing_is_no_content(api):
    rows = table(data(api, ACS5_2023, "get=NAME&for=county:001,999&in=state:10"))
    assert rows == [["NAME", "state", "county"], ["County 10/001", "10", "001"]]
    assert data(api, ACS5_2023, "get=NAME&for=county:999&in=state:10").status == 204
    assert data(api, ACS5_2023, "get=NAME&for=county:999&in=state:10").body == b""
    assert len(table(data(api, ACS5_2023, "get=NAME&for=county:001,001&in=state:10"))) == 2
    assert data(api, ACS5_2023, "get=NAME&for=county:*&in=state:99").status == 204


def test_parents_follow_the_service_rules(api):
    both = table(data(api, ACS5_2023, "get=NAME&for=county:*&in=state:10,44"))
    assert sorted(r[1] for r in both[1:]) == ["10"] * 3 + ["44"] * 4
    assert len(table(data(api, ACS5_2023, "get=NAME&for=county:*"))) == 1 + 9
    assert error(data(api, ACS5_2023, "get=NAME&for=county:001&in=state:10,44")) == (400, "error: wildcard mismatch in geography hierarchy")
    assert error(data(api, ACS5_2023, "get=NAME&for=county:001&in=state:*")) == (400, "error: wildcard mismatch in geography hierarchy")
    assert error(data(api, ACS5_2023, "get=NAME&for=county:001")) == (400, "error: ambiguous geography")
    # The listed product lets no parent of a tract stay a wildcard.
    assert error(data(api, LISTED, "get=NAME&for=tract:*&in=state:44")) == (400, "error: ambiguous geography")
    assert error(data(api, LISTED, "get=NAME&for=tract:*&in=state:44 county:*")) == (400, "error: wildcard not allowed for 'county'")
    assert len(table(data(api, LISTED, "get=NAME&for=tract:*&in=state:44 county:001,007"))) == 1 + 4
    # ACS 5-year 2023 lets the county stay a wildcard under a named state (measured).
    assert len(table(data(api, ACS5_2023, "get=NAME&for=tract:*&in=state:44"))) == 1 + 7
    assert len(table(data(api, ACS5_2023, "get=NAME&for=tract:*&in=state:44 county:*"))) == 1 + 7
    assert error(data(api, ACS5_2023, "get=NAME&for=tract:*&in=county:001"))[0] == 400
    assert error(data(api, ACS5_2023, "get=NAME&for=place:*"))[0] == 400


def test_a_world_that_lets_a_county_stay_a_wildcard_for_tracts():
    api = FakeCensusAPI(World(wildcard={"state": (), "county": ("state",), "tract": ("county",)}))
    assert len(table(data(api, ACS5_2023, "get=NAME&for=tract:*&in=state:44"))) == 1 + 7
    assert error(data(api, ACS5_2023, "get=NAME&for=tract:000100&in=state:44 county:*")) == (
        400, "error: wildcard mismatch in geography hierarchy")
    assert error(data(api, ACS5_2023, "get=NAME&for=tract:000100&in=state:44")) == (400, "error: ambiguous geography")


def test_get_holds_at_most_fifty_known_items(api):
    fifty = ",".join(f"B{k:05d}_001E" for k in range(1, 51))
    assert len(table(data(api, ACS5_2023, f"get={fifty}&for=state:10"))[0]) == 51
    assert error(data(api, ACS5_2023, f"get={fifty},NAME&for=state:10"))[0] == 400
    assert error(data(api, ACS5_2023, "get=NOPE_001E&for=state:10")) == (400, "error: unknown variable 'NOPE_001E'")
    assert error(data(api, ACS5_2022, "get=B01001_003E&for=state:10"))[0] == 400
    assert data(api, ACS5_2023, "get=B01001_003E&for=state:10").status == 200


def test_columns_are_the_get_items_in_order_then_the_geography(api):
    rows = table(data(api, ACS5_2023, "get=GEO_ID,B01001_001E,NAME&for=county:003&in=state:10"))
    assert rows == [["GEO_ID", "B01001_001E", "NAME", "state", "county"], ["0500000US10003", "778718", "County 10/003", "10", "003"]]


def test_a_group_comes_back_as_its_members_sorted(api):
    rows = table(data(api, ACS5_2023, "get=group(B01001)&for=county:001&in=state:10"))
    assert rows[0] == ["B01001_001E", "B01001_002E", "B01001_003E", "GEO_ID", "NAME", "state", "county"]
    assert rows[0][:5] == sorted(World().groups(ACS5_2023)["B01001"]) != list(World().groups(ACS5_2023)["B01001"])
    assert error(data(api, ACS5_2023, "get=group(B01001),group(B01001)&for=state:10"))[0] == 400
    assert error(data(api, ACS5_2023, "get=group(NOPE)&for=state:10"))[0] == 400


def test_a_wrong_product_or_vintage_never_gets_the_intended_answer(api):
    assert error(data(api, ACS5_2023.__class__(dataset="acs/acs5", vintage=1901), "get=NAME&for=state:10"))[0] == 404
    assert error(data(api, ACS5_2023.__class__(dataset="acs/acs1", vintage=2023), "get=NAME&for=state:10"))[0] == 404
    a = table(data(api, ACS5_2023, "get=B01001_001E&for=county:001&in=state:10"))
    b = table(data(api, ACS5_2022, "get=B01001_001E&for=county:001&in=state:10"))
    assert a[1][0] == "562837" and b[1][0] == "877907"


def test_no_key_is_the_services_missing_key_answer(api):
    response = data(api, ACS5_2023, "get=NAME&for=state:10", key=False)
    headers = dict(response.headers)
    assert response.status == 302 and "missing_key" in headers["Location"] and headers["x-datawebapi-keyerror"] == "1"


def test_an_over_long_url_is_refused_as_measured(api):
    codes = ",".join(f"{k:06d}" for k in range(1, 1300))
    response = data(api, ACS5_2023, f"get=NAME&for=tract:{codes}&in=state:44 county:001")
    assert response.status == 520 and response.body.startswith(b"<!DOCTYPE html>") and len(response.body) == 7339
    assert len(f"{API}/2023/acs/acs5?get=NAME&for=tract:{codes}") > fake_module.MAX_URL_BYTES == 7498
    short = ",".join(f"{k:06d}" for k in range(1, 500))
    assert data(api, ACS5_2023, f"get=NAME&for=tract:{short}&in=state:44 county:001").status == 200
    # The other refusals a test can ask for: the HTML 400 the service once
    # gave for the same URL, and a bare 414.
    for status, body in ((400, b"<html>"), (414, b"")):
        other = data(FakeCensusAPI(World(), long_url_status=status), ACS5_2023,
                     f"get=NAME&for=tract:{codes}&in=state:44 county:001")
        assert other.status == status and other.body.startswith(body)
    assert len(data(FakeCensusAPI(World(), long_url_status=400), ACS5_2023, f"get=NAME&for=tract:{codes}").body) == 435
    with pytest.raises(ValueError):
        FakeCensusAPI(World(), long_url_status=413)


def test_a_url_of_the_largest_size_measured_as_accepted_is_answered(api):
    from cendat.testing.fake_api import HttpRequest

    base = f"{API}/2023/acs/acs5?get=NAME&for=state:10&key="
    assert api(HttpRequest(base + "k" * (7498 - len(base)))).status == 200
    assert api(HttpRequest(base + "k" * (7499 - len(base)))).status == 520


def test_rows_come_in_the_services_own_order(api):
    rows = table(data(api, ACS5_2023, "get=NAME&for=county:*&in=state:44"))[1:]
    codes = [r[-1] for r in rows]
    assert sorted(codes) == ["001", "003", "005", "007"] and codes != sorted(codes)
    reverse = FakeCensusAPI(World(), row_order="reverse")
    assert [r[-1] for r in table(data(reverse, ACS5_2023, "get=NAME&for=county:*&in=state:44"))[1:]] == codes[::-1]
    with pytest.raises(ValueError):
        FakeCensusAPI(World(), row_order="sorted")


def test_a_microdata_place_comes_once_for_each_row_it_holds(api):
    rows = table(data(api, MICRO, "get=P0001&for=county:*&in=state:44"))[1:]
    assert sorted(r[-1] for r in rows) == ["001", "003", "003", "005", "007", "007"]


def test_anything_else_is_not_found(api):
    assert get(api, "https://api.census.gov/elsewhere").status == 404
    assert get(api, "http://api.census.gov/data.json").status == 404
    assert api(HttpRequest(f"{API}/2023/acs/acs5?get=NAME&for=state:10{KEY}", method="POST")).status == 405
    assert error(data(api, ACS5_2023, "get=NAME&get=NAME&for=state:10"))[0] == 400
    with pytest.raises(TypeError):
        api("https://api.census.gov/data.json")


# --------------------------------------------------------------------------
# Metadata
# --------------------------------------------------------------------------


def test_metadata_endpoints_are_served_from_the_same_facts(api):
    catalog = table(get(api, "https://api.census.gov/data.json"))
    assert {(d["c_vintage"], "/".join(d["c_dataset"])) for d in catalog["dataset"]} == {
        (p.vintage, p.dataset) for p in World().products}
    assert any(d.get("c_isMicrodata") for d in catalog["dataset"])
    levels = table(get(api, f"{API}/2023/acs/acs5/geography.json"))["fips"]
    county = next(x for x in levels if x["name"] == "county")
    assert county["requires"] == ["state"] and county["wildcard"] == ["state"] and county["geoLevelDisplay"] == "050"
    tract = next(x for x in levels if x["name"] == "tract")
    assert tract["wildcard"] == ["county"] and tract["optionalWithWCFor"] == "county"  # as recorded
    listed = table(get(api, f"{API}/2023/test/listed/geography.json"))["fips"]
    assert "wildcard" not in next(x for x in listed if x["name"] == "tract")
    variables = table(get(api, f"{API}/2023/acs/acs5/variables.json"))["variables"]
    assert variables["B01001_001E"]["group"] == "B01001" and variables["B00001_001E"]["group"] == "N/A"
    assert "B01001_003E" not in table(get(api, f"{API}/2022/acs/acs5/variables.json"))["variables"]
    groups = table(get(api, f"{API}/2023/acs/acs5/groups.json"))["groups"]
    assert [g["name"] for g in groups] == ["B01001"] and groups[0]["variables"].endswith("/groups/B01001.json")
    members = table(get(api, f"{API}/2023/acs/acs5/groups/B01001.json"))["variables"]
    assert list(members) == list(World().groups(ACS5_2023)["B01001"])
    assert get(api, f"{API}/2023/acs/acs5/groups/NOPE.json").status == 404
    assert get(api, f"{API}/1901/acs/acs5/geography.json").status == 404
    assert get(api, f"{API}/2023/acs/acs5/sorts.json").status == 404


# --------------------------------------------------------------------------
# TIGERweb
# --------------------------------------------------------------------------


def where(text):
    return quote(text, safe="*,:()")


W_STATE_IN_10 = where("STATE IN ('10')")
W_STATE_IN_10_AND_COUNTY_IN_003_999 = where("STATE IN ('10') AND COUNTY IN ('003','999')")
W_TRACT_IN_000100 = where("TRACT IN ('000100')")
W_STATE_IN_72 = where("STATE IN ('72')")
W_STATE_IN_10_AND_COUNTY_IN_001 = where("STATE IN ('10') AND COUNTY IN ('001')")


def tiger(api, service, layer, query):
    return table(get(api, f"{TIGER}/{service}/MapServer/{layer}/query?{query}"))


def test_the_services_and_their_layers_are_listed(api):
    services = table(get(api, f"{TIGER}?f=pjson"))["services"]
    assert [s["name"] for s in services] == ["TIGERweb/tigerWMS_ACS2022", "TIGERweb/tigerWMS_ACS2023"]
    layers = table(get(api, f"{TIGER}/tigerWMS_ACS2023/MapServer?f=pjson"))["layers"]
    assert {x["id"] for x in layers} == {80, 82, 8}
    assert "error" in table(get(api, f"{TIGER}/tigerWMS_ACS1999/MapServer?f=pjson"))


def test_a_layer_answers_its_own_features_filtered_ordered_and_paged(api):
    q = f"where={W_STATE_IN_10}&outFields=*&returnGeometry=true&returnCountOnly=false&f=geojson&orderByFields=GEOID"
    page = tiger(api, "tigerWMS_ACS2023", 82, q)
    assert [f["properties"]["GEOID"] for f in page["features"]] == ["10001", "10003", "10005"]
    assert page["features"][0]["properties"]["STATE"] == "10" and page["features"][0]["geometry"]["type"] == "Polygon"
    count = tiger(api, "tigerWMS_ACS2023", 82, f"where={W_STATE_IN_10}&returnCountOnly=true&f=geojson")
    assert count == {"count": 3}
    first = tiger(api, "tigerWMS_ACS2023", 82, q + "&resultOffset=0&resultRecordCount=2")
    rest = tiger(api, "tigerWMS_ACS2023", 82, q + "&resultOffset=2&resultRecordCount=2")
    assert first["exceededTransferLimit"] is True and "exceededTransferLimit" not in rest
    assert [f["properties"]["GEOID"] for f in first["features"] + rest["features"]] == ["10001", "10003", "10005"]
    narrow = tiger(api, "tigerWMS_ACS2023", 82, f"where={W_STATE_IN_10_AND_COUNTY_IN_003_999}"
                   "&outFields=GEOID&f=geojson")
    assert [f["properties"] for f in narrow["features"]] == [{"GEOID": "10003"}]
    bare = tiger(api, "tigerWMS_ACS2023", 82, f"where={W_STATE_IN_10}&returnGeometry=false&f=geojson")
    assert all(f["geometry"] is None for f in bare["features"])


def test_a_wrong_layer_or_vintage_gets_its_own_shapes_or_an_error(api):
    q = f"where={W_STATE_IN_10}&f=geojson&orderByFields=GEOID"
    tracts = tiger(api, "tigerWMS_ACS2023", 8, q)
    assert len(tracts["features"]) == 6 and all(len(f["properties"]["GEOID"]) == 11 for f in tracts["features"])
    older = tiger(api, "tigerWMS_ACS2022", 82, q)["features"][0]["geometry"]
    newer = tiger(api, "tigerWMS_ACS2023", 82, q)["features"][0]["geometry"]
    assert older != newer
    assert "error" in tiger(api, "tigerWMS_ACS2023", 9999, q)
    assert "error" in tiger(api, "tigerWMS_ACS1999", 82, q)
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, f"where={where('BOGUS IN (1)')}&f=geojson")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, f"where={W_TRACT_IN_000100}&f=geojson")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, f"where=1%3D1&f=json")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, f"where=1%3D1&outFields=NOPE&f=geojson")
    gap = tiger(api, "tigerWMS_ACS2022", 82, f"where={W_STATE_IN_72}&f=geojson")
    assert [f["properties"]["GEOID"] for f in gap["features"]] == ["72001"]


# --------------------------------------------------------------------------
# Answers written out by hand
# --------------------------------------------------------------------------

#: The counties of state 10 in ACS 5-year 2023: total population, name,
#: identifier. Written out, not computed.
DELAWARE_2023 = [
    ("562837", "County 10/001", "0500000US10001", "10", "001"),
    ("596867", "County 10/005", "0500000US10005", "10", "005"),
    ("778718", "County 10/003", "0500000US10003", "10", "003"),
]
#: The microdata product's counties of state 44: two places hold two rows.
MICRO_44 = sorted([("352365", "44", "001"), ("565060", "44", "003"), ("565060", "44", "003"), ("972350", "44", "005"),
                   ("767639", "44", "007"), ("767639", "44", "007")])
#: The boundary of county 10/001 in the 2023 and the 2022 layers.
SQUARE_2023 = {"type": "Polygon", "coordinates": [[[-99.957, 31.98], [-99.94699999999999, 31.98],
                                                    [-99.94699999999999, 31.990000000000002], [-99.957, 31.990000000000002],
                                                    [-99.957, 31.98]]]}
SQUARE_2022 = {"type": "Polygon", "coordinates": [[[-99.958, 31.98], [-99.948, 31.98], [-99.948, 31.990000000000002],
                                                    [-99.958, 31.990000000000002], [-99.958, 31.98]]]}


def test_hand_written_answers_agree_with_the_fake_services_and_the_expected_answers(api):
    got = table(data(api, ACS5_2023, "get=B01001_001E,NAME,GEO_ID&for=county:*&in=state:10"))
    assert sorted(tuple(r) for r in got[1:]) == DELAWARE_2023
    q = Query(targets=(Target(product=ACS5_2023, level=COUNTY, measures=Variables(names=("B01001_001E",))),),
              scope=(Clause(where={"state": "10"}),), options=Options(names=True, geoids=True, geometry=True))
    te = expected_answer(World(), "hand", q).targets[0]
    assert sorted(te.rows) == DELAWARE_2023
    assert te.boundaries["0500000US10001"] == (SQUARE_2023, (-99.957, 31.98, -99.94699999999999, 31.990000000000002))
    micro = table(data(api, MICRO, "get=P0001&for=county:*&in=state:44"))
    assert sorted(tuple(r) for r in micro[1:]) == MICRO_44
    q = Query(targets=(Target(product=MICRO, level=COUNTY, measures=Variables(names=("P0001",))),), scope=(Clause(where={"state": "44"}),))
    assert list(expected_answer(World(), "micro", q).targets[0].rows) == MICRO_44
    for vintage, shape in ((2023, SQUARE_2023), (2022, SQUARE_2022)):
        page = tiger(api, f"tigerWMS_ACS{vintage}", 82, f"where={W_STATE_IN_10_AND_COUNTY_IN_001}&f=geojson")
        assert page["features"][0]["geometry"] == shape


def test_expected_answers_for_groups_and_identifiers():
    w = World()
    group = Query(targets=(Target(product=ACS5_2022, level=COUNTY, measures=Group(name="B01001")),),
                  scope=(Clause(where={"state": "72"}),), options=Options(names=True, geometry=True))
    te = expected_answer(w, "g", group).targets[0]
    assert te.columns == ("B01001_001E", "B01001_002E", "GEO_ID", "NAME", "state", "county")
    assert te.geoids == {"0500000US72001"} and not te.complete_possible
    plain = Query(targets=(Target(product=ACS5_2023, level=TRACT, measures=Variables(names=("B01001_001E",))),),
                  scope=(Clause(where={"state": "44", "county": "007"}),), options=Options(geometry=True))
    te = expected_answer(w, "t", plain).targets[0]
    assert te.columns == ("B01001_001E", "GEO_ID", "state", "county", "tract")
    assert ("303048", "1400000US44007000400", "44", "007", "000400") in te.rows


def test_the_expected_answers_share_no_routine_with_the_fake_services():
    """The fake services and the expected answers share the world's stored
    facts only: neither module calls the other's routines, and the fake
    services never call the world's row builder."""
    world_src = Path(world_module.__file__).read_text(encoding="utf-8")
    fake_src = Path(fake_module.__file__).read_text(encoding="utf-8")
    imports = {n.module for n in ast.walk(ast.parse(world_src)) if isinstance(n, ast.ImportFrom)}
    assert not any("fake_api" in (m or "") for m in imports)
    calls = {n.func.attr for n in ast.walk(ast.parse(fake_src)) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert "row" not in calls and "places" not in calls and "feature" not in calls


def test_requests_the_services_cannot_read(api):
    assert error(data(api, ACS5_2023, "for=state:10"))[0] == 400
    assert error(data(api, ACS5_2023, "get=NAME"))[0] == 400
    assert error(data(api, ACS5_2023, "get=NAME&for=county:*&in=county:001"))[0] == 400
    assert error(data(api, ACS5_2023, "get=NAME&for=county:*&in=state:10 state:44"))[0] == 400
    assert error(data(api, ACS5_2023, "get=NAME&for=county:*&in=state"))[0] == 400
    assert error(data(api, ACS5_2023, "get=NAME&for=tract:*&in=state:10,44 county:001")) == (
        400, "error: wildcard mismatch in geography hierarchy")
    assert get(api, f"{API}/2023").status == 404
    assert get(api, f"{API}/abcd/acs/acs5?get=NAME&for=state:10").status == 404
    assert get(api, f"{API}/2023/ACS!/acs5?get=NAME&for=state:10").status == 404
    received = api.receive(HttpRequest(f"{API}/2023/acs/acs5?get=NAME&for=county:003,001&in=state:10 county:x nothing"))
    assert received.codes == ("001", "003") and received.path == (("state", "10"), ("county", "x")) and not received.keyed
    assert api.receive(HttpRequest(f"{TIGER}/tigerWMS_ACS2023/MapServer/82/query?where=nonsense")).path == ()


def test_tiger_queries_it_cannot_read(api):
    base = f"where={W_STATE_IN_10}&f=geojson"
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, base + "&orderByFields=NOPE")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, base + "&resultOffset=x")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, base + "&resultOffset=-1")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, f"where={where('STATE IN (10)')}&f=geojson")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, f"where={where(chr(39) + 'x' + chr(39))}&f=geojson")
    twice = where("STATE IN ('10') AND STATE IN ('44')")
    assert "error" in tiger(api, "tigerWMS_ACS2023", 82, f"where={twice}&f=geojson")
    states = tiger(api, "tigerWMS_ACS2023", 80, "where=1%3D1&f=geojson&orderByFields=GEOID")
    assert [f["properties"]["GEOID"] for f in states["features"]] == ["06", "10", "44", "72"]
    unordered = tiger(api, "tigerWMS_ACS2023", 80, "where=1%3D1&f=geojson")
    assert sorted(f["properties"]["GEOID"] for f in unordered["features"]) == ["06", "10", "44", "72"]
    assert get(api, f"{TIGER}/tigerWMS_ACS2023/MapServer/82").status == 200


def test_the_measured_answers_are_given_exactly(api):
    """The answers measured against the live services (see the table in the fake
    services' docstring)."""
    assert error(data(api, ACS5_2023, "get=NOSUCH_001E&for=state:10")) == (400, "error: unknown variable 'NOSUCH_001E'")
    assert error(data(api, ACS5_2023, "get=group(NOSUCH)&for=state:10")) == (400, "error: Group ' NOSUCH ' does not exist.")
    assert error(data(api, ACS5_2023, "get=NAME&for=place:*")) == (400, "error: unknown/unsupported geography hierarchy")
    fifty_one = ",".join(f"B{k:05d}_001E" for k in range(1, 52))
    assert error(data(api, ACS5_2023, f"get={fifty_one}&for=state:10")) == (400, "error: 'get' is limited to 50 variables")
    for response in (data(api, ACS5_2023.__class__(dataset="acs/nosuch", vintage=2023), "get=NAME&for=state:10"),
                     data(api, ACS5_2023.__class__(dataset="acs/acs5", vintage=1901), "get=NAME&for=state:10"),
                     get(api, f"{API}/1901/acs/acs5/variables.json"), get(api, f"{API}/2023/acs/acs5/groups/NOSUCH.json")):
        assert response.status == 404 and len(response.body) == 427
        assert dict(response.headers)["Content-Type"].startswith("text/html")
        assert "<title>HTTP Status 404 \u2013 Not Found</title>" in response.body.decode("utf-8")
    keyless = data(api, ACS5_2023.__class__(dataset="acs/nosuch", vintage=2023), "get=NAME&for=state:10", key=False)
    assert keyless.status == 302 and keyless.body == b""
    assert dict(keyless.headers)["Location"] == "https://api.census.gov/data/missing_key.html"
    missing = tiger(api, "tigerWMS_ACS2023", 9999, f"where={W_STATE_IN_10}&f=geojson")
    assert missing == {"error": {"code": 404, "message": "Layer not found", "details": []}}
    assert table(get(api, f"{TIGER}/tigerWMS_ACS2023/MapServer?f=pjson"))["maxRecordCount"] == 100_000


def test_the_limits_are_arguments_of_the_fake_services():
    small = FakeCensusAPI(World(), max_url_bytes=200, max_records=2)
    assert data(small, ACS5_2023, "get=" + ",".join(f"B{k:05d}_001E" for k in range(1, 20)) + "&for=state:10").status == 520
    page = tiger(small, "tigerWMS_ACS2023", 82, f"where={W_STATE_IN_10}&f=geojson&orderByFields=GEOID&resultRecordCount=1000")
    assert len(page["features"]) == 2 and page["exceededTransferLimit"] is True
    every = tiger(FakeCensusAPI(World()), "tigerWMS_ACS2023", 82, "where=1%3D1&returnGeometry=false&f=geojson")
    assert len(every["features"]) == 9 + 8 and "exceededTransferLimit" not in every
    with pytest.raises(ValueError):
        FakeCensusAPI(World(), max_records=0)
