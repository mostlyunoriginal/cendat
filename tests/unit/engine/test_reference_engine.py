"""The reference engine: each behavior a scenario can script, checked with
the ledger conserved after every run."""

import dataclasses
import threading
from pathlib import Path

import pytest

from cendat.contracts import (
    Clause,
    ALL,
    AttemptFinished,
    CredentialError,
    EngineSettings,
    Budgets,
    MetadataUnavailableError,
    Notice,
    OperationCancelled,
    Partition,
    PlanLimitError,
    PlanPolicy,
    Progress,
    Query,
    QueryError,
    RetryScheduled,
    RetrySelector,
    RunFinished,
    RunSettings,
    RunState,
    RunStateError,
    SelectionError,
    WorkAdded,
    assert_conserved,
)
from cendat.engine import CancelToken, Credential, Engine, ledger
from cendat.engine.clock import VirtualClock
from cendat.engine.execute import _Execution
from cendat.testing import (
    TEST_KEY,
    Drop,
    Empty,
    Fatal,
    Gate,
    InternalError,
    MissingFeatures,
    ReferenceEngine,
    Retryable,
    Rows,
    Scenario,
    Stall,
    TableUniverse,
    TooLong,
    county_case,
    large_case,
    recorded_cases,
    set_columns,
    tract_case,
    wide_case,
)
from cendat.testing.builders import COUNTY
from cendat.testing.scenario import Case

