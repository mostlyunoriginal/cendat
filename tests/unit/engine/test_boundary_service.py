"""The boundary service against the fake that behaves as the real service
was measured to. The checks that a deliberately wrong service must fail
are functions (``check_…``), used here and by the tests of wrong variants
(``test_boundary_variants.py``)."""

from __future__ import annotations

import json
import threading
from urllib.parse import parse_qsl, urlsplit

import pytest

from cendat.contracts import BoundaryRequest, BoundarySource, OperationCancelled, RunSettings
from cendat.engine import Credential
from cendat.engine import boundaries as B
from cendat.engine.clock import VirtualClock
from cendat.engine.credential import CancelToken
from cendat.engine.supervisor import Supervisor
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import HttpResponse
from cendat.testing.http import http_transport

from .tigerweb_support import (
    ACS2021,
    ACS2023,
    ISLANDS,
    counties_world,
    descriptions,
    geometry_of,
    measured,
    query_urls,
    ri_by_state,
    ri_cartographic,
    ri_geoids,
    ri_legal,
    service,
)
from cendat.testing.tigerweb_kit import FakeTigerWeb, cartographic_of, square

WATER = ("44005990000", "44009990100", "44009990200")


def params(url):
    return dict(parse_qsl(urlsplit(url).query, keep_blank_values=True))


def where_of(url):
    return params(url).get("where")


def path_of(url):
    return urlsplit(url).path


def counties(scale="20m", **kw):
    return BoundaryRequest(source=ACS2023, level="county", kind="cartographic", scale=scale,
                           geoids=("44001", "44003", "44099", "66010", "78010"), **kw)


# ===========================================================================
# The checks (each a behaviour a wrong service fails)
# ===========================================================================


def check_layers_found_by_name_in_each_vintage(svc_factory=None):
    """A layer is found by name: ACS 2021 tracts are layer 6, ACS 2023's
    layer 8 is block groups there."""
    fake = FakeTigerWeb.from_descriptions(descriptions())
    features = [square(f"4400101010{i}", -71 + i, 41, STATE="44", AREALAND=1, AREAWATER=0) for i in range(3)]
    fake.put("TIGERweb", "tigerWMS_ACS2021", "Census Tracts", features)
    svc, transport, _ = service(fake)
    result = svc.fetch(BoundaryRequest(source=ACS2021, level="tract", kind="legal", step="full",
                                       geoids=[f["properties"]["GEOID"] for f in features]))
    assert result.complete and len(result.features) == 3, result.missing
    assert {path_of(u) for u in query_urls(transport)} == {
        "/arcgis/rest/services/TIGERweb/tigerWMS_ACS2021/MapServer/6/query"}


def check_labels_copies_are_never_used():
    """The data layer is the one outside the Labels group, at any depth:
    tracts 500K are layer 4 (1 is the Labels copy); states 500K are layer 7
    (2 is a copy in a group inside the Labels group)."""
    fake = measured()
    states = [square(s, -100 + i, 40, STATE=s, AREALAND=5, AREAWATER=1) for i, s in enumerate(("08", "44"))]
    fake.put("Generalized_ACS2023", "State_County", "States 500K", states)
    svc, transport, _ = service(fake)
    tracts = svc.fetch(ri_by_state())
    assert tracts.complete and len(tracts.features) == 247
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="state", kind="cartographic", scale="500k", geoids=("08", "44")))
    assert result.complete and len(result.features) == 2, result.missing
    paths = {path_of(u) for u in query_urls(transport)}
    assert "/arcgis/rest/services/Generalized_ACS2023/Tracts_Blocks/MapServer/4/query" in paths
    assert "/arcgis/rest/services/Generalized_ACS2023/State_County/MapServer/7/query" in paths
    assert not any(p.endswith(("/Tracts_Blocks/MapServer/1/query", "/State_County/MapServer/2/query")) for p in paths)


def check_refusal_divides_and_never_resends_unchanged():
    """A refused reply's request is divided, never sent again unchanged, and
    the set is still complete."""
    fake = measured(refusal_bytes=120_000)
    svc, transport, _ = service(fake)
    result = svc.fetch(ri_by_state())
    refused = fake.refused
    assert refused, "the fake refused nothing: the check checks nothing"
    urls = transport.urls()
    for url in refused:
        assert urls.count(url) == 1, "a refused request was sent again unchanged"
    assert result.complete and len(result.features) == 247 and len(result.missing_with("water_only")) == 3


def check_short_answer_is_not_complete():
    """A page short of a feature, with no sign, is not taken as complete:
    the missing identifier is asked for again by its identifier."""
    fake = measured()
    gone = ri_cartographic()[17]["properties"]["GEOID"]
    fake.withhold([gone])
    svc, transport, _ = service(fake)
    result = svc.fetch(ri_by_state())
    assert result.complete and result.feature(gone) is not None
    again = [where_of(u) for u in query_urls(transport) if gone in (where_of(u) or "")]
    assert len(again) == 1 and again[0].startswith("GEOID IN (")


def check_water_only_only_on_evidence():
    """An area with land that a cartographic layer lacks is unresolved, not
    water only; the water-only tracts are water only from the legal
    layer's figures, read without shapes."""
    fake = measured()
    land = ri_cartographic()[10]["properties"]["GEOID"]
    carto = [f for f in ri_cartographic() if f["properties"]["GEOID"] != land]
    fake.folders["Generalized_ACS2023"]["Tracts_Blocks"].data_layer("Census Tracts 500K").features = []
    fake.put("Generalized_ACS2023", "Tracts_Blocks", "Census Tracts 500K", carto)
    svc, transport, _ = service(fake)
    result = svc.fetch(ri_by_state())
    assert result.missing_with("water_only") == WATER
    assert result.missing_with("unresolved") == (land,) and not result.complete
    evidence = [u for u in query_urls(transport) if "tigerWMS_ACS2023" in u]
    assert evidence and all(params(u)["returnGeometry"] == "false" for u in evidence)
    assert [b.purpose for b in result.batches] == ["shapes", "evidence"]


