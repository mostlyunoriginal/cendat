"""The engine's metadata read from the real catalog: :class:`CatalogMetadata`.

Every test reads a :class:`~cendat.engine.catalog.MetadataCatalog` over the
fake services, answering with the recorded documents of the real service
where a test needs real metadata (``tests/unit/fixtures/recorded``) and
with a few small documents of the real service copied here as they were
served (each says where it comes from)."""

import pytest

from cendat.contracts import (
    Clause,
    Group,
    LevelRef,
    MetadataUnavailableError,
    OperationCancelled,
    Options,
    ProductRef,
    Query,
    QueryError,
    SelectionError,
    Target,
    Variables,
)
from cendat.contracts.query import planned_columns
from cendat.engine.catalog_source import CatalogMetadata
from cendat.engine.credential import CancelToken
from cendat.engine.metadata import MetadataSource, QueryFacts
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService, document, not_found, status
from cendat.testing.world import ACS5_2023, LARGE_2022, LISTED, MICRO

from .catalog_support import DHC_2020, PUMS_2022, WAIT, Caller, catalog, path_of, serve_recorded, until, waiters

NATION = (Clause(where=()),)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
STATE = LevelRef(name="state", sumlev="040")
PUMS_STATE = LevelRef(name="state", sumlev="040")
UNKNOWN = ProductRef(dataset="no/such", vintage=2023)

#: The geography of ``pdb/tract`` 2015 as the service wrote it: its one
#: level names two parents, and no level of either name exists, so neither
#: can be listed (the summary level is written under another key).
PDB_TRACT_GEOGRAPHY = {"fips": [{"name": "tract", "geoLevelId": "140", "requires": ["state", "county"]}]}
PDB_TRACT = LevelRef(name="tract", requires=("state", "county"))

#: The documents of ``pep/housing`` 2015 as the service wrote them: no
#: NAME, no GEO_ID (its places are named in GEONAME), and no groups.
PEP_HOUSING_GEOGRAPHY = {"fips": [
    {"name": "us", "geoLevelId": "010"},
    {"name": "state", "geoLevelId": "040"},
    {"name": "county", "geoLevelId": "050", "requires": ["state"], "wildcard": ["state"], "optionalWithWCFor": "state"},
]}
PEP_HOUSING_VARIABLES = {"variables": {
    "for": {"label": "Census API FIPS 'for' clause", "concept": "Census API Geography Specification",
            "predicateType": "fips-for", "group": "N/A", "limit": 0, "predicateOnly": True},
    "in": {"label": "Census API FIPS 'in' clause", "concept": "Census API Geography Specification",
           "predicateType": "fips-in", "group": "N/A", "limit": 0, "predicateOnly": True},
    "LASTUPDATE": {"label": "Last Update", "concept": "Estimate Measures", "predicateType": "string", "group": "N/A",
                   "limit": 0},
    "NATION": {"label": "Nation", "concept": "Estimate Measures", "predicateType": "int", "group": "N/A", "limit": 0},
    "SUMLEV": {"label": "Summary level", "concept": "Estimate Variables", "group": "N/A", "limit": 0},
    "HUEST": {"label": "Housing Unit Estimate", "concept": "Estimate Variables", "predicateType": "int", "group": "N/A",
              "limit": 0},
    "STATE": {"label": "State FIPS Code", "concept": "Selectable Geographies", "group": "N/A", "limit": 0},
    "GEONAME": {"label": "Geography Name", "concept": "Estimate Measures", "group": "N/A", "limit": 0},
    "DATE_": {"label": "Estimate Date", "concept": "Estimate Variables", "required": "true", "predicateType": "int",
              "group": "N/A", "limit": 0},
    "DIVISION": {"label": "Division code", "concept": "Estimate Variables", "group": "N/A", "limit": 0},
    "REGION": {"label": "Region code", "concept": "Estimate Variables", "group": "N/A", "limit": 0},
    "COUNTY": {"label": "County FIPS code", "concept": "Selectable Geographies", "group": "N/A", "limit": 0},
}}
PEP_COUNTY = LevelRef(name="county", requires=("state",))

