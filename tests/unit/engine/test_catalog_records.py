"""The metadata catalog's records: every recorded metadata reply parses into
records checked by hand; a document without the expected shape is the
library's metadata error and nothing else; records are keyed by product."""

import copy
import dataclasses
import json
import random

import pytest

from cendat.contracts import (
    GroupSchema,
    LevelRef,
    MetadataUnavailableError,
    ProductRef,
)
from cendat.engine.catalog import (
    MAX_LEVELS,
    parse_catalog,
    parse_group_schema,
    parse_groups,
    parse_levels,
    parse_variables,
)
from cendat.testing.catalog_kit import MetadataService, document

from .catalog_support import (
    ACS5_2022,
    ACS5_2023,
    DHC_2020,
    PUMS_2022,
    RECORDED_PRODUCTS,
    catalog,
    path_of,
    recorded_document,
    recorded_metadata_paths,
    serve_recorded,
)

CPS_MAR_2023 = ProductRef(dataset="cps/basic/mar", vintage=2023)
CPS_MAR_2024 = ProductRef(dataset="cps/basic/mar", vintage=2024)


def _group_of(path: str):
    """The group a group's own document describes (``…/groups/NAME.json``), or None."""
    parts = path.split("/")
    return parts[-1][: -len(".json")] if len(parts) > 2 and parts[-2] == "groups" else None


def _product_of(path: str) -> ProductRef:
    parts = path.split("/")[2:-1]
    if _group_of(path) is not None:
        parts = parts[:-1]
    return ProductRef(dataset="/".join(parts[1:]), vintage=int(parts[0]))


def _parse(path: str, body):
    if path == "/data.json":
        return parse_catalog(body)
    product = _product_of(path)
    if _group_of(path) is not None:
        return parse_group_schema(product, _group_of(path), body).members
    if path.endswith("geography.json"):
        return parse_levels(product, body)
    if path.endswith("groups.json"):
        return parse_groups(product, body)
    return parse_variables(product, body)


# --------------------------------------------------------------------------
# Every recorded reply parses, with spot checks written out by hand
# --------------------------------------------------------------------------


def test_every_recorded_metadata_reply_parses_into_records():
    paths = recorded_metadata_paths()
    # data.json; geography, groups, variables of six products; five groups' own documents
    assert len(paths) == 24
    assert sorted(p for p in paths if _group_of(p)) == ["/data/2020/dec/dhc/groups/H9.json",
                                                        "/data/2020/dec/dhc/groups/P1.json",
                                                        "/data/2022/acs/acs5/groups/B01001.json",
                                                        "/data/2023/acs/acs5/groups/B01001.json",
                                                        "/data/2023/acs/acs5/groups/B19013.json"]
    for path in paths:
        records = _parse(path, recorded_document(path))
        assert isinstance(records, tuple)
        if path != "/data.json":
            assert all(getattr(r, "product") == _product_of(path) for r in records)


def test_the_recorded_product_list_gives_the_six_products_with_their_titles_and_kinds():
    products = parse_catalog(recorded_document("/data.json"))
    # by dataset, then vintage
    assert [r.ref for r in products] == [PUMS_2022, ACS5_2022, ACS5_2023, CPS_MAR_2023, CPS_MAR_2024, DHC_2020]
    by = {r.ref: r for r in products}
    assert by[ACS5_2023].title == "ACS 5-Year Detailed Tables"
    assert by[ACS5_2023].display == "ACS 5-Year Detailed Tables (2023/acs/acs5)"
    assert by[ACS5_2023].kind == "aggregate" and by[ACS5_2023].url == "https://api.census.gov/data/2023/acs/acs5"
    assert by[PUMS_2022].kind == "microdata"
    assert by[PUMS_2022].display == ("2022 American Community Survey: 1-Year Estimates - Public Use Microdata Sample "
                                     "(2022/acs/acs1/pums)")
    assert by[DHC_2020].title == "Decennial Census: Demographic and Housing Characteristics"
    assert by[DHC_2020].description.startswith("This product will include topics such as age, sex, race")
    assert by[DHC_2020].kind == "aggregate"
    assert by[ACS5_2022].title == "American Community Survey: 5-Year Estimates: Detailed Tables 5-Year"
    assert by[ACS5_2022].kind == "aggregate"
    assert by[ACS5_2022].description.startswith("The American Community Survey (ACS) is an ongoing survey")
    for cps, year in ((CPS_MAR_2023, 2023), (CPS_MAR_2024, 2024)):
        assert by[cps].title == "Current Population Survey: Basic Monthly"
        assert by[cps].display == f"Current Population Survey: Basic Monthly ({year}/cps/basic/mar)"
        assert by[cps].kind == "microdata" and by[cps].url == f"https://api.census.gov/data/{year}/cps/basic/mar"
        assert by[cps].description.startswith("To provide estimates of employment, unemployment, and other "
                                              "characteristics of the general")