def check_mixed_scales_are_recorded_per_feature():
    """At 20M the island counties are absent: they are fetched at 5M and
    each says so; the others are at 20M."""
    svc, transport, _ = service(counties_world())
    result = svc.fetch(counties())
    for geoid in ISLANDS:
        assert result.feature(geoid).scale == "5m"
    assert result.feature("44001").scale == "20m" and result.feature("44003").scale == "20m"
    assert result.details == ("5m", "20m")
    # The area of water only is looked for at every finer scale before the evidence is read.
    assert [(b.layer.layer, b.layer.scale, b.purpose) for b in result.batches] == [
        ("Counties 20M", "20m", "shapes"), ("Counties 5M", "5m", "shapes"), ("Counties 500K", "500k", "shapes"),
        ("Counties", None, "evidence")]
    assert result.missing_with("water_only") == ("44099",) and result.complete


def check_both_flag_places_are_read(flag_places):
    """The paged filter follows the transfer flag wherever the reply writes
    it, and needs no request by identifier."""
    fake = measured(flag_places=flag_places)
    svc, transport, _ = service(fake, target_bytes=60_000)
    result = svc.fetch(ri_by_state())
    assert result.complete and len(result.features) == 247
    shapes = [u for u in query_urls(transport) if "Generalized" in u]
    paged = [u for u in shapes if where_of(u) == "STATE='44'"]
    by_id = [where_of(u) for u in shapes if u not in paged]
    assert len(paged) > 3
    # Only the tracts of water only, which no page holds, are asked for by identifier.
    assert by_id == ["GEOID IN ('44005990000','44009990100','44009990200')"], "every shape came from the paged filter"


# ===========================================================================
# A. Two kinds, recorded on every batch and feature
# ===========================================================================


def test_the_recorded_cartographic_tracts_come_back_feature_for_feature():
    svc, transport, _ = service(measured())
    result = svc.fetch(ri_by_state())
    recorded = {f["properties"]["GEOID"]: f for f in ri_cartographic()}
    assert {f.geoid for f in result.features} == set(recorded) and len(result.features) == 247
    for feature in result.features:
        source = recorded[feature.geoid]
        assert json.loads(feature.geometry) == geometry_of(source)
        assert feature.area_land == source["properties"]["AREALAND"] and feature.area_water == source["properties"]["AREAWATER"]
        assert feature.scale == "500k" and feature.step is None
    assert result.kind == "cartographic" and result.crs == "EPSG:4326"
    (shapes, evidence) = result.batches
    assert (shapes.layer.folder, shapes.layer.service, shapes.layer.layer, shapes.layer.vintage, shapes.layer.scale) == (
        "Generalized_ACS2023", "Tracts_Blocks", "Census Tracts 500K", 2023, "500k")
    # The filter, then the three tracts it lacked, asked for once more by identifier.
    assert shapes.features == 247 and shapes.sends == 2
    assert (evidence.layer.service, evidence.layer.layer, evidence.purpose) == ("tigerWMS_ACS2023", "Census Tracts", "evidence")


def test_the_recorded_legal_tracts_at_a_step_come_back_feature_for_feature():
    svc, transport, _ = service(measured())
    request = BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="0.0005", prefix="44", expected=ri_geoids())
    result = svc.fetch(request)
    recorded = {f["properties"]["GEOID"]: f for f in ri_legal()}
    assert result.complete and len(result.features) == 250 and not result.missing
    for feature in result.features:
        assert json.loads(feature.geometry) == geometry_of(recorded[feature.geoid])
        assert feature.step == "0.0005" and feature.scale is None
    (url,) = query_urls(transport)
    assert params(url)["maxAllowableOffset"] == "0.0005" and where_of(url) == "GEOID LIKE '44%'"
    (batch,) = result.batches
    assert (batch.layer.kind, batch.layer.service, batch.layer.layer, batch.layer.step) == (
        "legal", "tigerWMS_ACS2023", "Census Tracts", "0.0005")


def test_full_legal_shapes_send_no_step():
    svc, transport, _ = service(measured())
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full", geoids=ri_geoids()[:3]))
    assert result.complete and {f.step for f in result.features} == {"full"}
    assert all("maxAllowableOffset" not in params(u) for u in query_urls(transport))


# ===========================================================================
# B. Layers by name; discovery remembered per generation
# ===========================================================================


def test_layers_are_found_by_name_in_each_vintage():
    check_layers_found_by_name_in_each_vintage()


def test_labels_copies_are_never_used():
    check_labels_copies_are_never_used()


def test_discovery_is_read_once_a_generation_and_again_after_a_refresh():
    svc, transport, _ = service(measured())
    svc.fetch(ri_by_state())
    meta = [u for u in transport.urls() if "/query?" not in u]
    assert len(meta) == 5  # root, Generalized_ACS2023, its Tracts_Blocks; TIGERweb, its tigerWMS_ACS2023 (evidence)
    svc.fetch(ri_by_state())
    assert [u for u in transport.urls() if "/query?" not in u] == meta
    assert svc.refresh() == 2 and svc.generation == 2
    svc.fetch(ri_by_state())
    assert len([u for u in transport.urls() if "/query?" not in u]) == 10


def test_a_failure_to_read_is_not_remembered():
    svc, transport, _ = service(measured(), settings=RunSettings(retries=0))
    transport.on_send = lambda request, url: HttpResponse(status=503) if request.endpoint == "tiger_root" else None
    first = svc.fetch(ri_by_state())
    assert not first.complete and {m.status for m in first.missing} == {"failed"}
    assert "could not be read" in first.missing[0].reason
    transport.on_send = None
    assert svc.fetch(ri_by_state()).complete


def test_not_published_is_concluded_only_from_listings_read_whole():
    svc, transport, _ = service(measured())
    for source, kind, detail, why in (
        (BoundarySource(family="acs", vintage=2013), "cartographic", {"scale": "500k"}, "no folder Generalized_ACS2013"),
        (BoundarySource(family="census", vintage=2010), "cartographic", {"scale": "500k"}, "No cartographic boundaries"),
        (BoundarySource(family="acs", vintage=2020), "legal", {"step": "full"}, "no service tigerWMS_ACS2020"),
        (BoundarySource(family="acs", vintage=2019), "cartographic", {"scale": "5m"}, "no layer 'Census Tracts 5M'"),
    ):
        result = svc.fetch(BoundaryRequest(source=source, level="tract", kind=kind, geoids=("44007010100",), **detail))
        (missing,) = result.missing
        assert missing.status == "not_published" and why in missing.reason and result.complete
    # Nothing was fetched in place of the kind asked for.
    assert query_urls(transport) == []


