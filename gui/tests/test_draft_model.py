"""The draft: its edits, and its JSON form read back as a file from a
stranger."""

import json

import pytest

from cendat.contracts import Clause, LevelRef

from cendat_gui.draft.model import (
    MAX_VARIABLES,
    NATION,
    OTHER,
    STATES,
    UNSET,
    Draft,
    DraftError,
    LevelChoice,
    Scope,
    StateChoice,
    read_draft,
)

COUNTY = LevelChoice("county", ("state",), "050")
#: A second level named "county", under other parents (as real products have).
COUNTY_IN_DISTRICT = LevelChoice("county", ("state", "congressional district"), "510")
TRACT = LevelChoice("tract", ("state", "county"), "140")


def full_draft():
    return (Draft().with_dataset("acs/acs5").add_vintages((2023, 2019, 2021)).add_level(COUNTY)
            .add_level(COUNTY_IN_DISTRICT).add_county("10", "003").add_county("10", "001").add_state("06")
            .add_table("B19013").add_variable("B01001_001E").with_options(attributes=True))


def test_a_new_draft_is_empty_with_the_default_options():
    d = Draft()
    assert d.empty and d.dataset is None and d.scope.kind == UNSET
    assert (d.options.names, d.options.geoids, d.options.attributes, d.options.geometry) == (True, True, False, False)
    assert d.request is None


def test_edits_return_new_drafts_and_leave_the_old_one_as_it_was():
    d = Draft()
    e = d.with_dataset("acs/acs5")
    assert d.dataset is None and e.dataset == "acs/acs5"
    assert e.add_vintages((2023, 2019, 2023)).vintages == (2019, 2023)
    assert e.add_vintages((2023,)).toggle_vintage(2023).vintages == ()
    assert e.add_vintages((2019, 2023)).remove_vintage(2019).vintages == (2023,)


def test_a_level_is_its_name_and_its_parents_never_its_name_alone():
    d = Draft().add_level(COUNTY).add_level(COUNTY_IN_DISTRICT)
    assert len(d.levels) == 2  # two levels named county, under different parents
    again = d.add_level(LevelChoice("county", ("state",), None))  # the same level, without a summary level
    assert len(again.levels) == 2
    assert d.remove_level(COUNTY.key).levels == (COUNTY_IN_DISTRICT,)
    assert LevelChoice("county", ("state",), "050") == LevelChoice("county", ("state",), None)


def test_the_scope_edits():
    d = Draft().add_state("06").add_state("06").add_state("36")
    assert d.scope.kind == STATES and [s.state for s in d.scope.states] == ["06", "36"]
    d = d.add_county("06", "037").add_county("06", "001")
    assert d.scope.state("06").counties == ("001", "037")  # narrowed from every county to those picked
    assert d.remove_county("06", "001").scope.state("06").counties == ("037",)
    gone = d.remove_county("06", "001").remove_county("06", "037")
    assert [s.state for s in gone.scope.states] == ["36"]  # the state goes with its last county
    assert d.set_counties("06", None).scope.state("06").counties is None
    assert d.remove_state("06").remove_state("36").scope.kind == UNSET
    assert d.set_nation().scope.kind == NATION and d.set_nation().clear_scope().scope.kind == UNSET
    assert Draft().add_county("10", "005").scope.state("10").counties == ("005",)


def test_tables_variables_and_the_request():
    d = Draft().add_table("B19013")
    assert d.request == "groups"
    d = d.add_variable("B01001_001E").add_variable("B01001_001E")
    assert d.variables == ("B01001_001E",) and d.request == "variables"
    assert d.remove_table("B19013").remove_variable("B01001_001E").request is None


@pytest.mark.parametrize("bad", [
    lambda: Draft(dataset="ACS/acs5"),
    lambda: Draft(vintages=(1800,)),
    lambda: Draft(vintages=(True,)),
    lambda: Draft(variables=("B01001 001E",)),
    lambda: LevelChoice("tract", ("tract",)),
    lambda: LevelChoice("bad\nname"),
    lambda: StateChoice("6"),
    lambda: StateChoice("06", ("37",)),
    lambda: Scope(STATES, ()),
    lambda: Scope(OTHER, ()),
    lambda: Scope("everywhere"),
])
def test_a_draft_that_cannot_be_is_refused(bad):
    with pytest.raises(DraftError):
        bad()


def test_the_json_form_reads_back_exactly():
    d = full_draft()
    text = json.dumps(d.to_json())
    assert Draft.from_json(text) == d
    assert Draft.from_json(d.to_json()) == d
    assert Draft.from_json(text.encode("utf-8")) == d
    # The summary level is kept for display.
    assert [lv.sumlev for lv in Draft.from_json(text).levels] == ["050", "510"]


def test_other_clauses_are_kept_exactly():
    clauses = (Clause(where={"state": "06", "place": ("44000", "67000")}),
               Clause(where=(), levels=(LevelRef(name="us", sumlev="010", requires=()),)))
    d = Draft(scope=Scope(OTHER, clauses=clauses))
    assert Draft.from_json(json.dumps(d.to_json())).scope.clauses == clauses


def _doc(**changes):
    doc = full_draft().to_json()
    doc.update(changes)
    return doc


HOSTILE = {
    "not json": "{not json",
    "a list": "[]",
    "too deep": "[" * 1000 + "]" * 1000,
    "too large": '{"x": "' + "a" * 5_100_000 + '"}',
    "a newer schema": _doc(schema=2),
    "another kind": _doc(kind="cendat-query"),
    "a schema that is text": _doc(schema="1"),
    "an extra field": _doc(extra=1),
    "a missing field": {k: v for k, v in full_draft().to_json().items() if k != "tables"},
    "a bad product": _doc(dataset="acs//acs5"),
    "vintages as text": _doc(vintages=["2023"]),
    "a vintage that is true": _doc(vintages=[True]),
    "a level that is text": _doc(levels=["county"]),
    "a level name with a control character": _doc(levels=[{"name": "co\u0007unty", "requires": [], "sumlev": None}]),
    "a parent that is a number": _doc(levels=[{"name": "county", "requires": [1], "sumlev": None}]),
    "a short county code": _doc(scope={"kind": "states", "states": [{"state": "06", "counties": ["1"]}], "clauses": []}),
    "a state as a number": _doc(scope={"kind": "states", "states": [{"state": 6, "counties": None}], "clauses": []}),
    "a scope kind unknown": _doc(scope={"kind": "planet", "states": [], "clauses": []}),
    "clauses that cannot be read": _doc(scope={"kind": "other", "states": [], "clauses": [{"where": 1, "levels": None}]}),
    "too many variables": _doc(variables=[f"V{k}" for k in range(MAX_VARIABLES + 1)]),
    "a variable with markup": _doc(variables=["<b>B01001</b>"]),
    "an option that is text": _doc(options={"names": "yes", "geoids": True, "attributes": False, "geometry": False}),
    "options missing one": _doc(options={"names": True, "geoids": True, "attributes": False}),
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_a_document_that_cannot_be_read_gives_an_empty_draft_and_a_notice(name):
    draft, notice = read_draft(HOSTILE[name])
    assert draft == Draft()
    assert notice and "could not be read back" in notice


def test_no_document_is_an_empty_draft_without_a_notice():
    assert read_draft(None) == (Draft(), None)
    assert read_draft(full_draft().to_json()) == (full_draft(), None)