def test_a_title_ends_in_the_products_path_whatever_scheme_its_access_url_uses():
    body = copy.deepcopy(recorded_document("/data.json"))
    for entry in body["dataset"]:
        for dist in entry["distribution"]:
            dist["accessURL"] = dist["accessURL"].replace("https://", "http://")
    by = {r.ref: r for r in parse_catalog(body)}
    assert by[ACS5_2023].display.endswith("(2023/acs/acs5)") and by[ACS5_2023].url.startswith("https://")
    del body["dataset"][0]["distribution"]
    assert DHC_2020 in {r.ref for r in parse_catalog(body)}


def _entry_of(body, product):
    """The product list's entry for ``product``, found by its dataset and
    vintage, wherever the service put it."""
    (entry,) = [e for e in body["dataset"]
                if "/".join(e.get("c_dataset", ())) == product.dataset and e.get("c_vintage") == product.vintage]
    return entry


def test_entries_without_a_vintage_or_a_flag_are_not_listed():
    body = copy.deepcopy(recorded_document("/data.json"))
    acs5_2023 = _entry_of(body, ACS5_2023)
    series = copy.deepcopy(acs5_2023)
    del series["c_vintage"]  # a time series: no vintage
    series["c_dataset"] = ["timeseries", "eits"]
    neither = copy.deepcopy(acs5_2023)
    neither["c_dataset"], neither["c_vintage"] = ["pdb", "tract"], 2023
    neither.pop("c_isAggregate")
    body["dataset"] += [series, neither]
    assert len(parse_catalog(body)) == 6
    text_flags = copy.deepcopy(acs5_2023)
    text_flags["c_dataset"], text_flags["c_isAggregate"], text_flags["c_vintage"] = ["x"], "true", "2023"
    body["dataset"].append(text_flags)
    assert ProductRef(dataset="x", vintage=2023) in {r.ref for r in parse_catalog(body)}


def test_the_recorded_levels_keep_their_parents_and_wildcards_and_two_levels_may_share_a_name():
    levels = parse_levels(ACS5_2023, recorded_document(path_of(ACS5_2023, "geography.json")))
    by = {(r.level.name, r.level.sumlev): r for r in levels}
    tract = by[("tract", "140")]
    assert tract.level.requires == ("state", "county") and tract.wildcard == ("county",)
    assert tract.optional_with_wildcard_for == "county" and tract.reference_date == "2023-01-01"
    group = by[("block group", "150")]
    assert group.level.requires == ("state", "county", "tract") and group.wildcard == ("county", "tract")
    assert by[("state", "040")].level.requires == () and by[("state", "040")].wildcard == ()
    assert [r.level.name for r in levels[:4]] == ["us", "region", "division", "state"]  # the document's order
    dhc = parse_levels(DHC_2020, recorded_document(path_of(DHC_2020, "geography.json")))
    urban = [r.level for r in dhc if r.level.name == "urban/rural"]
    assert urban == [
        LevelRef(name="urban/rural", sumlev="085",
                 requires=("state", "county", "county subdivision", "place/remainder (or part)", "tract (or part)")),
        LevelRef(name="urban/rural", sumlev="090",
                 requires=("state", "county", "county subdivision", "place/remainder (or part)", "tract (or part)",
                           "block group (or part)")),
    ]
    assert len(dhc) == 164 and len({r.level for r in dhc}) == 164
    pums = parse_levels(PUMS_2022, recorded_document(path_of(PUMS_2022, "geography.json")))
    assert [(r.level.name, r.level.requires) for r in pums][-1] == ("public use microdata area", ("state",))