#: A group document written for these tests in the service's form: the
#: estimate and its three attribute columns, each typed, and neither NAME
#: nor GEO_ID (the real documents are recorded; this one serves the fake
#: world's product where a group without identifiers is needed).
B01001_DOCUMENT = {"variables": {
    "B01001_001E": {"label": "Estimate!!Total:", "concept": "Sex by Age", "predicateType": "int", "group": "B01001"},
    "B01001_001EA": {"label": "Annotation of Estimate!!Total:", "concept": "Sex by Age", "predicateType": "string",
                     "group": "B01001"},
    "B01001_001M": {"label": "Margin of Error!!Total:", "concept": "Sex by Age", "predicateType": "int",
                    "group": "B01001"},
    "B01001_001MA": {"label": "Annotation of Margin of Error!!Total:", "concept": "Sex by Age",
                     "predicateType": "string", "group": "B01001"},
}}
B01001_PATH = path_of(ACS5_2023, "groups/B01001.json")


def recorded():
    """A source over a catalog that answers with the recorded documents."""
    cat, service, transport = catalog(serve_recorded(MetadataService()))
    return CatalogMetadata(cat), cat, service


def fake():
    """A source over a catalog of the fake services' world."""
    cat, service, transport = catalog()
    return CatalogMetadata(cat), cat, service


def query(*targets, **options):
    return Query(targets=targets, scope=NATION, options=Options(**options))


def variables(product, level, *names):
    return Target(product=product, level=level, measures=Variables(names=names))


def group(product, level, name):
    return Target(product=product, level=level, measures=Group(name=name))


def refusal(source, q):
    with pytest.raises(SelectionError) as caught:
        source.facts(q)
    return caught.value


def issues_of(error):
    return [(i.code, i.path, i.field, i.value) for i in error.issues]


def serve_pep_housing(service, product=LARGE_2022):
    service.serve(path_of(product, "geography.json"), document(PEP_HOUSING_GEOGRAPHY))
    service.serve(path_of(product, "variables.json"), document(PEP_HOUSING_VARIABLES))
    service.serve(path_of(product, "groups.json"), document({"groups": []}))


# --------------------------------------------------------------------------
# The source itself
# --------------------------------------------------------------------------


def test_the_source_is_the_engines_metadata_source_with_the_constructors_values():
    source, cat, _ = fake()
    members = [n for n in vars(MetadataSource) if not n.startswith("_")]
    assert sorted(members) == ["capability_version", "facts", "products", "requires_key"]
    assert all(hasattr(source, n) for n in members)
    assert source.requires_key is True and source.capability_version == 1
    assert source.catalog is cat
    other = CatalogMetadata(cat, requires_key=False, capability_version=3)
    assert other.requires_key is False and other.capability_version == 3
    assert source.products == cat.products() and {r.ref for r in source.products} >= {ACS5_2023, MICRO}
    for bad in [lambda: CatalogMetadata(object()), lambda: CatalogMetadata(cat, requires_key=1),
                lambda: CatalogMetadata(cat, capability_version=True), lambda: CatalogMetadata(cat, capability_version=-1)]:
        with pytest.raises(TypeError):
            bad()
    with pytest.raises(TypeError):
        source.facts("not a query")
    assert "CatalogMetadata" in repr(source)


# --------------------------------------------------------------------------
# Columns
# --------------------------------------------------------------------------


def test_a_target_of_variables_gets_its_columns_in_the_planned_order_with_the_variable_lists_metadata():
    source, cat, service = recorded()
    service.serve(B01001_PATH, not_found())
    q = query(variables(ACS5_2023, COUNTY, "B01001_002E", "B01001_001E"), names=True, geoids=True, attributes=True)
    facts = source.facts(q)
    columns = facts.targets[0].columns
    attributes = ("B01001_002EA", "B01001_002M", "B01001_002MA", "B01001_001EA", "B01001_001M", "B01001_001MA")
    assert [(c.name, c.added_for) for c in columns] == list(planned_columns(q, 0, attributes=attributes))
    assert [c.index for c in columns] == list(range(len(columns)))
    by = {c.name: c for c in columns}
    first = by["B01001_001E"]
    assert (first.role, first.label, first.concept, first.group, first.declared_type, first.effective_type,
            first.attribute_of) == ("measure", "Estimate!!Total:", "Sex by Age", "B01001", "int", "int", None)
    for name in ("B01001_001EA", "B01001_001M", "B01001_001MA"):
        assert by[name].attribute_of == "B01001_001E" and by[name].role == "measure"
        # No document declares them (the group's document is not there):
        # nothing is typed by its name.
        assert by[name].declared_type is None and by[name].label is None and by[name].effective_type == "string"
    for name in ("B01001_002EA", "B01001_002M", "B01001_002MA"):
        assert by[name].attribute_of == "B01001_002E"
    assert (by["NAME"].role, by["GEO_ID"].role, by["state"].role, by["county"].role) == ("name", "geoid", "geography",
                                                                                          "geography")
    assert by["GEO_ID"].label == "Geography" and by["GEO_ID"].declared_type == "string"
    assert by["GEO_ID"].group is None  # it belongs to every group of the product
    assert all(c.effective_type == "string" for c in columns if c.role != "measure")
    assert all(c.added_for is None for c in columns)


