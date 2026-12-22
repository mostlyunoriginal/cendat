"""The contract of the boundary service: its filters, its URLs, the
classification of its size refusal, and the records of what is asked and
what comes back."""

from __future__ import annotations

import json

import pytest

from cendat.contracts import (
    BoundaryBatch,
    BoundaryFeature,
    BoundaryLayer,
    BoundaryMissing,
    BoundaryRequest,
    BoundarySet,
    BoundarySource,
    Plan,  # noqa: F401 - the reader is the plan's
    ProductRef,
    Request,
    TigerQuery,
    TigerWhere,
    TransportPolicyError,
)
from cendat.contracts._json import Reader
from cendat.contracts.boundaries import MAX_FEATURE_CHARS, finer_scales, layer_name
from cendat.contracts.plan import _read_tiger
from cendat.contracts.transport import SendFacts, classify, divisible, encoded_length, request_params, request_url

ROOT = "https://tigerweb.geo.census.gov/arcgis/rest/services"
ACS = BoundarySource(family="acs", vintage=2023)
SQUARE = json.dumps({"type": "Polygon", "coordinates": [[[-71, 41], [-70, 41], [-70, 42], [-71, 42], [-71, 41]]]},
                    separators=(",", ":"))


# -- the filter ------------------------------------------------------------------------


@pytest.mark.parametrize("where, text", [
    (TigerWhere(field="GEOID", op="in", values=("44001", "44003")), "GEOID IN ('44001','44003')"),
    (TigerWhere(field="GEOID", op="like", values=("44007",)), "GEOID LIKE '44007%'"),
    (TigerWhere(field="STATE", op="eq", values=("44",)), "STATE='44'"),
    (TigerWhere(field="STATE", op="in", values=["08", "44"]), "STATE IN ('08','44')"),
])
def test_the_filters_that_can_be_written(where, text):
    assert where.text() == text and isinstance(where.values, tuple)


@pytest.mark.parametrize("kwargs", [
    {"field": "COUNTY", "op": "in", "values": ("001", "003")},
    {"field": "COUNTY", "op": "eq", "values": ("001",)},
    {"field": "TRACT", "op": "in", "values": ("010100",)},
    {"field": "TRACT", "op": "eq", "values": ("010100",)},
    {"field": "GEOID", "op": "eq", "values": ("44001",)},
    {"field": "STATE", "op": "like", "values": ("4",)},
    {"field": "GEOID", "op": "or", "values": ("44001",)},
    {"field": "GEOID", "op": "in", "values": ()},
    {"field": "GEOID", "op": "in", "values": "44001"},
    {"field": "GEOID", "op": "in", "values": ("44001", "44001")},
    {"field": "GEOID", "op": "in", "values": ("44001') OR ('1'='1",)},
    {"field": "GEOID", "op": "like", "values": ("44_",)},
    {"field": "GEOID", "op": "like", "values": ("44%",)},
    {"field": "GEOID", "op": "like", "values": ("44", "08")},
    {"field": "STATE", "op": "eq", "values": ("4",)},
    {"field": "STATE", "op": "in", "values": ("044",)},
    {"field": "STATE", "op": "eq", "values": (44,)},
])
def test_no_other_filter_can_be_written(kwargs):
    with pytest.raises(TransportPolicyError):
        TigerWhere(**kwargs)


def test_a_query_that_names_its_folder_cannot_carry_a_list_of_counties():
    with pytest.raises(TransportPolicyError):
        TigerQuery(folder="TIGERweb", service="tigerWMS_ACS2023", layer=8, filters=(("COUNTY", ("001", "003")),))
    with pytest.raises(TransportPolicyError):
        TigerQuery(folder="TIGERweb", service="tigerWMS_ACS2023", layer=8, filters=(("TRACT", ("010100",)),))
    for kwargs in ({"where": TigerWhere(field="STATE", op="eq", values=("44",))}, {"step": "0.0005"},
                   {"return_geometry": False}):
        with pytest.raises(TransportPolicyError):
            TigerQuery(service="tigerWMS_ACS2023", layer=8, **kwargs)
    for kwargs in ({"folder": "TIGER/web"}, {"folder": "key"}, {"folder": "f", "step": "0.001"},
                   {"folder": "f", "return_geometry": 1}, {"folder": "f", "where": "STATE='44'"}):
        with pytest.raises(TransportPolicyError):
            TigerQuery(**kwargs)