def test_a_summary_level_written_as_two_codes_is_read_as_none_and_the_product_keeps_its_levels():
    # The real entry of old cbp, ewks and nonemp products, when measured.
    cbp = ProductRef(dataset="cbp", vintage=2011)
    body = {"fips": [{"name": "us", "geoLevelId": "1", "geoLevelDisplay": "010", "limit": "1"},
                     {"name": "metropolitan statistical area/micropolitan statistical area", "geoLevelId": "08",
                      "geoLevelDisplay": "08,09", "limit": "939"},
                     {"name": "combined statistical area", "geoLevelDisplay": "(008,009)"},
                     {"name": "county", "geoLevelDisplay": 50, "requires": ["state"]},
                     {"name": "zone", "geoLevelDisplay": "E60"}]}
    levels = parse_levels(cbp, body)
    assert [r.level.sumlev for r in levels] == ["010", None, None, None, "E60"]
    assert levels[1].level == LevelRef(name="metropolitan statistical area/micropolitan statistical area")


def test_a_wildcard_written_false_is_no_wildcard_and_a_level_without_a_summary_level_is_kept():
    levels = parse_levels(ACS5_2023, {"fips": [{"name": "us", "geoLevelDisplay": "010", "wildcard": False},
                                               {"name": "zone", "requires": ["state"]}]})
    assert levels[0].wildcard == () and levels[1].level == LevelRef(name="zone", sumlev=None, requires=("state",))
    # The service's own answer for a product without levels: a default entry and no fips.
    assert parse_levels(ACS5_2023, {"default": [{"isDefault": "true"}]}) == ()
    assert parse_levels(ACS5_2023, {"fips": []}) == ()


def test_the_recorded_groups_and_their_universes():
    groups = parse_groups(ACS5_2023, recorded_document(path_of(ACS5_2023, "groups.json")))
    assert [(g.name, g.universe) for g in groups] == [("B01001", "Total population"), ("B19013", "Households")]
    assert groups[0].description == "Sex by Age"
    assert parse_groups(PUMS_2022, recorded_document(path_of(PUMS_2022, "groups.json"))) == ()


def test_the_recorded_variables_keep_label_concept_type_groups_and_attributes():
    variables = {v.name: v for v in parse_variables(ACS5_2023, recorded_document(path_of(ACS5_2023, "variables.json")))}
    total = variables["B01001_001E"]
    assert total.label == "Estimate!!Total:" and total.concept == "Sex by Age" and total.declared_type == "int"
    assert total.groups == ("B01001",) and total.attributes == ("B01001_001EA", "B01001_001M", "B01001_001MA")
    assert total.attribute_of is None and not total.predicate_only
    assert sum(1 for v in variables.values() if "B01001" in v.groups) == 50  # 49 estimates and GEO_ID
    geo = variables["GEO_ID"]
    assert geo.declared_type == "string" and len(geo.groups) > 100 and "B01001" in geo.groups and geo.attributes == ("NAME",)
    assert {n for n, v in variables.items() if v.predicate_only} == {"for", "in", "ucgid"}
    assert variables["for"].declared_type is None  # fips-for is not a value type
    assert list(variables) == sorted(variables)


def test_the_recorded_microdata_variables_keep_value_labels_ranges_and_weights():
    variables = {v.name: v for v in parse_variables(PUMS_2022, recorded_document(path_of(PUMS_2022, "variables.json")))}
    assert variables["SEX"].declared_type == "int" and dict(variables["SEX"].value_labels) == {"1": "Male", "2": "Female"}
    assert variables["SEX"].suggested_weight == "PWGTP"
    assert variables["ST"].declared_type is None and variables["ST"].labels["10"] == "Delaware/DE"
    assert variables["PUMA"].declared_type is None
    assert variables["AGEP"].value_range == ("1", "99") and variables["AGEP"].labels["00"] == "Under 1 year"
    assert variables["PWGTP"].is_weight and variables["PWGTP"].value_range == ("1", "9999")


