"""The helper's read-only views, its listings, ``codes`` and
``describe_groups``, as they replace 0.9's."""

import inspect

import pytest

from cendat.contracts import (
    CredentialError,
    GroupRecord,
    LevelRecord,
    Listing,
    ProductRecord,
    QueryError,
    SelectionError,
    VariableRecord,
)
from cendat.describe import GroupDescription
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import document
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY

POP = "B01001_001E"
MALE = "B01001_002E"


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------


def test_the_views_are_tuples_of_records_one_per_item(helper):
    helper.set_years([2022, 2023]).set_products("acs/acs5").set_geos("050").set_variables([POP, MALE])
    assert all(isinstance(r, ProductRecord) for r in helper.products) and len(helper.products) == 2
    assert all(isinstance(r, LevelRecord) for r in helper.geos) and len(helper.geos) == 2
    assert [(r.product, r.name) for r in helper.variables] == [(ACS5_2022, POP), (ACS5_2022, MALE), (ACS5_2023, POP),
                                                               (ACS5_2023, MALE)]
    assert all(isinstance(r, VariableRecord) for r in helper.variables)
    assert helper.variables[0].to_dict()["product"] == "acs/acs5@2022"
    helper.set_groups("B01001")
    assert [type(r) for r in helper.groups] == [GroupRecord, GroupRecord]
    assert helper.variables == ()


def test_the_helper_is_not_subscripted(helper):
    with pytest.raises(TypeError):
        helper["products"]


def test_years_are_a_sorted_tuple(helper):
    helper.set_years([2023, 2021, 2023])
    assert helper.years == (2021, 2023)


# --------------------------------------------------------------------------
# Listings
# --------------------------------------------------------------------------


def test_list_products_returns_a_listing_filtered_by_the_helpers_years(helper):
    listing = helper.list_products()
    assert isinstance(listing, Listing) and listing.kind == "products"
    assert {r.ref.vintage for r in listing} == {2023}
    assert "Test product acs/acs5 (2023/acs/acs5)" in listing.names  # titles keep the path in parentheses
    assert listing.to_dicts()[0]["product"] == str(listing[0].ref)
    assert {r.ref.vintage for r in helper.list_products(years=2022)} == {2022}
    assert len(helper.list_products(patterns="description that no product has", match_in="desc")) == 0


def test_the_listings_signatures(helper):
    for name, first in (("list_products", "years"), ("list_geos", "patterns"), ("list_groups", "patterns"),
                        ("list_variables", "patterns")):
        parameters = inspect.signature(getattr(helper, name)).parameters
        assert list(parameters)[0] == first
        assert "to_dicts" not in parameters
        for keyword in ("logic", "match_in", "groups"):
            if keyword in parameters:
                assert parameters[keyword].kind is inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        helper.list_products(to_dicts=False)
    with pytest.raises(TypeError):
        helper.set_products(titles=["acs/acs5@2023"])


def test_list_geos_takes_patterns_first_and_names_are_summary_levels(helper):
    helper.set_products(ACS5_2023)
    assert helper.list_geos().names == ("040", "050", "140")
    assert [r.level for r in helper.list_geos("^county$")] == [COUNTY]


def test_list_groups_and_list_variables(helper):
    helper.set_products(ACS5_2023)
    assert helper.list_groups().names == ("B01001",)
    assert helper.list_groups("^B01001$", match_in="name").names == ("B01001",)
    assert set(helper.list_variables(groups="B01001").names) == {POP, MALE, "B01001_003E"}
    assert helper.list_variables(patterns=["B01001", "_002"], match_in="name").names == (MALE,)


def test_logic_takes_all_or_any_and_the_functions(helper):
    helper.set_products(ACS5_2023)
    for logic in ("any", any):
        assert set(helper.list_variables(patterns=[POP, MALE], logic=logic, match_in="name").names) == {POP, MALE}
    for logic in ("all", all):
        assert helper.list_variables(patterns=[POP, MALE], logic=logic, match_in="name").names == ()
    with pytest.raises(QueryError):
        helper.list_variables(patterns=POP, logic="either")


def test_an_invalid_pattern_is_a_query_error(helper):
    helper.set_products(ACS5_2023)
    with pytest.raises(QueryError) as caught:
        helper.list_variables(patterns="(")
    assert caught.value.codes == ("query.bad_pattern",)


def test_listing_needs_selected_products(helper):
    for call in (helper.list_geos, helper.list_groups, helper.list_variables, helper.describe_groups):
        with pytest.raises(SelectionError) as caught:
            call()
        assert caught.value.codes == ("selection.no_products",)


# --------------------------------------------------------------------------
# codes
# --------------------------------------------------------------------------


def test_codes_reads_the_only_selected_product(helper):
    helper.set_products(ACS5_2023)
    listing = helper.codes("050", within={"state": "10"})
    assert listing.kind == "codes" and listing.names == ("001", "003", "005")
    assert helper.codes("county", "10/00[13]", within={"state": "10"}).names == ("001", "003")
    record = helper.list_geos("^state$")[0]
    assert helper.codes(record).names == ("10", "44", "72")
    assert helper.codes(record.level).names == ("10", "44", "72")


def test_codes_with_no_product_selected_or_named_says_so(helper):
    with pytest.raises(SelectionError) as caught:
        helper.codes("040")
    assert caught.value.codes == ("selection.no_products",)
    assert str(caught.value) == "No product is selected: select one with set_products(), or name one with product=..."
    assert caught.value.issues[0].field == "products"