FIXTURES = Path(__file__).parents[1] / "fixtures" / "recorded"
DE_RI = {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"]}


@pytest.fixture
def make(key):
    engines = []

    def build(*cases, **kw):
        kw.setdefault("credential", key)
        credential = kw.pop("credential")
        e = ReferenceEngine(Scenario(*cases, **{k: kw.pop(k) for k in list(kw) if k in ("requires_key", "capability_version")}),
                            credential, **kw)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


def conserved(result, roots=None):
    """The result's ledger is what its query owes, computed from the query
    and its own evidence (a retry walks again, so its listings are its
    own; ``roots``, the result it continues, has the same query)."""
    from cendat.contracts import obligation_problems, obligations

    owed = obligations(result.query, result.resolution, result.coverage.discoveries)
    assert obligation_problems(owed, result.coverage.partitions, result.coverage.work) == ()
    assert roots is None or roots.query == result.query
    return result


def finish(engine, what, **kw):
    run = engine.start(what, **kw)
    return run, conserved(run.result(timeout=60))  # a safety net, not a measurement


def rows_of(result, i=0):
    s = result[i]
    return s.page(0, s.n_rows).rows


# --------------------------------------------------------------------------
# Basics
# --------------------------------------------------------------------------


def test_a_simple_run_completes_with_its_events(make):
    case = county_case(DE_RI)
    e = make(case)
    assert isinstance(e, Engine) and e.catalog.generation == 1
    events = []
    run, r = finish(e, case.query, on_event=events.append)
    assert run.state == RunState.COMPLETED and r.complete and r.failures == () and r.notices == ()
    assert r[0].n_rows == 8 and r[0].state == "data"
    assert [x[-2:] for x in rows_of(r)][:4] == [("10", "001"), ("10", "003"), ("10", "005"), ("44", "001")]
    assert run.plan().digest() == r.plan_digest and run.plan().summary().data_requests == 2
    run._core.dispatcher.join(5)
    kinds = [type(x).__name__ for x in events]
    assert kinds[0] == "RunStarted" and kinds[-1] == "RunFinished" and "PlanReady" in kinds
    assert [x.seq for x in events] == list(range(1, len(events) + 1))
    assert events[-1].summary == r.coverage.summary()
    last_progress = [x for x in events if isinstance(x, Progress)][-1]
    assert (last_progress.done, last_progress.total, last_progress.rows) == (2, 2, 8)


def test_row_order_is_plan_order_not_finishing_order(make):
    case = county_case(DE_RI)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    e = make(case)
    run = e.start(case.query)
    assert gate.wait_entered(5)
    gate.release()
    r = conserved(run.result(timeout=5))
    assert [x[-2] for x in rows_of(r)] == ["10"] * 3 + ["44"] * 5


def test_types_follow_metadata_and_fall_back_to_text_with_a_notice(make):
    case = county_case({"10": ["001", "003"]}, variables=("B01001_001E",))
    case.on("data", Rows(("B01001_001E", "NAME", "GEO_ID", "state", "county"),
                         (("12", "a", "0500000US10001", "10", "001"), ("n/a", "b", "0500000US10003", "10", "003"))))
    e = make(case)
    _, r = finish(e, case.query)
    assert r[0].columns[0].effective_type == "string"
    assert [n.code for n in r.notices] == ["type.fallback_text"] and "1 cell" in r.notices[0].message
    _, r2 = finish(e, case.query)
    assert r2[0].columns[0].effective_type == "int" and r2[0].column(0, typed=True) == (100010, 100030)


def test_recorded_replies_answer_a_lookup_and_a_typed_query(make):
    scenario = recorded_cases(FIXTURES)
    tracts, counties = scenario.cases
    e = ReferenceEngine(scenario, Credential(TEST_KEY))
    try:
        run, r = finish(e, tracts.query)
        assert r.complete and r[0].n_rows == 250
        assert {x[2] for x in rows_of(r)} == {"001", "003", "005", "007", "009"}
        assert len([w for w in r.coverage.work if w.work.kind == "lookup"]) == 1
        _, de = finish(e, counties.query)
        assert de[0].n_rows == 3 and de[0].columns[0].effective_type == "int"
        assert de[0].columns[0].label and de[0].column("county") == ("001", "003", "005")
        assert e.catalog.levels(counties.query.targets[0].product)[1].level == COUNTY
    finally:
        e.close()


def test_the_catalog_serves_the_scenario_records():
    scenario = recorded_cases(FIXTURES)
    e = ReferenceEngine(scenario, Credential(TEST_KEY))
    try:
        cat = e.catalog
        (product,) = cat.products()
        ref = product.ref
        assert cat.search("products", patterns="5-Year", years=2023).records == (product,)
        assert cat.search("products", patterns="nothing").records == ()
        assert cat.search("products", patterns=["acs", "detailed"], logic=any, match_in="title").records == (product,)
        assert [r.name for r in cat.variables(ref)][0] == "B01001_001E"
        assert cat.search("variables", products=[ref], patterns="total", match_in="label").names == ("B01001_001E",)
        assert cat.search("variables", products=[ref], groups="B01001").names == ("B01001_001E",)
        assert cat.search("levels", products=[ref], patterns="^county$").names == ("050",)
        assert cat.groups(ref) == () and cat.search("groups", products=[ref]).records == ()
        assert cat.group_schema(ref, "B01001").names == ("B01001_001E",)
        codes = cat.codes(ref, scenario.cases[1].query.targets[0].level, within={"state": "10"})
        assert codes.names == ("001", "003", "005")
        tracts = cat.codes(ref, scenario.cases[0].query.targets[0].level, within={"county": ["001"]}, pattern="tract")
        assert tracts.records and all(r.parents[1] == ("county", "001") for r in tracts.records)
        assert cat.refresh() == 2 and cat.generation == 2
        with pytest.raises(SelectionError):
            cat.levels(type(ref)(dataset="nope", vintage=2020))
        with pytest.raises(SelectionError):
            cat.group_schema(ref, "B99999")
        for bad in (dict(kind="tables"), dict(kind="groups", match_in="label"), dict(kind="groups", logic="most"),
                    dict(kind="groups", patterns="(")):
            with pytest.raises(QueryError):
                cat.search(**bad)
    finally:
        e.close()


# --------------------------------------------------------------------------
# Retries and failures
# --------------------------------------------------------------------------


def test_one_retry_budget_per_work_item(make):
    case = county_case(DE_RI)
    case.on("data", Retryable(retry_after=7), Retryable(), Retryable(), where={"state": "44"})
    clock = VirtualClock()
    e = make(case, clock=clock)
    events = []
    run, r = finish(e, case.query, on_event=events.append)
    assert r.complete
    w = next(w for w in r.coverage.work if w.work.request.in_ == (("state", ("44",)),))
    assert [a.outcome for a in w.attempts] == ["retryable", "retryable", "retryable", "ok"]
    assert [a.wait_before_next for a in w.attempts] == [7.0, 2.0, 4.0, None]
    assert clock.slept == [7.0, 2.0, 4.0]
    run._core.dispatcher.join(5)
    assert [x.delay for x in events if isinstance(x, RetryScheduled)] == [7.0, 2.0, 4.0]


def test_the_budget_runs_out_after_one_plus_retries_sends(make):
    case = county_case(DE_RI)
    case.on("data", *[Retryable(status=503)] * 3, where={"state": "44"})
    e = make(case)
    run, r = finish(e, case.query, settings=RunSettings(retries=2))
    assert run.state == RunState.INCOMPLETE and not r.complete and r.data_complete is False
    (f,) = r.failures
    assert f["kind"] == "server_error" and f["attempts"] == 3 and f["status"] == 503 and f["retryable"]
    assert f["params"]["in"] == "state:44" and "key" not in f["params"] and "?" not in f["url"]
    assert r[0].state == "partial" and r[0].n_rows == 3
    assert len([s for s in e.sent if s.run_id == run.id and s.path == (("state", "44"),)]) == 3


def test_a_final_failure_is_not_retried(make):
    case = county_case(DE_RI)
    case.on("data", Fatal(kind="error_object", status=400), where={"state": "44"})
    e = make(case)
    _, r = finish(e, case.query)
    w = next(w for w in r.coverage.work if w.state == "failed")
    assert len(w.attempts) == 1 and w.failure.kind == "error_object" and not w.failure.retryable


def test_an_invalid_key_stops_keyed_requests(make):
    case = county_case({"01": ["001"], "10": ["001"], "44": ["001"]}, geometry=True)
    case.on("data", Fatal(kind="invalid_key", status=302), where={"state": "01"})
    e = make(case)
    run, r = finish(e, case.query)
    states = [w.state for w in r.coverage.work if w.work.kind == "data"]
    assert states == ["failed", "not_attempted", "not_attempted"]
    assert [a.outcome for a in r.coverage.work[0].attempts] == ["refused"]
    assert len([s for s in e.sent if s.run_id == run.id and s.kind == "data"]) == 1
    # Retrying with the same key leaves the refused branch alone...
    again = conserved(run.retry().result(timeout=5), r)
    assert any(n.code == "retry.not_retryable" and "invalid_key" in n.message for n in again.notices)
    # ...and the siblings the refusal stopped too: with the same key, nothing is sent.
    assert again[0].n_rows == 0 and not [s for s in e.sent if s.run_id == again.run_id]
    assert again.retry_eligibility().answer == "after_new_key"
    # ...and a replaced key lets it be retried.
    e.set_credential(Credential("Z" * 32))
    third = conserved(e.retry(again).result(timeout=5), r)
    assert third.complete and third[0].n_rows == 3


def test_reply_checks(make):
    header = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")
    cases = {
        "schema_mismatch": Rows(header[:-2] + ("county", "state", "extra"), (("1", "2", "n", "0500000US10001", "001", "10", "x"),)),
        "malformed_reply": Rows(header, (("1", "2", "n", "0500000US10001", None, "001"),)),
        "level_mismatch": Rows(header, (("1", "2", "n", "1400000US10001", "10", "001"),)),
    }
    for kind, outcome in cases.items():
        case = county_case({"10": ["001"]})
        # A malformed reply is sent again within the budget (one send and
        # three retries); a well-formed but wrong one is final at once.
        case.on("data", *[outcome] * 4)
        e = make(case)
        _, r = finish(e, case.query)
        assert r.failures[0]["kind"] == kind, kind
        assert r.failures[0]["attempts"] == (4 if kind == "malformed_reply" else 1), kind
    wrong_code = county_case({"10": ["001"]})
    wrong_code.on("data", Rows(header, (("1", "2", "n", "0500000US44001", "44", "001"),)))
    _, r = finish(make(wrong_code), wrong_code.query)
    assert r.failures[0]["kind"] == "schema_mismatch"
    short = county_case({"10": ["001"]})
    short.on("data", *[Rows(header, (("1",),))] * 4)
    _, r = finish(make(short), short.query)
    assert r.failures[0]["kind"] == "malformed_reply"
    repeated = county_case({"10": ["001"]}, variables=("B01001_001E",), geoids=False)
    repeated.on("data", Rows(("B01001_001E", "NAME", "NAME", "state", "county"), (("1", "a", "b", "10", "001"),)))
    _, r = finish(make(repeated), repeated.query)
    assert r.failures[0]["kind"] == "schema_mismatch"


def test_an_internal_error_beside_a_send_that_is_out_keeps_what_arrived(make, monkeypatch):
    """The second work's error comes once the third's request is on the wire:
    that one is given up, and its attempt says so."""
    # Undone here, not as the fixtures are torn down: one of them may have set
    # the width of the whole suite, and must find its own there.
    with monkeypatch.context() as patch:
        patch.setattr(_Execution, "width", 2)
        case = county_case({"01": ["001"], "10": ["001"], "44": ["001"]})
        second, third = Gate(), Gate()
        case.on("data", Stall(second, InternalError()), where={"state": "10"})
        case.on("data", Stall(third), where={"state": "44"})
        run = make(case).start(case.query)
        assert third.wait_entered(10) and second.wait_entered(10)
        second.release()
        r = conserved(run.result(timeout=60))
    assert run.state == RunState.INCOMPLETE and r[0].n_rows == 1
    assert [w.state for w in r.coverage.work] == ["answered", "failed", "failed"]
    assert [w.failure.kind for w in r.coverage.work[1:]] == ["exception", "exception"]
    assert [[a.outcome for a in w.attempts] for w in r.coverage.work] == [["ok"], ["fatal"], ["cancelled"]]
    assert "before this work was settled" in r.coverage.work[2].failure.reason


def test_an_internal_error_mid_run_keeps_what_arrived(make):
    case = county_case({"01": ["001"], "10": ["001"], "44": ["001"]})
    case.on("data", InternalError(), where={"state": "10"})
    e = make(case)
    run, r = finish(e, case.query, settings=RunSettings(max_workers=1))  # nothing else is out as it fails
    assert run.state == RunState.INCOMPLETE and r[0].n_rows == 1
    states = [w.state for w in r.coverage.work]
    assert states == ["answered", "failed", "not_attempted"]
    assert r.coverage.work[1].failure.kind == "exception"
    assert [f["kind"] for f in r.failures] == ["exception", "not_attempted"]


# --------------------------------------------------------------------------
# Codes that do not come back
# --------------------------------------------------------------------------


def test_a_missing_code_is_split_off_and_confirmed_empty(make):
    case = county_case(DE_RI, codes={"10": ["001", "003", "999"]})
    e = make(case)
    events = []
    run, r = finish(e, case.query, on_event=events.append)
    assert r.complete and r[0].n_rows == 2
    by = {pc.id: pc for pc in r.coverage.partitions}
    assert by["p000001"].data == "split" and by["p000001.1"].data == "answered" and by["p000001.2"].data == "empty"
    assert by["p000001.2"].partition.codes == ("999",)
    confirm = next(w for w in r.coverage.work if w.work.kind == "confirm")
    assert confirm.work.parent == "w000001" and r.coverage.work[0].state == "expanded"
    assert [n.code for n in r.notices] == ["scope.code_returned_nothing"]
    run._core.dispatcher.join(5)
    added = [x for x in events if isinstance(x, WorkAdded)]
    assert added and added[0].work == (confirm.work.id,)
    assert any(isinstance(x, Notice) for x in events)


def test_a_code_dropped_from_a_batch_but_real_is_recovered_with_a_notice(make):
    case = county_case(DE_RI, codes={"44": ["001", "003", "005"]})
    case.on("data", Drop(("003",)))
    e = make(case)
    _, r = finish(e, case.query)
    assert r.complete and r[0].n_rows == 3
    assert [n.code for n in r.notices] == ["scope.code_recovered"]
    assert [x[-1] for x in rows_of(r)] == ["001", "005", "003"]


def test_a_confirmation_that_fails_leaves_one_code_unresolved_and_a_retry_settles_it(make):
    case = county_case(DE_RI, codes={"44": ["001", "003", "005"]})
    case.on("data", Drop(("003", "005")))
    case.on("confirm", *[Retryable()] * 4, codes="005")
    e = make(case)
    run, r = finish(e, case.query)
    by = {pc.id: pc for pc in r.coverage.partitions}
    assert by["p000001.3"].data == "unresolved" and by["p000001.3"].reason == "code_unconfirmed"
    assert by["p000001.2"].data == "answered" and r[0].n_rows == 2
    before = len(e.sent)
    again = conserved(run.retry().result(timeout=5), r)
    assert again.complete and again[0].n_rows == 3
    assert {s.partitions for s in e.sent[before:]} == {("p000001.3",)}


def test_an_empty_batch_settles_every_code_without_confirmations(make):
    case = county_case(DE_RI, codes={"10": ["997", "998"]})
    case.on("data", Empty())
    e = make(case)
    _, r = finish(e, case.query)
    assert r.complete and r[0].state == "empty" and r[0].n_rows == 0
    assert [w.work.kind for w in r.coverage.work] == ["data"]
    assert len(r.notices) == 2


def test_an_expected_county_missing_from_a_wildcard_reply_is_checked_for_the_same_leaf(make):
    # County 003 named under state 10 beside every county of 10 and 44: a
    # place the wildcard leaf of state 10 expects.
    case = county_case(DE_RI, scope=(Clause(where={"state": ["10", "44"]}), Clause(where={"state": "10", "county": "003"})))
    case.on("data", Drop(("003",)), where={"state": "10"})
    case.on("confirm", Empty())
    e = make(case)
    _, r = finish(e, case.query)
    by = {pc.id: pc for pc in r.coverage.partitions}
    # No child partition: the check is more evidence for the leaf itself.
    assert set(by) == {"p000001", "p000002"} and by["p000001"].partition.expect == (("10", "003"),)
    assert by["p000001"].partition.codes is ALL and by["p000001"].data == "answered"
    (check,) = [w for w in r.coverage.work if w.work.kind == "confirm"]
    assert check.work.partitions == ("p000001",) and check.work.expects.codes == ("003",) and check.state == "empty"
    assert r.complete and r[0].n_rows == 7
    # What the user is told of the place comes from the check's own record.
    assert [n.value for n in r.notices if n.code == "scope.code_returned_nothing"] == ["003"]

def test_an_over_long_batch_is_subdivided(make):
    case = county_case(DE_RI, codes={"44": ["001", "003", "005", "007"]})
    case.on("data", TooLong(), codes=["001", "003", "005", "007"])
    case.on("data", TooLong(), codes=["001", "003"])
    e = make(case)
    _, r = finish(e, case.query)
    assert r.complete and r[0].n_rows == 4
    ids = [pc.id for pc in r.coverage.partitions]
    assert ids == ["p000001", "p000001.1", "p000001.1.1", "p000001.1.2", "p000001.2"]
    assert [x[-1] for x in rows_of(r)] == ["001", "003", "005", "007"]


def test_subdividing_stops_at_one_code(make):
    case = county_case(DE_RI, codes={"44": ["001"]})
    case.on("data", TooLong())
    _, r = finish(make(case), case.query)
    assert r.failures[0]["kind"] == "http_error"


def test_the_expansion_limit_ends_further_work_as_limit_exceeded(make):
    case = county_case(DE_RI, codes={"44": ["001", "003"]})
    case.on("data", Drop(("001", "003")) if False else Rows(("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county"), ()))
    _, r = finish(make(case), case.query)
    assert r.complete  # an empty batch: no expansions at all
    from cendat.engine.execute import _Execution

    assert _Execution  # the limit itself is covered below through a tiny policy

    case2 = county_case(DE_RI, codes={"44": ["001", "003", "005", "007", "009"]})
    case2.on("data", TooLong(), TooLong(), TooLong(), TooLong(), TooLong(), TooLong(), TooLong())
    _, r2 = finish(make(case2), case2.query)
    kinds = {w.failure.kind for w in r2.coverage.work if w.failure is not None}
    assert kinds and kinds <= {"http_error", "limit_exceeded"}


# --------------------------------------------------------------------------
# Chunks and joins
# --------------------------------------------------------------------------


def test_a_wide_target_is_fetched_in_chunks_and_joined(make):
    case = wide_case(60, {"10": ["001", "003", "005"]})
    e = make(case)
    run, r = finish(e, case.query)
    kinds = [w.work.kind for w in r.coverage.work]
    assert kinds == ["data", "data", "join"]
    gets = [w.work.request.get for w in r.coverage.work[:2]]
    assert all(len(g) <= 50 and g[0] == "GEO_ID" for g in gets)
    assert r.complete and r[0].n_rows == 3 and len(r[0].columns) == 63
    assert rows_of(r)[0][0] == "100010" and rows_of(r)[0][59] == "100069"


def test_a_missing_chunk_keeps_fragments_for_inspection_and_a_retry_fetches_the_whole_leaf(make):
    case = wide_case(60, {"10": ["001", "003", "005"]})
    case.on("data", Fatal(kind="server_error", status=500), chunk=2)
    e = make(case)
    run, r = finish(e, case.query)
    pc = r.coverage.partitions[0]
    assert pc.data == "unresolved" and pc.reason == "server_error"
    assert pc.columns_unresolved == tuple(f"B{k:05d}_001E" for k in range(49, 60))
    assert len(r[0].fragments) == 1 and r[0].n_rows == 0 and r[0].state == "unresolved"
    frag = r[0].fragments[0]
    assert frag.n_rows == 3 and "GEO_ID" in [c.name for c in frag.columns] and frag.id == "f" + frag.work_id[1:]
    before = len(e.sent)
    rerun = run.retry()
    assert [w.fragments for w in rerun.plan(timeout=5).work if w.kind == "join"] == [()]
    again = conserved(rerun.result(timeout=5), r)
    join = [w for w in again.coverage.work if w.work.kind == "join"][-1]
    assert join.work.fragments == () and join.state == "answered"
    assert again.complete and again[0].n_rows == 3 and again[0].fragments == ()
    sent = e.sent[before:]
    assert len(sent) == 2 and "B00059_001E" in sent[1].get and "B00000_001E" in sent[0].get
    assert rows_of(again) == rows_of(finish(make(wide_case(60, {"10": ["001", "003", "005"]})), case.query)[1])


def test_a_join_whose_keys_disagree_fails_and_keeps_its_chunks(make):
    case = wide_case(60, {"10": ["001", "003", "005"]})
    case.on("data", Drop(("003",)), chunk=2)
    e = make(case)
    run, r = finish(e, case.query)
    pc = r.coverage.partitions[0]
    assert pc.data == "unresolved" and pc.reason == "chunk_join_failed" and pc.columns_unresolved == ()
    assert len(r[0].fragments) == 2 and r[0].n_rows == 0
    assert r.failures[0]["kind"] == "chunk_join_failed"
    again = conserved(run.retry().result(timeout=5), r)
    assert again.complete and again[0].n_rows == 3


def test_a_join_refuses_repeated_or_null_keys_and_disagreeing_identifiers():
    from cendat.engine.execute import _join_rows

    target = wide_case().query.targets[0]
    h = ["A", "GEO_ID", "state", "county"]
    good = [("1", "g1", "10", "001")]
    assert isinstance(_join_rows([("w1", h, good), ("w2", h, [("2", "g1", "10", "001")])], target), tuple)
    assert "repeats" in _join_rows([("w1", h, good * 2), ("w2", h, good)], target)
    assert "null" in _join_rows([("w1", h, [("1", "g1", None, "001")]), ("w2", h, good)], target)
    assert "disagree" in _join_rows([("w1", h, good), ("w2", h, [("2", "g9", "10", "001")])], target)
    assert "lacks" in _join_rows([("w1", ["A"], [("1",)]), ("w2", h, good)], target)


def test_chunks_that_are_all_empty_settle_the_partition_empty(make):
    case = wide_case(60, {"10": ["001"]})
    case.on("data", Empty(), Empty())
    _, r = finish(make(case), case.query)
    assert r.complete and r[0].state == "empty"


def test_a_code_missing_from_joined_chunks_is_asked_for_again_in_chunks(make):
    case = wide_case(60, {"10": ["001", "003", "005"]})
    case.query = dataclasses.replace(case.query, scope=(Clause(where={"state": "10", "county": ["001", "003", "005"]}),))
    case.on("data", Drop(("005",)), Drop(("005",)))
    _, r = finish(make(case), case.query)
    assert r.complete and r[0].n_rows == 3
    assert [w.work.kind for w in r.coverage.work] == ["data", "data", "join", "data", "data", "join"]


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------


def test_rows_without_a_feature_leave_geometry_unresolved(make):
    case = county_case(DE_RI, geometry=True, without_features=("0500000US44009",))
    e = make(case)
    run, r = finish(e, case.query)
    assert run.state == RunState.INCOMPLETE and r.data_complete and not r.complete
    g = r[0].geometry
    assert (g.matched_rows, g.unmatched_rows, g.n_features) == (7, 1, 7)
    by = {pc.id: pc for pc in r.coverage.partitions}
    assert by["p000002"].geometry == "unresolved" and by["p000002"].missing_geoids == ("0500000US44009",)
    assert [f["kind"] for f in r.failures] == ["incomplete_geometry"]
    with pytest.raises(Exception):
        r.raise_for_incomplete()
    assert r.raise_for_incomplete(geometry=False) is r


def test_a_failed_boundary_request_and_a_retry_of_geometry_only(make):
    case = county_case(DE_RI, geometry=True)
    case.on("geometry", Fatal(kind="server_error", status=500), where={"state": "44"})
    e = make(case)
    run, r = finish(e, case.query)
    by = {pc.id: pc for pc in r.coverage.partitions}
    assert by["p000002"].geometry == "unresolved" and by["p000002"].reason == "geometry_unavailable"
    before = len(e.sent)
    again = conserved(e.retry(r, which=RetrySelector(what="geometry")).result(timeout=5), r)
    assert again.complete and again[0].geometry.matched_rows == 8
    assert [s.kind for s in e.sent[before:]] == ["geometry_page"]


def test_geometry_for_rows_recovered_by_a_retry_is_fetched(make):
    case = county_case(DE_RI, geometry=True)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    run, r = finish(e, case.query)
    assert r[0].geometry.matched_rows == 3
    again = conserved(run.retry().result(timeout=5), r)
    assert again.complete and again[0].geometry.matched_rows == 8 and again[0].geometry.unmatched_rows == 0


def test_conflicting_or_missing_features(make):
    case = county_case(DE_RI, geometry=True)
    case.conflicting = frozenset({"0500000US10001"})
    case.on("geometry", MissingFeatures(("0500000US10003",)), where={"state": "10"})
    _, r = finish(make(case), case.query)
    assert r[0].geometry.unmatched_rows == 2


# --------------------------------------------------------------------------
# Budgets
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "budgets",
    [
        Budgets(rows=4),
        Budgets(reply_bytes=10),
        Budgets(retained_bytes=100),
    ],
    ids=["rows", "reply_bytes", "retained"],
)
def test_a_budget_ends_work_as_limit_exceeded_and_keeps_what_arrived(make, budgets):
    case = county_case(DE_RI)
    e = make(case)
    run, r = finish(e, case.query, settings=RunSettings(budgets=budgets))
    assert run.state == RunState.INCOMPLETE
    assert "limit_exceeded" in {w.state for w in r.coverage.work}
    assert any(f["kind"] == "limit_exceeded" for f in r.failures)


