"""Planning inputs, the columns a target is asked for, level selectors across
products, the events of each operation, failure addressing, the notice
vocabulary and where an issue points, exports' shared rules, and query
files."""

import dataclasses
import json
import os

import pytest

from cendat.contracts import (
    Budgets,
    Clause,
    Column,
    EngineSettings,
    ExportInfo,
    FailureRecord,
    GeometryCapability,
    Group,
    Issue,
    LevelRecord,
    LevelRef,
    Options,
    PlanLimitError,
    PlanningInputs,
    PlanPolicy,
    ProductRef,
    Query,
    QueryError,
    QueryFileError,
    RetrySelector,
    RunSettings,
    ScopeError,
    Tabulation,
    Target,
    TargetInputs,
    Variables,
    applicable_clauses,
    check_planning_inputs,
    issue_location_problems,
    load_query,
    planned_columns,
    query_columns,
    save_query,
    scope_from_within,
)
from cendat.contracts import errors as E
from cendat.contracts.convert import column_keys, spreadsheet_cell
from cendat.contracts.events import (
    AttemptFinished,
    Notice,
    PhaseChanged,
    PlanReady,
    Progress,
    RunFinished,
    RunStarted,
    RunState,
    ThrottleChanged,
    WorkAdded,
    event_problems,
)

ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
ACS5_2022 = ProductRef(dataset="acs/acs5", vintage=2022)
PUMS = ProductRef(dataset="acs/acs1/pums", vintage=2022)
STATE = LevelRef(name="state", sumlev="040", requires=())
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))


def query(*targets, scope=(Clause(where={"state": "10"}),), options=Options()):
    return Query(targets=targets, scope=scope, options=options)


def target(product=ACS5, level=COUNTY, names=("B01001_001E",)):
    return Target(product=product, level=level, measures=Variables(names=names))


# Options and the columns a target is asked for ----------------------------------


def test_asking_for_boundaries_leaves_the_identifier_option_as_given():
    assert Options(geometry=True).geoids is False
    with_ids = query(target(), options=Options(geometry=True, geoids=True))
    without = query(target(), options=Options(geometry=True))
    assert without.options.geoids is False and without.to_json()["options"]["geoids"] is False
    # the digest of a query that asks for boundaries without identifiers is its own
    assert with_ids.digest() != without.digest()
    assert Query.from_json(without.to_json()) == without


def test_the_columns_say_why_an_identifier_is_fetched():
    q = query(target(names=("B01001_001E", "B01001_002E")), options=Options(names=True, geometry=True))
    assert planned_columns(q, 0) == (("B01001_001E", None), ("B01001_002E", None), ("NAME", None), ("GEO_ID", "geometry"),
                                     ("state", None), ("county", None))
    asked = query(target(), options=Options(geoids=True, geometry=True))
    assert dict(planned_columns(asked, 0))["GEO_ID"] is None
    plain = query(target(), options=Options(names=True))
    assert "GEO_ID" not in dict(planned_columns(plain, 0))
    attrs = query(target(), options=Options(attributes=True))
    assert [n for n, _ in planned_columns(attrs, 0, attributes=("B01001_001EA", "B01001_001M"))][:3] == [
        "B01001_001E", "B01001_001EA", "B01001_001M"]
    group = Query(targets=(Target(product=ACS5, level=COUNTY, measures=Group(name="B01001")),), scope=(Clause(where={"state": "10"}),),
                  options=Options(geometry=True))
    with pytest.raises(ValueError):
        planned_columns(group, 0)
    assert dict(planned_columns(group, 0, members=("B01001_001E", "GEO_ID", "NAME")))["GEO_ID"] is None
    assert dict(planned_columns(group, 0, members=("B01001_001E", "NAME")))["GEO_ID"] == "geometry"
    assert query_columns(q, 0) == frozenset(n for n, _ in planned_columns(q, 0))


def test_a_column_added_for_boundaries_is_marked_and_kept():
    c = Column(index=3, name="GEO_ID", role="geoid", added_for="geometry")
    assert Column.from_json(c.to_json()) == c and c.to_json()["added_for"] == "geometry"
    assert "added_for" not in Column(index=0, name="GEO_ID", role="geoid").to_json()
    for bad in (dict(name="NAME", added_for="geometry"), dict(name="GEO_ID", added_for="user")):
        with pytest.raises(ValueError):
            Column(index=0, role="geoid", **bad)


