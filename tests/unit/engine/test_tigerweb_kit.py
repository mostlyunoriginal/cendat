"""The fake boundary service behaves as the real one was measured to: each
behaviour of :mod:`cendat.testing.tigerweb_kit`, on its own."""

from __future__ import annotations

import json
from urllib.parse import quote

import pytest

from cendat.contracts import Request, TigerQuery
from cendat.contracts.transport import SendContext, request_url
from cendat.engine.replies import decode_reply
from cendat.testing.fake_api import HttpRequest
from cendat.testing.http import http_transport
from cendat.testing.tigerweb_kit import REJECTED_PAGE, FakeTigerWeb, TigerWebTransport, cartographic_of, square

from .tigerweb_support import ISLANDS, counties_world, descriptions, measured, ri_cartographic, ri_legal

ROOT = "https://tigerweb.geo.census.gov/arcgis/rest/services"
TRACTS_2023 = f"{ROOT}/TIGERweb/tigerWMS_ACS2023/MapServer/8/query"
CARTO_2023 = f"{ROOT}/Generalized_ACS2023/Tracts_Blocks/MapServer/4/query"


def get(fake, url, **params):
    query = "&".join(f"{k}={quote(str(v), safe='*,')}" for k, v in params.items())
    return fake(HttpRequest(url=url + ("?" + query if query else "")))


def doc(response):
    assert response.status == 200, response
    return json.loads(response.body)


def geoids(response):
    return sorted(f["properties"]["GEOID"] for f in doc(response)["features"])


@pytest.fixture(scope="module")
def fake():
    return measured()


# -- folders, services, layers -------------------------------------------------------


def test_the_root_lists_its_folders_and_a_folder_its_services(fake):
    root = doc(get(fake, ROOT, f="json"))
    assert root["services"] == [] and "Generalized_ACS2023" in root["folders"] and "TIGERweb" in root["folders"]
    assert "Generalized_ACS2013" not in root["folders"] and "Generalized_ACS2020" not in root["folders"]
    listing = doc(get(fake, f"{ROOT}/Generalized_ACS2023", f="json"))
    assert {"name": "Generalized_ACS2023/Tracts_Blocks", "type": "MapServer"} in listing["services"]
    tiger = [s["name"] for s in doc(get(fake, f"{ROOT}/TIGERweb", f="json"))["services"]]
    assert "TIGERweb/tigerWMS_ACS2023" in tiger and "TIGERweb/tigerWMS_ACS2020" not in tiger


def _layers(fake, folder, service):
    return {(layer["id"], layer["name"], layer["parentLayerId"]) for layer in
            doc(get(fake, f"{ROOT}/{folder}/{service}/MapServer", f="json"))["layers"]}


def test_layer_numbers_shift_between_vintages_and_every_level_has_a_labels_copy(fake):
    assert (8, "Census Tracts", -1) in _layers(fake, "TIGERweb", "tigerWMS_ACS2023")
    assert (6, "Census Tracts", -1) in _layers(fake, "TIGERweb", "tigerWMS_ACS2021")
    assert (14, "Census Tracts", -1) in _layers(fake, "TIGERweb", "tigerWMS_Census2010")
    assert (4, "Census Tracts 500K", -1) in _layers(fake, "Generalized_ACS2023", "Tracts_Blocks")
    assert (3, "Census Tracts 500K", -1) in _layers(fake, "Generalized_ACS2019", "Tracts_Blocks")
    # The copy inside the Labels group, at the top of the list.
    assert (1, "Census Tracts 500K", 0) in _layers(fake, "Generalized_ACS2023", "Tracts_Blocks")
    # In State_County the copy sits in a group inside the Labels group.
    layers = _layers(fake, "Generalized_ACS2023", "State_County")
    assert (0, "Labels", -1) in layers and (1, "States", 0) in layers and (2, "States 500K", 1) in layers
    assert (7, "States 500K", 6) in layers and (6, "States", -1) in layers