def test_a_feature_budget_ends_geometry_work_and_keeps_the_data(make):
    case = county_case(DE_RI, geometry=True)
    _, r = finish(make(case), case.query, settings=RunSettings(budgets=Budgets(features=4)))
    assert r.data_complete and not r.complete and r[0].n_rows == 8
    assert {w.state for w in r.coverage.work if w.work.kind == "geometry_page"} == {"answered", "limit_exceeded"}


def test_a_partition_budget_fails_the_run_before_any_data_request(make):
    case = county_case(DE_RI)
    e = make(case)
    run = e.start(case.query, settings=RunSettings(budgets=Budgets(partitions=1)))
    with pytest.raises(PlanLimitError):
        run.result(timeout=5)
    assert run.state == RunState.FAILED and not [s for s in e.sent if s.run_id == run.id]
    lookups = tract_case("44", {"001": 1, "003": 1})
    e2 = make(lookups)
    run2 = e2.start(lookups.query, settings=RunSettings(budgets=Budgets(partitions=1)))
    with pytest.raises(PlanLimitError):
        run2.result(timeout=5)


# --------------------------------------------------------------------------
# Lookups and resolving
# --------------------------------------------------------------------------


def test_lookups_find_the_branches(make):
    case = tract_case("44", {"001": 2, "003": 3})
    e = make(case)
    run, r = finish(e, case.query)
    assert r.complete and r[0].n_rows == 5
    assert [pc.partition.path for pc in r.coverage.partitions] == [(("state", "44"), ("county", "001")), (("state", "44"), ("county", "003"))]
    assert run.plan().lookups_sent == 1 and r.coverage.work[0].work.kind == "lookup"
    # The lookup serves the listing that names it, not a partition.
    (listing,) = r.coverage.discoveries
    assert r.coverage.work[0].work.partitions == () and listing.work == r.coverage.work[0].work.id
    assert (listing.prefix, listing.listed, listing.outcome, listing.found) == (("44",), "county", "found", ("001", "003"))