# Level selectors across products ---------------------------------------------------


def test_a_level_selector_applies_to_that_level_in_every_product():
    targets = (target(ACS5, COUNTY), target(ACS5_2022, COUNTY), target(ACS5, TRACT))
    scope = (Clause(where={"state": "10"}, levels=(COUNTY,)), Clause(where={"state": "44"}, levels=(TRACT,)))
    assert applicable_clauses(scope, [t.level for t in targets]) == ((0,), (0,), (1,))
    q = Query(targets=targets, scope=scope)
    assert q.scope[0].levels == (COUNTY,)


def test_a_product_qualified_selector_is_its_level_when_no_other_product_selects_it():
    record = LevelRecord(product=ACS5, level=COUNTY, wildcard=("state",))
    for selector in ((ACS5, COUNTY), record, [record]):
        clause = Clause(where={"state": "10"}, levels=selector)
        assert clause == Clause(where={"state": "10"}, levels=(COUNTY,))
        assert clause.qualified == ((COUNTY, (ACS5,)),)
        q = Query(targets=(target(ACS5, COUNTY), target(ACS5_2022, TRACT)),
                  scope=(clause, Clause(where={"state": "10"}, levels=(TRACT,))))
        assert q.to_json()["scope"][0]["levels"] == [COUNTY.to_json()]


def test_different_scopes_for_one_level_in_two_vintages_are_refused_with_advice():
    first = Clause(where={"state": "10"}, levels=((ACS5, COUNTY),))
    second = Clause(where={"state": "44"}, levels=((ACS5_2022, COUNTY),))
    with pytest.raises(QueryError) as info:
        Query(targets=(target(ACS5, COUNTY), target(ACS5_2022, COUNTY)), scope=(first, second))
    assert info.value.codes == ("query.bad_scope", "query.bad_scope")
    issue = info.value.issues[0]
    assert issue.path == ("within", 0, "levels", 0) and issue.field == "within" and "run two queries" in issue.message
    with pytest.raises(QueryError):
        Clause(where={"state": "10"}, levels=((ACS5, "county"),))


# Planning inputs ------------------------------------------------------------------------


def test_planning_inputs_carry_what_the_planner_needs():
    cap = GeometryCapability(service="tigerWMS_ACS2023", layer=82, id_prefix="0500000US", id_parts=("state", "county"),
                             filters=(("state", "STATE"), ("county", "COUNTY")), out_fields=("GEOID",))
    entry = TargetInputs(target=0, chunking=True, join_key=("state", "county", "GEO_ID"), geometry=cap)
    inputs = PlanningInputs(policy=PlanPolicy(url_budget=3000, max_columns=20), key_length=40, targets=(entry,), capability_version=3)
    assert (inputs.url_budget, inputs.max_columns, inputs.key_length) == (3000, 20, 40)
    assert inputs[0].batches_codes and cap.field_for("county") == "COUNTY" and cap.field_for("tract") is None
    assert not TargetInputs(target=0, batching=()).batches_codes
    for bad in (
        lambda: TargetInputs(target=0, batching=("both",)),
        lambda: TargetInputs(target=0, chunking=True),
        lambda: TargetInputs(target=-1),
        lambda: PlanningInputs(targets=(TargetInputs(target=1),)),
        lambda: PlanningInputs(key_length=129),
        lambda: PlanningInputs(key_length=16),
        lambda: PlanningInputs(key_length=31),
        lambda: GeometryCapability(service="key", layer=1),
        lambda: GeometryCapability(service="s", layer=1, order_by="key"),
        lambda: GeometryCapability(service="s", layer=1, filters=(("state", "key"),)),
        lambda: GeometryCapability(service="s", layer=10_000),
    ):
        with pytest.raises(ValueError):
            bad()


def _inputs(*entries, max_columns=50):
    return PlanningInputs(policy=PlanPolicy(max_columns=max_columns), targets=entries)