def test_a_labels_copy_has_no_identifiers(fake):
    fields = {f["name"] for f in doc(get(fake, f"{ROOT}/Generalized_ACS2023/Tracts_Blocks/MapServer/1", f="json"))["fields"]}
    assert fields == {"OBJECTID", "BASENAME"}
    refused = doc(get(fake, f"{ROOT}/Generalized_ACS2023/Tracts_Blocks/MapServer/1/query", where="GEOID LIKE '44%'",
                      outFields="GEOID", f="geojson"))
    assert refused["error"]["code"] == 400
    shown = doc(get(fake, f"{ROOT}/Generalized_ACS2023/Tracts_Blocks/MapServer/1/query", where="1=1", outFields="*",
                    returnGeometry="false", f="geojson"))
    assert len(shown["features"]) == 247 and set(shown["features"][0]["properties"]) == {"OBJECTID", "BASENAME"}


# -- filters ------------------------------------------------------------------------------


def test_the_reliable_filters_answer_right(fake):
    everything = geoids(get(fake, CARTO_2023, where="STATE='44'", outFields="GEOID", returnGeometry="false", f="geojson"))
    assert len(everything) == 247
    county = [g for g in everything if g.startswith("44007")]
    assert geoids(get(fake, CARTO_2023, where="GEOID LIKE '44007%'", outFields="GEOID", f="geojson")) == county
    assert geoids(get(fake, CARTO_2023, where="STATE IN ('44','08')", outFields="GEOID", f="geojson")) == everything
    assert geoids(get(fake, CARTO_2023, where=f"GEOID IN ('{county[0]}','{county[1]}')", outFields="GEOID",
                      f="geojson")) == county[:2]
    assert geoids(get(fake, CARTO_2023, where=f"GEOID='{county[0]}'", outFields="GEOID", f="geojson")) == county[:1]
    assert geoids(get(fake, CARTO_2023, where="STATE='44' AND (COUNTY='001' OR COUNTY='007')", outFields="GEOID",
                      f="geojson")) == [g for g in everything if g[2:5] in ("001", "007")]
    assert geoids(get(fake, CARTO_2023, where="STATE='44' AND COUNTY IN ('007')", outFields="GEOID", f="geojson")) == county


def test_a_list_of_counties_answers_the_first_county_only_with_no_sign(fake):
    everything = geoids(get(fake, CARTO_2023, where="1=1", outFields="GEOID", f="geojson"))
    for listed, first in ((("007", "001", "003"), "007"), (("003", "007"), "003")):
        where = "STATE='44' AND COUNTY IN (" + ",".join(f"'{c}'" for c in listed) + ")"
        response = get(fake, CARTO_2023, where=where, outFields="GEOID", f="geojson")
        assert response.status == 200 and "exceededTransferLimit" not in doc(response)
        assert geoids(response) == [g for g in everything if g[2:5] == first]


def test_any_condition_on_tract_answers_nothing(fake):
    for where in ("STATE='44' AND COUNTY='007' AND TRACT IN ('010100','010200')", "STATE='44' AND TRACT='010100'"):
        response = get(fake, TRACTS_2023, where=where, outFields="GEOID", f="geojson")
        assert response.status == 200 and doc(response)["features"] == []


def test_the_2020_census_answers_a_list_of_counties_right():
    fake = FakeTigerWeb.from_descriptions(descriptions())
    features = [square(f"4400{i}000100", -71 + i, 41, COUNTY=f"00{i}", STATE="44") for i in (1, 3, 5)]
    fake.put("TIGERweb", "tigerWMS_Census2020", "Census Tracts", features)
    url = f"{ROOT}/TIGERweb/tigerWMS_Census2020/MapServer/6/query"
    assert len(doc(get(fake, url, where="COUNTY IN ('001','003','005')", outFields="GEOID", f="geojson"))["features"]) == 3


def test_an_unpadded_code_matches_nothing(fake):
    assert doc(get(fake, CARTO_2023, where="STATE='4'", outFields="GEOID", f="geojson"))["features"] == []
    assert doc(get(fake, CARTO_2023, where="STATE='4'", returnCountOnly="true", f="geojson")) == {"count": 0}
    assert doc(get(fake, CARTO_2023, where="STATE='44'", returnCountOnly="true", f="geojson")) == {"count": 247}


# -- paging ------------------------------------------------------------------------------