def test_attribute_columns_take_their_types_from_the_real_group_document_read_once():
    # The recorded group document of B01001, as the service serves it: the
    # attribute columns are entries of their own, each typed.
    source, cat, service = recorded()
    q = query(variables(ACS5_2023, COUNTY, "B01001_001E", "B01001_002E"), attributes=True)
    by = {c.name: c for c in source.facts(q).targets[0].columns}
    expected = {
        "B01001_001EA": ("string", "Annotation of Estimate!!Total:", "B01001_001E"),
        "B01001_001M": ("int", "Margin of Error!!Total:", "B01001_001E"),
        "B01001_001MA": ("string", "Annotation of Margin of Error!!Total:", "B01001_001E"),
        "B01001_002M": ("int", "Margin of Error!!Total:!!Male:", "B01001_002E"),
    }
    for name, (declared, label, estimate) in expected.items():
        assert (by[name].declared_type, by[name].label, by[name].attribute_of) == (declared, label, estimate), name
        assert by[name].concept == "Sex by Age" and by[name].group == "B01001" and by[name].role == "measure"
    assert by["B01001_001M"].effective_type == "int" and by["B01001_001EA"].effective_type == "string"
    schema = {m.name: m for m in cat.group_schema(ACS5_2023, "B01001").members}
    for name in ("B01001_001EA", "B01001_001M", "B01001_001MA", "B01001_002EA", "B01001_002M", "B01001_002MA"):
        assert by[name].declared_type == schema[name].declared_type is not None, name
    # One document for the one group both estimates belong to (the same
    # the catalog reads to learn which identifiers the product offers).
    assert service.count(B01001_PATH) == 1
    # Without the option, no attribute column.
    source2, _, service2 = recorded()
    plain = source2.facts(query(variables(ACS5_2023, COUNTY, "B01001_001E")))
    assert [c.name for c in plain.targets[0].columns] == ["B01001_001E", "state", "county"]


def test_an_attribute_column_asked_for_by_name_is_a_column_of_the_product():
    source, cat, service = recorded()
    facts = source.facts(query(variables(ACS5_2023, COUNTY, "B01001_001M", "B01001_001E")))
    by = {c.name: c for c in facts.targets[0].columns}
    assert by["B01001_001M"].attribute_of == "B01001_001E" and by["B01001_001M"].declared_type == "int"
    assert by["B01001_001E"].attribute_of is None
    # Asked for alone, an attribute column names the estimate that lists it.
    alone = source.facts(query(variables(ACS5_2023, COUNTY, "B01001_001MA"))).targets[0].columns[0]
    assert (alone.attribute_of, alone.declared_type, alone.label) == ("B01001_001E", "string",
                                                                      "Annotation of Margin of Error!!Total:")


def test_a_group_target_on_the_real_document_has_every_member_typed_and_no_attribute_links():
    source, cat, service = recorded()
    q = query(group(ACS5_2023, COUNTY, "B01001"), names=True, geoids=True)
    columns = source.facts(q).targets[0].columns
    schema = cat.group_schema(ACS5_2023, "B01001")
    assert len(schema.members) == 198
    assert [(c.name, c.added_for) for c in columns] == list(planned_columns(q, 0, members=schema.names))
    assert [c.name for c in columns][:4] == ["B01001_001E", "B01001_001EA", "B01001_001M", "B01001_001MA"]
    assert [c.name for c in columns][-4:] == ["GEO_ID", "NAME", "state", "county"]
    by = {c.name: c for c in columns}
    members = {m.name: m for m in schema.members}
    for name, member in members.items():
        assert by[name].declared_type == member.declared_type is not None and by[name].label == member.label, name
    assert [by[n].declared_type for n in ("B01001_001E", "B01001_001EA", "B01001_001M", "B01001_001MA")] == [
        "int", "string", "int", "string"]
    assert (by["NAME"].role, by["NAME"].declared_type, by["NAME"].label) == ("name", "string", "Geographic Area Name")
    assert (by["GEO_ID"].role, by["GEO_ID"].declared_type, by["GEO_ID"].label) == ("geoid", "string", "Geography")
    assert all(c.role == "measure" for c in columns[:-4])
    # The group's own document does not say which column is an attribute of
    # which, and the product's variable list is not read to say so.
    assert all(c.attribute_of is None for c in columns)
    assert service.count(path_of(ACS5_2023, "variables.json")) == 0