# -- the URLs ------------------------------------------------------------------------------


def test_the_urls_of_the_boundary_service():
    assert request_url(Request(endpoint="tiger_root")) == f"{ROOT}?f=json"
    assert request_url(Request(endpoint="tiger_folder", tiger=TigerQuery(folder="Generalized_ACS2023"))) == (
        f"{ROOT}/Generalized_ACS2023?f=json")
    assert request_url(Request(endpoint="tiger_layers", tiger=TigerQuery(folder="Generalized_ACS2023",
                                                                         service="Tracts_Blocks"))) == (
        f"{ROOT}/Generalized_ACS2023/Tracts_Blocks/MapServer?f=json")
    page = TigerQuery(folder="TIGERweb", service="tigerWMS_ACS2023", layer=8, where=TigerWhere(field="GEOID", op="like",
                                                                                                values=("44007",)),
                      step="0.0005", out_fields=("OBJECTID", "GEOID"), order_by="OBJECTID", offset=200, page_size=100)
    assert request_url(Request(endpoint="tiger_query", tiger=page)) == (
        f"{ROOT}/TIGERweb/tigerWMS_ACS2023/MapServer/8/query?where=GEOID%20LIKE%20%2744007%25%27"
        "&outFields=OBJECTID,GEOID&returnGeometry=true&returnCountOnly=false&outSR=4326&f=geojson&maxAllowableOffset=0.0005"
        "&orderByFields=OBJECTID&resultOffset=200&resultRecordCount=100")
    attributes = TigerQuery(folder="TIGERweb", service="s", layer=1, return_geometry=False)
    assert dict(request_params(Request(endpoint="tiger_query", tiger=attributes)))["returnGeometry"] == "false"
    count = dict(request_params(Request(endpoint="tiger_count", tiger=page)))
    assert count["returnCountOnly"] == "true" and "maxAllowableOffset" not in count and "resultOffset" not in count
    for request in (Request(endpoint="tiger_query", tiger=page), Request(endpoint="tiger_count", tiger=page)):
        assert "timeout" not in dict(request_params(request))
        assert not request.keyed and encoded_length(request, key_length=40) == len(request_url(request))


def test_the_present_boundary_query_is_written_as_before():
    old = TigerQuery(service="s", layer=1, filters=(("STATE", ("10", "44")),), order_by="GEOID", page_size=1000)
    url = request_url(Request(endpoint="tiger_query", tiger=old))
    assert url.startswith(f"{ROOT}/TIGERweb/s/MapServer/1/query?where=STATE%20IN%20(%2710%27,%2744%27)")
    assert "timeout=30" in url and "folder" not in json.dumps(old.to_json())
    assert request_url(Request(endpoint="tiger_layers", tiger=TigerQuery(service="s"))) == f"{ROOT}/TIGERweb/s/MapServer?f=pjson"


@pytest.mark.parametrize("kwargs", [
    {"endpoint": "tiger_root", "tiger": TigerQuery(folder="TIGERweb")},
    {"endpoint": "tiger_folder"},
    {"endpoint": "tiger_folder", "tiger": TigerQuery()},
    {"endpoint": "tiger_folder", "tiger": TigerQuery(folder="TIGERweb", service="s")},
    {"endpoint": "tiger_folder", "tiger": TigerQuery(folder="TIGERweb", layer=1)},
])
def test_the_listings_take_only_their_folder(kwargs):
    with pytest.raises(TransportPolicyError):
        Request(**kwargs)


def test_a_boundary_query_is_kept_and_read_back():
    t = TigerQuery(folder="Generalized_ACS2023", service="Tracts_Blocks", layer=4,
                   where=TigerWhere(field="STATE", op="in", values=("08", "44")), step="0.002", return_geometry=False,
                   out_fields=("GEOID",), order_by="OBJECTID", offset=5, page_size=10)
    doc = t.to_json()
    assert doc["folder"] == "Generalized_ACS2023" and doc["where"] == {"field": "STATE", "op": "in", "values": ["08", "44"]}
    r = Reader()
    assert r.finish(_read_tiger(r, doc, ())) == t
    bare = TigerQuery(folder="TIGERweb", service="s")
    r = Reader()
    assert r.finish(_read_tiger(r, bare.to_json(), ())) == bare