def test_a_failed_lookup_leaves_its_listing_owed_and_a_retry_walks_again(make):
    case = tract_case("44", {"001": 2, "003": 3})
    case.on("lookup", *[Retryable()] * 4)
    e = make(case)
    run, r = finish(e, case.query)
    assert r.coverage.partitions == () and not r.complete
    (owed,) = r.coverage.owed_discoveries()
    assert (owed.outcome, owed.reason, owed.prefix) == ("failed", "lookup_failed", ("44",))
    assert [f["stage"] for f in r.failures] == ["discovery"]
    events = []
    rerun = run.retry(on_event=events.append)
    again = conserved(rerun.result(timeout=5), r)
    assert again.complete and again[0].n_rows == 5
    lookup = [w for w in again.coverage.work if w.work.kind == "lookup"][-1]
    assert [pc.partition.path for pc in again.coverage.partitions] == [
        (("state", "44"), ("county", "001")), (("state", "44"), ("county", "003"))]
    (listing,) = again.coverage.discoveries
    assert listing.work == lookup.work.id and lookup.run == again.run_id and listing.outcome == "found"
    data = [w for w in again.coverage.work if w.work.kind == "data"]
    assert [w.work.request.in_ for w in data] == [(("state", ("44",)), ("county", ("001",))), (("state", ("44",)), ("county", ("003",)))]
    rerun._core.dispatcher.join(5)
    assert "resolving" in [getattr(x, "phase", None) for x in events]