def test_a_group_target_of_the_2020_decennial_product_on_its_real_document():
    source, cat, service = recorded()
    state = next(r.level for r in cat.levels(DHC_2020) if r.level.name == "state")
    q = query(group(DHC_2020, state, "P1"))
    columns = source.facts(q).targets[0].columns
    assert [(c.name, c.role, c.declared_type) for c in columns] == [
        ("GEO_ID", "geoid", "string"), ("NAME", "name", "string"), ("P1_001N", "measure", "int"),
        ("P1_001NA", "measure", "string"), ("state", "geography", None)]
    assert [(c.name, c.added_for) for c in columns] == list(
        planned_columns(q, 0, members=cat.group_schema(DHC_2020, "P1").names))
    assert columns[2].effective_type == "int" and columns[2].concept == "TOTAL POPULATION"
    assert all(c.attribute_of is None for c in columns)


def test_boundaries_add_a_geo_id_to_a_group_that_lacks_one_marked_as_fetched_for_them():
    source, cat, service = fake()
    service.serve(B01001_PATH, document(B01001_DOCUMENT))
    q = query(group(ACS5_2023, COUNTY, "B01001"), geometry=True)
    columns = source.facts(q).targets[0].columns
    assert [(c.name, c.added_for) for c in columns][-3:] == [("GEO_ID", "geometry"), ("state", None), ("county", None)]
    assert columns[-3].role == "geoid"
    # A group that has GEO_ID keeps it as its own member.
    service.serve(B01001_PATH, None)
    cat.refresh()
    columns = source.facts(q).targets[0].columns
    assert [c.added_for for c in columns if c.name == "GEO_ID"] == [None]


def test_a_variable_named_as_a_geography_level_is_that_levels_column():
    source, cat, _ = fake()
    q = query(variables(ACS5_2023, COUNTY, "state", "B01001_001E"))
    columns = source.facts(q).targets[0].columns
    assert [(c.name, c.role) for c in columns] == [("B01001_001E", "measure"), ("state", "geography"),
                                                   ("county", "geography")]


def test_microdata_has_no_identifiers_is_not_chunked_and_keeps_its_value_labels():
    source, cat, service = recorded()
    level = cat.level_record(PUMS_2022, PUMS_STATE).level
    facts = source.facts(query(variables(PUMS_2022, level, "AGEP", "SEX", "PWGTP")))
    target = facts.targets[0]
    assert target.identifiers == () and target.chunking is False
    by = {c.name: c for c in target.columns}
    sex = next(v for v in cat.variables(PUMS_2022) if v.name == "SEX")
    assert by["SEX"].value_labels == sex.value_labels and len(sex.value_labels) >= 2
    assert by["SEX"].declared_type == "int" and by["PWGTP"].value_labels == ()
    assert [c.name for c in target.columns] == ["AGEP", "SEX", "PWGTP", "state"]


def test_microdata_refuses_names_identifiers_and_boundaries_at_once():
    source, cat, _ = recorded()
    level = cat.level_record(PUMS_2022, PUMS_STATE).level
    error = refusal(source, query(variables(PUMS_2022, level, "AGEP"), names=True, geoids=True, geometry=True))
    assert issues_of(error) == [
        ("options.unsupported", ("options", "names"), "options", "names"),
        ("options.unsupported", ("options", "geoids"), "options", "geoids"),
        ("options.unsupported", ("options", "geometry"), "options", "geometry"),
    ]
    assert all(i.product == PUMS_2022 for i in error.issues)
    assert "acs/acs1/pums@2022 has no NAME column" in error.issues[0].message
    assert "has no GEO_ID column, so the identifiers option" in error.issues[1].message
    assert error.issues[2].message.startswith("Boundaries are joined to rows by GEO_ID, which acs/acs1/pums@2022")


