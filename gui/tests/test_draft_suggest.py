"""Suggestions for the pane's fields, and what the pane says, over generated
lists."""

import pytest

from cendat.contracts import GroupRecord, LevelRef, ProductRecord, ProductRef, VariableRecord
from cendat.engine import CancelToken

from cendat_gui.draft import places
from cendat_gui.draft.compile import compile_draft, Known
from cendat_gui.draft.model import Draft, LevelChoice, Scope, StateChoice
from cendat_gui.draft.suggest import (
    VariableIndex,
    families,
    parse_years,
    search_variables,
    suggest_levels,
    suggest_products,
    suggest_vintages,
    suggest_within,
)
from cendat_gui.draft.words import needed, plural, within_summary


def _products():
    out = []
    for v in range(2009, 2024):
        out.append(ProductRecord.make(ref=ProductRef(dataset="acs/acs5", vintage=v), title=f"American Community Survey: 5-Year Estimates {v}"))
    for v in (2021, 2022, 2023):
        out.append(ProductRecord.make(ref=ProductRef(dataset="acs/acs1", vintage=v), title=f"ACS 1-Year Estimates {v}"))
        out.append(ProductRecord.make(ref=ProductRef(dataset="acs/acs5/subject", vintage=v), title="ACS 5-Year Subject Tables"))
        out.append(ProductRecord.make(ref=ProductRef(dataset="acs/acs1/pums", vintage=v), title="ACS 1-Year PUMS",
                                      kind="microdata"))
    out.append(ProductRecord.make(ref=ProductRef(dataset="dec/dhc", vintage=2020), title="Decennial DHC"))
    return out


FAMILIES = families(_products())


def test_products_are_grouped_as_families_with_their_vintages():
    acs5 = next(f for f in FAMILIES if f.dataset == "acs/acs5")
    assert acs5.vintages == tuple(range(2009, 2024)) and acs5.title.endswith("2023")


@pytest.mark.parametrize("text, first", [("acs/acs5", "acs/acs5"), ("acs5", "acs/acs5"), ("5-year", "acs/acs5"),
                                         ("subject", "acs/acs5/subject"), ("pums", "acs/acs1/pums"), ("dec", "dec/dhc")])
def test_a_product_by_path_or_words(text, first):
    found = suggest_products(text, FAMILIES)
    assert found and found[0].value == first
    assert "2009 to 2023" in next(s.meta for s in found if s.value == "acs/acs5") if first == "acs/acs5" else True


def test_no_product_matches_nonsense():
    assert suggest_products("zzz", FAMILIES) == [] and suggest_products("  ", FAMILIES) == []


def test_vintages_a_year_or_a_range_of_the_familys_vintages():
    have = tuple(range(2009, 2024))
    assert parse_years("2019-2023") == [2019, 2020, 2021, 2022, 2023] and parse_years("2019 to 2021") == [2019, 2020, 2021]
    (add,) = suggest_vintages("2019-2023", have, (), "acs/acs5")
    assert add.value == (2019, 2020, 2021, 2022, 2023)
    add, no = suggest_vintages("2005-2010", have, (), "acs/acs5")
    assert add.value == (2009, 2010) and no.disabled and "2005 to 2008" in no.text
    assert [s.value for s in suggest_vintages("201", have, (2019,), "acs/acs5")][0] == (2019,)


LEVELS = (
    LevelRef(name="us", sumlev="010", requires=()),
    LevelRef(name="state", sumlev="040", requires=()),
    LevelRef(name="county", sumlev="050", requires=("state",)),
    LevelRef(name="county", sumlev="510", requires=("state", "congressional district")),
    LevelRef(name="county", sumlev="155", requires=("state", "place")),
    LevelRef(name="tract", sumlev="140", requires=("state", "county")),
    LevelRef(name="block group", sumlev="150", requires=("state", "county", "tract")),
) + tuple(LevelRef(name=f"generated level {k}", sumlev=f"9{k:02d}", requires=("state",)) for k in range(60))


