"""The interfaces the production engine and the app build against, and the
reference implementations' conformance to them: the catalog, planning
inputs and the URL budget, identifiers fetched for boundaries, boundaries
that are not available, the events of each operation and their units,
failure addressing, and records and CSV exports."""

import csv
import io
import os

import pytest

from cendat.contracts import (
    ALL,
    Catalog,
    Clause,
    ConversionError,
    GroupRecord,
    IncompleteResultError,
    LevelRecord,
    MetadataUnavailableError,
    OperationCancelled,
    Options,
    PlanLimitError,
    PlanPolicy,
    ProductRecord,
    ProductRef,
    Query,
    QueryError,
    ResultExports,
    RetrySelector,
    RunSettings,
    RunState,
    RunStateError,
    ScopeError,
    SelectionError,
    Target,
    VariableRecord,
    Variables,
    ViewExports,
    event_problems,
    signature_problems,
)
from cendat.contracts.events import AttemptFinished, EventsDropped, Progress
from cendat.contracts.transport import encoded_length
from cendat.engine import CancelToken, Credential
from cendat.engine.store import StoredResult, StoredView
from cendat.testing import Fatal, ReferenceEngine, Scenario, TEST_KEY, county_case, tract_case, wide_case
from cendat.testing.builders import ACS5_2023, COUNTY, STATE, TRACT
from cendat.testing.catalog import ScenarioCatalog

from .test_store import make_set, other_set, result_of

