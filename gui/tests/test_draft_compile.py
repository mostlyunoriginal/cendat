"""Compiling a draft into a query, and a query back into a draft.

Every compiled query is also passed through the contracts'
``applicable_clauses`` and, for the drafts over the test kit's world,
through ``Engine.plan`` on the fake service."""

import pytest

from cendat.contracts import Clause, Group, LevelRef, Options, ProductRef, Query, Target, Variables, applicable_clauses
from cendat.engine import Credential, create_engine
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY
from cendat.testing.fake_api import FakeCensusAPI
from cendat.testing.transport import FakeTransport
from cendat.testing.world import World

from cendat_gui.draft.compile import Known, compile_draft, draft_from_query, kept_text, years_text
from cendat_gui.draft.model import NATION, OTHER, STATES, Draft, LevelChoice, Scope
from cendat_gui.draft.suggest import VariableIndex
from cendat_gui import samples

US = LevelRef(name="us", sumlev="010", requires=())
STATE = LevelRef(name="state", sumlev="040", requires=())
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
CBSA = LevelRef(name="metropolitan statistical area/micropolitan statistical area", sumlev="310", requires=())
#: A second "county", under other parents (sumlev 510 in the real service).
COUNTY_IN_CD = LevelRef(name="county", sumlev="510", requires=("state", "congressional district"))
LEVELS = (US, STATE, COUNTY, TRACT, CBSA, COUNTY_IN_CD)


def known(levels=LEVELS, by_vintage=None, members=None):
    def lv(dataset, vintage):
        return (by_vintage or {}).get(vintage, levels)

    def mem(dataset, vintage, table):
        if members is None:
            return None
        return members.get((vintage, table), ())

    return Known(lv, mem)


def draft(*levels, vintages=(2023,), **kw):
    d = Draft(dataset="acs/acs5", vintages=vintages, levels=tuple(LevelChoice.of(r) for r in levels), **kw)
    return d


def check(query):
    applicable_clauses(query.scope, query.levels)  # raises on any misfit
    return query


def test_the_delaware_example_writes_two_clauses():
    d = draft(STATE, COUNTY, TRACT, variables=("B01001_001E",)).add_county("10", "001").add_county("10", "003")
    c = compile_draft(d, known())
    q = check(c.query)
    assert q.scope == (Clause(where={"state": "10"}, levels=(STATE,)),
                       Clause(where={"state": "10", "county": ("001", "003")}, levels=(COUNTY, TRACT)))
    assert applicable_clauses(q.scope, q.levels) == ((0,), (1,), (1,))


def test_levels_with_one_fit_share_clauses_without_a_level_limit():
    d = draft(COUNTY, TRACT, variables=("B01001_001E",)).add_county("10", "001")
    q = check(compile_draft(d, known()).query)
    assert q.scope == (Clause(where={"state": "10", "county": ("001",)}),)
    d = draft(STATE, COUNTY, variables=("B01001_001E",)).add_state("06").add_state("36")
    q = check(compile_draft(d, known()).query)
    assert q.scope == (Clause(where={"state": ("06", "36")}),)


def test_states_with_every_county_share_a_clause_and_states_with_counties_have_their_own():
    d = draft(COUNTY, variables=("B01001_001E",)).add_state("06").add_county("36", "005").add_state("10")
    q = check(compile_draft(d, known()).query)
    assert q.scope == (Clause(where={"state": ("06", "10")}), Clause(where={"state": "36", "county": "005"}))


def test_a_level_with_neither_key_gets_everything_and_a_note():
    d = draft(COUNTY, CBSA, variables=("B01001_001E",)).add_state("06")
    c = compile_draft(d, known())
    q = check(c.query)
    assert q.scope == (Clause(where={"state": "06"}, levels=(COUNTY,)), Clause(where=(), levels=(CBSA,)))
    assert any("do not narrow" in n for n in c.notes_at("within"))


def test_the_nation_is_one_clause_without_keys():
    d = draft(STATE, COUNTY, TRACT, variables=("B01001_001E",)).set_nation()
    q = check(compile_draft(d, known()).query)
    assert q.scope == (Clause(where=()),)


def test_nationwide_levels_need_no_scope_and_others_do():
    c = compile_draft(draft(US, CBSA, variables=("B01001_001E",)), known())
    assert check(c.query).scope == (Clause(where=()),)
    c = compile_draft(draft(COUNTY, variables=("B01001_001E",)), known())
    assert c.query is None and c.reasons_at("within")


def test_other_clauses_are_kept_exactly():
    clauses = (Clause(where={"state": "06"}, levels=(COUNTY,)), Clause(where=(), levels=(CBSA,)))
    d = draft(COUNTY, CBSA, variables=("B01001_001E",), scope=Scope(OTHER, clauses=clauses))
    assert compile_draft(d, known()).query.scope == clauses