def test_published_scales_and_steps_are_read_from_the_service():
    svc, _, _ = service(measured())
    assert svc.published(ACS2023, "tract", "cartographic") == ("500k", "5m")
    assert svc.published(BoundarySource(family="acs", vintage=2019), "tract", "cartographic") == ("500k",)
    assert svc.published(ACS2023, "county", "cartographic") == ("500k", "5m", "20m")
    assert svc.published(BoundarySource(family="acs", vintage=2013), "tract", "cartographic") == ()
    assert svc.published(ACS2023, "tract", "legal") == ("full", "0.0001", "0.0005", "0.002")
    assert svc.published(BoundarySource(family="acs", vintage=2020), "tract", "legal") == ()


def test_the_boundary_vintage_is_the_datas():
    from cendat.contracts import ProductRef

    assert BoundarySource.for_product(ProductRef(dataset="acs/acs5", vintage=2021)) == ACS2021
    svc, transport, _ = service(measured())
    svc.fetch(BoundaryRequest(source=ACS2021, level="tract", kind="cartographic", scale="500k", geoids=("44007010100",)))
    assert all("2023" not in u for u in transport.urls())


# ===========================================================================
# C. Only GEOID and STATE filters; GET only; no key
# ===========================================================================


def test_every_query_filters_by_geoid_or_state_only_and_sends_no_time_limit():
    svc, transport, _ = service(counties_world())
    svc.fetch(counties())
    svc.fetch(ri_by_state())
    for url in query_urls(transport):
        p = params(url)
        assert p["where"].startswith(("GEOID IN (", "GEOID LIKE '", "STATE='", "STATE IN (")), p["where"]
        assert "COUNTY" not in p["where"] and "TRACT" not in p["where"]
        assert "timeout" not in p and p["outSR"] == "4326" and p["f"] == "geojson" and p["orderByFields"] == "OBJECTID"


def test_a_long_list_is_cut_to_fit_the_url():
    fake = FakeTigerWeb.from_descriptions(descriptions())
    geoids = [f"44{i:010d}" for i in range(6000)]
    fake.put("Generalized_ACS2023", "Tracts_Blocks", "Census Block Groups 500K",
             [square(g, -71, 41, 0.001, STATE="44", AREALAND=1, AREAWATER=0) for g in geoids])
    svc, transport, _ = service(fake)
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="block group", kind="cartographic", scale="500k", geoids=geoids))
    assert result.complete and len(result.features) == 6000
    urls = query_urls(transport)
    assert len(urls) > 1 and all(len(u) <= B.MAX_URL_CHARS for u in urls)
    asked = [g for u in urls for g in where_of(u)[len("GEOID IN ("):-1].replace("'", "").split(",")]
    assert sorted(asked) == geoids  # each asked for once


def test_through_the_real_transport_only_gets_and_never_the_key():
    fake = measured()
    transport, adapter = http_transport(fake)
    key = Credential(TEST_KEY)
    svc = B.BoundaryService(transport, clock=VirtualClock(), held=(key,))
    try:
        result = svc.fetch(ri_by_state())
        by_prefix = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="0.0005", prefix="44007",
                                              expected=[g for g in ri_geoids() if g.startswith("44007")]))
    finally:
        transport.close()
    assert result.complete and len(result.features) == 247
    assert by_prefix.complete and len(by_prefix.features) == len(by_prefix.request.asked) > 100
    seen = adapter.seen()
    assert seen and all(s.method == "GET" for s in seen)
    assert all(TEST_KEY not in s.url and "key=" not in s.url for s in seen)
    assert all(urlsplit(s.url).netloc == "tigerweb.geo.census.gov" for s in seen)


# ===========================================================================
# D. Pages by bytes; the refusal divides
# ===========================================================================


def test_pages_are_sized_by_bytes_and_follow_the_flag():
    svc, transport, _ = service(measured(), target_bytes=60_000)
    result = svc.fetch(ri_by_state())
    assert result.complete and len(result.features) == 247
    shapes = [u for u in query_urls(transport) if "Generalized" in u and where_of(u) == "STATE='44'"]
    offsets = [int(params(u)["resultOffset"]) for u in shapes]
    sizes = [int(params(u)["resultRecordCount"]) for u in shapes]
    assert offsets == sorted(offsets) and offsets[0] == 0 and len(shapes) > 3
    # The first page is sized by the measured prior, the next by the bytes seen.
    assert sizes[0] == int(60_000 // (B.PRIOR_BYTES["tract"] * 0.14)) and sizes[1] != sizes[0]
    for offset, size, nxt in zip(offsets, sizes, offsets[1:]):
        assert nxt == offset + size


@pytest.mark.parametrize("places", [("top", "properties"), ("top",), ("properties",)])
def test_the_flag_is_read_in_both_places(places):
    check_both_flag_places_are_read(places)


def test_a_refused_reply_is_divided_never_resent():
    check_refusal_divides_and_never_resends_unchanged()


def test_a_refused_list_is_halved():
    svc, transport, _ = service(measured(refusal_bytes=40_000))
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="cartographic", scale="500k",
                                       geoids=[g for g in ri_geoids() if g not in WATER]))
    assert result.complete and len(result.features) == 247
    refused = [u for u, r in transport.replies if r.failure is not None and r.failure.kind == "reply_too_large"]
    assert refused and all(transport.urls().count(u) == 1 for u in refused)


def test_an_area_refused_alone_is_a_failure_naming_the_cause():
    sizes = sorted(len(json.dumps(f)) for f in ri_cartographic())
    limit = sizes[-3] + 50  # the two largest tracts cannot come back
    svc, transport, _ = service(measured(refusal_bytes=limit))
    result = svc.fetch(ri_by_state())
    failed = [m for m in result.missing if m.status == "failed"]
    assert len(failed) == 2 and all("refused the reply for this area alone as too large" in m.reason for m in failed)
    assert len(result.features) == 245 and not result.complete


