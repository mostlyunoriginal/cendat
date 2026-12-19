"""Metadata records, listings, and the concrete values of a result."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from .contracts_helpers import ACS1, ACS5, COUNTY, STATE, TRACT, query

from cendat.contracts import (
    ArchiveInfo,
    CodeRecord,
    Column,
    FailureRecord,
    Feature,
    Fragment,
    GeometrySet,
    GroupRecord,
    GroupSchema,
    LevelRecord,
    Listing,
    Page,
    ProductRecord,
    Result,
    ResultSet,
    TableView,
    VariableRecord,
)


def product(ref=ACS5, title="American Community Survey: 5-Year Estimates: Detailed Tables 5-Year"):
    return ProductRecord.make(ref=ref, title=title, description="ACS", kind="aggregate")


def variable(name="B01001_001E", **kw):
    fields = dict(product=ACS5, name=name, label="Estimate!!Total:", concept="Sex by Age", groups=["B01001"], declared_type="int")
    fields.update(kw)
    return VariableRecord(**fields)


# Records -------------------------------------------------------------------


def test_product_record():
    p = product()
    assert p.display == "American Community Survey: 5-Year Estimates: Detailed Tables 5-Year (2023/acs/acs5)"
    assert p.url == "https://api.census.gov/data/2023/acs/acs5"
    assert p.name == p.display
    assert p.to_dict()["product"] == "acs/acs5@2023"
    for kw in (dict(display="x"), dict(url="https://evil.example/data/2023/acs/acs5"), dict(kind="timeseries"), dict(title=None), dict(ref="acs/acs5")):
        fields = dict(ref=ACS5, title="T", display="T (2023/acs/acs5)", description="", kind="aggregate", url="https://api.census.gov/data/2023/acs/acs5")
        fields.update(kw)
        with pytest.raises(ValueError):
            ProductRecord(**fields)


def test_level_record():
    rec = LevelRecord(product=ACS5, level=TRACT, wildcard=["county"], optional_with_wildcard_for="county")
    assert rec.wildcard == ("county",) and rec.name == "140"
    assert LevelRecord(product=ACS5, level=STATE.__class__(name="us", sumlev=None)).name == "us"
    assert rec.to_dict()["requires"] == ["state", "county"]
    for kw in (dict(wildcard=("place",)), dict(optional_with_wildcard_for="state"), dict(reference_date=5), dict(level="tract"), dict(product=None)):
        fields = dict(product=ACS5, level=TRACT, wildcard=("county",))
        fields.update(kw)
        with pytest.raises(ValueError):
            LevelRecord(**fields)


def test_group_record():
    g = GroupRecord(product=ACS5, name="B01001", description="Sex by Age", universe="Total population")
    assert g.to_dict()["universe"] == "Total population"
    for kw in (dict(name="B01001 x"), dict(description=None), dict(universe=5), dict(product="x")):
        fields = dict(product=ACS5, name="B01001", description="d")
        fields.update(kw)
        with pytest.raises(ValueError):
            GroupRecord(**fields)


def test_variable_record():
    v = variable(value_labels={"2": "Female", "1": "Male"}, value_range=["0", "99"], attributes=["B01001_001EA"])
    assert v.value_labels == (("1", "Male"), ("2", "Female"))
    assert v.labels["2"] == "Female" and v.value_range == ("0", "99")
    assert v.to_dict()["value_labels"] == {"1": "Male", "2": "Female"}
    variable(name="for", predicate_only=True, declared_type=None)
    for kw in (
        dict(name=""),
        dict(declared_type="date"),
        dict(groups=("B01001", 5)),
        dict(attributes=(None,)),
        dict(predicate_only="no"),
        dict(is_weight=1),
        dict(value_labels=(("1", "a"), ("1", "b"))),
        dict(value_labels=(("1", 2),)),
        dict(value_range=("0",)),
        dict(suggested_weight=5),
        dict(label=None),
        dict(product="acs"),
    ):
        with pytest.raises(ValueError):
            variable(**kw)


def test_group_schema_sorts_members():
    s = GroupSchema(product=ACS5, group="B01001", members=[variable("NAME"), variable("B01001_001E"), variable("GEO_ID")])
    assert s.names == ("B01001_001E", "GEO_ID", "NAME")
    assert s.to_dict()["members"][0]["name"] == "B01001_001E"
    with pytest.raises(ValueError):
        GroupSchema(product=ACS5, group="B01001", members=[variable(), variable()])
    with pytest.raises(ValueError):
        GroupSchema(product=ACS5, group="B01001", members=["x"])
    with pytest.raises(ValueError):
        GroupSchema(product=ACS5, group="bad group", members=[])


def test_code_record():
    c = CodeRecord(product=ACS5, level=COUNTY, code="003", name="New Castle County, Delaware", parents=[["state", "10"]])
    assert c.parents == (("state", "10"),)
    assert c.to_dict()["parents"] == {"state": "10"}
    for kw in (dict(code="3/"), dict(code=3), dict(parents=(("state", 10),)), dict(name=5), dict(level="county")):
        fields = dict(product=ACS5, level=COUNTY, code="003")
        fields.update(kw)
        with pytest.raises(ValueError):
            CodeRecord(**fields)


# Listings ------------------------------------------------------------------


def test_listing_products():
    records = (product(), product(ACS1, "ACS 1-Year"))
    listing = Listing(kind="products", records=records, products=(ACS5, ACS1), generation=2, filters={"patterns": "acs", "logic": "all"}.items())
    assert len(listing) == 2 and list(listing) == list(records)
    assert listing[0] is records[0]
    assert listing.names == tuple(sorted(r.display for r in records))
    assert listing.filters == (("logic", "all"), ("patterns", "acs"))
    assert listing.filter_map["logic"] == "all"
    part = listing[1:]
    assert isinstance(part, Listing) and part.records == records[1:] and part.generation == 2
    assert listing.to_dicts()[1]["title"] == "ACS 1-Year"
    text = repr(listing)
    assert text.startswith("Listing of 2 products") and "acs/acs1@2023" in text
    assert "<table>" in listing._repr_html_()


def test_listing_names_per_kind_and_long_reprs():
    levels = Listing(kind="levels", records=[LevelRecord(product=ACS5, level=COUNTY), LevelRecord(product=ACS5, level=STATE.__class__(name="us", sumlev=None))])
    assert levels.names == ("050", "us")
    codes = Listing(kind="codes", records=[CodeRecord(product=ACS5, level=COUNTY, code=f"{i:03d}") for i in range(25)])
    assert codes.names[0] == "000" and "\u2026 5 more" in repr(codes) and "5 more" in codes._repr_html_()
    groups = Listing(kind="groups", records=[GroupRecord(product=ACS5, name="B01001", description="x" * 100)])
    assert groups.names == ("B01001",) and "\u2026" in repr(groups)
    variables = Listing(kind="variables", records=[variable(), variable()])
    assert variables.names == ("B01001_001E",)
    assert Listing(kind="variables", records=()).names == ()


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(kind="things", records=()),
        dict(kind="products", records=(variable(),)),
        dict(kind="products", records=(), products=("acs",)),
        dict(kind="products", records=(), generation=-1),
        dict(kind="products", records=(), generation=True),
        dict(kind="products", records=(), filters=(("a", 1),)),
        dict(kind="products", records=(), filters=(("a", "1"), ("a", "2"))),
        dict(kind="products", records="x"),
    ],
)
def test_listing_rules(kwargs):
    with pytest.raises(ValueError):
        Listing(**kwargs)


# Result values ----------------------------------------------------------------


def test_column():
    c = Column(index=0, name="AGEP", declared_type="int", effective_type="int", value_labels={"00": "Under 1 year"})
    assert c.labels["00"] == "Under 1 year" and c.occurrence == 1
    Column(index=1, name="state", role="geography")
    for kw in (
        dict(index=-1),
        dict(name=""),
        dict(occurrence=0),
        dict(role="key"),
        dict(label=5),
        dict(declared_type="date"),
        dict(effective_type=None),
        dict(role="geoid", effective_type="int"),
        dict(value_labels=(("1", 1),)),
    ):
        fields = dict(index=0, name="X")
        fields.update(kw)
        with pytest.raises(ValueError):
            Column(**fields)


def test_page():
    cols = (Column(index=0, name="NAME", role="name"), Column(index=1, name="AGEP", effective_type="int"))
    page = Page(start=10, stop=12, columns=cols, rows=(("a", 1), (None, 2.5)))
    assert len(page) == 2
    for kw in (
        dict(start=-1),
        dict(start=3, stop=2),
        dict(rows=(("a", 1),)),
        dict(rows=(("a",), ("b",))),
        dict(rows=(("a", True), ("b", 1))),
        dict(rows=(("a", [1]), ("b", 1))),
        dict(columns=("NAME",)),
        dict(rows=[("a", 1), ("b", 2)]),
    ):
        fields = dict(start=0, stop=2, columns=cols, rows=(("a", 1), ("b", 2)))
        fields.update(kw)
        with pytest.raises(ValueError):
            Page(**fields)


def test_feature():
    geometry = {"type": "Polygon", "coordinates": [[[-75.7, 39.0], [-75.5, 39.0], [-75.5, 39.2], [-75.7, 39.0]]]}
    f = Feature(geoid="0500000US10001", geojson=json.dumps(geometry), bounds=[-75.7, 39, -75.5, 39.2])
    assert f.bounds == (-75.7, 39.0, -75.5, 39.2)
    copy = f.geometry()
    copy["type"] = "changed"
    assert f.geometry()["type"] == "Polygon"
    for kw in (dict(geoid=""), dict(geojson=""), dict(bounds=(1, 2, 3)), dict(bounds=(3, 0, 1, 1)), dict(bounds=(0, 0, float("inf"), 1)), dict(bounds=(0, 0, True, 1))):
        fields = dict(geoid="x", geojson="{}", bounds=(0, 0, 1, 1))
        fields.update(kw)
        with pytest.raises(ValueError):
            Feature(**fields)


def test_failure_record_is_a_read_only_mapping_with_the_old_keys():
    rec = FailureRecord(
        stage="data",
        kind="server_error",
        reason="HTTP 503",
        url="https://api.census.gov/data/2023/acs/acs5",
        params={"get": "NAME", "for": "county:*"},
        status=503,
        product=ACS5,
        level=COUNTY,
        work_id="w000003",
        attempts=4,
        retryable=True,
    )
    assert rec["kind"] == "server_error" and rec["product"] == "acs/acs5@2023" and rec["vintage"] == 2023
    assert rec["sumlev"] == "050" and rec["level"] == "county" and rec["params"]["for"] == "county:*"
    as_dict = dict(rec)
    assert set(as_dict) == {"stage", "kind", "url", "params", "status", "reason", "product", "vintage", "sumlev", "level", "work_id", "attempts", "retryable"}
    assert len(rec) == 13 and rec.get("missing") is None
    with pytest.raises(KeyError):
        rec["missing"]
    with pytest.raises(TypeError):
        rec["kind"] = "x"
    bare = FailureRecord(stage="planning", kind="parent_not_listable", reason="r")
    assert bare["product"] is None and bare["vintage"] is None and bare["sumlev"] is None and bare["level"] is None
    assert bare.sort_key(5) < rec.sort_key(0)
    hash(rec)


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(stage="execution"),
        dict(kind="oops"),
        dict(reason=None),
        dict(url="https://api.census.gov/data/2023/acs/acs5?get=NAME"),
        dict(url=5),
        dict(params={"key": "abc"}),
        dict(params={" KEY ": "abc"}),
        dict(params=(("get", 1),)),
        dict(params=(("get", "a"), ("get", "b"))),
        dict(status="503"),
        dict(product="acs/acs5@2023"),
        dict(level="county"),
        dict(work_id="x"),
        dict(attempts=-1),
        dict(retryable="yes"),
    ],
)
def test_failure_record_rules(kwargs):
    fields = dict(stage="data", kind="server_error", reason="r")
    fields.update(kwargs)
    with pytest.raises(ValueError):
        FailureRecord(**fields)


def test_archive_info():
    created = datetime(2026, 12, 19, tzinfo=timezone.utc)
    info = ArchiveInfo(path="/x", schema=1, query=query(), created_at=created, n_rows=5, n_features=0, bytes_on_disk=100, complete=True)
    assert info.query == query()
    for kw in (
        dict(created_at=datetime(2026, 12, 19)),
        dict(created_at=datetime(2026, 12, 19, tzinfo=timezone(timedelta(hours=1)))),
        dict(query="q"),
        dict(path=""),
        dict(schema=0),
        dict(n_rows=-1),
        dict(complete=1),
    ):
        fields = dict(path="/x", schema=1, query=query(), created_at=created, n_rows=5, n_features=0, bytes_on_disk=100, complete=True)
        fields.update(kw)
        with pytest.raises(ValueError):
            ArchiveInfo(**fields)


def test_interfaces_are_runtime_checkable_protocols():
    class FakeGeometry:
        crs = "EPSG:4326"
        n_features = 0
        matched_rows = 0
        unmatched_rows = 0
        bounds = None

        def feature(self, geoid):
            return None

        def features(self):
            return iter(())

        def rows(self, geoid):
            return ()

    assert isinstance(FakeGeometry(), GeometrySet)
    assert not isinstance(object(), Result)
    for protocol in (Result, ResultSet, TableView, Fragment, GeometrySet):
        assert getattr(protocol, "_is_protocol", False)