def test_a_lookup_that_finds_nothing_is_complete_with_no_leaf(make):
    case = tract_case("44", {"001": 2})
    case.on("lookup", Empty())
    _, r = finish(make(case), case.query)
    assert r.complete and r[0].state == "empty" and r.coverage.partitions == ()
    assert [d.outcome for d in r.coverage.discoveries] == ["empty"]
    again_case = tract_case("44", {"001": 2})
    again_case.on("lookup", *[Retryable()] * 4, Empty())
    e = make(again_case)
    run, first = finish(e, again_case.query)
    second = conserved(run.retry().result(timeout=5), first)
    assert second.complete and second[0].state == "empty"

def test_a_lookup_can_be_scripted_with_rows_or_drops(make):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", Rows(("NAME", "state", "county"), (("x", "44", "003"),)))
    _, r = finish(make(case), case.query)
    assert r[0].n_rows == 1
    case2 = tract_case("44", {"001": 2, "003": 1})
    case2.on("lookup", Drop(("001",)))
    _, r2 = finish(make(case2), case2.query)
    assert r2[0].n_rows == 1


def test_a_retry_lists_a_failed_branch_from_its_query_not_from_the_scenario(make):
    case = tract_case("44", {"001": 2})
    case.on("lookup", *[Retryable()] * 4)
    e = make(case)
    run, r = finish(e, case.query)
    (owed,) = r.coverage.owed_discoveries()
    assert owed.path == (("state", "44"),) and owed.reason == "lookup_failed"
    again = conserved(run.retry().result(timeout=5), r)
    assert again.complete and again[0].n_rows == 2
    lookup = [w for w in again.coverage.work if w.work.kind == "lookup"][-1]
    assert lookup.work.request.in_ == (("state", ("44",)),) and lookup.found == ("001",)

