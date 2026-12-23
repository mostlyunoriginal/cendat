"""The metadata catalog over the fake services: what is read and when, what
is remembered, failures, generations, searching, codes and identifiers.
Request counting and failures are also driven through the real HTTP
transport."""

import pytest

from cendat.contracts import (
    ALL,
    CredentialError,
    Listing,
    LevelRef,
    MetadataUnavailableError,
    ProductRef,
    QueryError,
    RunSettings,
    ScopeError,
    SelectionError,
)
from cendat.contracts.catalog import Catalog
from cendat.contracts.conformance import signature_problems
from cendat.engine import Credential
from cendat.engine.catalog import MetadataCatalog
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService, document, not_found, status
from cendat.testing.fake_api import HttpResponse
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY, LISTED, MICRO, STATE, TRACT

from .catalog_support import PUMS_2022, catalog, path_of, serve_recorded

VARIABLES = path_of(ACS5_2023, "variables.json")
BOTH = pytest.mark.parametrize("http", [False, True], ids=["fake", "http"])


def test_the_catalog_implements_the_protocol():
    cat, _, _ = catalog()
    assert signature_problems(cat, Catalog) == [] and signature_problems(cat.snapshot(), Catalog) == []
    assert signature_problems(MetadataCatalog, Catalog) == []
    assert cat.generation == 1


# --------------------------------------------------------------------------
# What is read, and when
# --------------------------------------------------------------------------


@BOTH
def test_listing_setting_and_describing_one_product_reads_each_endpoint_at_most_once(http):
    cat, service, _ = catalog(http=http)
    cat.products()
    cat.search("products", patterns="acs5", years=2023)
    cat.levels(ACS5_2023)
    cat.search("levels", products=ACS5_2023, patterns="county")
    cat.groups(ACS5_2023)
    cat.search("groups", products=ACS5_2023)
    cat.group_schema(ACS5_2023, "B01001")
    cat.group_schema(ACS5_2023, "B01001")
    cat.variables(ACS5_2023)
    cat.search("variables", products=ACS5_2023, patterns="B0100", groups="B01001")
    cat.identifiers(ACS5_2023, COUNTY)
    cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    cat.codes(ACS5_2023, COUNTY, within={"state": "10"}, pattern="001")
    paths = [p for p, _ in service.requests()]
    assert sorted(paths) == sorted(set(paths))  # each once
    assert set(paths) == {"/data.json", path_of(ACS5_2023, "geography.json"), path_of(ACS5_2023, "groups.json"),
                          path_of(ACS5_2023, "groups/B01001.json"), VARIABLES, path_of(ACS5_2023)}


@BOTH
def test_a_workflow_that_selects_whole_groups_never_requests_the_variable_list(http):
    cat, service, _ = catalog(http=http)
    cat.search("products", patterns="acs5")
    cat.levels(ACS5_2023)
    cat.search("groups", products=ACS5_2023, patterns="B01")
    schema = cat.group_schema(ACS5_2023, "B01001")
    assert schema.names == ("B01001_001E", "B01001_002E", "B01001_003E", "GEO_ID", "NAME")
    assert cat.identifiers(ACS5_2023, TRACT) == ("NAME", "GEO_ID")
    cat.codes(ACS5_2023, TRACT, within={"state": "44", "county": "007"})
    assert service.count(VARIABLES) == 0
    assert service.count() == 5  # data.json, geography, groups, the group's document, the tracts


def test_metadata_requests_carry_no_key_and_a_listing_of_codes_does():
    cat, service, transport = catalog()
    cat.variables(ACS5_2023)
    cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    sent = transport.sends()
    assert [s.keyed for s in sent] == [s.endpoint == "data" for s in sent] and sent[-1].keyed
    assert all("key=" not in url for path, url in service.requests() if path.endswith(".json"))


def test_a_product_the_catalog_does_not_list_reads_only_the_product_list():
    cat, service, _ = catalog()
    other = ProductRef(dataset="acs/acs1", vintage=2023)
    for call in (cat.levels, cat.groups, cat.variables):
        with pytest.raises(SelectionError) as caught:
            call(other)
        assert caught.value.issues[0].code == "selection.unknown_product"
    with pytest.raises(QueryError):
        cat.levels("acs/acs5@2023")
    assert service.count() == 1


def test_an_unknown_group_is_a_selection_error_and_is_remembered():
    cat, service, _ = catalog()
    for _ in range(2):
        with pytest.raises(SelectionError) as caught:
            cat.group_schema(ACS5_2023, "B99999")
        assert caught.value.issues[0].code == "selection.unknown_group"
    assert service.count(path_of(ACS5_2023, "groups/B99999.json")) == 1
    with pytest.raises(SelectionError):
        cat.group_schema(ACS5_2023, "not a name")  # nothing to read
    with pytest.raises(QueryError):
        cat.group_schema(ACS5_2023, 7)
    assert service.count() == 2


# --------------------------------------------------------------------------
# What is remembered, and failures
# --------------------------------------------------------------------------


def test_no_groups_answered_with_an_empty_list_is_remembered_and_a_404_is_an_error_asked_again():
    service = MetadataService()
    cat, _, _ = catalog(service)
    assert cat.groups(LISTED) == () and cat.groups(LISTED) == ()  # {"groups": []}, as the live service answers
    assert service.count(path_of(LISTED, "groups.json")) == 1
    service.script(path_of(ACS5_2023, "groups.json"), not_found())
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.groups(ACS5_2023)
    assert not caught.value.retryable and service.count(path_of(ACS5_2023, "groups.json")) == 1  # not retried
    assert [g.name for g in cat.groups(ACS5_2023)] == ["B01001"]  # not remembered: asked again
    assert service.count(path_of(ACS5_2023, "groups.json")) == 2
    recorded = serve_recorded(MetadataService())
    cat, _, _ = catalog(recorded)
    assert cat.groups(PUMS_2022) == () and cat.levels(PUMS_2022)[0].product == PUMS_2022