def test_pages_carry_the_flag_in_both_places_and_none_on_the_last(fake):
    seen, offset = [], 0
    while True:
        page = doc(get(fake, CARTO_2023, where="STATE='44'", outFields="GEOID,OBJECTID", orderByFields="OBJECTID",
                       resultOffset=offset, resultRecordCount=100, returnGeometry="false", f="geojson"))
        seen += [f["properties"]["OBJECTID"] for f in page["features"]]
        offset += len(page["features"])
        if len(page["features"]) == 100 and offset < 247:
            assert page["exceededTransferLimit"] is True and page["properties"] == {"exceededTransferLimit": True}
        else:
            assert "exceededTransferLimit" not in page and "properties" not in page
            break
    assert seen == sorted(seen) and len(set(seen)) == 247
    past = doc(get(fake, CARTO_2023, where="STATE='44'", resultOffset=5000, outFields="GEOID", f="geojson"))
    assert past["features"] == [] and "exceededTransferLimit" not in past


def test_a_reply_holds_at_most_the_record_limit_whatever_is_asked():
    fake = measured(max_records=50)
    page = doc(get(fake, CARTO_2023, where="1=1", outFields="GEOID", resultRecordCount=150000, f="geojson"))
    assert len(page["features"]) == 50 and page["exceededTransferLimit"] is True
    assert doc(get(fake, CARTO_2023, where="1=1", resultRecordCount=-1, f="geojson"))["error"]["code"] == 400


def test_the_flag_can_be_written_in_one_place_only():
    page = doc(get(measured(flag_places=("properties",)), CARTO_2023, where="1=1", outFields="GEOID",
                   resultRecordCount=10, f="geojson"))
    assert "exceededTransferLimit" not in page and page["properties"] == {"exceededTransferLimit": True}


# -- size, compression ------------------------------------------------------------------------


def test_a_reply_over_the_limit_is_the_188_byte_refusal_page():
    fake = measured(refusal_bytes=100_000)
    response = get(fake, CARTO_2023, where="STATE='44'", outFields="*", f="geojson")
    assert response.status == 200 and response.body == REJECTED_PAGE and len(response.body) == 188
    assert dict(response.headers)["Content-Type"].startswith("text/html")
    assert doc(get(fake, CARTO_2023, where="STATE='44'", outFields="*", resultRecordCount=10, f="geojson"))["features"]


def test_the_refusal_page_is_too_long_only_for_a_request_that_may_be_divided():
    divided = decode_reply(status=200, headers=(("Content-Type", "text/html"),), body=REJECTED_PAGE, expects="document",
                           divisible=True)
    assert divided.outcome == "too_long" and divided.failure.kind == "reply_too_large" and not divided.failure.retryable
    assert "Request Rejected" in divided.failure.reason
    plain = decode_reply(status=200, headers=(("Content-Type", "text/html"),), body=REJECTED_PAGE, expects="document")
    assert plain.outcome == "retryable" and plain.failure.kind == "malformed_reply"
    other = decode_reply(status=200, headers=(), body=b"<html><head><title>Something else</title></head></html>",
                         expects="document", divisible=True)
    assert other.outcome == "retryable" and other.failure.kind == "malformed_reply"


def test_nothing_is_compressed_whatever_is_accepted():
    fake = measured()
    transport, adapter = http_transport(fake)
    try:
        request = Request(endpoint="tiger_query", tiger=TigerQuery(folder="Generalized_ACS2023", service="Tracts_Blocks",
                                                                   layer=4, out_fields=("GEOID",), page_size=5))
        reply = transport.send(request, SendContext())
        assert reply.outcome == "document" and len(reply.document["features"]) == 5
    finally:
        transport.close()
    response = fake(HttpRequest(url=f"{CARTO_2023}?where=1%3D1&f=geojson",
                                headers=(("Accept-Encoding", "gzip, deflate, br"),)))
    assert all(name.lower() != "content-encoding" for name, _ in response.headers)


# -- simplification ----------------------------------------------------------------------------


def test_a_recorded_simplification_is_answered_as_recorded(fake):
    recorded = {f["properties"]["GEOID"]: f["geometry"] for f in ri_legal()}
    page = doc(get(fake, TRACTS_2023, where="STATE='44'", outFields="GEOID", maxAllowableOffset="0.0005", f="geojson"))
    assert {f["properties"]["GEOID"]: f["geometry"] for f in page["features"]} == recorded