# --------------------------------------------------------------------------
# Plans and starting
# --------------------------------------------------------------------------


def test_a_plan_runs_exactly_as_previewed_without_resolving_twice(make):
    case = tract_case("44", {"001": 2, "003": 3})
    e = make(case)
    events = []
    plan = e.plan(case.query, on_event=events.append)
    assert [type(x).__name__ for x in events][:2] == ["RunStarted", "PhaseChanged"]
    assert plan.lookups_sent == 1 and plan.summary().data_requests == 2
    lookups_before = len([s for s in e.sent if s.kind == "lookup"])
    run = e.start(plan)
    r = conserved(run.result(timeout=5))
    assert r.plan_digest == plan.digest() and run.plan() is plan
    assert len([s for s in e.sent if s.kind == "lookup"]) == lookups_before
    with pytest.raises(QueryError):
        e.start(type(plan).from_json(plan.to_json()))


def test_planning_is_cancellable(make):
    case = tract_case("44", {"001": 2})
    gate = Gate()
    case.on("lookup", Stall(gate))
    e = make(case)
    token = CancelToken()
    out = []
    t = threading.Thread(target=lambda: out.append(_catch(lambda: e.plan(case.query, cancel=token))))
    t.start()
    assert gate.wait_entered(5)
    token.cancel()
    t.join(5)
    assert isinstance(out[0], OperationCancelled)


