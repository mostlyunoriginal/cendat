"""Running the selection: ``query``, ``plan``, ``start`` and ``get_data``,
and every argument ``get_data`` had in 0.9 and what it became."""

import threading

import pytest

from cendat.contracts import (
    ALL,
    Clause,
    CredentialError,
    IncompleteResultError,
    LevelRef,
    Options,
    Plan,
    Query,
    QueryError,
    Result,
    ScopeError,
    SelectionError,
    Target,
    Variables,
)
from cendat.engine import Run, RunState
from cendat.helper import CenDatHelper
from cendat.testing import TEST_KEY
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY, LISTED, STATE, TRACT, UNNAMED, World

from .conftest import WAIT

POP = "B01001_001E"
MALE = "B01001_002E"


def counties(helper):
    return helper.set_products(ACS5_2023).set_geos("050").set_variables([POP, MALE])


# --------------------------------------------------------------------------
# The whole chain
# --------------------------------------------------------------------------


def test_list_set_and_get_returns_a_result_with_the_expected_rows_and_columns(helper):
    world = World()
    products = helper.list_products(patterns="acs")
    helper.set_products(products)
    helper.set_geos(helper.list_geos(patterns="^county$"))
    helper.set_variables(helper.list_variables(patterns="B01001_00[12]E$"))
    result = helper.get_data(within={"state": ["10", "44"]})
    try:
        assert isinstance(result, Result) and result.complete
        (only,) = result.sets
        assert [c.name for c in only.columns] == [POP, MALE, "state", "county"]
        rows = sorted(only.page(0, only.n_rows).rows, key=lambda r: (r[2], r[3]))
        places = [p for p in world.places(ACS5_2023, "county") if p[0] in ("10", "44")]
        expected = sorted(((world.cell(ACS5_2023, p, POP), world.cell(ACS5_2023, p, MALE)) + p for p in places),
                          key=lambda r: (r[2], r[3]))
        assert rows == expected
    finally:
        result.close()


def test_groups_selected_for_one_product_are_one_result_set_each(owned):
    class TwoGroups(World):
        def groups(self, product):
            found = dict(super().groups(product))
            if found:
                found["B00001"] = ("NAME", "GEO_ID", "B00001_001E")
            return found

    owned.api.world = TwoGroups()
    with CenDatHelper(key=TEST_KEY, reporter=None) as h:
        h.set_products(ACS5_2023).set_geos("040").set_groups(["B01001", "B00001"])
        result = h.get_data()
        try:
            assert [t.measures.name for t in result.query.targets] == ["B01001", "B00001"]
            assert len(result.sets) == 2 and all(s.n_rows == 3 for s in result.sets)
        finally:
            result.close()


# --------------------------------------------------------------------------
# within
# --------------------------------------------------------------------------


@pytest.mark.parametrize("within, scope", [
    ("us", (Clause(),)),
    ("US", (Clause(),)),
    ({"state": "10"}, (Clause(where={"state": ("10",)}),)),
    ([{"state": "10"}, {"state": "44"}], (Clause(where={"state": ("10",)}), Clause(where={"state": ("44",)}))),
    (Clause(where={"state": ALL}), (Clause(where={"state": ALL}),)),
    ([Clause(where={"state": "72"}), {"state": "10"}], (Clause(where={"state": ("72",)}), Clause(where={"state": ("10",)}))),
])
def test_within_takes_us_a_mapping_a_list_of_mappings_and_clauses(helper, within, scope):
    counties(helper)
    assert helper.query(within).scope == scope


def test_within_none_is_us_and_query_plan_start_share_the_default(helper):
    counties(helper)
    assert helper.query().scope == (Clause(),)
    plan = helper.plan()
    assert isinstance(plan, Plan) and plan.query.scope == (Clause(),)
    run = helper.start()
    assert isinstance(run, Run) and run.query.scope == (Clause(),)
    run.result(timeout=WAIT).close()