def test_a_product_without_name_says_which_column_names_its_places():
    source, cat, service = fake()
    serve_pep_housing(service)
    facts = source.facts(query(variables(LARGE_2022, PEP_COUNTY, "HUEST", "GEONAME")))
    assert facts.targets[0].identifiers == ()
    assert facts.targets[0].level.wildcard == ("state",)
    by = {c.name: c for c in facts.targets[0].columns}
    assert by["HUEST"].declared_type == "int" and by["GEONAME"].declared_type is None
    error = refusal(source, query(variables(LARGE_2022, PEP_COUNTY, "HUEST"), names=True))
    (issue,) = error.issues
    assert issue.code == "options.unsupported" and issue.path == ("options", "names")
    assert issue.message.endswith("Its places are named in its GEONAME column: ask for GEONAME as a variable.")


def test_names_and_identifiers_options_are_not_refused_for_a_group_whose_columns_are_its_members():
    source, cat, service = fake()
    serve_pep_housing(service, ACS5_2023)
    service.serve(path_of(ACS5_2023, "groups.json"), None)  # the world's one group, B01001
    service.serve(B01001_PATH, document(B01001_DOCUMENT))  # neither NAME nor GEO_ID
    q = query(group(ACS5_2023, PEP_COUNTY, "B01001"), names=True, geoids=True)
    facts = source.facts(q)
    assert facts.targets[0].identifiers == ()
    assert [c.name for c in facts.targets[0].columns] == ["B01001_001E", "B01001_001EA", "B01001_001M", "B01001_001MA",
                                                          "state", "county"]
    error = refusal(source, query(group(ACS5_2023, PEP_COUNTY, "B01001"), geometry=True))
    assert issues_of(error) == [("options.unsupported", ("options", "geometry"), "options", "geometry")]


# --------------------------------------------------------------------------
# Level, identifiers, listings, chunking, layout, capability
# --------------------------------------------------------------------------


def test_the_level_is_the_catalogs_record_with_its_wildcards():
    source, cat, _ = recorded()
    tract = cat.level_record(ACS5_2023, TRACT)
    facts = source.facts(query(variables(ACS5_2023, TRACT, "B01001_001E")))
    assert facts.targets[0].level == tract and tract.wildcard == ("county",)


def test_identifiers_are_what_the_catalog_says_the_product_offers():
    source, cat, _ = recorded()
    facts = source.facts(query(variables(ACS5_2023, COUNTY, "B01001_001E")))
    assert facts.targets[0].identifiers == cat.identifiers(ACS5_2023, COUNTY) == ("NAME", "GEO_ID")


def test_parents_the_catalog_cannot_list_are_named_by_level_and_cannot_be_listed_under_any_path():
    source, cat, service = fake()
    service.serve(path_of(LISTED, "geography.json"), document(PDB_TRACT_GEOGRAPHY))
    facts = source.facts(query(variables(LISTED, PDB_TRACT, "B01001_001E")))
    target = facts.targets[0]
    assert target.unlistable_levels == frozenset({"state", "county"})
    assert target.cannot_list("county", (("state", "44"),)) and target.cannot_list("state", ())
    assert not target.cannot_list("tract", (("state", "44"), ("county", "001")))
    listed = source.facts(query(variables(ACS5_2023, TRACT, "B01001_001E"))).targets[0]
    assert listed.unlistable_levels == frozenset() and not listed.cannot_list("county", (("state", "44"),))


def test_chunking_follows_the_products_kind_and_layout_and_capability_are_not_invented():
    source, cat, _ = fake()
    micro_county = LevelRef(name="county", sumlev="050", requires=("state",))
    facts = source.facts(query(variables(ACS5_2023, COUNTY, "B01001_001E"), variables(MICRO, micro_county, "P0001")))
    assert [t.chunking for t in facts.targets] == [True, False]
    assert all(t.layout is None and t.capability is None for t in facts.targets)


# --------------------------------------------------------------------------
# Every refusal, with its code and its path, all at once
# --------------------------------------------------------------------------


