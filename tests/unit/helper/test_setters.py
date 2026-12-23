"""The setters of the 1.0 helper, one test per rule.

A setter accepts a listing, a slice of one, records, references or names;
resolves them against the catalog at once; replaces that part of the
selection or raises and changes nothing; and returns the helper. A failed
setter is remembered until a setter of that kind succeeds or the failure
is dismissed. There is no argument-less form.
"""

import pytest

from cendat.contracts import (
    LevelRef,
    MetadataUnavailableError,
    ProductRef,
    QueryError,
    SelectionError,
)
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import document, not_found
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY, LARGE_2023, STATE, TRACT

POP = "B01001_001E"
MALE = "B01001_002E"
ONLY_2023 = "B01001_003E"  # a variable the 2023 product has and the 2022 one lacks
MSA = "metropolitan statistical area/micropolitan statistical area"
COUNTY_IN_MSA = LevelRef(name="county", sumlev="050", requires=("state", MSA))

#: ACS 2023's levels with a name used twice under different parents (as the
#: real five-year ACS has five levels named "county"), both with summary
#: level 050, and a level without a summary level.
GEOGRAPHY_WITH_REPEATS = {"fips": [
    {"geoLevelDisplay": "040", "name": "state", "referenceDate": "2023-01-01"},
    {"geoLevelDisplay": "050", "name": "county", "requires": ["state"], "wildcard": ["state"],
     "optionalWithWCFor": "state", "referenceDate": "2023-01-01"},
    {"geoLevelDisplay": "050", "name": "county", "requires": ["state", MSA], "referenceDate": "2023-01-01"},
    {"geoLevelDisplay": "140", "name": "tract", "requires": ["state", "county"], "wildcard": ["county"],
     "optionalWithWCFor": "county", "referenceDate": "2023-01-01"},
    {"name": "school district (secondary)", "requires": ["state"], "referenceDate": "2023-01-01"},
]}


def both(helper):
    helper.set_years([2022, 2023]).set_products("acs/acs5")
    return helper


# --------------------------------------------------------------------------
# What a setter accepts
# --------------------------------------------------------------------------


def test_a_setter_accepts_a_listing_and_returns_the_helper(helper):
    products = helper.list_products(patterns="acs")
    assert helper.set_products(products) is helper
    assert helper.selection.products == (ACS5_2023,)


def test_a_setter_accepts_a_slice_of_a_listing(helper):
    helper.set_years([2022, 2023])
    products = helper.list_products(patterns="acs")
    helper.set_products(products[1:])
    assert helper.selection.products == (ACS5_2023,)


def test_a_setter_accepts_records_from_a_listing(helper):
    helper.set_products(ACS5_2023)
    levels = helper.list_geos()
    helper.set_geos([levels[0], levels[2]])
    assert helper.selection.levels == ((ACS5_2023, STATE), (ACS5_2023, TRACT))


def test_a_setter_accepts_references(helper):
    helper.set_products([ACS5_2023, ACS5_2022])
    helper.set_geos(COUNTY)
    assert helper.selection.products == (ACS5_2023, ACS5_2022)
    assert helper.selection.levels == ((ACS5_2023, COUNTY), (ACS5_2022, COUNTY))


def test_a_setter_accepts_one_name_or_several(helper):
    helper.set_products("acs/acs5@2023").set_geos("050").set_variables(POP)
    assert helper.selection.variables == ((ACS5_2023, POP),)
    helper.set_variables([POP, MALE])
    assert helper.selection.variables == ((ACS5_2023, POP), (ACS5_2023, MALE))


def test_a_setter_reads_a_generator_once_and_bounds_it(helper):
    helper.set_products(ACS5_2023)
    helper.set_variables(n for n in (POP, MALE))
    assert [n for _, n in helper.selection.variables] == [POP, MALE]

    pulled = []

    def endless():
        while True:
            pulled.append(1)
            if len(pulled) > 50_002:
                raise AssertionError("the setter read past its bound")
            yield POP

    with pytest.raises(QueryError) as caught:
        helper.set_variables(endless())
    assert caught.value.codes == ("query.too_large",)
    assert len(pulled) <= 50_001


def test_a_listing_of_another_kind_is_refused(helper):
    helper.set_products(ACS5_2023)
    with pytest.raises(QueryError):
        helper.set_variables(helper.list_groups())


# --------------------------------------------------------------------------
# Listings and records: exactly those, each with its own product
# --------------------------------------------------------------------------