def test_a_clause_applies_only_to_levels_whose_hierarchy_holds_its_keys(helper):
    helper.set_products(ACS5_2023).set_geos(["040", "050"]).set_variables(POP)
    with pytest.raises(ScopeError) as caught:
        helper.query(within={"state": "10", "county": "003"})
    assert "scope.level_unrestricted" in caught.value.codes
    assert "for state" in str(caught.value) or "separate clause" in str(caught.value)
    query = helper.query(within=[Clause(where={"state": "10"}, levels=(STATE,)),
                                 Clause(where={"state": "10", "county": "003"}, levels=(COUNTY,))])
    result = helper.get_data(within=query.scope)
    try:
        assert [s.n_rows for s in result.sets] == [1, 1]
    finally:
        result.close()


def test_a_malformed_within_is_a_query_error(helper):
    counties(helper)
    for bad in ("everywhere", [], 10, [["us"]]):
        with pytest.raises(QueryError):
            helper.get_data(within=bad)


# --------------------------------------------------------------------------
# The include_ switches and the run's settings
# --------------------------------------------------------------------------


def test_the_include_switches_are_the_querys_options(helper):
    counties(helper)
    query = helper.query(include_names=True, include_geoids=True, include_attributes=True, include_geometry=True)
    assert query.options == Options(names=True, geoids=True, attributes=True, geometry=True)
    assert helper.query().options == Options()


def test_an_include_switch_left_as_none_is_off_for_a_fresh_helper(helper):
    counties(helper)
    assert helper.query().options == Options(names=False, geoids=False, attributes=False, geometry=False)
    assert helper.query(include_names=None).options == helper.query(include_names=False).options
    for method in (helper.query, helper.plan, helper.start, helper.get_data):
        assert "None takes the selection's own option" in " ".join(method.__doc__.split())


def test_from_query_keeps_a_switch_that_is_on_unless_the_call_turns_it_off(helper):
    counties(helper)
    saved = helper.query(within={"state": "10"}, include_names=True, include_geoids=True)
    with CenDatHelper.from_query(saved, key=TEST_KEY, reporter=None) as again:
        assert again.query().options == Options(names=True, geoids=True)
        assert again.query(include_names=False).options == Options(names=False, geoids=True)
        assert again.query(include_attributes=True).options == Options(names=True, geoids=True, attributes=True)


@pytest.mark.parametrize("name", ["include_names", "include_geoids", "include_attributes", "include_geometry",
                                  "max_workers", "retries", "timeout", "strict", "verbose"])
def test_everything_after_within_is_keyword_only(helper, name):
    counties(helper)
    import inspect

    parameters = inspect.signature(helper.get_data).parameters
    assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
    assert list(parameters)[0] == "within"


def test_a_name_column_a_product_does_not_have_is_an_error_not_ignored(helper):
    helper.set_products(UNNAMED).set_geos("050").set_variables(POP)
    with pytest.raises(SelectionError) as caught:
        helper.get_data(include_names=True)
    assert caught.value.codes == ("options.unsupported",)


def test_max_workers_is_one_ceiling_and_none_is_no_longer_accepted(helper):
    counties(helper)
    for bad in (None, 0, 1000):
        with pytest.raises(QueryError) as caught:
            helper.get_data(max_workers=bad)
        assert caught.value.codes == ("settings.out_of_range",)
    helper.get_data(max_workers=1).close()


def test_timeout_is_kept_and_a_long_one_is_accepted(helper):
    counties(helper)
    with pytest.raises(QueryError):
        helper.plan(timeout=-1)
    helper.plan(timeout=500)  # longer than the default hard limit on one send, which follows it