def test_a_policy_that_cannot_work_is_refused_with_its_reason():
    wide = query(target(names=tuple(f"B{k:05d}_001E" for k in range(10))), options=Options(geoids=True))
    columns = (tuple(n for n, _ in planned_columns(wide, 0)),)
    chunkable = TargetInputs(target=0, chunking=True, join_key=("state", "county", "GEO_ID"))
    check_planning_inputs(_inputs(chunkable, max_columns=5), wide, columns)
    with pytest.raises(PlanLimitError) as info:
        check_planning_inputs(_inputs(chunkable, max_columns=1), wide, columns)
    issue = info.value.issues[0]
    assert issue.code == "settings.out_of_range" and issue.field == "settings" and issue.path == ("plan", "max_columns")
    assert "key columns" in issue.message and "GEO_ID" in issue.message
    with pytest.raises(PlanLimitError) as info:
        check_planning_inputs(_inputs(TargetInputs(target=0), max_columns=5), wide, columns)
    assert info.value.codes == ("plan.too_many_columns",)
    with pytest.raises(PlanLimitError) as info:
        check_planning_inputs(_inputs(TargetInputs(target=0, chunking=True, join_key=("state", "county", "SERIALNO")), max_columns=5),
                              wide, columns)
    assert "SERIALNO" in info.value.issues[0].message
    with pytest.raises(PlanLimitError) as info:
        check_planning_inputs(_inputs(TargetInputs(target=0, batching=("inner_parent",))), wide, columns)
    assert info.value.issues[0].path == ("plan", "batch_inner_parent")
    group = Query(targets=(Target(product=ACS5, level=COUNTY, measures=Group(name="B01001")),), scope=wide.scope)
    check_planning_inputs(_inputs(TargetInputs(target=0), max_columns=1), group, (("A",) * 60,))
    with pytest.raises(ValueError):
        check_planning_inputs(_inputs(), wide, columns)


# Events of each operation ------------------------------------------------------------------

RUN = "r-0123456789abcdef"


def stream(*specs):
    out = []
    for k, (cls, fields) in enumerate(specs, start=1):
        out.append(cls(run_id=RUN, seq=k, at=float(k), **fields))
    return out


START = (RunStarted, {"query_digest": "sha256:" + "0" * 64})
READY = (PlanReady, {"intents": 1, "work": 1, "requests_exact": 1, "requests_estimated": 1})
DONE = (RunFinished, {"state": RunState.COMPLETED, "complete": True})


def phase(name):
    return (PhaseChanged, {"phase": name})


def attempt(wid="w000001"):
    return (AttemptFinished, {"work_id": wid, "attempt": 1, "outcome": "ok"})


def progress(done, total, estimated=False):
    return (Progress, {"done": done, "total": total, "estimated": estimated})


def test_the_events_of_each_operation_in_order():
    preview = stream(START, phase("resolving"), attempt("w000001"), phase("planning"), READY)
    assert event_problems(preview, "preview") == []
    query_run = stream(START, phase("resolving"), attempt(), phase("planning"), READY, phase("executing"), attempt("w000002"),
                       progress(1, 2, True), (WorkAdded, {"parent": "w000002", "work": ("w000003",)}),
                       (ThrottleChanged, {"host": "api.census.gov", "limit": 8, "reason": "HTTP 429"}), progress(2, 2),
                       phase("reconciling"), phase("finishing"), DONE)
    assert event_problems(query_run, "run_query") == [] and event_problems(query_run, "retry") == []
    assert event_problems(query_run, "run") == []
    plan_run = stream(START, READY, phase("executing"), attempt(), progress(1, 1), phase("finishing"), DONE)
    assert event_problems(plan_run, "run_plan") == []
    cancelled = stream(START, phase("resolving"), attempt(), (RunFinished, {"state": RunState.CANCELLED, "complete": False}))
    assert event_problems(cancelled, "run_query") == []