def test_records_select_exactly_those_each_with_its_own_product(helper):
    both(helper)
    only_2022 = [r for r in helper.list_variables(patterns="^Estimate!!B01001_00[12]E$") if r.product == ACS5_2022]
    helper.set_variables(only_2022)
    assert helper.selection.variables == ((ACS5_2022, POP), (ACS5_2022, MALE))


def test_a_record_of_a_product_not_selected_is_refused(helper):
    helper.set_products(ACS5_2022)
    other = CenDatHelper(key=TEST_KEY, reporter=None, engine=helper.engine).set_products(ACS5_2023)
    record = other.list_variables(patterns=ONLY_2023)[0]
    with pytest.raises(SelectionError) as caught:
        helper.set_variables(record)
    assert caught.value.codes == ("selection.product_not_selected",)
    other.close()


def test_an_empty_listing_is_refused(helper):
    helper.set_products(ACS5_2023)
    empty = helper.list_variables(patterns="no such label")
    assert len(empty) == 0
    with pytest.raises(SelectionError) as caught:
        helper.set_variables(empty)
    assert caught.value.codes == ("selection.empty",)
    with pytest.raises(SelectionError):
        helper.set_variables([])


# --------------------------------------------------------------------------
# References and names
# --------------------------------------------------------------------------


def test_a_level_reference_selects_exactly_that_level(owned):
    owned.api.serve("/data/2023/acs/acs5/geography.json", document(GEOGRAPHY_WITH_REPEATS))
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023).set_geos(COUNTY_IN_MSA)
        assert h.selection.levels == ((ACS5_2023, COUNTY_IN_MSA),)
        assert [r.level for r in h.geos] == [COUNTY_IN_MSA]


def test_a_product_is_named_by_reference_text_display_title_or_dataset_path(helper):
    helper.set_products("acs/acs5@2022")  # a reference is not filtered by the years
    assert helper.selection.products == (ACS5_2022,)
    helper.set_products("Test product test/large (2023/test/large)")
    assert helper.selection.products == (LARGE_2023,)
    helper.set_products("acs/acs5")  # a dataset path: in each of the helper's years
    assert helper.selection.products == (ACS5_2023,)
    helper.set_years([2022, 2023]).set_products("acs/acs5")
    assert helper.selection.products == (ACS5_2022, ACS5_2023)


def test_a_dataset_path_needs_years_or_a_vintage(owned):
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        with pytest.raises(SelectionError) as caught:
            h.set_products("acs/acs5")
        assert "vintage" in str(caught.value)


def test_an_unknown_product_is_refused(helper):
    with pytest.raises(SelectionError) as caught:
        helper.set_products(["acs/acs5@2023", "no/such@2023"])
    assert caught.value.codes == ("selection.unknown_product",)
    assert helper.selection.products == ()


def test_a_level_is_named_by_summary_level_or_by_name(helper):
    helper.set_products(ACS5_2023)
    helper.set_geos("140")
    assert helper.selection.levels == ((ACS5_2023, TRACT),)
    helper.set_geos(["state", "county"], "desc")  # by is still positional
    assert helper.selection.levels == ((ACS5_2023, STATE), (ACS5_2023, COUNTY))
    with pytest.raises(QueryError):
        helper.set_geos("050", by="name")


def test_a_level_name_used_twice_in_a_product_is_ambiguous_and_lists_the_parents(owned):
    owned.api.serve("/data/2023/acs/acs5/geography.json", document(GEOGRAPHY_WITH_REPEATS))
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023)
        for value, by in (("050", "sumlev"), ("county", "desc")):
            with pytest.raises(SelectionError) as caught:
                h.set_geos(value, by)
            assert caught.value.codes == ("selection.ambiguous_level",)
            message = str(caught.value)
            assert "under state" in message and "metropolitan" in message
        assert h.selection.levels == ()
        records = h.list_geos(patterns="^county$")
        h.set_geos(records[1:])
        assert h.selection.levels == ((ACS5_2023, COUNTY_IN_MSA),)


def test_a_level_without_a_summary_level_is_listed_and_selected_by_name_or_record(owned):
    owned.api.serve("/data/2023/acs/acs5/geography.json", document(GEOGRAPHY_WITH_REPEATS))
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023)
        listing = h.list_geos()
        assert "school district (secondary)" in listing.names
        h.set_geos("school district (secondary)", by="desc")
        assert [lv.sumlev for _, lv in h.selection.levels] == [None]
        h.set_geos([r for r in listing if r.level.sumlev is None])
        assert [lv.name for _, lv in h.selection.levels] == ["school district (secondary)"]