def test_only_a_boundary_page_is_divided():
    page = Request(endpoint="tiger_query", tiger=TigerQuery(folder="TIGERweb", service="s", layer=1))
    assert divisible(page)
    assert not divisible(Request(endpoint="tiger_query", tiger=TigerQuery(service="s", layer=1)))
    assert not divisible(Request(endpoint="tiger_count", tiger=TigerQuery(folder="TIGERweb", service="s", layer=1)))
    assert not divisible(Request(endpoint="tiger_root")) and not divisible("tiger_query")


def test_the_size_refusal_is_divided_not_resent():
    verdict = classify(SendFacts(status=200, body="html", expects="document", size_refused=True))
    assert (verdict.outcome, verdict.kind, verdict.retryable) == ("too_long", "reply_too_large", False)
    assert classify(SendFacts(status=200, body="html", expects="document")).kind == "malformed_reply"
    for kwargs in ({"status": 200, "body": "document"}, {"status": 404, "body": "html"}, {"status": 200, "body": "html",
                                                                                       "size_refused": 1}):
        with pytest.raises(ValueError):
            SendFacts(size_refused=True, **kwargs) if "size_refused" not in kwargs else SendFacts(**kwargs)


# -- where boundaries come from ----------------------------------------------------------------------


def test_the_source_of_a_product_is_its_own_vintage():
    assert BoundarySource.for_product(ProductRef(dataset="acs/acs5", vintage=2023)) == ACS
    assert BoundarySource.for_product(ProductRef(dataset="acs/acs1/profile", vintage=2019)).vintage == 2019
    census = BoundarySource.for_product(ProductRef(dataset="dec/pl", vintage=2020))
    assert (census.legal_service, census.cartographic_folder) == ("tigerWMS_Census2020", "Generalized_TAB2020")
    old = BoundarySource.for_product(ProductRef(dataset="dec/sf1", vintage=2010))
    assert (old.legal_service, old.cartographic_folder, old.folder("cartographic")) == ("tigerWMS_Census2010", None, None)
    assert BoundarySource.for_product(ProductRef(dataset="dec/sf1", vintage=2000)) is None
    assert BoundarySource.for_product(ProductRef(dataset="pep/population", vintage=2019)) is None
    assert (ACS.legal_folder, ACS.legal_service, ACS.cartographic_folder) == ("TIGERweb", "tigerWMS_ACS2023", "Generalized_ACS2023")
    assert ACS.service("cartographic", "tract") == "Tracts_Blocks" and ACS.service("legal", "tract") == "tigerWMS_ACS2023"
    for kwargs in ({"family": "pep", "vintage": 2020}, {"family": "census", "vintage": 2000}, {"family": "acs", "vintage": "2023"}):
        with pytest.raises(ValueError):
            BoundarySource(**kwargs)
    with pytest.raises(ValueError):
        BoundarySource.for_product("acs/acs5@2023")


def test_layer_names_and_scales():
    assert layer_name("tract", "legal") == "Census Tracts"
    assert layer_name("county", "cartographic", "20m") == "Counties 20M"
    assert layer_name("block group", "cartographic", "500k") == "Census Block Groups 500K"
    assert finer_scales("20m") == ("5m", "500k") and finer_scales("500k") == ()
    for args in (("nation", "legal"), ("tract", "other"), ("tract", "cartographic", "1m")):
        with pytest.raises(ValueError):
            layer_name(*args)


# -- the request ------------------------------------------------------------------------------------


def test_a_request_by_list_prefix_or_states():
    by_list = BoundaryRequest(source=ACS, level="county", kind="cartographic", scale="5m", geoids=["44003", "44001", "44001"])
    assert by_list.geoids == ("44001", "44003") == by_list.asked and by_list.detail == "5m"
    by_prefix = BoundaryRequest(source=ACS, level="tract", kind="legal", step="full", prefix="44007",
                                expected={"44007010100", "44007010200"})
    assert by_prefix.asked == ("44007010100", "44007010200") and by_prefix.detail == "full"
    by_states = BoundaryRequest(source=ACS, level="county", kind="legal", step="0.002", states=["44", "08"], expected=("08001",))
    assert by_states.states == ("08", "44")