def test_an_unrecorded_step_thins_each_ring_and_rounds_its_coordinates(fake):
    full = {f["properties"]["GEOID"]: f["geometry"] for f in ri_cartographic()}
    for step, digits in (("0.0001", 5), ("0.002", 4)):
        page = doc(get(fake, CARTO_2023, where="STATE='44'", outFields="GEOID", maxAllowableOffset=step, f="geojson"))
        assert len(page["features"]) == 247
        for feature in page["features"]:
            shape = feature["geometry"]
            polygons = [shape["coordinates"]] if shape["type"] == "Polygon" else shape["coordinates"]
            original = full[feature["properties"]["GEOID"]]
            originals = [original["coordinates"]] if original["type"] == "Polygon" else original["coordinates"]
            assert [len(p) for p in polygons] == [len(p) for p in originals]  # no part or hole is dropped
            for ring, before in zip((r for p in polygons for r in p), (r for p in originals for r in p)):
                assert 4 <= len(ring) <= len(before) and ring[0] == ring[-1]
                assert all(round(c, digits) == c for point in ring for c in point)


# -- errors --------------------------------------------------------------------------------------


def test_errors_are_objects_on_http_200(fake):
    assert doc(get(fake, CARTO_2023, where="STATE=='44'", f="geojson"))["error"]["message"] == "Unable to complete operation."
    assert doc(get(fake, CARTO_2023, where="STATE=44", f="geojson"))["error"]["code"] == 400
    assert doc(get(fake, CARTO_2023, where="FOO='44'", f="geojson"))["error"]["message"] == "Failed to execute query."
    assert doc(get(fake, CARTO_2023, where="1=1", outFields="GEOID,FOO", f="geojson"))["error"]["code"] == 400
    assert doc(get(fake, f"{ROOT}/TIGERweb/tigerWMS_ACS2099/MapServer", f="json"))["error"]["code"] == 404
    assert doc(get(fake, f"{ROOT}/Generalized_ACS2013", f="json"))["error"]["code"] == 404


def test_an_unknown_layer_is_an_html_404_in_geojson_and_an_error_object_in_json(fake):
    page = get(fake, f"{ROOT}/TIGERweb/tigerWMS_ACS2023/MapServer/999/query", where="1=1", f="geojson")
    assert page.status == 404 and page.body.startswith(b"<html")
    assert doc(get(fake, f"{ROOT}/TIGERweb/tigerWMS_ACS2023/MapServer/999/query", where="1=1",
                   f="json"))["error"]["message"] == "Layer not found"


def test_a_url_of_32768_characters_gets_no_reply():
    fake = measured()
    transport = TigerWebTransport(fake)
    long = TigerQuery(folder="TIGERweb", service="tigerWMS_ACS2023", layer=8,
                      out_fields=tuple(f"F{i:05d}" for i in range(5000)))
    assert len(request_url(Request(endpoint="tiger_query", tiger=long))) >= 32_768
    reply = transport.send(Request(endpoint="tiger_query", tiger=long), SendContext())
    assert reply.outcome == "retryable" and reply.failure.kind == "connection_error"
    assert fake.requests == []  # nothing reached the service


# -- missing areas ----------------------------------------------------------------------------------


def test_areas_of_water_only_are_absent_from_cartographic_layers(fake):
    legal = {f["properties"]["GEOID"] for f in ri_legal()}
    carto = {f["properties"]["GEOID"] for f in ri_cartographic()}
    water = {f["properties"]["GEOID"] for f in ri_legal() if f["properties"]["AREALAND"] == 0}
    assert legal - carto == water == {"44005990000", "44009990100", "44009990200"}
    assert {f["properties"]["GEOID"] for f in cartographic_of(ri_legal())} == carto


def test_island_areas_are_absent_at_20m():
    fake = counties_world()
    url = f"{ROOT}/Generalized_ACS2023/State_County/MapServer/{{}}/query"
    at = {n: set(geoids(get(fake, url.format(n), where="1=1", outFields="GEOID", f="geojson"))) for n in (11, 12, 13)}
    assert at[11] == at[12] and set(ISLANDS) <= at[12] and not set(ISLANDS) & at[13]
    assert "44099" not in at[11]  # the area of water only, at every scale


# -- faults for tests -----------------------------------------------------------------------------


def test_withheld_and_varied_features(fake):
    local = measured()
    first = ri_cartographic()[0]["properties"]["GEOID"]
    local.withhold([first])
    assert first not in geoids(get(local, CARTO_2023, where="STATE='44'", outFields="GEOID", f="geojson"))
    assert first in geoids(get(local, CARTO_2023, where="STATE='44'", outFields="GEOID", f="geojson"))
    local.vary(first)
    twice = [f for f in doc(get(local, CARTO_2023, where=f"GEOID='{first}'", outFields="GEOID", f="geojson"))["features"]]
    assert len(twice) == 2 and twice[0]["geometry"] != twice[1]["geometry"]