def test_group_and_variable_names_are_exact_and_case_sensitive(helper):
    helper.set_products(ACS5_2023)
    with pytest.raises(SelectionError) as caught:
        helper.set_variables(POP.lower())
    assert caught.value.codes == ("selection.unknown_variable",)
    with pytest.raises(SelectionError) as caught:
        helper.set_groups("b01001")
    assert caught.value.codes == ("selection.unknown_group",)
    helper.set_groups("B01001")
    assert helper.selection.groups == ((ACS5_2023, "B01001"),)


# --------------------------------------------------------------------------
# Names in several products (where_available)
# --------------------------------------------------------------------------


def test_a_name_missing_from_some_product_is_refused_naming_the_products_that_lack_it(helper):
    both(helper)
    with pytest.raises(SelectionError) as caught:
        helper.set_variables([POP, ONLY_2023])
    assert caught.value.codes == ("selection.missing_in_product",)
    assert caught.value.issues[0].product == ACS5_2022
    assert "acs/acs5@2022" in str(caught.value)
    assert helper.selection.variables == ()


def test_where_available_selects_a_name_wherever_it_exists(helper):
    both(helper)
    helper.set_variables([POP, ONLY_2023], where_available=True)
    assert helper.selection.variables == ((ACS5_2022, POP), (ACS5_2023, POP), (ACS5_2023, ONLY_2023))


def test_a_name_that_exists_nowhere_is_refused_either_way(helper):
    both(helper)
    for flag in (False, True):
        with pytest.raises(SelectionError) as caught:
            helper.set_variables("B99999_999E", where_available=flag)
        assert caught.value.codes == ("selection.unknown_variable",)


def test_a_dataset_path_missing_from_some_year_needs_where_available(helper):
    helper.set_years([2022, 2023])
    with pytest.raises(SelectionError) as caught:
        helper.set_products("test/micro")
    assert caught.value.codes == ("selection.missing_in_product",) and "2022" in str(caught.value)
    helper.set_products("test/micro", where_available=True)
    assert helper.selection.products == (ProductRef(dataset="test/micro", vintage=2023),)


def test_a_level_missing_from_some_product_needs_where_available(helper):
    helper.set_products([ACS5_2023, ProductRef(dataset="test/micro", vintage=2023)])
    with pytest.raises(SelectionError) as caught:
        helper.set_geos("140")
    assert caught.value.codes == ("selection.missing_in_product",)
    helper.set_geos("140", where_available=True)
    assert helper.selection.levels == ((ACS5_2023, TRACT),)


def test_a_name_that_could_not_be_checked_is_metadata_unavailable_never_unknown(owned):
    owned.api.serve("/data/2022/acs/acs5/variables.json", not_found())
    with CenDatHelper(years=[2022, 2023], key=TEST_KEY, reporter=None) as h:
        h.set_products("acs/acs5")
        for flag in (False, True):
            with pytest.raises(MetadataUnavailableError) as caught:
                h.set_variables("B99999_999E", where_available=flag)
            assert set(caught.value.codes) == {"metadata.unavailable"}
        assert h.selection.variables == ()


def test_a_listing_over_a_product_whose_metadata_cannot_be_read_carries_what_was_read(owned):
    owned.api.serve("/data/2022/acs/acs5/variables.json", not_found())
    with CenDatHelper(years=[2022, 2023], key=TEST_KEY, reporter=None) as h:
        h.set_products("acs/acs5")
        with pytest.raises(MetadataUnavailableError) as caught:
            h.list_variables()
        assert caught.value.partial is not None and caught.value.partial.products == (ACS5_2023,)


# --------------------------------------------------------------------------
# Resolved at once; all or nothing
# --------------------------------------------------------------------------


def test_a_setter_resolves_against_the_catalog_at_once(helper):
    helper.set_products(ACS5_2023)
    path = "/data/2023/acs/acs5/variables.json"
    assert helper.engine.catalog.generation == 1
    before = len([s for s in helper.engine.transport.sends() if s.url.endswith(path)])
    helper.set_variables(POP)
    after = len([s for s in helper.engine.transport.sends() if s.url.endswith(path)])
    assert before == 0 and after == 1  # read when set, not when fetched