def test_an_error_object_and_an_html_404_are_failures_with_their_own_reasons():
    fake = measured()
    svc, transport, _ = service(fake, settings=RunSettings(retries=0))
    transport.on_send = lambda request, url: (HttpResponse(status=200, body=b'{"error":{"code":400,"message":"x"}}')
                                              if "/query?" in url else None)
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full", geoids=ri_geoids()[:2]))
    assert {m.status for m in result.missing} == {"failed"} and all("error message" in m.reason for m in result.missing)
    # The layers change after they were read: an unknown layer is an HTML 404.
    transport.on_send = None
    fake.folders["TIGERweb"]["tigerWMS_ACS2023"].layer(8).id = 1008
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full", geoids=ri_geoids()[:2]))
    assert all(m.status == "failed" and "layer was not found (HTTP 404)" in m.reason for m in result.missing)
    assert sum(1 for u in transport.urls() if "/8/query" in u) == 2  # no retry of a 404


def test_a_reply_that_is_not_a_collection_is_retried_then_a_failure():
    svc, transport, clock = service(measured(), settings=RunSettings(retries=1))
    transport.on_send = lambda request, url: HttpResponse(status=200, body=b'{"features": 3}') if "/query?" in url else None
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full", geoids=ri_geoids()[:1]))
    (missing,) = result.missing
    assert missing.status == "failed" and "not a collection of features" in missing.reason
    assert len(query_urls(transport)) == 2 and clock.slept


# ===========================================================================
# E. Reconciliation
# ===========================================================================


def test_a_short_answer_is_never_complete():
    check_short_answer_is_not_complete()


def test_a_feature_not_asked_for_is_dropped_and_counted():
    svc, _, _ = service(measured())
    expected = ri_geoids()[:100]
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="0.0005", states=("44",),
                                       expected=expected))
    assert {f.geoid for f in result.features} == set(expected) and result.unasked == 150 and result.complete


def test_two_different_shapes_refuse_the_identifier_and_identical_copies_collapse():
    fake = measured()
    varied = ri_geoids()[5]
    fake.vary(varied)
    svc, transport, _ = service(fake)
    twice = ri_geoids()[6]

    def doubled(request, url):
        if "/query?" not in url or twice not in url:
            return None
        body = json.loads(fake.answer(url).body)
        body["features"].append(body["features"][0])
        return HttpResponse(status=200, body=json.dumps(body).encode())

    transport.on_send = doubled
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="0.0005", geoids=(varied, twice)))
    assert result.missing_with("conflicting") == (varied,) and result.feature(varied) is None
    assert result.feature(twice) is not None and result.duplicates == 1 and not result.complete


def test_every_identifier_ends_once():
    svc, _, _ = service(counties_world())
    result = svc.fetch(counties())
    ends = [f.geoid for f in result.features] + [m.geoid for m in result.missing]
    assert sorted(ends) == sorted(counties().asked)


# ===========================================================================
# F. Missing shapes explained only on evidence; finer scales
# ===========================================================================


def test_water_only_only_on_evidence():
    check_water_only_only_on_evidence()


def test_a_missing_area_the_legal_layer_lacks_too_is_unresolved():
    fake = measured()
    svc, transport, _ = service(fake)
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="cartographic", scale="500k",
                                       geoids=("44001030100", "44001099999")))
    (missing,) = result.missing
    assert missing.status == "unresolved" and "does not list it" in missing.reason


def test_evidence_that_cannot_be_read_is_a_failure():
    svc, transport, _ = service(measured(), settings=RunSettings(retries=0))
    transport.on_send = lambda request, url: HttpResponse(status=503) if "tigerWMS_ACS2023/MapServer/8/query" in url else None
    result = svc.fetch(ri_by_state())
    assert {m.status for m in result.missing} == {"failed"} and len(result.missing) == 3
    assert all("evidence could not be read" in m.reason for m in result.missing)


def test_mixed_scales_are_recorded_per_feature():
    check_mixed_scales_are_recorded_per_feature()


# ===========================================================================
# G. Areas kept; coordinates; the per-feature cap
# ===========================================================================


def test_the_largest_measured_feature_fits_the_cap():
    from cendat.contracts.boundaries import MAX_FEATURE_CHARS

    assert MAX_FEATURE_CHARS >= 6 * 2_500_273  # Texas at full resolution, the largest measured


def test_a_feature_over_the_cap_is_a_failure_of_its_area(monkeypatch):
    sizes = sorted(len(json.dumps(geometry_of(f), separators=(",", ":"))) for f in ri_cartographic())
    monkeypatch.setattr(B, "MAX_FEATURE_CHARS", sizes[-2] - 1)
    svc, _, _ = service(measured())
    result = svc.fetch(ri_by_state())
    over = [m for m in result.missing if m.status == "failed"]
    assert len(over) == 2 and all("over the limit" in m.reason for m in over)


def test_a_shape_that_is_not_a_boundary_is_a_failure_of_its_area():
    fake = measured()
    bad = ri_geoids()[0]
    layer = fake.folders["TIGERweb"]["tigerWMS_ACS2023"].data_layer("Census Tracts")
    for f in layer.features:
        if f["properties"]["GEOID"] == bad:
            f["geometry"] = None
    svc, _, _ = service(fake)
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full", geoids=(bad,)))
    (missing,) = result.missing
    assert missing.status == "failed" and "no shape" in missing.reason


def test_coordinates_are_longitude_then_latitude():
    svc, _, _ = service(measured())
    result = svc.fetch(ri_by_state())
    west, south, east, north = result.feature("44001030100").bounds
    assert -72 < west < east < -71 and 41 < south < north < 42


# ===========================================================================
# H. As the rest of the engine
# ===========================================================================