def test_a_product_without_levels_is_listed_and_has_none():
    service = MetadataService()
    service.serve(path_of(ACS5_2022, "geography.json"), document({"default": [{"isDefault": "true"}]}))
    cat, _, _ = catalog(service)
    assert ACS5_2022 in {p.ref for p in cat.products()}
    assert cat.levels(ACS5_2022) == () and cat.levels(ACS5_2022) == ()
    assert service.count(path_of(ACS5_2022, "geography.json")) == 1
    with pytest.raises(SelectionError) as caught:
        cat.codes(ACS5_2022, COUNTY)
    assert caught.value.issues[0].code == "selection.unknown_level"


@pytest.mark.parametrize("endpoint", ["geography.json", "variables.json"])
def test_a_404_on_a_listed_products_levels_or_variables_is_an_error_that_will_not_pass(endpoint):
    service = MetadataService()
    service.script(path_of(ACS5_2023, endpoint), not_found())
    cat, _, _ = catalog(service)
    call = cat.levels if endpoint == "geography.json" else cat.variables
    with pytest.raises(MetadataUnavailableError) as caught:
        call(ACS5_2023)
    assert not caught.value.retryable and service.count(path_of(ACS5_2023, endpoint)) == 1
    assert call(ACS5_2023) and service.count(path_of(ACS5_2023, endpoint)) == 2


@BOTH
def test_a_503_then_a_200_within_the_budget_succeeds_with_two_sends(http):
    cat, service, _ = catalog(http=http)
    cat.products()
    service.script(VARIABLES, status(503))
    assert len(cat.variables(ACS5_2023)) == 78
    assert service.count(VARIABLES) == 2


@BOTH
def test_past_the_budget_a_failure_that_may_pass_is_retryable_and_the_next_call_fetches_again(http):
    cat, service, _ = catalog(http=http, retries=2)
    cat.products()
    service.script(VARIABLES, status(503), status(429), status(502))
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.variables(ACS5_2023)
    assert caught.value.retryable and caught.value.issues[0].product == ACS5_2023
    assert "after 3 attempts" in str(caught.value)
    assert service.count(VARIABLES) == 3
    assert len(cat.variables(ACS5_2023)) == 78  # not remembered: read again
    assert service.count(VARIABLES) == 4


def test_retries_wait_as_retry_after_says_else_back_off_with_jitter_on_the_injected_clock():
    clock = VirtualClock()
    cat, service, _ = catalog(clock=clock, retries=3)
    cat.products()
    service.script(VARIABLES, status(503, retry_after="7"), status(503, retry_after="9999"), status(503))
    cat.variables(ACS5_2023)
    waits = clock.slept
    assert waits[0] == 7.0 and waits[1] == 120.0 and 2.0 <= waits[2] <= 4.0


def test_a_document_of_the_wrong_shape_is_reported_after_one_send_and_not_remembered():
    cat, service, _ = catalog(retries=3)
    cat.products()
    service.script(VARIABLES, document({"variables": [1]}))
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.variables(ACS5_2023)
    assert not caught.value.retryable and service.count(VARIABLES) == 1
    message = str(caught.value)
    assert message == "The variable list of acs/acs5@2023 is not in the expected form: it has no table of variables."
    assert len(cat.variables(ACS5_2023)) == 78 and service.count(VARIABLES) == 2  # not remembered


def test_a_failure_that_will_not_pass_is_reported_once_and_not_remembered():
    cat, service, _ = catalog(retries=3)
    cat.products()
    service.script(VARIABLES, HttpResponse(301, (("Location", "https://example.invalid/"),), b""))
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.variables(ACS5_2023)
    assert not caught.value.retryable and "redirect" in str(caught.value)
    assert service.count(VARIABLES) == 1  # not retried
    assert len(cat.variables(ACS5_2023)) == 78  # nor remembered


def test_a_certificate_failure_is_final_and_not_remembered(monkeypatch):
    from cendat.engine.replies import decode_reply

    cat, service, transport = catalog(http=True)
    cat.products()
    original = transport.send
    failed = []

    def once(request, context):
        if request.endpoint == "variables" and not failed:
            failed.append(request)
            return decode_reply(expects="document", error="certificate")
        return original(request, context)

    monkeypatch.setattr(transport, "send", once)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.variables(ACS5_2023)
    assert not caught.value.retryable and "certificate_unverified" in str(caught.value)
    assert len(failed) == 1 and service.count(VARIABLES) == 0
    assert len(cat.variables(ACS5_2023)) == 78  # a corrected environment works without a refresh


# --------------------------------------------------------------------------
# Generations
# --------------------------------------------------------------------------


def test_refresh_starts_a_new_generation_and_reads_everything_again():
    cat, service, _ = catalog()
    first = cat.variables(ACS5_2023)
    assert cat.refresh() == 2 and cat.generation == 2
    second = cat.variables(ACS5_2023)
    assert service.count(VARIABLES) == 2 and first == second and first is not second
    listing = cat.search("variables", products=ACS5_2023, patterns="B01001")
    assert listing.generation == 2


def test_a_pinned_snapshot_keeps_reading_its_generation_while_the_catalog_reads_the_new_one():
    cat, service, _ = catalog()
    snap = cat.snapshot()
    first = snap.variables(ACS5_2023)
    cat.refresh()
    assert snap.generation == 1 and cat.generation == 2
    assert snap.variables(ACS5_2023) is first and service.count(VARIABLES) == 1
    assert cat.variables(ACS5_2023) is not first and service.count(VARIABLES) == 2
    assert snap.search("groups", products=ACS5_2023).generation == 1
    assert cat.snapshot(1).variables(ACS5_2023) is first
    assert snap.refresh() == 3 and snap.generation == 1