@pytest.mark.parametrize("kwargs", [
    {"kind": "cartographic", "geoids": ("44001",)},
    {"kind": "cartographic", "scale": "500k", "step": "full", "geoids": ("44001",)},
    {"kind": "legal", "scale": "500k", "geoids": ("44001",)},
    {"kind": "legal", "step": "0.001", "geoids": ("44001",)},
    {"kind": "shoreline", "scale": "500k", "geoids": ("44001",)},
    {"kind": "legal", "step": "full"},
    {"kind": "legal", "step": "full", "geoids": ()},
    {"kind": "legal", "step": "full", "geoids": ("4401",)},
    {"kind": "legal", "step": "full", "geoids": ("44001", "4400A")},
    {"kind": "legal", "step": "full", "geoids": "44001"},
    {"kind": "legal", "step": "full", "geoids": ("44001",), "expected": ("44001",)},
    {"kind": "legal", "step": "full", "geoids": ("44001",), "prefix": "44"},
    {"kind": "legal", "step": "full", "prefix": "44"},
    {"kind": "legal", "step": "full", "prefix": "4%", "expected": ()},
    {"kind": "legal", "step": "full", "prefix": "440011", "expected": ()},
    {"kind": "legal", "step": "full", "prefix": "44", "expected": ("08001",)},
    {"kind": "legal", "step": "full", "states": ("4",), "expected": ()},
    {"kind": "legal", "step": "full", "states": (), "expected": ()},
    {"kind": "legal", "step": "full", "states": ("44",), "expected": ("08001",)},
])
def test_a_request_that_breaks_its_rules_is_refused(kwargs):
    with pytest.raises(ValueError):
        BoundaryRequest(source=ACS, level="county", **kwargs)


def test_a_request_names_a_known_level_and_source():
    with pytest.raises(ValueError):
        BoundaryRequest(source=ACS, level="place", kind="legal", step="full", geoids=("4400100",))
    with pytest.raises(ValueError):
        BoundaryRequest(source="acs@2023", level="county", kind="legal", step="full", geoids=("44001",))


# -- what comes back ----------------------------------------------------------------------------------


def feature(geoid="44001", **kw):
    if "step" not in kw:
        kw.setdefault("scale", "500k")
    return BoundaryFeature(geoid=geoid, geometry=SQUARE, **kw)


def layer(kind="cartographic", **kw):
    if kind == "cartographic":
        kw.setdefault("scale", "500k")
    kw.setdefault("folder", "Generalized_ACS2023")
    return BoundaryLayer(kind=kind, vintage=2023, service="State_County", layer="Counties 500K", **kw)


def test_a_feature_keeps_its_shape_bounds_and_areas():
    f = feature(bounds=(0, 0, 0, 0), area_land=5, area_water=0)
    assert f.bounds == (-71.0, 41.0, -70.0, 42.0) and f.detail == "500k" and (f.area_land, f.area_water) == (5, 0)
    assert BoundaryFeature(geoid="44001", geometry=SQUARE, step="full").detail == "full"


@pytest.mark.parametrize("kwargs", [
    {"geometry": "{}"},
    {"geometry": json.dumps({"type": "Point", "coordinates": [0, 0]})},
    {"geometry": ""},
    {"geometry": SQUARE, "scale": None},
    {"geometry": SQUARE, "scale": "500k", "step": "full"},
    {"geometry": SQUARE, "scale": "1m"},
    {"geometry": SQUARE, "area_land": -1},
    {"geometry": SQUARE, "area_water": 1.5},
    {"geometry": SQUARE, "geoid": "44-001"},
])
def test_a_feature_that_breaks_its_rules_is_refused(kwargs):
    kwargs.setdefault("geoid", "44001")
    if "scale" not in kwargs and "step" not in kwargs:
        kwargs["scale"] = "500k"
    with pytest.raises(ValueError):
        BoundaryFeature(**kwargs)