def test_a_failure_that_may_pass_is_sent_again_after_a_wait():
    svc, transport, clock = service(measured())
    failures = iter([HttpResponse(status=503, headers=(("Retry-After", "7"),))])
    transport.on_send = lambda request, url: next(failures, None) if "/query?" in url else None
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full", geoids=ri_geoids()[:2]))
    assert result.complete and clock.slept == [7.0] and len(query_urls(transport)) == 2 and result.sends == 5


def test_the_budget_of_sends_ends_the_fetch_with_reasons():
    svc, _, _ = service(measured(), target_bytes=20_000)
    result = svc.fetch(ri_by_state(), max_sends=5)
    assert result.sends == 5 and result.features
    failed = [m for m in result.missing if m.status == "failed"]
    assert failed and all("budget of 5 sends" in m.reason for m in failed)


def test_the_budget_of_features_ends_the_fetch_with_reasons():
    svc, _, _ = service(measured(), target_bytes=20_000)
    result = svc.fetch(ri_by_state(), max_features=30)
    assert len(result.features) <= 30
    assert all("budget of 30 features" in m.reason for m in result.missing if m.status == "failed")
    assert len(result.features) + len(result.missing) == 250


def test_the_deadline_ends_the_fetch_with_reasons():
    svc, transport, clock = service(measured(), target_bytes=20_000)

    def slow(request, url):
        clock.advance(10)
        return None

    transport.on_send = slow
    result = svc.fetch(ri_by_state(), deadline=45)
    assert result.sends == 5  # four discovery and query sends of 10 seconds each, then one more starts before 45
    assert all("deadline passed" in m.reason for m in result.missing if m.status == "failed") and not result.complete


def test_cancel_stops_the_wait_at_once_and_the_fetch_at_its_next_step():
    svc, transport, _ = service(measured())
    gate = threading.Event()
    transport.gate = gate
    cancel = CancelToken()
    outcome = {}

    def caller():
        try:
            svc.fetch(ri_by_state(), cancel=cancel)
        except OperationCancelled as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=caller)
    thread.start()
    assert transport.entered.wait(10)
    names = svc.supervisor.names()
    assert any(n.startswith("cendat-fetch-boundaries-") for n in names)
    assert any(n.startswith("cendat-send-boundaries-") for n in names)
    cancel.cancel()
    thread.join(10)
    assert not thread.is_alive() and isinstance(outcome.get("error"), OperationCancelled)
    assert svc.close(timeout=10) == ()  # the send saw its cancel and returned; nothing is left
    assert len(transport.sent) == 1


def test_a_cancelled_token_sends_nothing():
    svc, transport, _ = service(measured())
    cancel = CancelToken()
    cancel.cancel()
    with pytest.raises(OperationCancelled):
        svc.fetch(ri_by_state(), cancel=cancel)
    assert transport.sent == []


def test_sends_take_a_place_on_the_supervisor():
    supervisor = Supervisor(1)
    svc, transport, _ = service(measured(), supervisor=supervisor)
    results = []
    threads = [threading.Thread(target=lambda: results.append(svc.fetch(ri_by_state()))) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(results) == 3 and all(r.complete for r in results)
    assert supervisor.peak_sends() == 1
    assert svc.close() == ()  # an engine's supervisor: the engine closes it
    assert supervisor.names() == ()


def test_a_closing_register_admits_no_fetch():
    from cendat.contracts import RunStateError

    svc, transport, _ = service(measured())
    assert svc.close() == ()
    with pytest.raises(RunStateError):
        svc.fetch(ri_by_state())
    assert transport.sent == []


def test_arguments_are_checked():
    from cendat.contracts import QueryError

    svc, _, _ = service(measured())
    with pytest.raises(TypeError):
        svc.fetch("tracts")
    for bad in ({"deadline": 0}, {"max_sends": 0}, {"max_features": True}):
        with pytest.raises(QueryError):
            svc.fetch(ri_by_state(), **bad)
    with pytest.raises(QueryError):
        svc.published(ACS2023, "nation", "legal")
    with pytest.raises(ValueError):
        B.BoundaryService(None, target_bytes=B.TARGET_BYTES + 1)
    with pytest.raises(TypeError):
        B.BoundaryService(None, settings={})


def test_cartographic_of_matches_the_recorded_water_only_tracts():
    assert {f["properties"]["GEOID"] for f in cartographic_of(ri_legal())} == {
        f["properties"]["GEOID"] for f in ri_cartographic()}


# ===========================================================================
# Reading the service's documents
# ===========================================================================


def test_descriptions_that_cannot_be_read_are_refused_and_not_remembered():
    for document in (None, {"folders": "x"}, {"folders": [1]}):
        with pytest.raises(B._Unread):
            B.parse_folders(document)
    for document in ({}, {"services": [{"type": "MapServer"}]}):
        with pytest.raises(B._Unread):
            B.parse_services("F", document)
    assert B.parse_services("F", {"services": [{"name": "F/a", "type": "MapServer"}, {"name": "F/b", "type": "FeatureServer"},
                                               {"name": "G/c", "type": "MapServer"}]}) == frozenset({"a"})
    for document in ({}, {"layers": [3]}, {"layers": [{"id": "1", "name": "x"}]}, {"layers": [{"id": 1, "name": "a"},
                                                                                              {"id": 1, "name": "b"}]}):
        with pytest.raises(B._Unread):
            B.parse_layers("F/S", document)
    two = ((1, "Counties", -1, False), (2, "Counties", -1, False))
    with pytest.raises(B._Unread):
        B.find_layer(two, "Counties")
    looped = ((1, "Group", 2, True), (2, "Group", 1, True), (3, "Counties", 1, False))
    assert B.find_layer(looped, "Counties") == 3 and B.find_layer(looped, "States") is None


def test_a_malformed_description_fails_the_fetch_and_is_read_again():
    svc, transport, _ = service(measured())
    transport.on_send = lambda request, url: (HttpResponse(status=200, body=b'{"layers": "none"}')
                                              if request.endpoint == "tiger_layers" else None)
    first = svc.fetch(ri_by_state())
    assert {m.status for m in first.missing} == {"failed"} and "not the document it should be" in first.missing[0].reason
    with pytest.raises(Exception) as info:
        svc.published(ACS2023, "tract", "cartographic")
    assert info.value.codes == ("metadata.unavailable",)
    transport.on_send = None
    assert svc.fetch(ri_by_state()).complete


def test_the_budget_spent_while_reading_the_layers_is_a_service_error_for_published():
    svc, _, _ = service(measured())
    with pytest.raises(Exception) as info:
        svc.published(ACS2023, "tract", "cartographic", max_sends=1)
    assert info.value.codes == ("metadata.unavailable",) and "budget of 1 sends" in str(info.value)


def test_replies_that_are_not_collections_of_features():
    for document in (None, {"features": 1}, {"features": [1]}, {"features": [{"properties": {}}]},
                     {"features": [{"properties": {"GEOID": ""}}]}):
        with pytest.raises(ValueError):
            B.read_features(document, geometry=True)
    deep = {"type": "Polygon", "coordinates": [[[[[[[[[0]]]]]]]]]}
    ((_, shape, land, water),), more = B.read_features(
        {"features": [{"properties": {"GEOID": "1", "AREALAND": 2.5, "AREAWATER": -1}, "geometry": deep}]}, geometry=True)
    assert isinstance(shape, B._NoShape) and "nested" in shape and land is None and water is None and not more
    ((_, shape, land, _),), _ = B.read_features(
        {"features": [{"properties": {"GEOID": "1", "AREALAND": 7.0}, "geometry": [1]}]}, geometry=True)
    assert isinstance(shape, B._NoShape) and land == 7


# ===========================================================================
# More of the paths
# ===========================================================================


def test_a_request_by_several_states():
    svc, transport, _ = service(measured())
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="cartographic", scale="500k", states=("08", "44"),
                                       expected=ri_geoids()))
    assert result.complete and len(result.features) == 247
    assert where_of(query_urls(transport)[0]) == "STATE IN ('08','44')"