def test_a_generation_no_one_holds_any_more_cannot_be_pinned():
    import gc

    cat, _, _ = catalog()
    cat.refresh()
    gc.collect()
    with pytest.raises(MetadataUnavailableError):
        cat.snapshot(1)
    with pytest.raises(QueryError):
        cat.snapshot("1")
    assert cat.snapshot(2).generation == 2


def test_values_handed_out_are_immutable():
    import dataclasses

    cat, _, _ = catalog()
    products = cat.products()
    variables = cat.variables(ACS5_2023)
    listing = cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert isinstance(products, tuple) and isinstance(variables, tuple)
    for value in (products[0], variables[0], listing, listing[0], cat.group_schema(ACS5_2023, "B01001")):
        with pytest.raises((dataclasses.FrozenInstanceError, AttributeError, TypeError)):
            value.name = "changed"
    with pytest.raises(TypeError):
        variables[0].labels["x"] = "y"


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------


def test_search_over_the_recorded_metadata_against_hand_worked_answers():
    cat, service, _ = catalog(serve_recorded(MetadataService()))
    found = cat.search("products", patterns="5-Year", years=[2022, 2023])
    assert [r.ref for r in found] == [ProductRef(dataset="acs/acs5", vintage=2022), ProductRef(dataset="acs/acs5", vintage=2023)]
    assert dict(found.filters) == {"logic": "all", "match_in": "title", "patterns": '["5-Year"]', "years": "[2022, 2023]"}
    assert [r.ref.dataset for r in cat.search("products", patterns="^Decennial")] == ["dec/dhc"]
    assert [str(r.ref) for r in cat.search("products", patterns="demographic", match_in="desc")] == ["acs/acs5@2022",
                                                                                                      "acs/acs5@2023"]
    assert [str(r.ref) for r in cat.search("products", patterns=["quarters", "microdata"], logic="any",
                                           match_in="desc")] == ["acs/acs1/pums@2022", "dec/dhc@2020"]
    groups = cat.search("groups", products=[ProductRef(dataset="acs/acs5", vintage=2023)], patterns="income")
    assert [g.name for g in groups] == ["B19013"]
    variables = cat.search("variables", products=ProductRef(dataset="acs/acs5", vintage=2023), patterns=["male", "under 5"],
                           logic=any, groups=["B01001"])
    assert {v.name for v in variables} >= {"B01001_002E", "B01001_003E"} and len(variables) < 50
    by_name = cat.search("variables", products=ProductRef(dataset="acs/acs5", vintage=2023), patterns="^B19013_",
                         match_in="name")
    assert [v.name for v in by_name] == ["B19013_001E"]
    assert service.count("/data/2023/acs/acs5/variables.json") == 1
    levels = cat.search("levels", products=ProductRef(dataset="dec/dhc", vintage=2020), patterns="^urban/rural$")
    assert [r.level.sumlev for r in levels] == ["085", "090"] and levels.names == ("085", "090")


def test_searching_groups_never_reads_variables_and_a_failure_keeps_what_was_read():
    cat, service, _ = catalog()
    cat.search("groups", products=[ACS5_2022, ACS5_2023])
    assert service.count(VARIABLES) == 0 and service.count(path_of(ACS5_2022, "variables.json")) == 0
    service.serve(path_of(ACS5_2022, "variables.json"), status(503))
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.search("variables", products=[ACS5_2022, ACS5_2023], patterns="B0100")
    partial = caught.value.partial
    assert isinstance(partial, Listing) and partial.products == (ACS5_2023,) and len(partial) == 3


def test_search_refuses_an_unknown_match_in_a_refused_pattern_and_a_misplaced_filter_before_reading():
    cat, service, _ = catalog()
    with pytest.raises(QueryError) as caught:
        cat.search("variables", products=ACS5_2023, match_in="title")
    assert caught.value.issues[0].code == "query.bad_value"
    with pytest.raises(QueryError) as caught:
        cat.search("variables", products=ACS5_2023, patterns="(a|b)*")
    assert caught.value.issues[0].code == "query.bad_pattern"
    with pytest.raises(QueryError):
        cat.search("groups", products=ACS5_2023, years=2023)
    with pytest.raises(QueryError):
        cat.search("levels")
    assert service.count() == 0


def test_a_search_that_uses_up_its_time_budget_on_the_injected_clock_stops():
    clock = VirtualClock()
    cat, _, _ = catalog(clock=clock)
    cat.variables(ACS5_2023)
    original = clock.monotonic
    ticks = iter(range(10_000))

    clock.monotonic = lambda: original() + next(ticks)  # a second per look at the clock
    with pytest.raises(QueryError) as caught:
        cat.search("variables", products=ACS5_2023, patterns="B")
    assert caught.value.issues[0].code == "query.pattern_too_slow"


def test_a_cancelled_search_stops():
    from cendat.contracts import OperationCancelled
    from cendat.engine import CancelToken

    cat, service, _ = catalog()
    token = CancelToken()
    token.cancel()
    with pytest.raises(OperationCancelled):
        cat.search("variables", products=ACS5_2023, cancel=token)
    assert service.count() == 0


# --------------------------------------------------------------------------
# codes
# --------------------------------------------------------------------------


def test_codes_of_a_level_with_names_and_parent_paths_in_order():
    cat, _, _ = catalog()
    listing = cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert [(r.code, r.name, r.parents) for r in listing] == [
        ("001", "County 10/001", (("state", "10"),)), ("003", "County 10/003", (("state", "10"),)),
        ("005", "County 10/005", (("state", "10"),))]
    assert listing.products == (ACS5_2023,) and listing.generation == 1 and listing.kind == "codes"
    assert [r.code for r in cat.codes(ACS5_2023, STATE)] == ["10", "44", "72"]
    named = cat.codes(ACS5_2023, COUNTY, within={"state": ["10", "44"]}, pattern="/00[57]$")
    assert [(r.parents[0][1], r.code) for r in named] == [("10", "005"), ("44", "005"), ("44", "007")]
    assert dict(named.filters)["pattern"] == "/00[57]$"