# -- the rest of the fake's surface ---------------------------------------------------------------


def test_requests_it_does_not_answer(fake):
    assert fake(HttpRequest(url=f"{CARTO_2023}?where=1%3D1", method="POST")).status == 405
    assert get(fake, "https://tigerweb.geo.census.gov/other").status == 404
    for url in (f"{ROOT}/Generalized_ACS2023/Tracts_Blocks/MapServer/x/query", f"{ROOT}/Generalized_ACS2023/Tracts_Blocks/"
                                                                               "MapServer/4/other"):
        assert doc(get(fake, url, f="json"))["error"]["code"] == 400
    for bad in ({"resultOffset": "a"}, {"maxAllowableOffset": "x"}, {"maxAllowableOffset": "-1"}, {"orderByFields": "FOO"},
                {"where": "GEOID IN ()"}, {"where": "GEOID IN ('1',2)"}, {"where": "GEOID LIKE '4%4'"}):
        query = {"where": "1=1", "f": "geojson", **bad}
        assert doc(get(fake, CARTO_2023, **query))["error"]["code"] == 400, bad


def test_a_step_far_too_large_keeps_four_positions_a_ring(fake):
    page = doc(get(fake, CARTO_2023, where="STATE='44'", outFields="GEOID", maxAllowableOffset="1", f="geojson"))
    rings = [r for f in page["features"] for p in ([f["geometry"]["coordinates"]] if f["geometry"]["type"] == "Polygon"
                                                   else f["geometry"]["coordinates"]) for r in p]
    assert rings and all(len(r) >= 4 and r[0] == r[-1] for r in rings)
    assert all(c == int(c) for r in rings for point in r for c in point)  # whole degrees at an offset of one


def test_layers_can_be_built_in_code():
    fake = FakeTigerWeb()
    svc = fake.add_layers("Generalized_ACS2099", "Tracts_Blocks", ["Census Tracts 500K"], start=10)
    assert [(layer.id, layer.name, layer.parent, layer.copy_of) for layer in svc.layers] == [
        (10, "Labels", -1, None), (11, "Census Tracts 500K", 10, 12), (12, "Census Tracts 500K", -1, None)]
    fake.put("Generalized_ACS2099", "Tracts_Blocks", "Census Tracts 500K", [square("44001010100", -71, 41)])
    assert fake.service("Generalized_ACS2099", "Tracts_Blocks").data_layer("Census Tracts 500K").features[0]["properties"][
        "OBJECTID"] == 1
    with pytest.raises(KeyError):
        svc.data_layer("Counties 500K")
    bare = fake.add_layers("TIGERweb", "tigerWMS_ACS2099", ["Census Tracts"], labels=False)
    assert [layer.name for layer in bare.layers] == ["Census Tracts"]


def test_the_transport_over_the_fake_is_a_transport():
    import threading

    from cendat.engine.credential import CancelToken

    transport = TigerWebTransport(measured())
    request = Request(endpoint="tiger_query", tiger=TigerQuery(folder="Generalized_ACS2023", service="Tracts_Blocks", layer=4))
    assert transport.send(request, SendContext(max_reply_bytes=1000)).failure.kind == "reply_too_large"
    token = CancelToken()
    token.cancel()
    assert transport.send(request, SendContext(cancel=token)).failure.kind == "connection_error"
    assert len(transport.sent) == 1  # a cancelled send never reached it
    transport.gate = threading.Event()
    held = CancelToken()
    out = []
    thread = threading.Thread(target=lambda: out.append(transport.send(request, SendContext(cancel=held))))
    thread.start()
    assert transport.entered.wait(10)
    held.cancel()
    thread.join(10)
    assert out and out[0].failure.kind == "connection_error"
    transport.on_send = lambda r, u: "connection"
    transport.gate = None
    assert transport.send(request, SendContext()).failure.kind == "connection_error"
    assert transport.throttle("tigerweb.geo.census.gov").limit is None and transport.on_throttle(print)() is None
    transport.close()
    assert transport.closed