def test_the_recorded_group_documents_list_every_column_typed_and_link_no_attributes():
    # A real group document's entry has concept, group, label, limit,
    # predicateOnly, predicateType and universe: no attributes member.
    for path, group, count in (("/data/2023/acs/acs5/groups/B01001.json", "B01001", 198),
                               ("/data/2020/dec/dhc/groups/P1.json", "P1", 4)):
        body = recorded_document(path)
        assert len(body["variables"]) == count
        assert all("attributes" not in entry for entry in body["variables"].values())
        schema = parse_group_schema(_product_of(path), group, body)
        assert len(schema.members) == count and all(m.attributes == () and m.attribute_of is None for m in schema.members)
        assert all(m.declared_type in ("int", "string") for m in schema.members)
        assert {m.name for m in schema.members} >= {"NAME", "GEO_ID"}
    by = {m.name: m for m in parse_group_schema(ACS5_2023, "B01001",
                                                recorded_document("/data/2023/acs/acs5/groups/B01001.json")).members}
    assert [by[n].declared_type for n in ("B01001_001E", "B01001_001EA", "B01001_001M", "B01001_001MA")] == [
        "int", "string", "int", "string"]
    by = {m.name: m for m in parse_group_schema(DHC_2020, "P1", recorded_document("/data/2020/dec/dhc/groups/P1.json")).members}
    assert (by["P1_001N"].declared_type, by["P1_001NA"].declared_type) == ("int", "string")


def test_a_long_type_is_an_integer_and_the_predicate_types_are_no_value_type():
    # Two entries as the service wrote them: STATE of the 1992 SIPP topical
    # module (wave 2) and GTCO of the 2024 CPS ASEC, each typed "long".
    body = {"variables": {
        "STATE": {"label": "FIPS State Code", "predicateType": "long", "group": "N/A", "limit": 0,
                  "values": {"range": [{"min": "1", "max": "63", "description": "Continuous values of STATE"}]}},
        "GTCO": {"label": "FIPS County Code.  Read the full description prior to using this field.",
                 "predicateType": "long", "group": "N/A", "limit": 0,
                 "values": {"item": {"000": "Not Identified"},
                            "range": [{"min": "1", "max": "810", "description": "Specific County Code"}]}},
        "for": {"label": "Census API FIPS 'for' clause", "predicateType": "fips-for", "group": "N/A", "limit": 0,
                "predicateOnly": True},
        "ucgid": {"label": "Uniform Census Geography Identifier clause", "predicateType": "ucgid", "group": "N/A",
                  "limit": 0, "predicateOnly": True},
        "OTHER": {"label": "a type the library does not know", "predicateType": "decimal", "group": "N/A"},
    }}
    by = {v.name: v for v in parse_variables(PUMS_2022, body)}
    assert by["STATE"].declared_type == "int" and by["STATE"].value_range == ("1", "63")
    assert by["GTCO"].declared_type == "int" and by["GTCO"].labels["000"] == "Not Identified"
    assert by["for"].declared_type is None and by["ucgid"].declared_type is None and by["OTHER"].declared_type is None
    member = parse_group_schema(PUMS_2022, "G1", {"variables": {"STATE": body["variables"]["STATE"]}}).members[0]
    assert member.declared_type == "int"


def test_an_attribute_column_listed_in_the_full_list_names_the_variable_it_belongs_to():
    body = {"variables": {"GEO_ID": {"label": "Geography", "attributes": "NAME", "group": "N/A"},
                          "NAME": {"label": "Geographic Area Name", "group": "N/A"},
                          "B1_001E": {"label": "Total", "attributes": "B1_001M", "group": "B1"},
                          "B1_001M": {"label": "Margin", "group": "B1"}}}
    by = {v.name: v for v in parse_variables(ACS5_2023, body)}
    assert by["NAME"].attribute_of == "GEO_ID" and by["B1_001M"].attribute_of == "B1_001E"
    assert by["B1_001E"].attribute_of is None