def test_a_code_that_exists_under_two_parents_is_two_records():
    cat, service, _ = catalog()
    listing = cat.codes(ACS5_2023, COUNTY, within={"state": ["10", "44"]})
    ones = [r for r in listing if r.code == "001"]
    assert [r.parents for r in ones] == [(("state", "10"),), (("state", "44"),)]
    assert listing.names.count("001") == 1 and len(listing) == 7
    assert service.count(path_of(ACS5_2023)) == 1  # one request: a list of states at the last parent


def test_codes_under_an_open_parent_the_level_lets_stay_a_wildcard_and_one_it_does_not():
    cat, service, _ = catalog()
    tracts = cat.codes(ACS5_2023, TRACT, within={"state": "72"})
    assert [(r.parents, r.code) for r in tracts] == [
        ((("state", "72"), ("county", "001")), "000100"), ((("state", "72"), ("county", "009")), "000100"),
        ((("state", "72"), ("county", "009")), "000200")]
    assert service.count(path_of(ACS5_2023)) == 1  # the county left a wildcard
    listed = cat.codes(LISTED, TRACT, within={"state": "72"})
    assert [r.code for r in listed] == ["000100", "000100", "000200"]
    assert service.count(path_of(LISTED)) == 3  # the counties listed first, then each county's tracts
    every = cat.codes(LISTED, TRACT)
    assert len(every) == 16


def test_codes_refuse_a_within_that_is_not_a_parent_and_an_unknown_level():
    cat, _, _ = catalog()
    with pytest.raises(ScopeError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"tract": "000100"})
    assert caught.value.issues[0].code == "scope.key_not_in_hierarchy"
    with pytest.raises(SelectionError):
        cat.codes(ACS5_2023, LevelRef(name="county", sumlev="155", requires=("state", "place")))
    with pytest.raises(QueryError):
        cat.codes(ACS5_2023, "county")
    with pytest.raises(QueryError) as caught:
        cat.codes(ACS5_2023, COUNTY, pattern="(a+)+")
    assert caught.value.issues[0].code == "query.bad_pattern"


def test_no_match_is_an_empty_listing_and_is_remembered():
    cat, service, _ = catalog()
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "99"})) == 0  # HTTP 204
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "99"})) == 0
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "10"}, pattern="nowhere")) == 0
    assert service.count(path_of(ACS5_2023)) == 2


def test_two_levels_with_one_name_are_told_apart_by_their_parents():
    service = MetadataService()
    geography = {"fips": [{"name": "state", "geoLevelDisplay": "040"},
                          {"name": "county", "geoLevelDisplay": "050", "requires": ["state"], "wildcard": ["state"]},
                          {"name": "place", "geoLevelDisplay": "160", "requires": ["state"]},
                          {"name": "county", "geoLevelDisplay": "155", "requires": ["state", "place"]}]}
    service.serve(path_of(ACS5_2023, "geography.json"), document(geography))
    service.serve(path_of(ACS5_2023), document([["NAME", "state", "place", "county"], ["Part of Kent", "10", "01000", "001"]]),
                  params={"get": "NAME", "for": "county:*", "in": "state:10 place:01000"})
    cat, _, _ = catalog(service)
    part = LevelRef(name="county", sumlev="155", requires=("state", "place"))
    levels = cat.search("levels", products=ACS5_2023, patterns="^county$")
    assert [r.level for r in levels] == [COUNTY, part]
    listing = cat.codes(ACS5_2023, part, within={"state": "10", "place": "01000"})
    assert [(r.level, r.code, r.name, r.parents) for r in listing] == [
        (part, "001", "Part of Kent", (("state", "10"), ("place", "01000")))]
    assert [r.level for r in cat.codes(ACS5_2023, COUNTY, within={"state": "10"})] == [COUNTY] * 3


def test_a_microdata_product_without_name_names_codes_from_the_geography_variables_labels():
    service = serve_recorded(MetadataService())
    pums = path_of(PUMS_2022)
    rows = [["ST", "state"], ["10", "10"], ["10", "10"], ["44", "44"], ["44", "44"], ["44", "44"]]
    service.serve(pums, document(rows), params={"get": "ST", "for": "state:*"})
    puma = [["AGEP", "state", "public use microdata area"], ["30", "10", "00100"], ["41", "10", "00100"],
            ["7", "10", "00200"]]
    service.serve(pums, document(puma), params={"get": "AGEP", "for": "public use microdata area:*", "in": "state:10"})
    cat, _, _ = catalog(service)
    state = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "state")
    assert [(r.code, r.name) for r in cat.codes(PUMS_2022, state)] == [("10", "Delaware/DE"), ("44", "Rhode Island/RI")]
    area = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "public use microdata area")
    listing = cat.codes(PUMS_2022, area, within={"state": "10"})
    # No variable of a public use microdata area is known (the labels of PUMA name nothing): names are None.
    assert [(r.code, r.name) for r in listing] == [("00100", None), ("00200", None)]