def test_every_problem_of_a_query_is_refused_once_with_its_code_and_path():
    source, cat, service = recorded()
    nowhere = LevelRef(name="nowhere", sumlev="999")
    level = cat.level_record(PUMS_2022, PUMS_STATE).level
    q = query(
        variables(UNKNOWN, COUNTY, "X"),
        variables(ACS5_2023, nowhere, "B01001_001E", "NO_SUCH", "for", "ucgid", "B01001_001M"),
        group(ACS5_2023, COUNTY, "B99999"),
        variables(PUMS_2022, level, "AGEP", "in"),
        variables(UNKNOWN, STATE, "Y"),
        names=True,
    )
    error = refusal(source, q)
    assert issues_of(error) == [
        ("selection.unknown_product", ("targets", 0, "product"), "products", "no/such@2023"),
        ("selection.unknown_level", ("targets", 1, "level"), "levels", "nowhere"),
        ("selection.unknown_product", ("targets", 4, "product"), "products", "no/such@2023"),
        ("selection.unknown_variable", ("targets", 1, "measures", "names", 1), "variables", "NO_SUCH"),
        ("selection.unknown_variable", ("targets", 1, "measures", "names", 2), "variables", "for"),
        ("selection.unknown_variable", ("targets", 1, "measures", "names", 3), "variables", "ucgid"),
        ("selection.unknown_group", ("targets", 2, "measures", "name"), "groups", "B99999"),
        ("selection.unknown_variable", ("targets", 3, "measures", "names", 1), "variables", "in"),
        ("options.unsupported", ("options", "names"), "options", "names"),
    ]
    messages = [i.message for i in error.issues]
    assert messages[0] == "This product is not in the catalog."
    assert messages[1] == "acs/acs5@2023 has no level with this name, summary level and parents."
    assert messages[3] == "acs/acs5@2023 has no variable of this name."
    assert messages[4].startswith("In acs/acs5@2023 this name only selects places") and messages[4] == messages[5]
    assert messages[6] == "acs/acs5@2023 has no group of this name."
    assert error.issues[1].level == nowhere and error.issues[1].product == ACS5_2023
    assert error.issues[8].product == PUMS_2022
    # The facts of a query that is refused are never partly given.
    assert not isinstance(error, QueryFacts)


def test_a_product_with_no_levels_refuses_every_level_and_its_options_are_not_guessed():
    source, cat, service = fake()
    service.serve(path_of(LARGE_2022, "geography.json"), document({"default": [{"isDefault": "true"}]}))
    error = refusal(source, query(variables(LARGE_2022, STATE, "B00001_001E"), names=True, geometry=True))
    assert issues_of(error) == [("selection.unknown_level", ("targets", 0, "level"), "levels", "state")]


def test_the_options_of_a_product_are_checked_even_when_its_level_is_unknown():
    source, cat, _ = recorded()
    error = refusal(source, query(variables(PUMS_2022, LevelRef(name="nowhere"), "AGEP"), geoids=True))
    assert issues_of(error) == [
        ("selection.unknown_level", ("targets", 0, "level"), "levels", "nowhere"),
        ("options.unsupported", ("options", "geoids"), "options", "geoids"),
    ]


def test_an_option_is_refused_once_for_a_product_however_many_targets_ask():
    source, cat, _ = recorded()
    level = cat.level_record(PUMS_2022, PUMS_STATE).level
    puma = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "public use microdata area")
    error = refusal(source, query(variables(PUMS_2022, level, "AGEP"), variables(PUMS_2022, puma, "SEX"), names=True))
    assert issues_of(error) == [("options.unsupported", ("options", "names"), "options", "names")]


def test_a_level_or_product_that_holds_the_catalogs_key_is_refused_by_the_catalog_as_it_refuses_any_call():
    source, cat, service = fake()
    for target in (variables(ACS5_2023, LevelRef(name=TEST_KEY), "B01001_001E"),
                   variables(ProductRef(dataset=f"x/{TEST_KEY}", vintage=2023), COUNTY, "B01001_001E")):
        with pytest.raises(QueryError) as caught:
            source.facts(query(variables(ACS5_2023, COUNTY, "B01001_001E"), target))
        assert [i.code for i in caught.value.issues] == ["query.contains_key"]
        assert TEST_KEY not in repr(caught.value.issues)
    assert service.count(path_of(ACS5_2023, "variables.json")) == 0