def test_a_setter_that_raises_changes_nothing(helper):
    helper.set_products(ACS5_2023).set_geos("050").set_variables([POP, MALE])
    before = helper.selection
    for call in (lambda: helper.set_variables([POP, "nope"]), lambda: helper.set_geos(["050", "999"]),
                 lambda: helper.set_products(["acs/acs5@2023", "no/such@2023"]), lambda: helper.set_years("2023"),
                 lambda: helper.set_groups(["B01001", "nope"])):
        with pytest.raises((SelectionError, QueryError)):
            call()
        assert helper.selection == before


def test_setting_products_drops_only_what_belonged_to_products_no_longer_selected(helper):
    both(helper).set_geos("050").set_variables(POP)
    helper.set_products(ACS5_2023)
    assert helper.selection.levels == ((ACS5_2023, COUNTY),)
    assert helper.selection.variables == ((ACS5_2023, POP),)


def test_set_groups_clears_the_variables_and_makes_whole_groups_the_request(helper):
    helper.set_products(ACS5_2023).set_variables(POP)
    helper.set_groups("B01001")
    assert helper.selection.variables == () and helper.selection.request == "groups"


def test_set_variables_is_not_limited_to_the_selected_groups(helper):
    helper.set_products(ACS5_2023).set_groups("B01001")
    helper.set_variables("B00002_001E")  # in no selected group
    assert helper.selection.variables == ((ACS5_2023, "B00002_001E"),)
    assert helper.selection.groups == ((ACS5_2023, "B01001"),)  # kept, as the filter of list_variables
    assert set(helper.list_variables().names) == {POP, MALE, ONLY_2023}


def test_set_years_returns_the_helper_and_refuses_a_malformed_value(helper):
    assert helper.set_years(range(2023, 2021, -1)) is helper
    assert helper.years == (2022, 2023)
    for bad in ("2023", 2023.0, [2023, "x"], True, [True]):
        with pytest.raises(QueryError):
            helper.set_years(bad)
    assert helper.years == (2022, 2023)


# --------------------------------------------------------------------------
# A failed setter blocks retrieval until fixed or dismissed
# --------------------------------------------------------------------------


def _ready(helper):
    return helper.set_products(ACS5_2023).set_geos("040").set_variables(POP)


def test_after_a_failed_setter_retrieval_is_refused_naming_the_failed_call(helper):
    _ready(helper)
    with pytest.raises(SelectionError):
        helper.set_variables("nope")
    for call in (helper.query, helper.plan, helper.start, helper.get_data):
        with pytest.raises(SelectionError) as caught:
            call()
        assert caught.value.codes == ("selection.edit_failed",)
        assert "set_variables()" in str(caught.value)


def test_a_setter_of_the_same_kind_that_succeeds_clears_the_failure(helper):
    _ready(helper)
    with pytest.raises(SelectionError):
        helper.set_variables("nope")
    helper.set_products(ACS5_2023)  # another kind does not clear it
    with pytest.raises(SelectionError):
        helper.query()
    helper.set_variables(MALE)
    assert helper.query().targets[0].measures.names == (MALE,)


def test_dismiss_failed_edit_uses_the_selection_as_it_stands(helper):
    _ready(helper)
    with pytest.raises(SelectionError):
        helper.set_geos("999")
    assert helper.dismiss_failed_edit() is helper
    assert helper.query().levels == (STATE,)


def test_every_failed_kind_is_named(helper):
    _ready(helper)
    with pytest.raises(SelectionError):
        helper.set_geos("999")
    with pytest.raises(QueryError):
        helper.set_years("x")
    with pytest.raises(SelectionError) as caught:
        helper.query()
    assert caught.value.codes == ("selection.edit_failed", "selection.edit_failed")
    assert {i.field for i in caught.value.issues} == {"levels", "years"}


# --------------------------------------------------------------------------
# No argument-less setters
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["set_products", "set_geos", "set_groups", "set_variables"])
def test_a_bare_setter_is_refused_and_shows_the_explicit_form(helper, name):
    helper.set_products(ACS5_2023)
    helper.list_products(), helper.list_geos(), helper.list_groups(), helper.list_variables()  # nothing is remembered
    with pytest.raises(SelectionError) as caught:
        getattr(helper, name)()
    assert caught.value.codes == ("listing.required",)
    assert f"h.{name}(" in str(caught.value) and "= h.list_" in str(caught.value)
    with pytest.raises(SelectionError) as caught:
        helper.query()
    assert caught.value.codes == ("selection.edit_failed",)


def test_a_setter_before_any_product_is_selected_says_so(helper):
    with pytest.raises(SelectionError) as caught:
        helper.set_geos("050")
    assert caught.value.codes == ("selection.no_products",)