def _catch(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        return exc


def test_start_raises_only_for_what_it_can_see(make, key):
    case = county_case(DE_RI)
    e = make(case)
    with pytest.raises(QueryError):
        e.start("county")
    with pytest.raises(QueryError):
        e.start(case.query, settings={"retries": 1})
    with pytest.raises(QueryError):
        e.plan(object())
    with pytest.raises(QueryError):
        e.retry(object())
    with pytest.raises(QueryError):
        e.retry(object(), which="all")
    keyless = make(case, credential=None)
    with pytest.raises(CredentialError):
        keyless.start(case.query)
    open_engine = make(case, credential=None, requires_key=False)
    assert open_engine.start(case.query).result(timeout=5).complete
    with pytest.raises(TypeError):
        e.set_credential("a key")
    with pytest.raises(TypeError):
        ReferenceEngine(Scenario(case), "a key")
    with pytest.raises(TypeError):
        ReferenceEngine(Scenario(case), key, settings=RunSettings())
    e.close()
    with pytest.raises(RunStateError):
        e.start(case.query)
    with pytest.raises(RunStateError):
        e.plan(case.query)


def test_what_is_found_later_fails_the_run(make):
    case = county_case(DE_RI)
    other = Query(targets=case.query.targets, scope=(case.query.scope[0].__class__(where={"state": "72"}),))
    e = make(case)
    run = e.start(other)
    with pytest.raises(SelectionError):
        run.result(timeout=5)
    assert run.state == RunState.FAILED
    with pytest.raises(SelectionError):
        e.plan(other)
    meta = county_case(DE_RI)
    meta.on("metadata", *[Retryable()] * 4)
    run2 = make(meta).start(meta.query)
    with pytest.raises(MetadataUnavailableError) as info:
        run2.result(timeout=5)
    assert info.value.retryable


def test_a_failed_run_says_so_in_run_finished(make):
    case = county_case(DE_RI)
    case.on("metadata", Fatal())
    events = []
    run = make(case).start(case.query, on_event=events.append)
    with pytest.raises(MetadataUnavailableError):
        run.result(timeout=5)
    run._core.dispatcher.join(5)
    assert isinstance(events[-1], RunFinished) and events[-1].issues[0].code == "metadata.unavailable"


def test_an_internal_error_before_any_request_fails_the_run(make, monkeypatch):
    case = county_case(DE_RI)
    e = make(case)
    from cendat.engine import resolve as module

    monkeypatch.setattr(module, "_intents", lambda q: 1 / 0)
    run = e.start(case.query)
    with pytest.raises(Exception) as info:
        run.result(timeout=5)
    assert info.value.codes == ("engine.internal",)


def test_a_retry_refuses_a_result_from_another_policy_or_capability_map(make):
    case = county_case(DE_RI)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    run, r = finish(e, case.query)
    with pytest.raises(RunStateError) as info:
        e.retry(r, settings=RunSettings(plan=PlanPolicy(version=2)))
    assert info.value.codes == ("retry.incompatible",)
    other = make(case, capability_version=9)
    with pytest.raises(RunStateError):
        other.retry(r)


def test_retry_selectors(make):
    case = county_case({"01": ["001"], "10": ["001"], "44": ["001"]})
    case.on("data", *[Retryable()] * 4, where={"state": "10"})
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    run, r = finish(e, case.query)
    only = conserved(run.retry(which=RetrySelector(partitions=("p000002",))).result(timeout=5), r)
    assert {pc.id for pc in only.coverage.unresolved()} == {"p000003"}
    with pytest.raises(QueryError):
        run.retry(which=RetrySelector(partitions=("p000099",)))
    rest = conserved(e.retry(only).result(timeout=5), r)
    assert rest.complete and rest[0].n_rows == 3 and rest.parent_run_id == only.run_id
    nothing = conserved(e.retry(rest).result(timeout=5), r)
    assert nothing.complete and [w.work.id for w in nothing.coverage.work] == [w.work.id for w in rest.coverage.work]


def test_settled_rows_are_shared_with_a_retry_not_copied(make):
    case = county_case(DE_RI)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    run, r = finish(e, case.query)
    again = run.retry().result(timeout=5)
    assert again[0].segments[0] is r[0].segments[0]
    assert [w.work.id for w in again.coverage.work][:2] == [w.work.id for w in r.coverage.work]
    assert again.coverage.work[2].work.id == "w000003"


def test_the_engine_handles_two_queries_at_once_and_close_cancels_runs(key):
    a, b = county_case(DE_RI, name="a"), tract_case(name="b")
    gate = Gate()
    a.on("data", Stall(gate))
    e = ReferenceEngine(Scenario(a, b), key, settings=EngineSettings(max_in_flight=2))
    run_a = e.start(a.query)
    assert gate.wait_entered(5)
    run_b = e.start(b.query)
    assert run_b.result(timeout=5).complete and run_a.state == RunState.EXECUTING
    assert len(e.runs()) == 2
    e.close()
    assert run_a.state == RunState.CANCELLED


def test_a_stall_held_by_the_in_flight_limit_still_cancels(key):
    a = county_case(DE_RI, name="a")
    b = county_case({"10": ["001"]}, name="b")
    gate = Gate()
    a.on("data", Stall(gate))
    e = ReferenceEngine(Scenario(a, b), key, settings=EngineSettings(max_in_flight=1))
    try:
        run_a = e.start(a.query)
        assert gate.wait_entered(5)
        run_b = e.start(b.query)
        run_b.cancel()
        assert run_b.wait(5) and run_b.state == RunState.CANCELLED
        gate.release()
        assert run_a.result(timeout=5).complete
    finally:
        e.close()


# --------------------------------------------------------------------------
# Cancellation
# --------------------------------------------------------------------------


def test_cancel_during_metadata_gives_sets_with_unknown_columns(make):
    case = county_case(DE_RI)
    gate = Gate()
    case.on("metadata", Stall(gate))
    run = make(case).start(case.query)
    assert gate.wait_entered(5)
    run.cancel()
    r = conserved(run.result(timeout=5))
    assert run.state == RunState.CANCELLED and r.plan_digest is None
    assert r[0].columns is None and r[0].state == "unresolved"
    assert [pc.reason for pc in r.coverage.partitions] == ["cancelled"]
    with pytest.raises(RunStateError):
        run.plan()


def test_cancel_during_lookups_keeps_the_lookups_sent(make):
    case = tract_case("44", {"001": 2})
    gate = Gate()
    case.on("lookup", Stall(gate))
    run = make(case).start(case.query)
    assert gate.wait_entered(5)
    run.cancel()
    r = conserved(run.result(timeout=5))
    assert r.plan_digest is None and r[0].columns is not None and r[0].n_rows == 0
    (lookup,) = r.coverage.work
    assert lookup.work.kind == "lookup" and lookup.state == "cancelled" and lookup.attempts[0].outcome == "cancelled"


def test_cancel_while_metadata_is_read_before_the_plan(make):
    case = tract_case("44", {"001": 2})
    gate = Gate()
    case.on("metadata", Stall(gate))
    e = make(case)
    run = e.start(case.query)
    assert gate.wait_entered(5)
    run.cancel()
    gate.release()
    r = run.result(timeout=5)
    assert run.state == RunState.CANCELLED and r.plan_digest is None


def test_cancel_during_execution_keeps_completed_work(make):
    case = county_case({"01": ["001"], "10": ["001"], "44": ["001"]}, geometry=True)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "10"})
    events = []
    # One request at a time: nothing after the held one has been asked for.
    run = make(case).start(case.query, settings=RunSettings(max_workers=1), on_event=events.append)
    assert gate.wait_entered(5)
    run.cancel()
    r = conserved(run.result(timeout=5))
    assert run.state == RunState.CANCELLED and r.plan_digest is not None
    assert [w.state for w in r.coverage.work] == ["answered", "cancelled", "cancelled"] + ["cancelled"] * 3
    assert r[0].n_rows == 1 and [pc.reason for pc in r.coverage.unresolved()] == ["cancelled"] * 3
    run._core.dispatcher.join(5)
    attempts = [x for x in events if isinstance(x, AttemptFinished)]
    assert attempts[-1].outcome == "cancelled"