def test_a_groups_own_document_is_its_schema_with_types_and_no_attribute_links():
    body = {"variables": {"B1_001E": {"label": "Total", "predicateType": "int", "group": "B1", "predicateOnly": True,
                                      "attributes": "B1_001M"},
                          "NAME": {"label": "Name", "predicateType": "string", "group": "N/A"}}}
    schema = parse_group_schema(ACS5_2023, "B1", body)
    assert isinstance(schema, GroupSchema) and schema.names == ("B1_001E", "NAME")
    assert schema.members[0].declared_type == "int" and schema.members[0].groups == ("B1",)
    assert not schema.members[0].predicate_only and schema.members[0].attributes == ()


# --------------------------------------------------------------------------
# A document without the expected shape
# --------------------------------------------------------------------------

BAD = [
    ("/data.json", []),
    ("/data.json", {"dataset": {}}),
    ("/data.json", {"dataset": [1]}),
    ("/data.json", {"dataset": [{"c_vintage": 2023, "c_isAggregate": True, "c_dataset": ["a"]}]}),  # no title
    ("/data.json", {"dataset": [{"c_vintage": "soon", "c_isAggregate": True, "c_dataset": ["a"], "title": "t"}]}),
    ("/data.json", {"dataset": [{"c_vintage": 2023, "c_isAggregate": 1, "c_dataset": ["a"], "title": "t"}]}),
    ("/data.json", {"dataset": [{"c_vintage": 2023, "c_isAggregate": True, "c_dataset": ["A B"], "title": "t"}]}),
    ("/data.json", {"dataset": [{"c_vintage": 2023, "c_isAggregate": True, "c_dataset": ["a"], "title": "t"}] * 2}),
    ("/data.json", {"dataset": [{"c_vintage": 2023, "c_isAggregate": True, "c_dataset": ["a"], "title": "t",
                                 "description": 5}]}),
    ("geography", []),
    ("geography", {"fips": {}}),
    ("geography", {"fips": [{"geoLevelDisplay": "040"}]}),
    ("geography", {"fips": [{"name": "county", "requires": "state"}]}),
    ("geography", {"fips": [{"name": "county", "requires": ["state"], "wildcard": ["tract"]}]}),
    ("geography", {"fips": [{"name": "state", "geoLevelDisplay": "040"}] * 2}),
    ("geography", {"fips": [{"name": "x"}] * (MAX_LEVELS + 1)}),
    # Only a default entry without fips says "no levels"; nothing else does.
    ("geography", {}),
    ("geography", {"fips": None}),
    ("geography", {"fips": None, "default": [{"isDefault": "true"}]}),
    ("geography", {"groups": []}),
    ("geography", {"variables": {}}),
    ("geography", {"message": "The service is down for maintenance."}),
    ("groups", []),
    ("groups", {}),
    ("groups", {"groups": [{"name": "B 1", "description": "x"}]}),
    ("groups", {"groups": [{"name": "B1"}]}),
    ("groups", {"groups": [{"name": "B1", "description": "x"}, {"name": "B1", "description": "y"}]}),
    ("variables", []),
    ("variables", {"variables": []}),
    ("variables", {"variables": {"A": {"label": "a", "values": []}}}),
    ("variables", {"variables": {"A": {"label": "a", "values": {"item": []}}}}),
    ("variables", {"variables": {"A": {"label": "a", "values": {"range": {}}}}}),
    ("variables", {"variables": {"A": {"group": "N/A"}}}),
    ("variables", {"variables": {"A": {"label": 1}}}),
    ("variables", {"variables": {"A": {"label": "a", "group": 3}}}),
    ("variables", {"variables": {"A": {"label": "a", "values": {"item": {"1": 2}}}}}),
    ("variables", {"variables": {"A": {"label": "a", "values": {"range": [{"min": "1"}]}}}}),
    ("variables", {"variables": {"A": {"label": "a", "is-weight": "yes"}}}),
    ("variables", {"variables": {"": {"label": "a"}}}),
]