def test_a_list_that_holds_more_than_one_reply_is_asked_for_again():
    fake = measured(max_records=100)
    svc, transport, _ = service(fake)
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="0.0005", geoids=ri_geoids()))
    assert result.complete and len(result.features) == 250
    lists = [where_of(u).count(",") + 1 for u in query_urls(transport)]
    assert lists[0] == 250 and lists[1] == 150 and lists[2] == 50


def test_a_page_that_says_more_but_holds_nothing_hands_the_rest_to_identifiers():
    fake = measured()
    svc, transport, _ = service(fake)

    def empty_but_more(request, url):
        if "STATE" in (where_of(url) or "") and "Generalized" in url:
            return HttpResponse(status=200, body=b'{"type":"FeatureCollection","features":[],"exceededTransferLimit":true}')
        return None

    transport.on_send = empty_but_more
    result = svc.fetch(ri_by_state())
    assert result.complete and len(result.features) == 247


def test_a_finer_scale_that_is_not_published_is_passed_over():
    fake = counties_world()
    svc_ = fake.folders["Generalized_ACS2023"]["State_County"]
    svc_.layers = [layer for layer in svc_.layers if layer.name != "Counties 5M"]
    svc, _, _ = service(fake)
    result = svc.fetch(counties())
    assert {result.feature(g).scale for g in ISLANDS} == {"500k"} and result.details == ("500k", "20m")


def test_without_a_legal_layer_there_is_no_evidence():
    fake = FakeTigerWeb.from_descriptions(descriptions())
    fake.add_layers("Generalized_ACS2024", "Tracts_Blocks", ["Census Tracts 500K"])
    fake.put("Generalized_ACS2024", "Tracts_Blocks", "Census Tracts 500K", [square("44007010100", -71, 41)])
    svc, _, _ = service(fake)
    result = svc.fetch(BoundaryRequest(source=BoundarySource(family="acs", vintage=2024), level="tract", kind="cartographic",
                                       scale="500k", geoids=("44007010100", "44007010200")))
    (missing,) = result.missing
    assert missing.status == "unresolved" and "no evidence why" in missing.reason and "no layer 'Census Tracts'" in missing.reason


def test_a_wait_longer_than_the_deadline_ends_the_fetch():
    svc, transport, clock = service(measured())
    transport.on_send = lambda request, url: (HttpResponse(status=503, headers=(("Retry-After", "100"),))
                                              if "/query?" in url else None)
    result = svc.fetch(BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full", geoids=ri_geoids()[:1]),
                       deadline=50)
    assert result.missing[0].status == "failed" and "deadline passed" in result.missing[0].reason and clock.slept == []


def test_close_cancels_a_fetch_in_progress():
    svc, transport, _ = service(measured())
    transport.gate = threading.Event()
    outcome = {}

    def caller():
        try:
            svc.fetch(ri_by_state())
        except OperationCancelled as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=caller)
    thread.start()
    assert transport.entered.wait(10)
    assert svc.close(timeout=10) == ()
    thread.join(10)
    assert isinstance(outcome.get("error"), OperationCancelled)


def test_a_defect_in_the_fetch_reaches_the_caller(monkeypatch):
    def broken(self, job):
        raise RuntimeError("a defect")

    monkeypatch.setattr(B.BoundaryService, "_fetch", broken)
    svc, _, _ = service(measured())
    with pytest.raises(RuntimeError):
        svc.fetch(ri_by_state())
    assert svc.supervisor.names() == ()


def test_two_fetches_read_the_service_once():
    svc, transport, _ = service(measured())
    transport.gate = threading.Event()
    results = []
    threads = [threading.Thread(target=lambda: results.append(svc.fetch(ri_by_state()))) for _ in range(2)]
    for t in threads:
        t.start()
    assert transport.entered.wait(10)
    transport.gate.set()
    for t in threads:
        t.join(30)
    assert len(results) == 2 and all(r.complete for r in results)
    assert sum(1 for u in transport.urls() if u.endswith("/services?f=json")) == 1


def test_more_arguments_are_checked():
    with pytest.raises(ValueError):
        B.BoundaryService(None, target_bytes=1000, max_expected_bytes=10)
    svc, _, _ = service(measured())
    assert repr(svc) == "BoundaryService(generation=1)"
    with pytest.raises(TypeError):
        svc.published("acs@2023", "tract", "legal")