def test_one_product_per_vintage_and_each_level_in_each_vintage_that_has_it():
    old_county = LevelRef(name="county", sumlev=None, requires=("state",))  # an older vintage without a summary level
    d = draft(COUNTY, TRACT, vintages=(2012, 2023), variables=("B01001_001E",)).add_state("10")
    c = compile_draft(d, known(by_vintage={2012: (old_county,), 2023: LEVELS}))
    q = check(c.query)
    assert [(t.product.vintage, t.level) for t in q.targets] == [(2012, old_county), (2023, COUNTY), (2023, TRACT)]
    assert c.notes_at("levels") == ("tract is not published for 2012: kept where available (2023 only).",)


def test_a_repeated_level_name_is_matched_by_its_parents():
    d = draft(COUNTY_IN_CD, variables=("B01001_001E",)).set_nation()
    q = check(compile_draft(d, known()).query)
    assert [t.level for t in q.targets] == [COUNTY_IN_CD]


def test_a_level_no_vintage_has_is_a_reason_at_its_field():
    d = draft(COUNTY, variables=("B01001_001E",)).set_nation()
    c = compile_draft(d, known(levels=(STATE,)))
    assert c.query is None and c.reasons_at("levels")


def test_only_tables_request_groups_only_variables_request_variables():
    d = draft(COUNTY, tables=("B19013", "B01001")).set_nation()
    q = compile_draft(d, known()).query
    assert [t.measures for t in q.targets] == [Group(name="B19013"), Group(name="B01001")]
    d = draft(COUNTY, variables=("B01001_001E", "B19013_001E")).set_nation()
    q = compile_draft(d, known()).query
    assert [t.measures for t in q.targets] == [Variables(names=("B01001_001E", "B19013_001E"))]


def test_tables_and_variables_write_each_table_out_as_its_variables_in_that_vintage():
    d = draft(COUNTY, vintages=(2022, 2023), tables=("B01001",), variables=("B19013_001E",)).set_nation()
    waiting = compile_draft(d, known())
    assert waiting.query is None and set(waiting.waiting) == {("variables", "acs/acs5", 2022), ("variables", "acs/acs5", 2023)}
    members = {(2022, "B01001"): ("B01001_001E",), (2023, "B01001"): ("B01001_001E", "B01001_002E")}
    q = compile_draft(d, known(members=members)).query
    assert [t.measures.names for t in q.targets] == [("B19013_001E", "B01001_001E"),
                                                     ("B19013_001E", "B01001_001E", "B01001_002E")]


def test_the_compile_waits_for_the_levels_of_each_vintage():
    d = draft(COUNTY, vintages=(2022, 2023), variables=("B01001_001E",)).set_nation()
    c = compile_draft(d, Known.nothing())
    assert c.query is None and c.waiting == (("levels", "acs/acs5", 2022), ("levels", "acs/acs5", 2023))


def test_what_is_still_needed_comes_first_by_field():
    c = compile_draft(Draft(), known())
    assert [r.field for r in c.reasons] == ["product", "vintages", "levels", "within", "variables"]
    c = compile_draft(Draft(dataset="acs/acs5", vintages=(2023,)), known())
    assert c.reasons[0].text == "Choose a geography level"


def test_kept_where_available_drops_a_name_only_where_a_vintage_lacks_it():
    d = draft(COUNTY, vintages=tuple(range(2012, 2024)), variables=("B19013_001E", "B01001_001E")).set_nation()
    gaps = {("variable", "B19013_001E", 2012)}
    c = compile_draft(d, known(), gaps)
    names = {t.product.vintage: t.measures.names for t in c.query.targets}
    assert names[2012] == ("B01001_001E",)
    assert all(names[v] == ("B19013_001E", "B01001_001E") for v in range(2013, 2024))
    (kept,) = c.kept
    assert kept_text(kept) == "B19013_001E is not published for 2012: kept where available (2013 to 2023 only)"


def test_a_name_no_chosen_vintage_has_is_kept_and_stays_a_problem():
    d = draft(COUNTY, vintages=(2012, 2013), variables=("B99999_001E",)).set_nation()
    gaps = {("variable", "B99999_001E", 2012), ("variable", "B99999_001E", 2013)}
    c = compile_draft(d, known(), gaps)
    assert all(t.measures.names == ("B99999_001E",) for t in c.query.targets) and not c.kept


def test_a_table_some_vintages_lack_is_kept_where_available():
    d = draft(COUNTY, vintages=(2022, 2023), tables=("B01001",)).set_nation()
    c = compile_draft(d, known(), {("table", "B01001", 2022)})
    assert [(t.product.vintage, t.measures) for t in c.query.targets] == [(2023, Group(name="B01001"))]