def test_a_microdata_state_variable_is_chosen_in_order_and_its_labels_name_codes_by_number():
    service = serve_recorded(MetadataService())
    variables = {"for": {"label": "f", "predicateOnly": True}, "AGEP": {"label": "Age"},
                 "GESTFIPS": {"label": "State", "values": {"item": {"1": "Alabama", "10": "Delaware"}}},
                 "HG_FIPS": {"label": "State", "values": {"item": {"01": "AL"}}},
                 "PUMA": {"label": "Area", "values": {"item": {"00100": "Public use microdata area codes",
                                                               "00200": "Public use microdata area codes"}}},
                 "REGION": {"label": "Region", "values": {"item": {"1": "Northeast"}}}}
    service.serve(path_of(PUMS_2022, "variables.json"), document({"variables": variables}))
    service.serve(path_of(PUMS_2022), document([["GESTFIPS", "state"], ["1", "01"], ["10", "10"], ["11", "11"]]),
                  params={"get": "GESTFIPS", "for": "state:*"})
    service.serve(path_of(PUMS_2022), document([["REGION", "region"], ["1", "1"], ["3", "3"]]),
                  params={"get": "REGION", "for": "region:*"})
    cat, _, _ = catalog(service)
    level = {r.level.name: r.level for r in cat.levels(PUMS_2022)}
    assert [(r.code, r.name) for r in cat.codes(PUMS_2022, level["state"])] == [
        ("01", "Alabama"), ("10", "Delaware"), ("11", None)]
    assert [(r.code, r.name) for r in cat.codes(PUMS_2022, level["region"])] == [("1", "Northeast"), ("3", None)]


def test_labels_that_are_all_one_text_name_nothing():
    from cendat.engine.catalog import _label_namer

    assert _label_namer((("00100", "Public use microdata area codes"), ("00200", "Public use microdata area codes"))) is None
    assert _label_namer(()) is None
    name = _label_namer((("1", "Male"), ("2", "Female")))
    assert name("1") == "Male" and name("01") == "Male" and name("3") is None and name("A") is None


def test_a_microdata_product_with_name_lists_each_place_once():
    cat, _, _ = catalog()
    listing = cat.codes(MICRO, COUNTY, within={"state": "44"})  # 003 and 007 hold two rows each
    assert [(r.code, r.name) for r in listing] == [("001", "County 44/001"), ("003", "County 44/003"),
                                                   ("005", "County 44/005"), ("007", "County 44/007")]


def test_a_lookup_reply_that_fails_the_lookup_check_is_retried_then_retryable():
    service = MetadataService()
    bad = document([["NAME", "state", "county"], ["x", "10", "001"], ["x", "10", "001"]])
    service.serve(path_of(ACS5_2023), bad, params={"get": "NAME", "for": "county:*", "in": "state:10"})
    cat, _, _ = catalog(service, retries=1)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert caught.value.retryable and "more than once" in str(caught.value)
    assert service.count(path_of(ACS5_2023)) == 2


@BOTH
def test_codes_need_a_key_and_a_refused_key_is_reported_and_not_remembered(http):
    cat, service, _ = catalog(http=http, key=False)
    with pytest.raises(CredentialError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert caught.value.issues[0].code == "credential.missing"
    assert service.count(path_of(ACS5_2023)) == 0
    good, wrong = Credential(TEST_KEY), Credential("f" * 40)
    keys = [wrong]
    service = MetadataService(accepted_keys={TEST_KEY})
    from cendat.testing.http import http_transport

    transport = http_transport(service)[0] if http else FakeTransport(service)
    cat = MetadataCatalog(transport, clock=VirtualClock(), credential=lambda: keys[0], held=lambda: tuple(keys))
    with pytest.raises(CredentialError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert caught.value.issues[0].code == "credential.invalid"
    assert service.count(path_of(ACS5_2023)) == 1  # a refused key is not sent again
    keys[0] = good
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "10"})) == 3


@pytest.fixture
def budget(monkeypatch):
    """Set the budget of requests of one codes() call."""
    from cendat.engine import catalog as module

    return lambda n: monkeypatch.setattr(module, "MAX_CODE_REQUESTS", n)


def _listings(service, product):
    return service.count(path_of(product))


def test_one_budget_counts_every_request_of_a_call_parents_included(budget):
    # The tracts of every state of a product whose tracts need their county
    # named: 1 listing of states, 3 of counties, then 9 of tracts.
    budget(12)
    cat, service, _ = catalog()
    with pytest.raises(QueryError) as caught:
        cat.codes(LISTED, TRACT)
    assert caught.value.issues[0].code == "query.too_large" and caught.value.issues[0].field == "within"
    assert _listings(service, LISTED) == 4  # the tracts were refused before any was sent
    budget(13)
    cat, service, _ = catalog()
    assert len(cat.codes(LISTED, TRACT)) == 16 and _listings(service, LISTED) == 13
    budget(1)  # every listing is remembered now: it costs nothing
    assert len(cat.codes(LISTED, TRACT)) == 16 and _listings(service, LISTED) == 13
    budget(4)  # the counties of state 44, then its four counties' tracts: five
    fresh, service, _ = catalog()
    with pytest.raises(QueryError):
        fresh.codes(LISTED, TRACT, within={"state": "44"})
    assert _listings(service, LISTED) == 1


def test_a_parent_the_product_cannot_list_is_scope_parent_not_listable():
    service = MetadataService()
    service.serve(path_of(ACS5_2023, "geography.json"),
                  document({"fips": [{"name": "tract", "geoLevelDisplay": "140", "requires": ["state", "county"]}]}))
    cat, _, _ = catalog(service)
    with pytest.raises(ScopeError) as caught:
        cat.codes(ACS5_2023, TRACT)
    assert caught.value.issues[0].code == "scope.parent_not_listable"


def test_a_levels_record_is_public_and_an_unknown_level_is_a_selection_error():
    cat, service, _ = catalog(serve_recorded(MetadataService()))
    tract = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
    for reader in (cat, cat.snapshot()):
        record = reader.level_record(ACS5_2023, tract)
        assert record.level == tract and record.wildcard == ("county",) and record.product == ACS5_2023
        with pytest.raises(SelectionError) as caught:
            reader.level_record(ACS5_2023, LevelRef(name="tract", sumlev="140", requires=("state",)))
        assert [i.code for i in caught.value.issues] == ["selection.unknown_level"]
    with pytest.raises(QueryError):
        cat.level_record(ACS5_2023, "tract")
    with pytest.raises(SelectionError) as caught:
        cat.level_record(ProductRef(dataset="no/such", vintage=2023), tract)
    assert [i.code for i in caught.value.issues] == ["selection.unknown_product"]