def test_retries_replaces_auto_retry_and_zero_sends_each_request_once(helper, owned):
    helper.set_products(ACS5_2023).set_geos("040").set_variables(POP)
    owned.transport.inject(Fault("data", "fail"))
    with pytest.raises(IncompleteResultError) as caught:
        helper.get_data(retries=0)
    assert len(owned.data_sends()) == 1
    result = caught.value.result
    assert not result.data_complete and result.failures[0]["kind"] == "server_error"
    result.close()


@pytest.mark.parametrize("old", ["preview_only", "in_place", "auto_retry", "max_retries", "min_workers"])
def test_the_removed_arguments_of_get_data_are_refused(helper, old):
    counties(helper)
    with pytest.raises(TypeError):
        helper.get_data(**{old: True})


def test_plan_replaces_the_preview_and_its_summary_counts_the_data_requests(helper):
    helper.set_products(ACS5_2023).set_geos("050").set_variables(POP)
    summary = helper.plan(within=[{"state": "10"}, {"state": "44"}]).summary()
    assert summary.data_requests == 2
    for gone in ("params", "n_calls", "call_type", "failures"):
        assert not hasattr(helper, gone)


def test_planning_that_sends_lookups_needs_a_key(owned):
    with CenDatHelper(reporter=None) as h:
        h.set_products(LISTED).set_geos("140").set_variables(POP)
        with pytest.raises(CredentialError) as caught:
            h.plan(within={"state": "10"})
        assert caught.value.codes == ("credential.missing",)
        summary = h.load_key(TEST_KEY).plan(within={"state": "10"}).summary()
        assert summary.lookups_sent == 1 and summary.data_requests == 3


# --------------------------------------------------------------------------
# strict: what an incomplete result does
# --------------------------------------------------------------------------


def test_strict_all_raises_for_missing_data_with_the_result_on_the_exception(helper, owned):
    counties(helper)
    owned.transport.inject(Fault("data", "fail_final"))
    with pytest.raises(IncompleteResultError) as caught:
        helper.get_data(within={"state": "10"})
    assert isinstance(caught.value.result, Result) and not caught.value.result.data_complete
    caught.value.result.close()


def test_strict_all_raises_for_missing_boundaries(helper):
    counties(helper)
    with pytest.raises(IncompleteResultError) as caught:
        helper.get_data(within={"state": "10"}, include_geometry=True)
    result = caught.value.result
    assert result.data_complete and not result.complete
    assert result.sets[0].n_rows == 3  # the data is there
    assert [f["kind"] for f in result.failures] == ["geometry_unsupported"]
    result.close()


def test_strict_data_returns_a_result_that_lacks_only_boundaries(helper):
    counties(helper)
    result = helper.get_data(within={"state": "10"}, include_geometry=True, strict="data")
    assert result.data_complete and not result.complete and result.sets[0].n_rows == 3
    result.close()


def test_strict_data_raises_for_missing_data(helper, owned):
    counties(helper)
    owned.transport.inject(Fault("data", "fail_final"))
    with pytest.raises(IncompleteResultError) as caught:
        helper.get_data(within={"state": "10"}, strict="data")
    caught.value.result.close()


def test_strict_none_never_raises_for_what_is_missing(helper, owned):
    counties(helper)
    owned.transport.inject(Fault("data", "fail_final"))
    result = helper.get_data(within={"state": "10"}, include_geometry=True, strict="none")
    assert isinstance(result, Result) and not result.data_complete and not result.complete
    result.close()


def test_strict_never_relaxes_an_error_in_the_request(helper):
    counties(helper)
    for strict in ("all", "data", "none"):
        with pytest.raises(ScopeError):
            helper.get_data(within={"tract": "000100"}, strict=strict)
    with pytest.raises(QueryError):
        helper.get_data(strict="some")


def test_a_complete_run_returns_its_result_under_every_strict(helper):
    counties(helper)
    for strict in ("all", "data", "none"):
        result = helper.get_data(within={"state": "72"}, strict=strict)
        assert result.complete
        result.close()