def test_a_shape_of_another_type_is_not_a_boundary():
    ((_, shape, _, _),), _ = B.read_features(
        {"features": [{"properties": {"GEOID": "1"}, "geometry": {"type": "Point", "coordinates": [0, 0]}}]}, geometry=True)
    assert isinstance(shape, B._NoShape) and "not a boundary" in shape


# ===========================================================================
# Waits are woken by what they wait for, never by a tick
# ===========================================================================


@pytest.fixture
def no_ticks(monkeypatch):
    """Every polling interval of the service an hour: a wait that depends on
    one would hold a test for that long."""
    monkeypatch.setattr(B, "_POLL", 3600.0)
    monkeypatch.setattr(B, "_INTERRUPTIBLE", 3600.0)
    monkeypatch.setattr(Supervisor, "TICK", 3600.0)


def _fetch_in_thread(svc, request, **kw):
    out = {}

    def run():
        try:
            out["result"] = svc.fetch(request, **kw)
        except BaseException as exc:  # noqa: BLE001 - the test reads it
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)  # a wrong service must fail the test, not hold the process
    thread.start()
    return thread, out


def _waiters(svc, key=("root",)):
    pending = svc._current.pending.get(key)
    return 0 if pending is None else len(pending.wakes)


def test_a_waiter_on_a_shared_read_is_woken_by_the_read(no_ticks):
    svc, transport, _ = service(measured())
    transport.gate = threading.Event()
    first, out1 = _fetch_in_thread(svc, ri_by_state())
    assert transport.entered.wait(10)
    second, out2 = _fetch_in_thread(svc, ri_by_state())
    assert svc.supervisor.wait_until(lambda state, acts: _waiters(svc) == 1, 10)
    transport.gate.set()
    first.join(20)
    second.join(20)
    assert not first.is_alive() and not second.is_alive()
    assert out1["result"].complete and out2["result"].complete
    assert sum(1 for u in transport.urls() if u.endswith("/services?f=json")) == 1


def test_a_waiter_on_a_shared_read_is_woken_by_its_cancel(no_ticks):
    svc, transport, _ = service(measured())
    transport.gate = threading.Event()
    first, out1 = _fetch_in_thread(svc, ri_by_state())
    assert transport.entered.wait(10)
    cancel = CancelToken()
    second, out2 = _fetch_in_thread(svc, ri_by_state(), cancel=cancel)
    assert svc.supervisor.wait_until(lambda state, acts: _waiters(svc) == 1, 10)
    cancel.cancel()
    second.join(20)
    assert not second.is_alive() and isinstance(out2["error"], OperationCancelled)
    # Its fetch ends too, while the first still holds the read.
    assert svc.supervisor.wait_until(lambda state, acts: sum(a.kind == "fetch" for a in acts) == 1, 20)
    assert _waiters(svc) == 0
    transport.gate.set()
    first.join(20)
    assert out1["result"].complete


def test_a_send_waiting_for_a_place_is_woken_when_one_is_freed(no_ticks):
    supervisor = Supervisor(1)
    held = supervisor.admit_send("cendat-send-other", run_id=None, cancel=None)
    svc, transport, _ = service(measured(), supervisor=supervisor)
    thread, out = _fetch_in_thread(svc, ri_by_state())
    assert supervisor.wait_until(lambda state, acts: any(a.kind == "fetch" and a.state == "running" for a in acts), 10)
    assert transport.sent == []
    held.end()
    thread.join(20)
    assert not thread.is_alive() and out["result"].complete


def test_the_caller_is_woken_by_its_cancel(no_ticks):
    svc, transport, _ = service(measured())
    transport.gate = threading.Event()
    cancel = CancelToken()
    thread, out = _fetch_in_thread(svc, ri_by_state(), cancel=cancel)
    assert transport.entered.wait(10)
    cancel.cancel()
    thread.join(20)
    assert not thread.is_alive() and isinstance(out["error"], OperationCancelled)
    assert svc.close(timeout=20) == ()


# ===========================================================================
# The paths where such a component breaks in service
# ===========================================================================


class _SleepWatch:
    """The real clock, telling when a wait before a resend has begun."""

    def __init__(self):
        from cendat.engine.clock import Clock

        self.clock = Clock()
        self.sleeping = threading.Event()

    def monotonic(self):
        return self.clock.monotonic()

    def now(self):
        return self.clock.now()

    def sleep(self, seconds, cancel=None):
        self.sleeping.set()
        return self.clock.sleep(seconds, cancel)


def test_a_cancel_during_the_wait_before_a_resend_ends_the_fetch(no_ticks):
    watch = _SleepWatch()
    svc, transport, _ = service(measured(), clock=watch)
    transport.on_send = lambda request, url: (HttpResponse(status=503, headers=(("Retry-After", "100"),))
                                              if "/query?" in url else None)
    cancel = CancelToken()
    thread, out = _fetch_in_thread(svc, BoundaryRequest(source=ACS2023, level="tract", kind="legal", step="full",
                                                        geoids=ri_geoids()[:1]), cancel=cancel)
    assert watch.sleeping.wait(10)
    cancel.cancel()
    thread.join(20)
    assert not thread.is_alive() and isinstance(out["error"], OperationCancelled)
    assert svc.supervisor.wait_until(lambda state, acts: not acts, 20)  # the fetch woke from its wait and ended
    assert len(query_urls(transport)) == 1  # nothing was sent again


def test_the_register_closing_while_a_send_waits_for_its_place(no_ticks):
    supervisor = Supervisor(1)
    held = supervisor.admit_send("cendat-send-other", run_id=None, cancel=None)
    svc, transport, _ = service(measured(), supervisor=supervisor)
    thread, out = _fetch_in_thread(svc, ri_by_state())
    assert supervisor.wait_until(lambda state, acts: any(a.kind == "fetch" and a.state == "running" for a in acts), 10)
    supervisor.begin_close()  # the tokens are not cancelled: the closing alone must end the wait
    thread.join(20)
    assert not thread.is_alive() and isinstance(out["error"], OperationCancelled)
    assert "closing" in str(out["error"]) or out["error"].codes == ("operation.cancelled",)
    held.end()
    assert supervisor.wait_empty(lambda: 10.0) == () and transport.sent == []