@pytest.mark.parametrize(
    "operation, specs, found",
    [
        ("preview", (START, phase("resolving"), phase("planning"), READY, DONE), "RunFinished"),
        ("preview", (START, phase("resolving")), "does not end with PlanReady"),
        ("run_query", (START, phase("planning"), phase("resolving"), READY, DONE), "out of order"),
        ("run_plan", (START, phase("resolving"), READY, DONE), "not one of this operation's"),
        ("run_query", (START, phase("resolving"), READY, DONE), "outside the planning phase"),
        ("run_query", (START, phase("resolving"), phase("planning"), phase("executing"), DONE), "before PlanReady"),
        ("run_query", (START, phase("resolving"), phase("planning"), READY, READY, DONE), "a second PlanReady"),
        ("run_query", (START, attempt(), DONE), "outside resolving"),
        ("run_query", (START, phase("resolving"), progress(0, 1), DONE), "Progress (seq 3) before PlanReady"),
        ("run_plan", (START, READY, phase("executing"), progress(1, 2), DONE), "not exact"),
        ("run_plan", (START, READY, phase("executing"), progress(2, 2, True), DONE), "not exact"),
        ("run_plan", (START, READY, phase("executing")), "no RunFinished"),
        ("run_plan", (START, READY, DONE, attempt()), "after RunFinished"),
        ("run_plan", (READY, DONE), "not RunStarted"),
        ("run_plan", (START, START, READY, DONE), "a second RunStarted"),
        ("run_plan", (START, READY, phase("executing"), phase("executing"), DONE), "out of order"),
        ("run_plan", (START, (Notice, {"issue": Issue(code="scope.code_recovered", message="m")}), READY, DONE), ""),
    ],
)
def test_the_checker_names_what_is_wrong(operation, specs, found):
    problems = event_problems(stream(*specs), operation)
    if found:
        assert any(found in p for p in problems), problems
    else:
        assert problems == []


def test_the_checker_reads_numbering_runs_and_time():
    events = stream(START, READY, DONE)
    assert event_problems(events[:1] + events[2:], "run_plan", ended=False) == ["seq is not 1, 2, 3 ..."]
    other = dataclasses.replace(events[1], run_id="r-fedcba9876543210")
    assert "the events name more than one run" in event_problems([events[0], other, events[2]], "run_plan")
    late = dataclasses.replace(events[1], at=0.0)
    assert "'at' decreases" in event_problems([events[0], late, events[2]], "run_plan")
    assert event_problems([], "run") == ["no event was delivered"]
    with pytest.raises(ValueError):
        event_problems(events, "replay")


def test_a_throttle_event_names_its_host():
    e = ThrottleChanged(run_id=RUN, seq=1, at=0.0, host="tigerweb.geo.census.gov", limit=2, reason="HTTP 503")
    assert e.host == "tigerweb.geo.census.gov"
    for host in ("", "https://api.census.gov/data", 5):
        with pytest.raises(ValueError):
            ThrottleChanged(run_id=RUN, seq=1, at=0.0, host=host, limit=2, reason="x")


# Failures, notices, issue locations -----------------------------------------------------------


def test_a_failure_names_the_target_and_partitions_it_bears_on():
    rec = FailureRecord(stage="data", kind="server_error", reason="503", target_index=1, partition_ids=["p000001", "p000002.1"])
    assert rec.partition_ids == ("p000001", "p000002.1") and FailureRecord.from_json(rec.to_json()) == rec
    assert set(rec) == {"stage", "kind", "url", "params", "status", "reason", "product", "vintage", "sumlev", "level", "work_id",
                        "attempts", "retryable"}  # the mapping keeps the keys code written for 0.9.0 reads
    plain = FailureRecord(stage="data", kind="server_error", reason="503")
    assert "target_index" not in plain.to_json() and "partition_ids" not in plain.to_json()
    for bad in (dict(target_index=-1), dict(target_index=True), dict(partition_ids=("w000001",)), dict(partition_ids=("p000001",) * 2)):
        with pytest.raises(ValueError):
            FailureRecord(stage="data", kind="server_error", reason="503", **bad)


def test_the_notice_vocabulary_is_complete_and_closed():
    for code in ("geometry.count_mismatch", "geometry.conflicting_feature", "geometry.unsupported", "geometry.limit_exceeded",
                 "scope.code_returned_nothing", "scope.code_recovered", "type.fallback_text", "type.widened",
                 "retry.not_retryable", "plan.lookup_failed"):
        assert code in E.NOTICE_CODES and code in E.ISSUE_CODES
    assert E.NOTICE_CODES <= E.ISSUE_CODES
    assert "convert.not_available" in E.ISSUE_CODES


def _raised(call):
    try:
        call()
    except E.CendatError as exc:
        return exc.issues
    raise AssertionError("nothing was raised")