# --------------------------------------------------------------------------
# One generation per call, cancelling, and failures of the catalog
# --------------------------------------------------------------------------


def test_each_call_reads_one_generation_and_a_refresh_between_calls_gives_the_next():
    source, cat, service = fake()
    q = query(variables(ACS5_2023, COUNTY, "B01001_001E"), names=True)
    assert source.facts(q).generation == 1
    cat.refresh()
    assert source.facts(q).generation == 2
    assert service.count(path_of(ACS5_2023, "geography.json")) == 2


def test_a_refresh_during_a_call_does_not_mix_generations_in_its_facts():
    source, cat, service = fake()
    q = query(variables(ACS5_2023, COUNTY, "B01001_001E"), names=True)
    gate = service.hold(path_of(ACS5_2023, "variables.json"))
    call = Caller(source.facts, q)
    call.start()
    try:
        assert gate.wait_entered(WAIT)
        assert cat.refresh() == 2  # while the call reads the variable list
    finally:
        gate.release()
    facts, error = call.outcome()
    assert error is None and facts.generation == 1
    # Everything the call read after the refresh came from its own
    # generation: nothing was read twice.
    for endpoint in ("geography.json", "variables.json", "groups.json"):
        assert service.count(path_of(ACS5_2023, endpoint)) == 1, endpoint
    assert service.count("/data.json") == 1
    again = source.facts(q)
    assert again.generation == 2 and service.count(path_of(ACS5_2023, "variables.json")) == 2


def test_a_cancel_before_the_call_reads_nothing():
    source, cat, service = fake()
    token = CancelToken()
    token.cancel()
    with pytest.raises(OperationCancelled):
        source.facts(query(variables(ACS5_2023, COUNTY, "B01001_001E")), cancel=token)
    assert service.count() == 0


def test_a_cancel_is_looked_at_between_the_catalogs_reads():
    source, cat, service = fake()

    class AfterProducts:
        """Cancelled once the product list has been read."""

        @property
        def cancelled(self):
            return service.count("/data.json") >= 1

    with pytest.raises(OperationCancelled):
        source.facts(query(variables(ACS5_2023, COUNTY, "B01001_001E")), cancel=AfterProducts())
    assert service.count("/data.json") == 1 and service.count(path_of(ACS5_2023, "geography.json")) == 0


def test_a_cancel_while_the_catalog_reads_ends_the_call_and_the_fetch_goes_on():
    source, cat, service = fake()
    q = query(variables(ACS5_2023, COUNTY, "B01001_001E"))
    variables_path = path_of(ACS5_2023, "variables.json")
    gate = service.hold(variables_path)
    token = CancelToken()
    call = Caller(source.facts, q, cancel=token)
    call.start()
    try:
        assert gate.wait_entered(WAIT) and until(lambda: waiters(cat, "variables") == 1)
        token.cancel()
        facts, error = call.outcome()
        assert isinstance(error, OperationCancelled) and facts is None
    finally:
        gate.release()
    assert until(lambda: not cat.pending())
    assert source.facts(q).targets[0].columns[0].declared_type == "int"
    assert service.count(variables_path) == 1  # the fetch was not repeated


def test_a_catalog_failure_passes_through_unchanged_and_the_next_call_reads_again():
    source, cat, service = fake()
    q = query(variables(ACS5_2023, COUNTY, "B01001_001E"))
    variables_path = path_of(ACS5_2023, "variables.json")
    service.script(variables_path, not_found())
    with pytest.raises(MetadataUnavailableError) as caught:
        source.facts(q)
    assert not isinstance(caught.value, SelectionError)
    assert [i.code for i in caught.value.issues] == ["metadata.unavailable"] and not caught.value.retryable
    assert source.facts(q).targets[0].columns[0].name == "B01001_001E"
    assert service.count(variables_path) == 2


def test_a_transient_failure_passes_through_retryable_and_is_not_remembered():
    service = MetadataService()
    cat, _, _ = catalog(service, retries=1)
    source = CatalogMetadata(cat)
    service.script("/data.json", status(503), status(503))
    q = query(variables(ACS5_2023, COUNTY, "B01001_001E"))
    with pytest.raises(MetadataUnavailableError) as caught:
        source.facts(q)
    assert caught.value.retryable
    assert source.facts(q).generation == 1 and service.count("/data.json") == 3