TWO_STATES = {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"]}
PRODUCT = ProductRecord.make(ref=ACS5_2023, title="American Community Survey 5-Year")


@pytest.fixture
def make():
    engines = []

    def build(*cases, scenario=None, key=TEST_KEY):
        e = ReferenceEngine(scenario or Scenario(*cases, products=(PRODUCT,)), Credential(key) if key else None)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


class Events:
    def __init__(self):
        self.events = []

    def __call__(self, event):
        self.events.append(event)


def finished(run, events):
    """The result of a run once its RunFinished has been delivered."""
    result = run.result(timeout=10)
    run.wait(10)
    return result


def wait_delivered(events, kind):
    import time

    for _ in range(400):
        if any(type(e).__name__ == kind for e in events.events):
            return
        time.sleep(0.01)
    raise AssertionError(f"no {kind} delivered")


# --------------------------------------------------------------------------
# The catalog
# --------------------------------------------------------------------------


def catalog_scenario():
    counties = county_case(TWO_STATES)
    tracts = tract_case()
    other = ProductRef(dataset="acs/acs1", vintage=2023)
    products = (PRODUCT, ProductRecord.make(ref=other, title="ACS 1-Year"),
                ProductRecord.make(ref=ProductRef(dataset="acs/acs5", vintage=2022), title="American Community Survey 5-Year"))
    levels = (LevelRecord(product=ACS5_2023, level=STATE), LevelRecord(product=ACS5_2023, level=COUNTY, wildcard=("state",)),
              LevelRecord(product=ACS5_2023, level=TRACT), LevelRecord(product=other, level=STATE))
    groups = (GroupRecord(product=ACS5_2023, name="B01001", description="SEX BY AGE"),
              GroupRecord(product=ACS5_2023, name="B02001", description="RACE"), GroupRecord(product=other, name="B01001", description="SEX"))
    variables = tuple(
        VariableRecord(product=p, name=n, label=label, concept=concept, groups=g)
        for p in (ACS5_2023, other)
        for n, label, concept, g in (("B01001_001E", "Estimate!!Total:", "SEX BY AGE", ("B01001",)),
                                     ("B01001_002E", "Estimate!!Total:!!Male:", "SEX BY AGE", ("B01001",)),
                                     ("B02001_001E", "Estimate!!Total:", "RACE", ("B02001",)))
    )
    return Scenario(counties, tracts, products=products, levels=levels, groups=groups, variables=variables)


def test_the_reference_catalog_conforms_by_signature():
    assert signature_problems(ScenarioCatalog, Catalog) == []
    assert signature_problems(ScenarioCatalog(catalog_scenario()), Catalog) == []


def test_codes_are_identified_by_their_parent_path():
    cat = ScenarioCatalog(catalog_scenario())
    listing = cat.codes(ACS5_2023, COUNTY)
    assert len(listing) == 8 and listing.kind == "codes" and listing.generation == cat.generation
    assert [(r.parents, r.code) for r in listing][:4] == [((("state", "10"),), "001"), ((("state", "10"),), "003"),
                                                          ((("state", "10"),), "005"), ((("state", "44"),), "001")]
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": "*"})) == 8
    assert len(cat.codes(ACS5_2023, COUNTY, within={"state": ["44"]})) == 5
    assert [r.code for r in cat.codes(ACS5_2023, COUNTY, within={"state": "10"}, pattern="county 00[35]")] == ["003", "005"]
    tracts = cat.codes(ACS5_2023, TRACT, within={"county": "003"})
    assert len(tracts) == 4 and all(r.parents == (("state", "44"), ("county", "003")) for r in tracts)
    assert cat.codes(ACS5_2023, COUNTY, within={"state": "99"}).records == ()


def test_an_unknown_parent_or_an_impossible_constraint_is_an_error_not_an_empty_listing():
    cat = ScenarioCatalog(catalog_scenario())
    with pytest.raises(ScopeError) as info:
        cat.codes(ACS5_2023, COUNTY, within={"tract": "000100"})
    assert info.value.codes == ("scope.key_not_in_hierarchy",) and info.value.issues[0].path == ("within", "tract")
    for bad in ({"state": 10}, {"state": []}, {"state": ["*", "10"]}):
        with pytest.raises(QueryError):
            cat.codes(ACS5_2023, COUNTY, within=bad)
    with pytest.raises(SelectionError) as info:
        cat.codes(ACS5_2023, COUNTY.__class__(name="place", sumlev="160", requires=("state",)))
    assert info.value.codes == ("selection.unknown_level",)
    with pytest.raises(SelectionError) as info:
        cat.codes(ProductRef(dataset="no/such", vintage=2023), COUNTY)
    assert info.value.codes == ("selection.unknown_product",)
    with pytest.raises(QueryError) as info:
        cat.codes(ACS5_2023, COUNTY, pattern="x" * 1001)
    assert info.value.codes == ("query.bad_pattern",)


def test_listing_and_search_follow_the_catalog_rules():
    cat = ScenarioCatalog(catalog_scenario())
    assert [str(r.ref) for r in cat.products()] == ["acs/acs1@2023", "acs/acs5@2022", "acs/acs5@2023"]
    assert [r.level.name for r in cat.levels(ACS5_2023)] == ["state", "county", "tract"]  # the metadata's order
    assert [r.name for r in cat.groups(ACS5_2023)] == ["B01001", "B02001"]
    assert cat.group_schema(ACS5_2023, "B01001").names == ("B01001_001E", "B01001_002E")
    with pytest.raises(SelectionError):
        cat.group_schema(ACS5_2023, "B99999")
    found = cat.search("products", patterns="community", years=2023)
    assert [str(r.ref) for r in found] == ["acs/acs5@2023"] and dict(found.filters)["years"] == "[2023]"
    found = cat.search("variables", products=[ACS5_2023], patterns="male", groups="B01001")
    assert found.names == ("B01001_002E",) and found.products == (ACS5_2023,)
    assert cat.search("groups", products=[ACS5_2023], patterns="^b02", match_in="name").names == ("B02001",)
    assert cat.search("variables", products=[ACS5_2023], patterns="nothing at all").records == ()
    for kw in (dict(kind="levels"), dict(kind="groups", products=[ACS5_2023], years=2023), dict(kind="variables", products=[ACS5_2023],
               match_in="title"), dict(kind="codes", products=[ACS5_2023]), dict(kind="variables", products=[ACS5_2023], patterns="(")):
        with pytest.raises(QueryError):
            cat.search(**kw)
    with pytest.raises(SelectionError):
        cat.search("groups", products=[ProductRef(dataset="no/such", vintage=2023)])
    first = cat.generation
    assert cat.refresh() == first + 1 and cat.search("groups", products=[ACS5_2023]).generation == first + 1


def test_metadata_that_cannot_be_read_is_reported_with_what_was_read():
    cat = ScenarioCatalog(catalog_scenario())
    other = ProductRef(dataset="acs/acs1", vintage=2023)
    cat.unavailable.add(other)
    with pytest.raises(MetadataUnavailableError) as info:
        cat.search("variables", products=[ACS5_2023, other], patterns="total")
    assert info.value.retryable and info.value.codes == ("metadata.unavailable",)
    partial = info.value.partial
    assert partial.products == (ACS5_2023,) and partial.names == ("B01001_001E", "B01001_002E", "B02001_001E")
    with pytest.raises(MetadataUnavailableError):
        cat.levels(other)


def test_a_cancelled_catalog_call_stops():
    cat = ScenarioCatalog(catalog_scenario())
    token = CancelToken()
    token.cancel()
    for call in (lambda: cat.products(cancel=token), lambda: cat.variables(ACS5_2023, cancel=token),
                 lambda: cat.codes(ACS5_2023, COUNTY, cancel=token),
                 lambda: cat.search("variables", products=[ACS5_2023], cancel=token)):
        with pytest.raises(OperationCancelled):
            call()


# --------------------------------------------------------------------------
# Planning inputs and the URL budget
# --------------------------------------------------------------------------


def many_codes(n=120):
    codes = [f"{k:03d}" for k in range(1, n + 1)]
    return county_case({"10": codes}, codes={"10": codes}, name="many")


def test_every_planned_request_fits_the_budget_with_the_actual_key(make):
    case = many_codes()
    short = make(case, key="a" * 16).plan(case.query, settings=RunSettings(plan=PlanPolicy(url_budget=400)))
    long = make(case, key="b" * 128).plan(case.query, settings=RunSettings(plan=PlanPolicy(url_budget=400)))
    for plan, length in ((short, 16), (long, 128)):
        for w in plan.work:
            if w.request is not None and w.request.keyed:
                assert encoded_length(w.request, key_length=length) <= 400
    # a longer key leaves room for fewer codes, so more requests
    assert len([w for w in long.work if w.kind == "data"]) > len([w for w in short.work if w.kind == "data"])


def test_a_request_that_cannot_fit_even_with_one_code_is_refused_when_planned(make):
    names = tuple(f"B{k:05d}_001E" for k in range(30))
    case = county_case({"10": ["001", "003"]}, codes={"10": ["001", "003"]}, variables=names, name="listed-wide")
    with pytest.raises(PlanLimitError) as info:
        make(case).plan(case.query, settings=RunSettings(plan=PlanPolicy(url_budget=300)))
    assert info.value.codes == ("plan.request_too_long",)
    wild = county_case({"10": ["001"]}, variables=tuple(f"B{k:05d}_001E" for k in range(40)), name="wide-wild")
    with pytest.raises(PlanLimitError) as info:
        make(wild).plan(wild.query, settings=RunSettings(plan=PlanPolicy(url_budget=300)))
    assert info.value.codes == ("plan.request_too_long",)


def test_a_product_not_qualified_for_batching_gets_one_request_per_code(make):
    from cendat.testing import planner as P

    case = many_codes(5)
    engine = make(case)
    plan = engine.plan(case.query)
    assert len([w for w in plan.work if w.kind == "data"]) == 1
    inputs = P.default_inputs(case.query, plan.columns, plan.policy)
    single = inputs.targets[0].__class__(target=0, batching=(), chunking=True, join_key=inputs.targets[0].join_key)
    unbatched = P.make_plan(query=case.query, intents=plan.intents, columns=plan.columns,
                            partitions=tuple(p for p in plan.partitions if p.split_from is None),
                            inputs=inputs.__class__(policy=plan.policy, targets=(single,)), catalog_generation=1, first_work=1,
                            data=[p.id for p in plan.partitions if p.split_from is None])
    assert [w.request.for_[1] for w in unbatched.work if w.kind == "data"] == [(c,) for c in ("001", "002", "003", "004", "005")]
    with pytest.raises(ValueError):
        P.make_plan(query=case.query, intents=plan.intents, columns=plan.columns, partitions=(), policy=PlanPolicy(url_budget=999),
                    inputs=inputs, catalog_generation=1, first_work=1, data=[])


def test_a_column_limit_too_small_for_the_key_is_refused_with_the_settings_code(make):
    case = wide_case(10, {"10": ["001"]})
    run = make(case).start(case.query, settings=RunSettings(plan=PlanPolicy(max_columns=1)))
    assert run.wait(10) and run.state == RunState.FAILED
    with pytest.raises(PlanLimitError) as info:
        run.result()
    assert info.value.codes == ("settings.out_of_range",) and "key columns" in str(info.value)
    assert make(case).start(case.query, settings=RunSettings(plan=PlanPolicy(max_columns=2))).result(timeout=10).complete


def test_a_product_not_qualified_for_chunks_is_refused_for_too_many_columns(make):
    case = wide_case(60, {"10": ["001"]})
    case.chunking = (False,)
    run = make(case).start(case.query)
    assert run.wait(10) and run.state == RunState.FAILED
    with pytest.raises(PlanLimitError) as info:
        run.result()
    assert info.value.codes == ("plan.too_many_columns",)


# --------------------------------------------------------------------------
# Identifiers and boundaries
# --------------------------------------------------------------------------


def test_an_identifier_fetched_for_boundaries_says_so(make):
    case = county_case({"10": ["001", "003"]}, geometry=True, geoids=False, name="geo")
    assert case.query.options.geoids is False
    result = make(case).start(case.query).result(timeout=10)
    geoid = next(c for c in result.sets[0].columns if c.name == "GEO_ID")
    assert geoid.added_for == "geometry" and result.complete
    assert all(c.added_for is None for c in result.sets[0].columns if c.name != "GEO_ID")
    asked = county_case({"10": ["001"]}, geometry=True, geoids=True, name="asked")
    assert next(c for c in make(asked).start(asked.query).result(timeout=10).sets[0].columns if c.name == "GEO_ID").added_for is None


def test_unsupported_boundaries_leave_the_data_and_only_the_geometry_unresolved(make):
    case = county_case({"10": ["001", "003"]}, geometry=True, geoids=False, name="nogeo")
    case.capabilities = (None,)
    engine = make(case)
    plan = engine.plan(case.query)
    assert [w.code for w in plan.warnings] == ["geometry.unsupported"] and not any(w.kind.startswith("geometry") for w in plan.work)
    result = engine.start(case.query).result(timeout=10)
    assert result.data_complete and not result.complete and result.sets[0].n_rows == 2
    (pc,) = [pc for pc in result.coverage.partitions if pc.is_leaf]
    assert (pc.data, pc.geometry, pc.reason, pc.rows_without_geometry) == ("answered", "unresolved", "geometry_unsupported", 2)
    assert [(f.kind, f.target_index, f.partition_ids) for f in result.failures] == [("geometry_unsupported", 0, (pc.id,))]
    assert result.retry_eligibility().answer == "no"
    assert not any(s.kind == "geometry" for s in engine.sent)


# --------------------------------------------------------------------------
# Events of each operation, and their units
# --------------------------------------------------------------------------


def _progress_matches(events, result):
    progress = [e for e in events if isinstance(e, Progress)]
    last = progress[-1]
    assert last.done == last.total and not last.estimated
    assert last.rows == sum(s.n_rows for s in result.sets)
    if not any(isinstance(e, EventsDropped) for e in events):
        assert last.bytes == sum(e.bytes or 0 for e in events if isinstance(e, AttemptFinished)) > 0
        assert last.failures == sum(1 for e in events if type(e).__name__ == "WorkFinished"
                                    and e.state in ("failed", "cancelled", "not_attempted", "limit_exceeded"))


def test_each_operation_emits_its_events_in_order_with_exact_counters(make):
    case = tract_case()  # lookups while resolving, then data
    failing = county_case(TWO_STATES, name="failing")
    failing.on("data", Fatal(), where={"state": "44"})
    engine = make(case, failing)

    preview = Events()
    plan = engine.plan(case.query, on_event=preview)
    wait_delivered(preview, "PlanReady")
    assert event_problems(preview.events, "preview") == []

    for what, operation in ((case.query, "run_query"), (plan, "run_plan")):
        events = Events()
        run = engine.start(what, on_event=events)
        result = finished(run, events)
        wait_delivered(events, "RunFinished")
        assert event_problems(events.events, operation) == [], operation
        _progress_matches(events.events, result)

    events = Events()
    first = finished(engine.start(failing.query, on_event=events), events)
    wait_delivered(events, "RunFinished")
    _progress_matches(events.events, first)
    assert first.failures and all(f.target_index == 0 and f.partition_ids for f in first.failures)
    unresolved = {pc.id for pc in first.coverage.partitions if pc.is_leaf and pc.unresolved}
    assert {p for f in first.failures for p in f.partition_ids} <= unresolved | {pc.id for pc in first.coverage.partitions}
    events = Events()
    again = finished(engine.retry(first, which=RetrySelector(), on_event=events), events)
    wait_delivered(events, "RunFinished")
    assert event_problems(events.events, "retry") == []
    assert again.complete and again.failures == ()
    _progress_matches(events.events, again)


def test_the_credential_gives_its_length_never_its_key():
    assert Credential(TEST_KEY).length == len(TEST_KEY)


# --------------------------------------------------------------------------
# Records and CSV
# --------------------------------------------------------------------------


def test_results_and_views_offer_the_export_signatures():
    assert signature_problems(StoredResult, ResultExports) == []
    assert signature_problems(StoredView, ViewExports) == []


def test_records_are_typed_or_raw_with_or_without_context_and_repeated_names_have_their_own_keys():
    r = result_of([make_set()])
    rows = list(r.to_records())
    assert len(rows) == 7
    assert list(rows[0]) == ["product", "vintage", "sumlev", "desc", "POP", "RATE", "NAME", "GEO_ID", "NAME__2", "state", "county"]
    assert rows[0]["POP"] == 100 and rows[0]["vintage"] == 2023 and rows[0]["RATE"] == 0.5
    raw = next(r.to_records(typed=False, context=False))
    assert raw["POP"] == "100" and "product" not in raw and raw["NAME__2"] == "C0"
    view_rows = list(result_of([make_set(), other_set()]).view([1]).to_records())
    assert list(view_rows[0])[:5] == ["product_ctx", "vintage", "sumlev", "desc", "POP"] and view_rows[0]["product"] == "mine"
    assert view_rows[0]["product_ctx"] == "acs/acs5"
    two = list(result_of([make_set(), other_set()]).to_records(sets=[1, 0]))
    assert [x["vintage"] for x in two] == [2022] * 2 + [2023] * 7 and two[0]["RATE"] is None


def test_an_incomplete_result_is_exported_only_when_acknowledged(tmp_path):
    from cendat.engine.store import StoredSet

    s = make_set()
    incomplete = result_of([StoredSet(target=s.target, columns=s.columns, segments=[], state="unresolved")], complete=False)
    with pytest.raises(IncompleteResultError) as info:
        incomplete.to_records()
    assert info.value.result is incomplete and info.value.codes == ("result.incomplete",)
    with pytest.raises(IncompleteResultError):
        incomplete.to_csv(tmp_path / "x.csv")
    with pytest.raises(IncompleteResultError):
        incomplete.view().to_records()
    assert os.listdir(tmp_path) == []
    assert list(incomplete.to_records(allow_incomplete=True)) == []
    info = incomplete.to_csv(tmp_path / "x.csv", allow_incomplete=True)
    assert info.rows == 0 and (tmp_path / "x.csv").read_text(encoding="utf-8").startswith("product,vintage")
    with pytest.raises(ConversionError):
        list(incomplete.to_records(allow_incomplete="yes"))


def test_csv_is_utf8_written_atomically_and_can_be_made_spreadsheet_safe(tmp_path):
    r = result_of([make_set()])
    path = tmp_path / "out.csv"
    info = r.to_csv(path)
    data = path.read_bytes()
    assert not data.startswith(b"\xef\xbb\xbf") and b"\r\n" in data
    table = list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))
    assert table[0][:5] == ["product", "vintage", "sumlev", "desc", "POP"] and len(table) == 8
    assert table[1][-2:] == ["10", "000"] and info.rows == 7 and info.bytes == len(data) and info.path == str(path)
    safe = r.to_csv(tmp_path / "safe.csv", spreadsheet_safe=True, typed=False, context=False)
    rows = list(csv.reader(io.StringIO((tmp_path / "safe.csv").read_text(encoding="utf-8"), newline="")))
    assert rows[1][-1] == '="000"' and rows[1][0] == "100" and safe.rows == 7
    r.to_csv(path, context=False)  # replaces the file
    assert path.read_text(encoding="utf-8").startswith("POP,")
    assert sorted(os.listdir(tmp_path)) == ["out.csv", "safe.csv"]
    with pytest.raises(ConversionError):
        r.to_csv(tmp_path)
    with pytest.raises(ConversionError):
        r.to_csv(tmp_path / "missing" / "x.csv")