#: Every place that raises a located issue, with the value it was given and
#: the names that value has at its top.
SITES = [
    (lambda: Clause(where={"state": ["10", 5]}), {"state", "levels"}),
    (lambda: Clause(where={"state": "10"}, levels=("county",)), {"state", "levels"}),
    (lambda: Variables(names=("ok", "not ok")), {"names"}),
    (lambda: Group(name="not ok"), {"name"}),
    (lambda: Options(names="yes"), {"names", "geoids", "attributes", "geometry"}),
    (lambda: Target(product="acs", level=COUNTY, measures=Variables(names=("A",))), {"product", "level", "measures"}),
    (lambda: Query(targets=(), scope=()), {"targets", "within", "options", "schema"}),
    (lambda: Query(targets=(target(),), scope=(Clause(where={"state": "10"}, levels=((ACS5_2022, COUNTY),)),)), {"within"}),
    (lambda: scope_from_within([{"state": "10"}, {"county": 3}]), {"within"}),
    (lambda: Query.from_json({"schema": 1, "targets": [{}], "scope": [], "options": {}}), {"targets", "scope", "options", "schema"}),
    (lambda: RunSettings(max_workers=0, timeout=-1), {"max_workers", "retries", "timeout", "deadline", "budgets", "plan"}),
    (lambda: EngineSettings(max_in_flight=0), {"max_in_flight", "connect_timeout"}),
    (lambda: Budgets(rows=0), {"partitions", "work", "rows", "reply_bytes", "bytes_in_flight", "retained_bytes", "features"}),
    (lambda: PlanPolicy(max_columns=0), {"version", "url_budget", "max_columns", "batch_inner_parent", "page_size"}),
    (lambda: RetrySelector(what="some", partitions=("x",)), {"what", "partitions"}),
    (lambda: applicable_clauses((Clause(where={"tract": "1"}, levels=(COUNTY,)), Clause(where={"place": "1"})), (COUNTY, STATE)),
     {"within"}),
]


@pytest.mark.parametrize("call, roots", SITES)
def test_every_issue_points_into_the_value_it_was_given(call, roots):
    issues = _raised(call)
    for issue in issues:
        assert issue_location_problems(issue, roots) == [], issue


def test_the_location_check_names_what_breaks_the_convention():
    assert issue_location_problems(Issue(code="query.bad_value", message="m", path=("a",)))  # a path without a field
    assert issue_location_problems(Issue(code="query.bad_value", message="m", field="within", path=("x",)), {"within"})
    assert issue_location_problems(Issue(code="query.bad_value", message="m", field="within", path=("within", 0)), {"within"}) == []


def test_scope_errors_and_catalog_errors_are_located():
    with pytest.raises(ScopeError) as info:
        applicable_clauses((Clause(where={"tract": "1"}),), (COUNTY,))
    assert all(i.field == "within" and (not i.path or i.path[0] == "within") for i in info.value.issues)


# Exports' shared rules and query files ------------------------------------------------------------


def test_record_keys_and_spreadsheet_cells():
    assert column_keys([("NAME", 1), ("NAME", 2)]) == ("NAME", "NAME__2")
    cases = {
        "=HYPERLINK(1)": "'=HYPERLINK(1)", "+1+1": "'+1+1", "+1": "+1", "-5": "-5", "-x": "'-x", "@SUM(A1)": "'@SUM(A1)", "\tx": "'\tx",
        "001": '="001"', "0": "0", "10": "10", "1234567890123456": '="1234567890123456"', "County 001": "County 001",
    }
    for value, safe in cases.items():
        assert spreadsheet_cell(value) == safe
    assert spreadsheet_cell(None) is None and spreadsheet_cell(5) == 5


def test_tabulation_and_export_values():
    t = Tabulation(columns=("SEX", "n", "pct", "cumn", "cumpct"), rows=[("1", 3, 60.0, 3, 60.0)], excluded=[("null_weight", 2)])
    assert t.rows == (("1", 3, 60.0, 3, 60.0),) and t.excluded == (("null_weight", 2),)
    assert str(t).startswith("shape: (1, 5)")
    for bad in (dict(columns=("SEX",), rows=()), dict(columns=("SEX", "n", "pct", "cumn", "cumpct"), rows=[("1",)]),
                dict(columns=("SEX", "SEX", "n", "pct", "cumn", "cumpct"), rows=()),
                dict(columns=("n", "pct", "cumn", "cumpct"), rows=(), excluded=[("other", 1)]),
                dict(columns=("n", "pct", "cumn", "cumpct"), rows=(), notices=("x",))):
        with pytest.raises(ValueError):
            Tabulation(**bad)
    assert ExportInfo(path="x.csv", rows=1, bytes=10).rows == 1
    with pytest.raises(ValueError):
        ExportInfo(path="", rows=0, bytes=0)