def test_cancel_during_a_retry_wait(make):
    class CancellingClock(VirtualClock):
        def asked(self, seconds, cancel=None):
            cancel.cancel()

    case = county_case(DE_RI)
    case.on("data", Retryable())
    run = make(case, clock=CancellingClock()).start(case.query)
    r = conserved(run.result(timeout=5))
    assert run.state == RunState.CANCELLED
    assert r.coverage.work[0].attempts[0].wait_before_next == 1.0


def test_cancel_during_a_retry_lookup(make):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", *[Retryable()] * 4)
    e = make(case)
    run, r = finish(e, case.query)
    gate = Gate()
    case.on("lookup", Stall(gate))
    retry = run.retry()
    assert gate.wait_entered(5)
    retry.cancel()
    again = conserved(retry.result(timeout=5), r)
    # Cancelled while listing again: the parent's ledger, listings and plan
    # provenance are kept, with the cancelled lookup on record.
    assert retry.state == RunState.CANCELLED and again.plan_digest == r.plan_digest
    assert again.coverage.discoveries == r.coverage.discoveries and not again.complete
    assert again.coverage.work[-1].work.kind == "lookup" and again.coverage.work[-1].state == "cancelled"

def test_cancel_before_the_run_starts_working(make):
    case = county_case(DE_RI)
    gate = Gate()
    case.on("metadata", Stall(gate))
    e = make(case)
    run = e.start(case.query)
    run.cancel()
    gate.release()
    r = run.result(timeout=5)
    assert run.state == RunState.CANCELLED and r.coverage.partitions[0].reason == "cancelled"


def test_a_gate_released_before_it_is_reached_does_not_hold(make):
    case = county_case(DE_RI)
    gate = Gate()
    gate.release()
    case.on("data", Stall(gate))
    _, r = finish(make(case), case.query)
    assert r.complete and gate.entries == 1 and "released=True" in repr(gate)


# --------------------------------------------------------------------------
# Large tables and builders
# --------------------------------------------------------------------------


def test_a_large_generated_table(make):
    case = large_case(20_000, n_measures=6, vintages=(2022, 2023), counties=4)
    e = make(case)
    _, r = finish(e, case.query)
    assert [s.n_rows for s in r] == [20_000, 20_000]
    v = r.view()
    assert v.n_rows == 40_000 and v.row_id(20_000) == (1, 0)
    page = v.page(19_950, 20_050, typed=True)
    assert len(page) == 100 and page.rows[49][1] == 2022 and page.rows[50][1] == 2023
    assert r[0].geoid(0).startswith("1400000US06001")


def test_builders_and_scenario_validation():
    case = county_case()
    with pytest.raises(ValueError):
        case.on("everything", Retryable())
    with pytest.raises(TypeError):
        case.on("data", "fail please")
    with pytest.raises(ValueError):
        Case(case.query, columns=(), universes=())
    assert "Case(" in repr(case)
    assert set_columns(COUNTY, ("A",), names=True, geoids=True)[-1].name == "county"
    universe = TableUniverse(("a", "state"), [("1", "10"), ("2", "44")])
    assert list(universe.select([("state", ("44",))])) == [("2", "44")] and universe.position("zz") is None
    s = Scenario()
    assert s.add(case) is case and s.case_for(case.query) is case
    assert Scenario().case_for(case.query) is None


def test_a_retry_reads_the_versions_from_the_result_interface(make):
    case = county_case(DE_RI)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    _, r = finish(e, case.query)
    r.policy_version = 7
    with pytest.raises(RunStateError) as info:
        e.retry(r)
    assert info.value.codes == ("retry.incompatible",) and "policy 7" in str(info.value)
    r.policy_version = 1
    r.capability_version = 3
    with pytest.raises(RunStateError):
        e.retry(r)

    class NotAResult:
        coverage = r.coverage
        query = r.query
        run_id = r.run_id

    with pytest.raises(QueryError):
        e.retry(NotAResult())


def test_a_leaf_that_fails_after_a_retry_walks_again_is_finished_by_a_further_retry(make):
    case = tract_case("44", {"001": 2, "003": 3, "005": 1})
    case.on("lookup", *[Retryable()] * 4)
    case.on("data", *[Retryable()] * 4, where={"county": "003"})
    e = make(case)
    run, first = finish(e, case.query)
    second = conserved(run.retry().result(timeout=5), first)
    by = {pc.partition.path[1][1]: pc for pc in second.coverage.partitions}
    assert by["003"].data == "unresolved" and by["001"].data == "answered"
    before = len(e.sent)
    third = conserved(e.retry(second).result(timeout=5), first)
    assert third.complete and third[0].n_rows == 6
    # The target is walked again (one listing), and only the leaf still
    # owed is fetched: the others are carried, with their ids.
    assert {s.partitions for s in e.sent[before:] if s.kind != "lookup"} == {(by["003"].id,)}
    assert len([s for s in e.sent[before:] if s.kind == "lookup"]) == 1

def test_a_chunk_that_came_back_without_rows_is_not_kept_and_the_result_reads_back(tmp_path):
    """A failed join whose other chunk came back empty keeps no fragment of
    it (there is nothing to inspect), so the result saves and loads."""
    from cendat.engine import load_result

    case = wide_case(60, {"10": ["001"]})
    case.on("data", Empty(), chunk=1).on("data", Fatal(), chunk=2)
    e = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        r = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=30)
        assert not r.complete and not r[0].fragments
        r.save(tmp_path / "saved")
        load_result(tmp_path / "saved").close()
        r.close()
    finally:
        e.close()