def test_two_different_answers_in_the_evidence_are_no_evidence():
    fake = measured()
    svc, transport, _ = service(fake)
    water = WATER[0]

    def twice(request, url):
        if "tigerWMS_ACS2023/MapServer/8/query" not in url:
            return None
        body = json.loads(fake.answer(url).body)
        for f in list(body["features"]):
            if f["properties"]["GEOID"] == water:
                body["features"].append({**f, "properties": {**f["properties"], "AREALAND": 5}})
        return HttpResponse(status=200, body=json.dumps(body).encode())

    transport.on_send = twice
    result = svc.fetch(ri_by_state())
    assert result.missing_with("water_only") == WATER[1:]
    (doubt,) = [m for m in result.missing if m.geoid == water]
    assert doubt.status == "unresolved" and "two different land and water areas" in doubt.reason


def _failing_thread(error):
    class Failing(threading.Thread):
        def start(self):
            raise error

    return Failing


def test_a_thread_that_cannot_be_started_leaves_nothing_and_tells_the_caller(monkeypatch):
    from cendat.contracts import RunStateError

    svc, transport, _ = service(measured())
    monkeypatch.setattr(B.threading, "Thread", _failing_thread(RuntimeError("can't start new thread")))
    with pytest.raises(RunStateError) as info:
        svc.fetch(ri_by_state())
    monkeypatch.undo()
    assert info.value.codes == ("run.bad_state",) and "could not be started" in str(info.value)
    assert svc.supervisor.names() == () and svc.supervisor.lives() == () and transport.sent == []
    assert svc.fetch(ri_by_state()).complete  # the service is still usable


def test_an_interrupted_start_leaves_nothing_and_tells_the_caller(monkeypatch):
    svc, transport, _ = service(measured())
    monkeypatch.setattr(B.threading, "Thread", _failing_thread(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        svc.fetch(ri_by_state())
    monkeypatch.undo()
    assert svc.supervisor.names() == () and svc.supervisor.lives() == () and transport.sent == []
    assert svc.close(timeout=5) == () and svc.supervisor.state == "closed"


def test_a_thread_that_cannot_be_made_tells_the_caller(monkeypatch):
    from cendat.contracts import RunStateError

    svc, _, _ = service(measured())

    def unmakeable(*args, **kwargs):
        raise RuntimeError("no thread")

    monkeypatch.setattr(B.threading, "Thread", unmakeable)
    with pytest.raises(RunStateError):
        svc.fetch(ri_by_state())
    monkeypatch.undo()
    assert svc.supervisor.names() == () and svc.supervisor.lives() == ()


# ===========================================================================
# One feature refused at a page's offset
# ===========================================================================


def test_one_feature_refused_at_a_pages_offset_is_passed_over_and_ends_as_a_failure():
    fake = measured()
    fields = "OBJECTID,GEOID,AREALAND,AREAWATER"
    alone = {}
    for f in ri_cartographic():
        g = f["properties"]["GEOID"]
        url = (f"https://tigerweb.geo.census.gov/arcgis/rest/services/Generalized_ACS2023/Tracts_Blocks/MapServer/4/query"
               f"?where=GEOID%3D%27{g}%27&outFields={fields}&f=geojson")
        alone[g] = len(fake.answer(url).body)
    ranked = sorted(alone, key=alone.get)
    big, second = ranked[-1], alone[ranked[-2]]
    # A page also carries the transfer flag, in two places (71 bytes): the
    # largest tract alone is refused; every other one alone, with the flag, fits.
    limit = second + 80
    assert alone[big] > limit
    fake.refusal_bytes = limit
    svc, transport, _ = service(fake, target_bytes=3 * limit)
    result = svc.fetch(ri_by_state())

    (failed,) = [m for m in result.missing if m.status == "failed"]
    assert failed.geoid == big and "refused the reply for this area alone as too large" in failed.reason
    assert result.missing_with("water_only") == WATER
    assert len(result.features) == 246 and result.feature(big) is None

    # Every other tract came from the paged filter; by identifier only the
    # refused one and the tracts of water only were asked for.
    by_id = {g for u in query_urls(transport) if where_of(u).startswith("GEOID IN (")
             for g in where_of(u)[len("GEOID IN ("):-1].replace("'", "").split(",")}
    assert by_id == {big, *WATER}

    # The pages answered are contiguous around the refused feature: each
    # starts where the last ended, but for one step of one, at its place.
    order = [f["properties"]["GEOID"] for f in sorted(ri_cartographic(), key=lambda f: f["properties"]["OBJECTID"])]
    pages = [(int(params(u)["resultOffset"]), len(r.document["features"])) for u, r in transport.replies
             if r.outcome == "document" and where_of(u) == "STATE='44'"]
    refused_alone = [int(params(u)["resultOffset"]) for u, r in transport.replies
                     if r.failed and where_of(u) == "STATE='44'" and params(u)["resultRecordCount"] == "1"]
    assert refused_alone == [order.index(big)]
    gaps = []
    expected = 0
    for offset, n in pages:
        if offset != expected:
            gaps.append((expected, offset))
        expected = offset + n
    assert gaps == [(order.index(big), order.index(big) + 1)] and expected == len(order)


def test_a_send_waiting_for_a_place_is_woken_by_the_cancel(no_ticks):
    supervisor = Supervisor(1)
    held = supervisor.admit_send("cendat-send-other", run_id=None, cancel=None)
    svc, transport, _ = service(measured(), supervisor=supervisor)
    cancel = CancelToken()
    thread, out = _fetch_in_thread(svc, ri_by_state(), cancel=cancel)
    assert supervisor.wait_until(lambda state, acts: any(a.kind == "fetch" and a.state == "running" for a in acts), 10)
    cancel.cancel()
    thread.join(20)
    assert not thread.is_alive() and isinstance(out["error"], OperationCancelled)
    # The fetch woke from its wait for a place and ended, the place still held.
    assert supervisor.wait_until(lambda state, acts: [a.name for a in acts] == ["cendat-send-other"], 20)
    held.end()
    assert transport.sent == []