def test_a_query_is_saved_atomically_and_read_back_as_untrusted_input(tmp_path):
    q = query(target(), options=Options(names=True, geometry=True))
    path = tmp_path / "q.json"
    q.save(path)
    assert load_query(path) == q == Query.load(path)
    assert json.loads(path.read_text(encoding="utf-8")) == q.to_json()
    assert [p.name for p in tmp_path.iterdir()] == ["q.json"]  # no temporary file left
    with pytest.raises(QueryFileError) as info:
        q.save(path)
    assert info.value.codes == ("file.exists",)
    other = query(target(names=("B01001_002E",)))
    save_query(other, path, overwrite=True)
    assert load_query(path) == other
    (tmp_path / "folder").mkdir()
    with pytest.raises(QueryFileError) as info:
        save_query(q, tmp_path / "folder", overwrite=True)
    assert info.value.codes == ("file.exists",)
    with pytest.raises(QueryFileError) as info:
        save_query(q, tmp_path / "missing" / "q.json")
    assert info.value.codes == ("file.not_found",)
    with pytest.raises(QueryError):
        save_query(q.to_json(), path)


@pytest.mark.parametrize(
    "content, code",
    [
        (b"{", "file.not_json"),
        (b'{"schema": 9, "targets": [], "scope": [], "options": {}}', "file.newer_schema"),
        (b'{"schema": 1, "targets": [], "scope": [], "options": {}, "run": "x"}', "file.unknown_field"),
        (b"\xff\xfe", "file.not_json"),
    ],
)
def test_a_query_file_that_cannot_be_accepted_is_refused(tmp_path, content, code):
    path = tmp_path / "q.json"
    path.write_bytes(content)
    with pytest.raises(QueryFileError) as info:
        load_query(path)
    assert code in info.value.codes


def test_a_query_file_must_exist_be_a_plain_file_and_be_small(tmp_path, monkeypatch):
    from cendat.contracts import queryfile

    with pytest.raises(QueryFileError) as info:
        load_query(tmp_path / "none.json")
    assert info.value.codes == ("file.not_found",)
    with pytest.raises(QueryFileError) as info:
        load_query(tmp_path)
    assert info.value.codes == ("file.damaged",)
    big = tmp_path / "big.json"
    big.write_bytes(b" " * 2048)
    monkeypatch.setattr(queryfile, "MAX_JSON_BYTES", 1024)
    with pytest.raises(QueryFileError) as info:
        load_query(big)
    assert info.value.codes == ("query.too_large",)


def test_a_query_is_written_as_python_that_rebuilds_it():
    import ast

    q = query(target())
    script = q.to_python()
    assert isinstance(script, str) and "Query.from_json(" in script
    assert Query.from_json(ast.literal_eval(script[script.index("{") : script.rindex("}") + 1])) == q
    from cendat.contracts import query_to_python

    with pytest.raises(QueryError):
        query_to_python("q")


def test_a_failed_write_leaves_nothing_behind(tmp_path, monkeypatch):
    from cendat.contracts import queryfile

    def refuse(*args, **kwargs):
        raise PermissionError("no")

    monkeypatch.setattr(queryfile.os, "replace", refuse)
    with pytest.raises(QueryFileError) as info:
        save_query(query(target()), tmp_path / "q.json")
    assert info.value.codes == ("file.damaged",) and os.listdir(tmp_path) == []



def test_a_query_file_that_cannot_be_opened_is_damaged(tmp_path, monkeypatch):
    from cendat.contracts import queryfile

    path = tmp_path / "q.json"
    query(target()).save(path)

    def refuse(*args, **kwargs):
        raise PermissionError("no")

    monkeypatch.setattr(queryfile.os, "open", refuse)
    with pytest.raises(QueryFileError) as info:
        load_query(path)
    assert info.value.codes == ("file.damaged",)