def test_a_cancelled_or_failed_export_leaves_the_file_as_it_was(tmp_path, monkeypatch):
    r = result_of([make_set()])
    path = tmp_path / "out.csv"
    path.write_text("before", encoding="utf-8")
    token = CancelToken()
    token.cancel()
    with pytest.raises(OperationCancelled):
        r.to_csv(path, cancel=token)
    assert path.read_text(encoding="utf-8") == "before" and os.listdir(tmp_path) == ["out.csv"]
    from cendat.engine import export

    def refuse(*args):
        raise PermissionError("in use")

    monkeypatch.setattr(export.os, "replace", refuse)
    with pytest.raises(ConversionError) as info:
        r.to_csv(path)
    assert "open in another program" in str(info.value)
    assert path.read_text(encoding="utf-8") == "before" and os.listdir(tmp_path) == ["out.csv"]


def test_exports_follow_the_reader_close_rules(tmp_path):
    r = result_of([make_set()])
    rows = r.to_records()
    view = r.view()
    r.close()
    with pytest.raises(RunStateError):
        next(rows)
    with pytest.raises(RunStateError):
        r.to_records()
    with pytest.raises(RunStateError):
        view.to_csv(tmp_path / "x.csv")
    assert os.listdir(tmp_path) == []


def test_frames_and_tabulation_are_declared_and_not_yet_available():
    r = result_of([make_set()])
    for call in (r.to_polars, r.to_pandas, r.to_geopandas, lambda: r.tabulate("POP", sets=[0])):
        with pytest.raises(ConversionError) as info:
            call()
        assert info.value.codes == ("convert.not_available",)


def test_a_result_a_run_returned_exports_its_rows(make, tmp_path):
    case = county_case(TWO_STATES)
    result = make(case).start(case.query).result(timeout=10)
    rows = list(result.to_records())
    assert len(rows) == 8 and rows[0]["desc"] == "county"
    assert result.to_csv(tmp_path / "c.csv").rows == 8


def test_listing_many_codes_observes_cancellation_between_rows():
    from cendat.contracts.catalog import CANCEL_EVERY
    from cendat.testing import large_case

    case = large_case(CANCEL_EVERY * 4, counties=2)
    product = case.query.targets[0].product
    cat = ScenarioCatalog(Scenario(case, products=(ProductRecord.make(ref=product, title="ACS"),)))

    class After:
        def __init__(self, n):
            self.n, self.reads = n, 0

        @property
        def cancelled(self):
            self.reads += 1
            return self.reads > self.n

    assert len(cat.codes(product, TRACT, cancel=After(10**6))) == CANCEL_EVERY * 4
    token = After(2)
    with pytest.raises(OperationCancelled):
        cat.codes(product, TRACT, cancel=token)
    assert token.reads == 3