def test_years_in_words():
    assert years_text([2013, 2014, 2015, 2023]) == "2013 to 2015 and 2023"
    assert years_text([2019, 2021, 2023]) == "2019, 2021 and 2023"
    assert years_text([2022, 2023]) == "2022 and 2023"
    assert years_text([2012]) == "2012"


# --------------------------------------------------------------------------
# From a query back to a draft
# --------------------------------------------------------------------------


@pytest.mark.parametrize("make", [
    lambda: draft(STATE, COUNTY, TRACT, variables=("B01001_001E",)).add_county("10", "001").add_county("10", "003"),
    lambda: draft(COUNTY, CBSA, vintages=(2021, 2023), tables=("B19013",)).add_state("06").add_state("36"),
    lambda: draft(COUNTY, variables=("B01001_001E",)).add_state("06").add_county("36", "005"),
    lambda: draft(STATE, variables=("B01001_001E",)).set_nation().with_options(names=False, attributes=True),
    lambda: draft(US, CBSA, tables=("B01001",)),
])
def test_a_compiled_draft_comes_back_from_its_query(make):
    d = make()
    q = compile_draft(d, known()).query
    found = draft_from_query(q)
    assert found.reason is None
    expected = d if d.scope.kind != "unset" else d.with_scope(Scope(NATION))
    assert found.draft == expected
    assert compile_draft(found.draft, known()).query == q


@pytest.mark.parametrize("sample", [samples.county_population, samples.tract_group, samples.microdata])
def test_the_samples_can_be_said_as_drafts(sample):
    query = sample().query
    found = draft_from_query(query)
    assert found.draft is not None, found.reason
    assert compile_draft(found.draft, Known.of_query(query)).query == query


def test_clauses_the_pane_cannot_draw_are_kept_as_other():
    query = Query(targets=(Target(product=ProductRef(dataset="acs/acs5", vintage=2023), level=TRACT,
                                  measures=Variables(names=("B01001_001E",))),),
                  scope=(Clause(where={"state": "06", "county": "*"}),), options=Options(names=True, geoids=True))
    found = draft_from_query(query)
    assert found.draft.scope.kind == OTHER and found.draft.scope.clauses == query.scope
    assert compile_draft(found.draft, Known.of_query(query)).query == query


def _target(dataset="acs/acs5", vintage=2023, level=COUNTY, measures=Variables(names=("B01001_001E",))):
    return Target(product=ProductRef(dataset=dataset, vintage=vintage), level=level, measures=measures)


@pytest.mark.parametrize("targets", [
    (_target(), _target(dataset="acs/acs1")),
    (_target(vintage=2022), _target(vintage=2023, measures=Variables(names=("B01001_002E",)))),
    (_target(vintage=2022), _target(vintage=2023), _target(vintage=2023, level=STATE)),
    (_target(), _target(measures=Group(name="B01001"))),
])
def test_a_query_the_draft_cannot_say_gives_a_reason(targets):
    query = Query(targets=targets, scope=(Clause(where=()),))
    found = draft_from_query(query)
    assert found.draft is None and found.reason


# --------------------------------------------------------------------------
# Through the engine, on the fake service
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def engine():
    transport = FakeTransport(FakeCensusAPI(World()), clock=VirtualClock())
    engine = create_engine(Credential(TEST_KEY), transport=transport)
    yield engine
    engine.close(5)


def catalog_known(engine):
    cat = engine.catalog

    def levels(dataset, vintage):
        return tuple(r.level for r in cat.levels(ProductRef(dataset=dataset, vintage=vintage)))

    def members(dataset, vintage, table):
        p = ProductRef(dataset=dataset, vintage=vintage)
        return VariableIndex(cat.variables(p), cat.groups(p)).estimates(table)

    return Known(levels, members)


WORLD_STATE = LevelChoice("state", (), "040")
WORLD_COUNTY = LevelChoice("county", ("state",), "050")
WORLD_TRACT = LevelChoice("tract", ("state", "county"), "140")


@pytest.mark.parametrize("make", [
    lambda: Draft(dataset="acs/acs5", vintages=(2023,), levels=(WORLD_STATE, WORLD_COUNTY, WORLD_TRACT),
                  variables=("B01001_001E",)).add_county("10", "001").add_county("10", "003"),
    lambda: Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(WORLD_COUNTY,),
                  tables=("B01001",)).add_state("10").add_state("44"),
    lambda: Draft(dataset="acs/acs5", vintages=(2022, 2023), levels=(WORLD_STATE, WORLD_TRACT), tables=("B01001",),
                  variables=("B00001_001E",)).add_county("44", "007"),
    lambda: Draft(dataset="acs/acs5", vintages=(2023,), levels=(WORLD_STATE,), variables=("B01001_001E",)).set_nation(),
])
def test_compiled_drafts_check_clean_and_plan_on_the_fake_service(engine, make):
    q = check(compile_draft(make(), catalog_known(engine)).query)
    assert engine.check(q) == ()
    assert engine.plan(q).work