def test_an_error_found_while_resolving_is_raised(owned):
    # A level the product does not have, asked for through a saved query.
    query = Query(targets=(Target(product=ACS5_2023, level=LevelRef(name="planet", sumlev="999"),
                                  measures=Variables(names=(POP,))),), scope=(Clause(),))
    with CenDatHelper.from_query(query, TEST_KEY, reporter=None) as h:
        with pytest.raises(SelectionError) as caught:
            h.get_data()
        assert "selection.unknown_level" in caught.value.codes


# --------------------------------------------------------------------------
# Saved queries
# --------------------------------------------------------------------------


def test_from_query_rebuilds_the_selection_with_its_scope_and_options(helper, owned):
    counties(helper)
    query = helper.query(within={"state": "44"}, include_geoids=True)
    with CenDatHelper.from_query(query, key=TEST_KEY, reporter=None) as again:
        assert again.selection.products == (ACS5_2023,)
        assert again.query() == query  # within=None: the selection's own scope and options
        result = again.get_data()
        try:
            assert result.query == query and result.sets[0].n_rows == 4
        finally:
            result.close()


def test_from_query_refuses_a_query_a_selection_cannot_say(owned):
    query = Query(targets=(Target(product=ACS5_2023, level=STATE, measures=Variables(names=(POP,))),
                           Target(product=ACS5_2023, level=COUNTY, measures=Variables(names=(MALE,)))),
                  scope=(Clause(),))
    with pytest.raises(SelectionError) as caught:
        CenDatHelper.from_query(query)
    assert caught.value.codes == ("selection.not_editable",)


def test_the_query_saves_and_loads(helper, tmp_path):
    counties(helper)
    query = helper.query(within={"state": "10"})
    path = tmp_path / "query.json"
    query.save(path)
    assert Query.load(path) == query


# --------------------------------------------------------------------------
# Runs are independent
# --------------------------------------------------------------------------


def test_two_threads_with_clones_run_at_once_and_neither_waits(helper, owned):
    helper.set_products(ACS5_2023).set_geos("040").set_variables(POP)
    other = helper.clone().set_products(ACS5_2022).set_geos("040").set_variables(POP)
    held_2023 = owned.transport.inject(Fault("data", "stall", product=ACS5_2023))
    held_2022 = owned.transport.inject(Fault("data", "stall", product=ACS5_2022))
    results, errors = {}, []

    def fetch(name, h):
        try:
            results[name] = h.get_data()
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=fetch, args=("2023", helper)), threading.Thread(target=fetch, args=("2022", other))]
    for t in threads:
        t.start()
    assert held_2023.wait_entered(WAIT) and held_2022.wait_entered(WAIT)
    # Both runs have a request on the wire at once, counted on one engine.
    assert helper.engine is other.engine and helper.engine.sends_in_flight == 2
    held_2023.lift()
    held_2022.lift()
    for t in threads:
        t.join(WAIT)
    assert errors == [] and set(results) == {"2023", "2022"}
    for r in results.values():
        assert r.complete
        r.close()
    other.close()


def test_start_returns_the_handle_at_once_and_passes_events_to_the_callers_callback(helper, owned):
    helper.set_products(ACS5_2023).set_geos("040").set_variables(POP)
    held = owned.transport.inject(Fault("data", "stall"))
    seen = []
    run = helper.start(on_event=seen.append)
    assert held.wait_entered(WAIT)
    assert not run.state.terminal  # it returned while its request is held
    held.lift()
    result = run.result(timeout=WAIT)
    run.wait(WAIT)
    assert run.state == RunState.COMPLETED and type(seen[0]).__name__ == "RunStarted"
    result.close()


def test_tracts_need_their_county_named_where_a_product_says_so(helper):
    helper.set_products(ACS5_2023).set_geos("140").set_variables(POP)
    result = helper.get_data(within={"state": "10", "county": "003"})
    try:
        assert result.query.levels == (TRACT,) and result.sets[0].n_rows == 3
    finally:
        result.close()