def test_the_level_that_lists_a_parent_is_the_one_whose_own_parents_are_those_above_it():
    cat, service, _ = catalog(serve_recorded(MetadataService()))
    tract = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
    for reader in (cat, cat.snapshot()):
        assert reader.parent_level(ACS5_2023, tract, "state") == LevelRef(name="state", sumlev="040")
        assert reader.parent_level(ACS5_2023, tract, "county") == LevelRef(name="county", sumlev="050",
                                                                           requires=("state",))
    for bad in ("tract", "place", 3):
        with pytest.raises(QueryError):
            cat.parent_level(ACS5_2023, tract, bad)
    # The geography of pdb/tract 2015 as the service wrote it: neither parent
    # has a level of its own, so neither can be listed, and codes() says so.
    service = MetadataService()
    service.serve(path_of(LISTED, "geography.json"),
                  document({"fips": [{"name": "tract", "geoLevelId": "140", "requires": ["state", "county"]}]}))
    cat, _, _ = catalog(service)
    level = LevelRef(name="tract", requires=("state", "county"))
    assert cat.parent_level(LISTED, level, "state") is None and cat.parent_level(LISTED, level, "county") is None
    with pytest.raises(ScopeError):
        cat.codes(LISTED, level, within={"state": "44"})


def test_the_listing_column_is_the_column_codes_asks_for_and_sends_no_data_request():
    entries = {"B01001_001E": {"label": "Total"}, "for": {"label": "f", "predicateOnly": True}}
    for extra, column in ((("GEO_TTL", "GEO_ID"), "GEO_TTL"), (("GEONAME",), "GEONAME"), (("GEO_ID",), "GEO_ID"),
                          ((), "B01001_001E"), (("NAME", "GEO_TTL"), "NAME")):
        service = MetadataService()
        service.serve(path_of(LISTED, "variables.json"),
                      document({"variables": {**entries, **{n: {"label": n} for n in extra}}}))
        cat, _, _ = catalog(service)
        assert cat.listing_column(LISTED, COUNTY) == column and cat.snapshot().listing_column(LISTED, COUNTY) == column
        assert service.count(path_of(LISTED)) == 0
    cat, _, _ = catalog(serve_recorded(MetadataService()))
    state, puma = (next(r.level for r in cat.levels(PUMS_2022) if r.level.name == name)
                   for name in ("state", "public use microdata area"))
    assert cat.listing_column(PUMS_2022, state) == "ST" and cat.listing_column(PUMS_2022, puma) == "AGEP"
    with pytest.raises(SelectionError):
        cat.listing_column(PUMS_2022, COUNTY)


# --------------------------------------------------------------------------
# What the app can learn before running
# --------------------------------------------------------------------------


def test_identifiers_give_one_answer_whatever_is_already_in_memory():
    # The real shape of an ACS variable list: NAME is only an attribute of GEO_ID.
    geo = {"label": "Geography", "predicateType": "string", "group": "B01001", "limit": 0, "attributes": "NAME"}
    total = {"label": "Estimate!!Total:", "predicateType": "int", "group": "B01001", "attributes": "B01001_001M"}
    for with_groups in (True, False):
        service = MetadataService()
        service.serve(VARIABLES, document({"variables": {"GEO_ID": geo, "B01001_001E": total}}))
        service.serve(path_of(ACS5_2023, "groups/B01001.json"),
                      document({"variables": {"B01001_001E": {"label": "Total", "predicateType": "int"}}}))
        if not with_groups:
            service.serve(path_of(ACS5_2023, "groups.json"), document({"groups": []}))
        cold, _, _ = catalog(service)
        before = cold.identifiers(ACS5_2023, COUNTY)
        warm, _, _ = catalog(service)
        warm.variables(ACS5_2023)
        if with_groups:
            warm.group_schema(ACS5_2023, "B01001")
        after = warm.identifiers(ACS5_2023, COUNTY)
        assert before == after == ("NAME", "GEO_ID") == cold.identifiers(ACS5_2023, COUNTY)


def test_identifiers_from_a_group_document_that_lists_both_cost_no_variable_list_and_one_that_lists_geo_id_only():
    cat, service, _ = catalog()
    assert cat.identifiers(ACS5_2023, COUNTY) == ("NAME", "GEO_ID")
    assert service.count(VARIABLES) == 0 and service.count() == 4  # data.json, geography, groups, the group's document
    cat.variables(ACS5_2023)
    assert cat.identifiers(ACS5_2023, COUNTY) == ("NAME", "GEO_ID")
    # A group document listing GEO_ID only, NAME nowhere (zbp, ecnsize when measured).
    service = MetadataService()
    service.serve(path_of(ACS5_2023, "groups/B01001.json"),
                  document({"variables": {"GEO_ID": {"label": "Geography", "predicateType": "string"},
                                          "B01001_001E": {"label": "Total", "predicateType": "int"}}}))
    service.serve(VARIABLES, document({"variables": {"B01001_001E": {"label": "Total"}}}))
    cat, _, _ = catalog(service)
    assert cat.identifiers(ACS5_2023, TRACT) == ("GEO_ID",)
    cat.variables(ACS5_2023)
    assert cat.identifiers(ACS5_2023, TRACT) == ("GEO_ID",) and service.count(VARIABLES) == 1


def test_identifiers_of_a_product_without_groups_or_of_microdata_read_the_variable_list():
    service = serve_recorded(MetadataService())
    cat, _, _ = catalog(service)
    state = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "state")
    assert cat.identifiers(PUMS_2022, state) == ()
    assert service.count(path_of(PUMS_2022, "variables.json")) == 1
    cat2, service2, _ = catalog()
    assert cat2.identifiers(LISTED, COUNTY) == ("NAME", "GEO_ID")
    assert service2.count(path_of(LISTED, "groups.json")) == 1 and service2.count(path_of(LISTED, "variables.json")) == 1
    with pytest.raises(SelectionError):
        cat2.identifiers(LISTED, LevelRef(name="block", requires=("state",)))