def test_a_level_by_name_or_summary_level():
    assert suggest_levels("140", LEVELS, ())[0].value == LevelChoice("tract", ("state", "county"))
    assert suggest_levels("tract", LEVELS, ())[0].value.name == "tract"
    assert suggest_levels("block", LEVELS, ())[0].value.name == "block group"


def test_a_repeated_level_name_is_told_apart_by_its_parents():
    found = [s for s in suggest_levels("county", LEVELS, ()) if s.value.name == "county"]
    assert len(found) == 3
    assert len({s.value.key for s in found}) == 3  # three levels, never collapsed by name
    assert found[0].value.requires == ("state",)  # the plain one first
    assert all("one of 3 levels named county" in s.meta for s in found)
    assert {s.meta.split(" · ")[0] for s in found} == {"in state", "in state › congressional district", "in state › place"}
    chosen = (LevelChoice("county", ("state", "place")),)
    marked = [s for s in suggest_levels("county", LEVELS, chosen) if s.on]
    assert [s.value.requires for s in marked] == [("state", "place")]


def test_within_the_nation_a_state_by_name_abbreviation_or_code():
    assert suggest_within("United States", Scope())[0].value == ("us",)
    assert suggest_within("us", Scope())[0].value == ("us",)
    assert suggest_within("California", Scope())[0].value == ("state", "06")
    assert suggest_within("CA", Scope())[0].value == ("state", "06")
    assert suggest_within("06", Scope())[0].value == ("state", "06")
    assert suggest_within("new", Scope())[0].value[0] == "state"


def test_within_a_county_by_name_or_code_with_its_state():
    first = suggest_within("Kent", Scope())[0]
    assert first.value[0] == "county" and "Kent County" in first.text  # an exact name before Kentucky
    found = suggest_within("10001", Scope())
    assert found[0].value == ("county", "10", "001") and "DE" in found[0].text
    in_query = Scope("states", (StateChoice("10"),))
    kents = [s for s in suggest_within("Kent", in_query) if s.value[0] == "county"]
    assert kents[0].value[1] == "10"  # counties of states in the query first
    assert "narrows Delaware" in kents[0].meta


def test_a_complete_code_the_names_list_lacks_is_still_offered():
    assert "99" not in places.STATES
    (state,) = [s for s in suggest_within("99", Scope()) if s.value == ("state", "99")]
    assert "lacks" in state.meta
    assert ("county", "10", "999") in [s.value for s in suggest_within("10999", Scope())]


def test_the_names_list_is_the_reference_one():
    assert len(places.STATES) == 52 and len(places.COUNTIES) == 3222
    assert places.county_name("01", "001") == "Autauga County"
    assert places.postal("72") == "PR" and places.county_count("10") == 3