@pytest.mark.parametrize("where, body", BAD, ids=[f"{w}-{i}" for i, (w, _) in enumerate(BAD)])
def test_a_document_without_the_expected_shape_is_the_metadata_error_with_a_reason(where, body):
    parse = {"/data.json": parse_catalog, "geography": lambda d: parse_levels(ACS5_2023, d),
             "groups": lambda d: parse_groups(ACS5_2023, d), "variables": lambda d: parse_variables(ACS5_2023, d)}[where]
    with pytest.raises(MetadataUnavailableError) as caught:
        parse(body)
    issue = caught.value.issues[0]
    assert issue.code == "metadata.unavailable" and "not in the expected form" in issue.message
    assert not caught.value.retryable  # the same document comes back on the next send
    assert issue.message.endswith(".") and ".." not in issue.message and issue.message.count("The ") == 1


def test_a_groups_document_whose_members_break_the_rules_is_refused():
    with pytest.raises(MetadataUnavailableError):
        parse_group_schema(ACS5_2023, "B1", {"variables": {"A": {"label": "a", "group": "B1", "is-weight": 1}}})
    with pytest.raises(MetadataUnavailableError):
        parse_group_schema(ACS5_2023, "B1", [])
    # A group the product lists is named by its variables (every one of the
    # measured products' groups is): a document of it without members is
    # not in the expected form, never "no such group".
    with pytest.raises(MetadataUnavailableError) as caught:
        parse_group_schema(ACS5_2023, "B1", {"variables": {}})
    assert "not in the expected form" in caught.value.issues[0].message and not caught.value.retryable


def test_unknown_extra_fields_are_ignored():
    body = {"fips": [{"name": "state", "geoLevelDisplay": "040", "somethingNew": {"deep": [1, 2]}}], "more": 1}
    assert parse_levels(ACS5_2023, body)[0].level == LevelRef(name="state", sumlev="040")


# --------------------------------------------------------------------------
# Random mutations of the recorded documents (seeded, bounded)
# --------------------------------------------------------------------------