def test_a_feature_is_at_most_the_limit():
    ring = [[-71 + i * 1e-7, 41] for i in range(MAX_FEATURE_CHARS // 12)] + [[-71, 42], [-71, 41]]
    long = json.dumps({"type": "Polygon", "coordinates": [ring]}, separators=(",", ":"))
    assert len(long) > MAX_FEATURE_CHARS
    with pytest.raises(ValueError):
        BoundaryFeature(geoid="44001", geometry=long, scale="500k")


def test_layers_missing_and_batches_follow_their_rules():
    assert layer().scale == "500k" and layer("legal", step="0.0005").step == "0.0005"
    for bad in (lambda: layer(step="full"), lambda: layer("legal", scale="5m"), lambda: layer(folder="a/b"),
                lambda: BoundaryLayer(kind="legal", vintage=2023, folder="TIGERweb", service="s", layer=""),
                lambda: BoundaryMissing(geoid="44001", status="lost", reason="r"),
                lambda: BoundaryBatch(layer=layer(), purpose="evidence"),
                lambda: BoundaryBatch(layer=layer(), sends=-1)):
        with pytest.raises(ValueError):
            bad()
    assert BoundaryMissing(geoid="44001", status="unresolved", reason="r").failed
    assert not BoundaryMissing(geoid="44001", status="water_only", reason="r").failed


def counties_request(scale="20m"):
    return BoundaryRequest(source=ACS, level="county", kind="cartographic", scale=scale, geoids=("44001", "44003", "66010"))


def test_a_set_holds_every_identifier_asked_for_once():
    batches = (BoundaryBatch(layer=layer(scale="20m")), BoundaryBatch(layer=layer(scale="5m")))
    s = BoundarySet(request=counties_request(), batches=batches,
                    features=(feature("66010", scale="5m"), feature("44001", scale="20m")),
                    missing=(BoundaryMissing(geoid="44003", status="water_only", reason="water"),))
    assert [f.geoid for f in s.features] == ["44001", "66010"] and s.complete and s.details == ("5m", "20m")
    assert s.feature("66010").scale == "5m" and s.feature("44003") is None and s.missing_with("water_only") == ("44003",)
    failed = BoundarySet(request=counties_request(), batches=batches, features=(feature("44001", scale="20m"),),
                         missing=(BoundaryMissing(geoid="44003", status="unresolved", reason="r"),
                                  BoundaryMissing(geoid="66010", status="not_published", reason="r")))
    assert not failed.complete


@pytest.mark.parametrize("change", [
    {"features": (feature("44001", scale="20m"),)},  # two identifiers end nowhere
    {"features": (feature("44001", scale="20m"), feature("44003", scale="20m"), feature("66010", scale="20m"),
                  feature("99001", scale="20m"))},  # one not asked for
    {"features": (feature("44001", scale="20m"), feature("44003", scale="20m")),
     "missing": (BoundaryMissing(geoid="44003", status="failed", reason="r"),
                 BoundaryMissing(geoid="66010", status="failed", reason="r"))},  # both a feature and missing
    {"features": (feature("44001", scale="20m"), feature("44003", scale="20m"), feature("66010", scale="500k"))},  # no batch at 500k
    {"features": (feature("44001", scale="20m"), feature("44003", scale="20m"), feature("66010", step="full"))},  # mixes kinds
    {"batches": (BoundaryBatch(layer=layer(scale="20m")), BoundaryBatch(layer=layer("legal", step="full")))},
    {"batches": (BoundaryBatch(layer=BoundaryLayer(kind="cartographic", vintage=2022, folder="G", service="S", layer="L",
                                                   scale="20m")),)},
    {"crs": "EPSG:3857"},
    {"sends": -1},
    {"features": [feature("44001", scale="20m"), "44003"]},
])
def test_a_set_that_breaks_its_rules_is_refused(change):
    base = {"request": counties_request(), "batches": (BoundaryBatch(layer=layer(scale="20m")),),
            "features": (feature("44001", scale="20m"), feature("44003", scale="20m"), feature("66010", scale="20m"))}
    base.update(change)
    with pytest.raises(ValueError):
        BoundarySet(**base)


def test_a_coarser_scale_than_asked_and_another_step_are_refused():
    with pytest.raises(ValueError):
        BoundarySet(request=counties_request("5m"), batches=(BoundaryBatch(layer=layer(scale="20m")),),
                    features=(feature("44001", scale="20m"), feature("44003", scale="20m"), feature("66010", scale="20m")))
    legal = BoundaryRequest(source=ACS, level="county", kind="legal", step="0.0005", geoids=("44001",))
    with pytest.raises(ValueError):
        BoundarySet(request=legal, batches=(BoundaryBatch(layer=layer("legal", step="full")),),
                    features=(feature("44001", scale=None, step="full"),))
    ok = BoundarySet(request=legal, batches=(BoundaryBatch(layer=layer("legal", step="0.0005")),),
                     features=(feature("44001", scale=None, step="0.0005"),))
    assert ok.details == ("0.0005",) and ok.kind == "legal"