def test_codes_parent_paths_and_wildcards_are_written_as_the_api_reads_them():
    cat, _, transport = catalog()
    cat.codes(ACS5_2023, TRACT, within={"state": ["10", "44"], "county": ALL})
    urls = sorted(s.url for s in transport.sends() if s.endpoint == "data")
    assert urls == [
        "https://api.census.gov/data/2023/acs/acs5?get=NAME&for=tract:*&in=state:10%20county:*",
        "https://api.census.gov/data/2023/acs/acs5?get=NAME&for=tract:*&in=state:44%20county:*",
    ]


def test_settings_set_the_budget_of_every_send():
    service = MetadataService()
    cat = MetadataCatalog(FakeTransport(service), settings=RunSettings(retries=0, timeout=5.0, deadline=9.0),
                          clock=VirtualClock())
    cat.products()
    service.script(VARIABLES, status(503))
    with pytest.raises(MetadataUnavailableError):
        cat.variables(ACS5_2023)
    assert service.count(VARIABLES) == 1
    with pytest.raises(TypeError):
        MetadataCatalog(FakeTransport(service), settings={"retries": 1})


# --------------------------------------------------------------------------
# The rest of the rules
# --------------------------------------------------------------------------


def test_a_metadata_reply_with_no_content_is_retried_like_a_malformed_one():
    cat, service, _ = catalog(retries=1)
    cat.products()
    service.script(VARIABLES, status(204))
    assert len(cat.variables(ACS5_2023)) == 78 and service.count(VARIABLES) == 2


def test_a_defect_in_the_transport_is_an_answer_for_the_waiters_not_a_hang(monkeypatch):
    cat, service, transport = catalog()

    def broken(request, context):
        raise RuntimeError("a defect")

    monkeypatch.setattr(transport, "send", broken)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.products()
    assert not caught.value.retryable and "internal error" in str(caught.value)
    assert cat.supervisor.wait_until(lambda state, acts: not acts, 5.0)


def test_a_listing_the_service_refuses_is_final_and_a_level_it_cannot_name_is_refused():
    service = MetadataService()
    service.serve(path_of(ACS5_2023), HttpResponse(400, (("Content-Type", "text/plain"),),
                                                   b"error: unknown/unsupported geography hierarchy"),
                  params={"get": "NAME", "for": "county:*", "in": "state:10"})
    cat, _, _ = catalog(service)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert not caught.value.retryable and service.count(path_of(ACS5_2023)) == 1
    service = MetadataService()
    odd = LevelRef(name="a//b", sumlev="999")
    service.serve(path_of(ACS5_2023, "geography.json"), document({"fips": [{"name": "a//b", "geoLevelDisplay": "999"}]}))
    cat, _, _ = catalog(service)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.codes(ACS5_2023, odd)
    assert not caught.value.retryable and service.count(path_of(ACS5_2023)) == 0


def test_a_microdata_level_without_a_geography_variable_lists_codes_without_names():
    service = serve_recorded(MetadataService())
    service.serve(path_of(PUMS_2022), document([["AGEP", "region"], ["30", "1"], ["41", "1"], ["7", "3"]]),
                  params={"get": "AGEP", "for": "region:*"})
    cat, _, _ = catalog(service)
    region = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "region")
    assert [(r.code, r.name) for r in cat.codes(PUMS_2022, region)] == [("1", None), ("3", None)]
    bad = document([["AGEP"], ["30"]])
    service.serve(path_of(PUMS_2022), bad, params={"get": "AGEP", "for": "region:*"})
    cat, _, _ = catalog(service, retries=0)
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.codes(PUMS_2022, region)
    assert caught.value.retryable


def test_a_microdata_product_with_no_variable_to_ask_for_cannot_list_codes():
    service = serve_recorded(MetadataService())
    service.serve(path_of(PUMS_2022, "variables.json"), document({"variables": {"for": {"label": "f", "predicateOnly": True}}}))
    cat, _, _ = catalog(service)
    region = next(r.level for r in cat.levels(PUMS_2022) if r.level.name == "region")
    with pytest.raises(MetadataUnavailableError) as caught:
        cat.codes(PUMS_2022, region)
    assert not caught.value.retryable


def test_identifiers_read_the_variable_list_when_the_first_groups_document_does_not_list_both():
    service = MetadataService()
    service.serve(path_of(ACS5_2023, "groups/B01001.json"),
                  document({"variables": {"B01001_001E": {"label": "Total", "predicateType": "int"}}}))
    cat, _, _ = catalog(service)
    assert cat.identifiers(ACS5_2023, COUNTY) == ("NAME", "GEO_ID")
    assert service.count(VARIABLES) == 1


def test_the_catalog_and_its_snapshot_say_their_generation_and_close_leaves_an_engines_register_alone():
    from cendat.engine.supervisor import Supervisor

    supervisor = Supervisor(2)
    cat, _, _ = catalog(supervisor=supervisor)
    assert repr(cat) == "MetadataCatalog(generation=1)" and repr(cat.snapshot()) == "CatalogSnapshot(generation=1)"
    assert cat.supervisor is supervisor and cat.close() == () and supervisor.state == "open"