def _places(value, path=()):
    """Every place in a JSON value: ``(path, value)``."""
    yield path, value
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _places(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _places(v, path + (i,))


def _at(value, path):
    for p in path:
        value = value[p]
    return value


WRONG = [None, 7, 2.5, True, "text", [], {}, ["x"], {"a": 1}]


def _mutate(body, rng):
    """One random change: drop a field, give a value the wrong type, cut a
    list short, or repeat an entry of a list."""
    body = copy.deepcopy(body)
    places = [p for p, _ in _places(body) if p]
    if not places:  # an earlier change left nothing inside
        return body
    path = rng.choice(places)
    parent, last = _at(body, path[:-1]), path[-1]
    kind = rng.choice(("drop", "type", "truncate", "duplicate"))
    if kind == "drop":
        if isinstance(parent, dict):
            del parent[last]
        else:
            parent.pop(last)
    elif kind == "type":
        parent[last] = copy.deepcopy(rng.choice(WRONG))
    else:
        lists = [p for p, v in _places(body) if isinstance(v, list) and v]
        if not lists:
            return body
        target = _at(body, rng.choice(lists))
        if kind == "truncate":
            del target[rng.randrange(len(target)):]
        else:
            target.append(copy.deepcopy(rng.choice(target)))
    return body


@pytest.mark.parametrize("seed", range(8))
def test_random_mutations_of_recorded_documents_parse_or_raise_the_metadata_error_and_nothing_else(seed):
    rng = random.Random(20261221 + seed)
    paths = recorded_metadata_paths()
    outcomes = {"parsed": 0, "refused": 0}
    for _ in range(60):
        path = rng.choice(paths)
        body = recorded_document(path)
        for _ in range(rng.randint(1, 3)):
            body = _mutate(body, rng)
        try:
            records = _parse(path, body)
        except MetadataUnavailableError as exc:
            assert exc.issues[0].code == "metadata.unavailable"
            outcomes["refused"] += 1
            continue
        assert isinstance(records, tuple)
        for r in records:  # a parsed record is a whole, valid record
            assert dataclasses.is_dataclass(r)
            json.dumps(r.to_dict())
        outcomes["parsed"] += 1
    assert outcomes["parsed"] and outcomes["refused"], outcomes


def _records_of_every_product(cat):
    out = {}
    for product in RECORDED_PRODUCTS:
        out[product] = (cat.levels(product), cat.groups(product), cat.variables(product))
    return out


@pytest.mark.parametrize("seed", range(3))
def test_a_mutated_document_of_one_product_changes_no_record_of_another(seed):
    rng = random.Random(7 + seed)
    clean, _, _ = catalog(serve_recorded(MetadataService()), retries=0)
    expected = _records_of_every_product(clean)
    for _ in range(12):
        victim = rng.choice(RECORDED_PRODUCTS)
        endpoint = rng.choice(("geography.json", "groups.json", "variables.json"))
        body = recorded_document(path_of(victim, endpoint))
        for _ in range(rng.randint(1, 3)):
            body = _mutate(body, rng)
        service = serve_recorded(MetadataService())
        service.serve(path_of(victim, endpoint), document(body))
        cat, _, _ = catalog(service, retries=0)
        # The victim first, then everyone else, concurrently and in turn.
        try:
            cat.levels(victim), cat.groups(victim), cat.variables(victim)
        except MetadataUnavailableError:
            pass
        for product in RECORDED_PRODUCTS:
            if product == victim:
                continue
            got = (cat.levels(product), cat.groups(product), cat.variables(product))
            assert got == expected[product]
            assert all(r.product == product for part in got for r in part)


# --------------------------------------------------------------------------
# Records are keyed by product
# --------------------------------------------------------------------------


def test_a_failing_document_of_one_product_leaves_the_other_products_records_intact():
    clean, _, _ = catalog(serve_recorded(MetadataService()))
    expected = {p: clean.variables(p) for p in (ACS5_2022, ACS5_2023)}
    service = serve_recorded(MetadataService())
    service.serve(path_of(ACS5_2022, "variables.json"), document({"variables": ["not", "a", "table"]}))
    cat, _, _ = catalog(service, retries=1)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.variables(ACS5_2022)
    assert not caught.value.retryable and caught.value.issues[0].product == ACS5_2022
    got = cat.variables(ACS5_2023)
    assert got == expected[ACS5_2023] and all(v.product == ACS5_2023 for v in got)
    labels = {v.name: v.label for v in got}
    assert labels["B01001_001E"] == "Estimate!!Total:"


def test_two_products_whose_documents_are_swapped_each_keep_their_own_identity():
    a = recorded_document(path_of(ACS5_2022, "groups.json"))
    b = recorded_document(path_of(ACS5_2023, "groups.json"))
    service = serve_recorded(MetadataService())
    service.serve(path_of(ACS5_2022, "groups.json"), document(b))
    service.serve(path_of(ACS5_2023, "groups.json"), document(a))
    cat, _, _ = catalog(service)
    groups_2022, groups_2023 = cat.groups(ACS5_2022), cat.groups(ACS5_2023)
    # Each record carries the product it was asked for, whatever the document said.
    assert all(g.product == ACS5_2022 for g in groups_2022) and all(g.product == ACS5_2023 for g in groups_2023)
    assert "2023 Inflation" in groups_2022[1].description and "2022 Inflation" in groups_2023[1].description
    # And the listing of both is product by product, never interleaved by position.
    listing = cat.search("groups", products=[ACS5_2023, ACS5_2022])
    assert [g.product for g in listing] == [ACS5_2023, ACS5_2023, ACS5_2022, ACS5_2022]


def test_a_variable_list_is_read_for_the_product_asked_even_when_another_fails_at_the_same_time():
    from .catalog_support import Caller

    service = serve_recorded(MetadataService())
    service.serve(path_of(ACS5_2022, "variables.json"), document([["a"]]))
    cat, _, _ = catalog(service, retries=2)
    cat.products()
    callers = [Caller(cat.variables, p) for p in (ACS5_2022, ACS5_2023, ACS5_2022, ACS5_2023)]
    for c in callers:
        c.start()
    results = [c.outcome() for c in callers]
    for c, (value, error) in zip(callers, results):
        if c.args[0] == ACS5_2022:
            assert isinstance(error, MetadataUnavailableError)
        else:
            assert error is None and {v.product for v in value} == {ACS5_2023} and len(value) == 54