def test_codes_reads_the_product_named(helper):
    helper.set_years([2022, 2023]).set_products("acs/acs5")
    with pytest.raises(SelectionError) as caught:
        helper.codes("040")
    assert caught.value.codes == ("selection.product_required",)
    assert str(caught.value).startswith("2 products are selected: name the one to read with product=")
    for product in (ACS5_2022, "acs/acs5@2022", helper.products[0], "Test product acs/acs5 (2022/acs/acs5)"):
        assert helper.codes("040", product=product).names == ("10", "44", "72")
    with pytest.raises(QueryError):
        helper.codes("040", product=2022)
    with pytest.raises(SelectionError) as caught:
        helper.codes(helper.list_geos()[-1], product=ACS5_2022)  # a level of the 2023 product
    assert caught.value.codes == ("selection.product_not_selected",)


def test_codes_of_an_unknown_level_and_without_a_key(owned):
    with CenDatHelper(reporter=None) as h:
        h.set_products(ACS5_2023)
        with pytest.raises(SelectionError) as caught:
            h.codes("999")
        assert caught.value.codes == ("selection.unknown_level",)
        with pytest.raises(QueryError):
            h.codes(40)
        with pytest.raises(CredentialError):
            h.codes("040")


def test_codes_refuses_an_ambiguous_level(owned):
    from .test_setters import GEOGRAPHY_WITH_REPEATS

    owned.api.serve("/data/2023/acs/acs5/geography.json", document(GEOGRAPHY_WITH_REPEATS))
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        for text in ("county", "050"):  # by name or by summary level, as set_geos reads them
            with pytest.raises(SelectionError) as caught:
                h.codes(text, product=ACS5_2023)
            assert caught.value.codes == ("selection.ambiguous_level",)
            assert "under state" in str(caught.value) and "metropolitan" in str(caught.value)
        # A record or a LevelRef selects exactly one of them.
        h.set_products(ACS5_2023)
        record = [r for r in h.list_geos("^county$") if r.level == COUNTY][0]
        assert h.codes(record, within={"state": "10"}).names == ("001", "003", "005")
        assert h.codes(COUNTY, within={"state": "10"}).names == ("001", "003", "005")


# --------------------------------------------------------------------------
# describe_groups
# --------------------------------------------------------------------------

VARIABLES = {"variables": {
    "B01001_001E": {"label": "Estimate!!Total:", "concept": "Sex by Age", "predicateType": "int", "group": "B01001"},
    "B01001_002E": {"label": "Estimate!!Total:!!Male:", "concept": "Sex by Age", "predicateType": "int", "group": "B01001"},
    "B01001_003E": {"label": "Estimate!!Total:!!Male:!!Under 5 years", "concept": "Sex by Age", "predicateType": "int",
                    "group": "B01001"},
    "NAME": {"label": "Geographic Area Name", "predicateType": "string", "group": "N/A"},
    "GEO_ID": {"label": "Geography", "predicateType": "string", "group": "N/A"},
}}

DESCRIBED = """\
--- Group: B01001 (Group B01001) ---

  Product: Test product acs/acs5 (2023/acs/acs5) (Vintage: 2023)
      B01001_001E: Total:
        B01001_002E: Male:
          B01001_003E: Under 5 years"""


def test_describe_groups_returns_data_whose_text_is_the_hierarchy_0_9_printed(owned):
    owned.api.serve("/data/2023/acs/acs5/variables.json", document(VARIABLES))
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023).set_groups("B01001")
        description = h.describe_groups()
        assert isinstance(description, GroupDescription)
        assert str(description) == repr(description) == DESCRIBED
        (group,) = description.groups
        assert group.product == ACS5_2023 and group.description == "Group B01001"
        assert [(v.name, v.depth) for v in group.variables] == [("B01001_001E", 1), ("B01001_002E", 2), ("B01001_003E", 3)]
        assert group.variables[2].parts == ("Estimate", "Total:", "Male:", "Under 5 years")
        assert description.to_dicts()[1] == {"group": "B01001", "product": "acs/acs5@2023", "name": "B01001_002E",
                                             "label": "Estimate!!Total:!!Male:", "depth": 2}
        assert str(h.describe_groups("B01001")) == DESCRIBED
        assert str(h.describe_groups(h.list_groups())) == DESCRIBED


def test_describe_groups_puts_each_product_under_its_group(helper):
    helper.set_years([2022, 2023]).set_products("acs/acs5")
    text = str(helper.describe_groups("B01001"))
    assert text.count("--- Group: B01001") == 1
    assert text.index("(Vintage: 2022)") < text.index("(Vintage: 2023)")
    assert len(helper.describe_groups("B01001")) == 2


def test_describe_groups_needs_a_group_that_exists(helper):
    helper.set_products(ACS5_2023)
    with pytest.raises(SelectionError) as caught:
        helper.describe_groups()
    assert caught.value.codes == ("selection.no_measures",)
    with pytest.raises(SelectionError) as caught:
        helper.describe_groups(["B01001", "B99999"])
    assert caught.value.codes == ("selection.unknown_group",)


def test_an_empty_description_says_so():
    assert str(GroupDescription(groups=())) == "No groups to describe."