def test_an_aggregate_product_names_its_codes_from_the_column_its_metadata_offers():
    # LISTED has no groups, so what it offers is read from its variable list.
    entries = {"B01001_001E": {"label": "Total"}, "for": {"label": "f", "predicateOnly": True}}
    for extra, column, named in ((("GEO_TTL", "GEO_ID"), "GEO_TTL", True), (("GEONAME",), "GEONAME", True),
                                 (("GEO_ID",), "GEO_ID", False), ((), "B01001_001E", False)):
        service = MetadataService()
        service.serve(path_of(LISTED, "variables.json"),
                      document({"variables": {**entries, **{n: {"label": n} for n in extra}}}))
        service.serve(path_of(LISTED), document([[column, "state", "county"], ["Kent County", "10", "001"]]),
                      params={"get": column, "for": "county:*", "in": "state:10"})
        cat, _, _ = catalog(service)
        listing = cat.codes(LISTED, COUNTY, within={"state": "10"})
        assert [(r.code, r.name) for r in listing] == [("001", "Kent County" if named else None)], column


def test_a_listing_of_geo_id_through_the_fake_service_has_one_place_a_row_and_no_names():
    service = MetadataService()
    service.serve(path_of(LISTED, "variables.json"), document({"variables": {"GEO_ID": {"label": "Geography"}}}))
    cat, _, _ = catalog(service)
    assert [(r.code, r.name) for r in cat.codes(LISTED, COUNTY, within={"state": "10"})] == [
        ("001", None), ("003", None), ("005", None)]


def test_a_listing_reply_over_its_ceiling_is_too_large_and_not_remembered(monkeypatch):
    from cendat.engine import catalog as module

    cat, service, _ = catalog()
    monkeypatch.setattr(module, "MAX_LISTING_BYTES", 40)
    with pytest.raises(QueryError) as caught:
        cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    issue = caught.value.issues[0]
    assert issue.code == "query.too_large" and issue.field == "within" and "name more of the parents" in issue.message
    assert service.count(path_of(ACS5_2023)) == 1  # not retried
    monkeypatch.setattr(module, "MAX_LISTING_BYTES", 64 * 1024 * 1024)
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "10"})) == 3 and service.count(path_of(ACS5_2023)) == 2


def test_the_listing_ceiling_is_the_smaller_of_its_own_and_the_settings_and_documents_keep_the_settings():
    from cendat.contracts import Budgets

    service = MetadataService()
    seen = []
    transport = FakeTransport(service)
    original = transport.send

    def send(request, context):
        seen.append((request.endpoint, context.max_reply_bytes))
        return original(request, context)

    transport.send = send
    cat = MetadataCatalog(transport, settings=RunSettings(budgets=Budgets(reply_bytes=100 * 1024 * 1024)),
                          clock=VirtualClock(), credential=Credential(TEST_KEY))
    cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    assert dict(seen) == {"catalog": 100 * 1024 * 1024, "geography": 100 * 1024 * 1024, "groups": 100 * 1024 * 1024,
                          "group": 100 * 1024 * 1024, "data": 64 * 1024 * 1024}


def test_a_remembered_listing_is_read_without_a_key():
    keys = [Credential(TEST_KEY)]
    service = MetadataService()
    cat = MetadataCatalog(FakeTransport(service), clock=VirtualClock(), credential=lambda: keys[0])
    first = cat.codes(ACS5_2023, COUNTY, within={"state": "10"})
    keys[0] = None
    assert cat.codes(ACS5_2023, COUNTY, within={"state": "10"}) == first
    with pytest.raises(CredentialError):
        cat.codes(ACS5_2023, COUNTY, within={"state": "44"})
    assert service.count(path_of(ACS5_2023)) == 1


def test_a_bad_generation_is_named_as_the_generation():
    cat, _, _ = catalog()
    with pytest.raises(QueryError) as caught:
        cat.snapshot("1")
    assert caught.value.issues[0].path == ("generation",)


def test_a_long_list_of_parent_codes_is_sent_in_bounded_requests_and_listed_in_full():
    from cendat.testing.world import World

    counties = {f"{i:04d}": ("000100",) for i in range(1200)}
    service = MetadataService(World(geography={"10": counties}))
    cat, _, transport = catalog(service)
    listing = cat.codes(ACS5_2023, TRACT, within={"state": "10", "county": sorted(counties)})
    sent = [s for s in transport.sends() if s.endpoint == "data"]
    lists = [dict(s.in_)["county"] for s in sent]
    assert len(sent) == 3 and max(len(c) for c in lists) <= 500 and sorted(c for chunk in lists for c in chunk) == sorted(counties)
    assert len(listing) == 1200 and {r.parents[1][1] for r in listing} == set(counties)
    assert len(cat.codes(ACS5_2023, TRACT, within={"state": "10", "county": sorted(counties)})) == 1200
    assert len([s for s in transport.sends() if s.endpoint == "data"]) == 3  # each list remembered


def test_a_list_of_long_codes_is_split_by_the_length_of_the_whole_url():
    from cendat.contracts import PlanPolicy
    from cendat.testing.world import World

    counties = {f"C{i:019d}": ("000100",) for i in range(200)}  # 20 characters each
    service = MetadataService(World(geography={"10": counties}))
    cat, _, transport = catalog(service)
    listing = cat.codes(ACS5_2023, TRACT, within={"state": "10", "county": sorted(counties)})
    lists = [dict(s.in_)["county"] for s in transport.sends() if s.endpoint == "data"]
    urls = [url for path, url in service.requests() if path == path_of(ACS5_2023)]
    # Each whole URL, the key included, within the planner's URL budget.
    assert len(lists) == 2 and all(len(url.encode("ascii")) <= PlanPolicy().url_budget for url in urls)
    assert len(listing) == 200


def test_the_requests_of_a_long_list_count_against_the_budget(budget):
    from cendat.testing.world import World

    budget(2)
    counties = {f"{i:04d}": ("000100",) for i in range(1200)}
    cat, service, _ = catalog(MetadataService(World(geography={"10": counties})))
    with pytest.raises(QueryError):
        cat.codes(ACS5_2023, TRACT, within={"state": "10", "county": sorted(counties)})
    assert service.count(path_of(ACS5_2023)) == 0