def _variables(n, product=ProductRef(dataset="acs/acs5", vintage=2023)):
    out = []
    for k in range(n):
        table = f"B{k // 50:05d}"
        name = f"{table}_{k % 50 + 1:03d}E"
        label = f"Estimate!!Total:!!Generated {k} {'household income' if k % 997 == 0 else 'people'}"
        out.append(VariableRecord(product=product, name=name, label=label, groups=(table,), attributes=(name[:-1] + "M",)))
        out.append(VariableRecord(product=product, name=name[:-1] + "M", label="Margin", groups=(table,),
                                  attribute_of=name))
    out.append(VariableRecord(product=product, name="for", label="Census API FIPS 'for' clause", predicate_only=True))
    groups = [GroupRecord(product=product, name=f"B{k:05d}", description=f"Generated table {k}") for k in range(n // 50)]
    return out, groups


@pytest.fixture(scope="module")
def index():
    variables, groups = _variables(30_000)
    return VariableIndex(variables, groups)


def test_the_search_form_leaves_out_margins_predicates_and_identifiers(index):
    assert len(index) == 30_000 and "for" not in index.names and not any(n.endswith("M") for n in index.names)
    assert index.estimates("B00001") == tuple(f"B00001_{k:03d}E" for k in range(1, 51))


def test_variables_by_identifier_or_by_words(index):
    found = search_variables(index, "B00002_001E")
    assert found.variables[0].value == ("variable", "B00002_001E")
    found = search_variables(index, "B00002")
    assert found.tables[0].value == ("table", "B00002") and found.more > 0
    found = search_variables(index, "household income")
    assert found.variables and all("household income" in s.text for s in found.variables)
    assert found.more == 31 - len(found.variables)


def test_matching_looks_at_its_cancel_token_and_stops_at_its_cap():
    class Counted:
        """A token that says cancelled from its second look on."""

        looks = 0

        @property
        def cancelled(self):
            self.looks += 1
            return self.looks > 1

    variables, groups = _variables(30_000)
    idx = VariableIndex(variables, groups)
    found = search_variables(idx, "people")  # a word in nearly every label: matching stops at its cap
    assert found.at_least and found.more == 1000 - len(found.variables)
    found = search_variables(idx, "B0")  # an identifier prefix of every record: the same
    assert found.at_least
    token = Counted()
    with pytest.raises(Exception) as caught:
        search_variables(idx, "B000", cancel=token)
    assert getattr(caught.value, "issues", None) and caught.value.issues[0].code == "operation.cancelled"
    assert token.looks == 2  # bounded: it stopped at the first look that said so
    stop = CancelToken()
    stop.cancel()
    with pytest.raises(Exception):
        VariableIndex(variables, groups, cancel=stop)


# --------------------------------------------------------------------------
# Words
# --------------------------------------------------------------------------

STATE = LevelChoice("state", (), "040")
COUNTY = LevelChoice("county", ("state",), "050")
TRACT = LevelChoice("tract", ("state", "county"), "140")
ZCTA = LevelChoice("zip code tabulation area", (), "860")


def test_the_scope_in_one_line():
    d = Draft(levels=(COUNTY,)).add_state("06").add_state("36")
    assert within_summary(d) == "Returns every county in California and New York: 120 counties."
    d = Draft(levels=(STATE, COUNTY)).add_county("10", "001").add_county("10", "003")
    assert within_summary(d) == "Returns Delaware and 2 counties in Delaware."
    d = Draft(levels=(TRACT,)).add_county("10", "001")
    assert within_summary(d) == "Returns tracts in the counties chosen in Delaware."
    d = Draft(levels=(ZCTA,)).add_state("10")
    assert "do not narrow" in within_summary(d)
    assert within_summary(Draft(levels=(STATE, COUNTY)).set_nation()) == (
        "Returns every state, DC and Puerto Rico and all counties in the nation.")
    assert within_summary(Draft(levels=(ZCTA,))) == "These levels are nationwide: no state is needed."
    assert within_summary(Draft()).startswith("Type a state")
    assert within_summary(Draft().add_state("99")).startswith("state 99")


def test_what_is_still_needed():
    c = compile_draft(Draft(dataset="acs/acs5", vintages=(2023,)), Known.nothing())
    assert needed(c) == "Choose a geography level"
    assert needed(compile_draft(Draft(), Known.nothing())) == "Choose a product"


def test_plurals():
    assert [plural(n) for n in ("county", "tract", "block group", "place", "state (or part)")] == [
        "counties", "tracts", "block groups", "places", "areas of the level state (or part)"]


def test_the_plan_in_words_says_what_each_figure_is():
    from types import SimpleNamespace

    from cendat_gui.draft.words import plan_lines

    summary = SimpleNamespace(requests_exact=2, requests_estimated=12, requests_by_kind=(("data", 2),),
                              resolve_sends=3, lookups_sent=1, sends_ceiling=48, retries=3, unplanned_partitions=0)
    assert plan_lines(summary) == [
        "2 requests planned (up to 12 if replies have to be divided or checked).",
        "Planned: 2 data.",
        "Making the plan sent 3 requests (metadata and place lists; 1 of them place lists).",
        "At most 48 sends in all with 3 retries each.",
    ]
    one = SimpleNamespace(requests_exact=1, requests_estimated=1, requests_by_kind=(), resolve_sends=0, lookups_sent=0,
                          sends_ceiling=4, retries=1, unplanned_partitions=2)
    assert plan_lines(one, ("Boundaries are not offered.",)) == [
        "1 request planned.", "Making the plan sent 0 requests (metadata and place lists).",
        "At most 4 sends in all with 1 retry each.", "2 groups of places are planned when the run lists them.",
        "Note: Boundaries are not offered."]


def _summary(**changes):
    from cendat.contracts import PlanSummary

    fields = dict(requests_by_kind=(("data", 2), ("lookup", 1)), requests_exact=3, requests_estimated=12,
                  data_requests=2, lookups_sent=1, unplanned_partitions=0, warnings=0, resolve_sends=3,
                  sends_ceiling=48, retries=3)
    fields.update(changes)
    return PlanSummary(**fields)


def test_a_plan_with_every_list_of_places_read_reads_as_before():
    from cendat_gui.draft.words import plan_lines

    assert plan_lines(_summary(lookups_failed=0), ("A note.",)) == [
        "3 requests planned (up to 12 if replies have to be divided or checked).",
        "Planned: 2 data, 1 place lists.",
        "Making the plan sent 3 requests (metadata and place lists; 1 of them place lists).",
        "At most 48 sends in all with 3 retries each.",
        "Note: A note.",
    ]


def test_a_plan_whose_lists_of_places_could_not_be_read_says_first_that_it_is_incomplete():
    from cendat_gui.draft.words import plan_lines

    notes = ("The list of county places in acs/acs5 2023 failed: the service was down. The requests for the places "
             "it would have listed are not counted in this plan.",)
    lines = plan_lines(_summary(lookups_failed=1, warnings=1), notes)
    assert lines == [
        "This preview is incomplete: 1 list of places could not be read, so the requests for the places in it are "
        "not counted.",
        "3 requests could be planned without it (up to 12 if replies have to be divided or checked).",
        "Could be planned: 2 data, 1 place lists.",
        "Making the plan sent 3 requests (metadata and place lists; 1 of them place lists).",
        "At most 48 sends in all for what could be planned, with 3 retries each.",
        "Note: " + notes[0],
    ]
    two = plan_lines(_summary(lookups_failed=2, requests_exact=0, requests_estimated=0, requests_by_kind=()))
    assert two[:2] == ["This preview is incomplete: 2 lists of places could not be read, so the requests for the "
                       "places in them are not counted.", "0 requests could be planned without them."]
    assert not any(line.startswith(("Planned:", "0 requests planned")) for line in two)


def test_a_summary_without_a_count_of_failed_lists_reads_as_complete():
    from types import SimpleNamespace

    from cendat_gui.draft.words import plan_lines

    summary = SimpleNamespace(requests_exact=1, requests_estimated=1)  # an engine whose summary has no such field
    assert plan_lines(summary) == ["1 request planned.", "Making the plan sent 0 requests (metadata and place lists)."]


def test_the_search_form_is_one_text_with_the_start_of_each_record(index):
    assert len(index.starts) == len(index.names) == 30_000
    for k in (0, 1, 4095, 4096, 29_999):
        record = index.record_text(k)
        assert record.startswith(index.names[k].lower() + "\x1e") and "\x1f" not in record
        assert index.record_at(index.starts[k] + 3) == k


def test_a_label_holding_a_separator_cannot_join_two_records():
    product = ProductRef(dataset="acs/acs5", vintage=2023)
    records = [VariableRecord(product=product, name="A_001E", label="one\x1ftwo\x1eB_002E"),
               VariableRecord(product=product, name="B_002E", label="three")]
    idx = VariableIndex(records)
    assert search_variables(idx, "B_002E").variables[0].value == ("variable", "B_002E")  # the identifier first
    assert [s.value for s in search_variables(idx, "two three").variables] == []  # never across two records
    assert idx.record_text(0) == "a_001e\x1eone two b_002e"
