"""Retry: provenance, what a retry inherits, cancellation that keeps what
completed, budgets, eligibility, a refused key, honest history, what a
retry of a loaded result may request, and boundary bookkeeping."""

import json
from array import array

import pytest

from cendat.contracts import (
    Budgets,
    PlanLimitError,
    PlanPolicy,
    QueryError,
    QueryFileError,
    RetrySelector,
    RunFinished,
    RunSettings,
    RunState,
    RunStateError,
    assert_conserved,
)
from cendat.engine import Credential, ledger, load_result
from cendat.engine.store import StoredResult, StoredSet
from cendat.testing import (
    TEST_KEY,
    Fatal,
    Features,
    Gate,
    MissingFeatures,
    ReferenceEngine,
    Retryable,
    Rows,
    Scenario,
    Stall,
    county_case,
    tract_case,
    wide_case,
)

from .fixtures.archives.editing import Edit

DE_RI = {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"]}
SQUARE = '{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,1],[0,0]]]}'


@pytest.fixture
def make(key):
    engines = []

    def build(*cases, **kw):
        e = ReferenceEngine(Scenario(*cases), kw.pop("credential", key), **kw)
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


def sent_by(engine, run_id):
    return [s for s in engine.sent if s.run_id == run_id]


# --------------------------------------------------------------------------
# Reply checks, as the reference engine uses them
# --------------------------------------------------------------------------


def test_a_wrong_header_with_no_rows_does_not_settle_a_partition(make):
    case = county_case(DE_RI)
    case.on("data", Rows(("bogus",), ()), where={"state": "10"})
    r = conserved(make(case).start(case.query).result(timeout=10))
    assert not r.complete and r[0].n_rows == 5
    (f,) = r.failures
    assert f.kind == "schema_mismatch" and f.retryable is False


def test_a_lookup_with_a_null_code_fails_the_lookup_once_the_budget_is_spent(make):
    case = tract_case()
    case.on("lookup", *[Rows(("county",), ((None,),))] * 4)
    r = conserved(make(case).start(case.query).result(timeout=10))
    assert not r.complete and r[0].n_rows == 0
    (f,) = r.failures
    assert (f.kind, f.cause, f.retryable, f.attempts) == ("lookup_failed", "malformed_reply", True, 4)
    (w,) = r.coverage.work
    assert [a.kind for a in w.attempts] == ["malformed_reply"] * 4 and {a.outcome for a in w.attempts} == {"retryable"}


def test_a_malformed_lookup_followed_by_a_good_one_answers(make):
    case = tract_case()
    case.on("lookup", Rows(("county",), ((None,),)))
    r = make(case).start(case.query).result(timeout=10)
    lookup = next(w for w in r.coverage.work if w.work.kind == "lookup")
    assert r.complete and lookup.state == "answered" and [a.outcome for a in lookup.attempts] == ["retryable", "ok"]


def test_a_malformed_reply_is_sent_again_within_the_budget(make):
    case = county_case({"10": ["001", "003"]})
    header = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")
    case.on("data", Rows(header, (("1", "2", "n", "0500000US10001", "10", None),)))
    e = make(case)
    run = e.start(case.query)
    r = run.result(timeout=10)
    (w,) = r.coverage.work
    assert r.complete and w.state == "answered" and [a.outcome for a in w.attempts] == ["retryable", "ok"]
    assert w.attempts[0].kind == "malformed_reply" and len(sent_by(e, run.id)) == 2


def test_malformed_replies_through_the_whole_budget_fail(make):
    case = county_case({"10": ["001"]})
    case.on("data", *[Rows(("A",), (("1", "2"),))] * 3)
    e = make(case)
    run = e.start(case.query, settings=RunSettings(retries=2))
    r = run.result(timeout=10)
    (f,) = r.failures
    assert (f.kind, f.attempts, f.retryable) == ("malformed_reply", 3, True) and len(sent_by(e, run.id)) == 3


def test_a_schema_mismatch_is_not_sent_again(make):
    case = county_case({"10": ["001"]})
    case.on("data", Rows(("bogus",), (("x",),)))
    e = make(case)
    run = e.start(case.query)
    r = run.result(timeout=10)
    (f,) = r.failures
    assert (f.kind, f.attempts, f.retryable) == ("schema_mismatch", 1, False) and len(sent_by(e, run.id)) == 1


def test_a_lookup_with_a_repeated_code_fails_and_a_retry_completes(make):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", *[Rows(("county", "state"), (("001", "44"), ("001", "44")))] * 4)
    e = make(case)
    first = conserved(e.start(case.query).result(timeout=10))
    assert not first.complete and first.failures[0].cause == "malformed_reply"
    again = conserved(e.retry(first).result(timeout=10), first)
    assert again.complete and again[0].n_rows == 3


def test_a_geoid_that_disagrees_with_its_codes_is_refused(make):
    case = county_case({"10": ["001"]})
    header = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")
    case.on("data", Rows(header, (("1", "2", "County 001", "0500000US10999", "10", "001"),)))
    r = make(case).start(case.query).result(timeout=10)
    assert not r.complete and r[0].n_rows == 0 and r.failures[0].kind == "level_mismatch"


def test_a_header_only_reply_with_the_right_columns_is_empty(make):
    case = county_case({"10": ["001"]})
    header = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")
    case.on("data", Rows(header, ()))
    r = make(case).start(case.query).result(timeout=10)
    assert r.complete and r[0].state == "empty"


def test_a_confirmation_whose_reply_fails_a_check_is_unconfirmed_with_its_cause(make):
    case = county_case({"10": ["001", "003"]}, codes={"10": ["001", "999"]})
    case.on("confirm", Rows(("bogus",), ()))
    r = make(case).start(case.query).result(timeout=10)
    (f,) = r.failures
    assert (f.kind, f.cause) == ("code_unconfirmed", "schema_mismatch")


def test_a_null_geometry_is_not_a_feature(make):
    case = county_case({"10": ["001", "003"]}, geometry=True)
    case.on("geometry", Features((("0500000US10001", "null"), ("0500000US10003", SQUARE))))
    r = conserved(make(case).start(case.query).result(timeout=10))
    g = r[0].geometry
    assert not r.complete and g.n_features == 1 and g.unmatched_rows == 1
    assert r.coverage.summary().rows_without_geometry == 1
    assert [x for pc in r.coverage.partitions for x in pc.missing_geoids] == ["0500000US10001"]


def test_conflicting_shapes_give_their_row_no_boundary(make):
    case = county_case({"10": ["001", "003"]}, geometry=True)
    case.conflicting = frozenset({"0500000US10003"})
    r = make(case).start(case.query).result(timeout=10)
    assert r[0].geometry.feature("0500000US10003") is None and r[0].geometry.n_features == 1


# --------------------------------------------------------------------------
# Geometry bookkeeping
# --------------------------------------------------------------------------


def test_a_failed_geometry_retry_keeps_the_features_held_and_every_count_agrees(make):
    case = county_case(DE_RI, geometry=True)
    case.on("geometry", MissingFeatures(("0500000US44003", "0500000US44005")), where={"state": "44"})
    e = make(case)
    first = conserved(e.start(case.query).result(timeout=10))
    assert first.coverage.summary().rows_without_geometry == 2
    case.on("geometry", *[Retryable()] * 4, where={"state": "44"})
    again = conserved(e.retry(first, which=RetrySelector(what="geometry")).result(timeout=10), first)
    g = again[0].geometry
    summary = again.coverage.summary()
    (f,) = [f for f in again.failures if f.kind == "incomplete_geometry"]
    assert summary.rows_without_geometry == g.unmatched_rows == 2 and g.n_features == 6
    assert f.reason.startswith("2 row(s)")
    ri = next(pc for pc in again.coverage.partitions if pc.is_leaf and pc.partition.path == (("state", "44"),))
    assert ri.geometry == "unresolved" and ri.reason == "geometry_unavailable"
    assert ri.rows_without_geometry == 2 and set(ri.missing_geoids) == {"0500000US44003", "0500000US44005"}
    # The missing identifiers are recorded; a later retry that succeeds fills them in.
    third = conserved(e.retry(again).result(timeout=10), first)
    assert third.complete and third[0].geometry.n_features == 8


# --------------------------------------------------------------------------
# Provenance and starting plans
# --------------------------------------------------------------------------


def test_a_previewed_plan_started_later_keeps_its_provenance(make):
    case = county_case({"10": ["001", "003"]})
    e = make(case)
    policy = PlanPolicy(max_columns=40)
    plan = e.plan(case.query, settings=RunSettings(plan=policy))
    e.catalog.refresh()
    r = e.start(plan).result(timeout=10)
    assert r.plan_digest == plan.digest() and r.policy == policy and r.policy_version == policy.version
    assert r.catalog_generation == plan.catalog_generation == 1 and e.catalog.generation == 2
    assert r.capability_version == plan.capability_version


def test_a_run_records_the_policy_it_was_planned_by_and_saving_keeps_it(make, tmp_path):
    case = county_case({"10": ["001", "003"]})
    e = make(case)
    policy = PlanPolicy(max_columns=7, url_budget=3000)
    r = e.start(case.query, settings=RunSettings(plan=policy)).result(timeout=10)
    assert r.policy == policy
    r.save(tmp_path / "a")
    manifest = json.loads((tmp_path / "a" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["policy"]["max_columns"] == 7
    with load_result(tmp_path / "a") as loaded:
        assert loaded.policy == policy
    # The default policy of its version is not written, and is read back.
    plain = e.start(case.query).result(timeout=10)
    plain.save(tmp_path / "b")
    assert "policy" not in json.loads((tmp_path / "b" / "manifest.json").read_text(encoding="utf-8"))
    with load_result(tmp_path / "b") as loaded:
        assert loaded.policy == PlanPolicy()


def test_a_policy_that_disagrees_with_its_version_is_refused_on_load(make, tmp_path):
    case = county_case({"10": ["001", "003"]})
    r = make(case).start(case.query, settings=RunSettings(plan=PlanPolicy(max_columns=7))).result(timeout=10)
    r.save(tmp_path / "a")
    path = tmp_path / "a" / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["policy"]["version"] = 3
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(QueryFileError) as info:
        load_result(tmp_path / "a")
    assert info.value.codes == ("file.damaged",)


def test_a_runs_plan_can_be_started_again(make):
    case = county_case({"10": ["001", "003"]})
    e = make(case)
    run = e.start(case.query)
    run.result(timeout=10)
    again = e.start(run.plan())
    r = again.result(timeout=10)
    assert r.complete and r.plan_digest == run.plan().digest() and again.plan(timeout=5) is run.plan()


def test_a_forgotten_or_foreign_plan_says_what_to_do(make):
    case = county_case({"10": ["001", "003"]})
    e = make(case)
    other = make(case)
    plan = other.plan(case.query)
    with pytest.raises(QueryError) as info:
        e.start(plan)
    assert "engine.start(plan.query)" in str(info.value) and "64" in str(info.value)
    # A retry's plan is not one start() runs.
    case.on("data", *[Retryable()] * 4)
    first = e.start(case.query).result(timeout=10)
    retry = e.retry(first)
    retry.result(timeout=10)
    with pytest.raises(QueryError):
        e.start(retry.plan())


def test_the_engine_remembers_only_its_last_plans(make, monkeypatch):
    from cendat.engine import core as module

    monkeypatch.setattr(module, "PLANS_KEPT", 2)
    case = county_case({"10": ["001", "003"]})
    e = make(case)
    plans = [e.plan(case.query) for _ in range(3)]
    with pytest.raises(QueryError):
        e.start(plans[0])
    assert e.start(plans[2]).result(timeout=10).complete


# --------------------------------------------------------------------------
# What a retry inherits
# --------------------------------------------------------------------------


def _chunked_failure(make):
    case = county_case({"10": ["001", "003"]}, variables=("B01001_001E", "B01001_002E", "B01001_003E"), names=False, geoids=True)
    case.on("data", Fatal(), chunk=2)
    e = make(case)
    first = e.start(case.query, settings=RunSettings(plan=PlanPolicy(max_columns=2))).result(timeout=10)
    assert not first.complete and first.policy.max_columns == 2
    return e, first


def test_a_retry_keeps_its_parents_request_shaping_by_default(make):
    e, first = _chunked_failure(make)
    again = conserved(e.retry(first, settings=RunSettings(retries=0)).result(timeout=10), first)
    assert again.complete and again.policy.max_columns == 2
    newer = [w.work.kind for w in again.coverage.work if w.run == again.run_id]
    # Every chunk again, under the parent's two-column shaping (kept fragments are never joined), then the join.
    assert newer == ["data", "data", "data", "join"]


def test_a_retry_under_a_wider_policy_given_explicitly_ends_complete(make):
    e, first = _chunked_failure(make)
    again = conserved(e.retry(first, settings=RunSettings(plan=PlanPolicy())).result(timeout=10), first)
    assert again.complete and again.policy == PlanPolicy()
    assert [w.work.kind for w in again.coverage.work if w.run == again.run_id] == ["data"]


def test_run_settings_of_a_retry_are_the_callers(make):
    case = county_case({"10": ["001"]})
    case.on("data", *[Retryable()] * 4)
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    case.on("data", *[Retryable()] * 2)
    again = e.retry(first, settings=RunSettings(retries=0)).result(timeout=10)
    newer = [w for w in again.coverage.work if w.run == again.run_id]
    assert len(newer[0].attempts) == 1 and not again.complete


def test_a_retry_refuses_an_explicit_policy_of_another_version(make):
    e, first = _chunked_failure(make)
    with pytest.raises(RunStateError) as info:
        e.retry(first, settings=RunSettings(plan=PlanPolicy(version=2)))
    assert info.value.codes == ("retry.incompatible",)


# --------------------------------------------------------------------------
# Cancelling keeps what completed
# --------------------------------------------------------------------------


def test_cancelling_keeps_the_chunks_that_arrived_for_inspection_and_a_retry_fetches_the_whole_leaf(make):
    case = wide_case(60, {"10": ["001", "003", "005"]})
    gate = Gate()
    case.on("data", Stall(gate), chunk=2)
    e = make(case)
    run = e.start(case.query)
    assert gate.wait_entered(5)
    run.cancel()
    r = conserved(run.result(timeout=10))
    assert run.state == RunState.CANCELLED
    (f,) = r[0].fragments
    pc = r.coverage.partitions[0]
    assert pc.reason == "cancelled" and len(pc.columns_unresolved) == 11
    assert set(pc.columns_unresolved).isdisjoint(c.name for c in f.columns)
    again = conserved(e.retry(r).result(timeout=10), r)
    sent = sent_by(e, again.run_id)
    assert again.complete and again[0].n_rows == 3 and len(sent) == 2 and again[0].fragments == ()
    assert set(pc.columns_unresolved) <= set(sent[1].get) and set(c.name for c in f.columns) - {"GEO_ID", "state", "county"} <= set(sent[0].get)


def test_cancelling_while_listing_again_loses_nothing(make):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", *[Retryable()] * 4)
    e = make(case)
    first = conserved(e.start(case.query).result(timeout=10))
    gate = Gate()
    case.on("lookup", Stall(gate))
    retry = e.retry(first)
    assert gate.wait_entered(5)
    retry.cancel()
    cancelled = conserved(retry.result(timeout=10), first)
    assert retry.state == RunState.CANCELLED
    assert cancelled.plan_digest == first.plan_digest and cancelled.policy == first.policy
    assert cancelled.catalog_generation == first.catalog_generation and cancelled.parent_run_id == first.run_id
    ids = [w.work.id for w in cancelled.coverage.work]
    assert ids[: len(first.coverage.work)] == [w.work.id for w in first.coverage.work] and len(ids) == len(first.coverage.work) + 1
    third = conserved(e.retry(cancelled).result(timeout=10), first)
    assert third.complete and third[0].n_rows == 3
    assert len(third.coverage.work) > len(cancelled.coverage.work)


def test_a_retry_of_a_complete_result_ends_completed_at_once(make):
    case = county_case({"10": ["001", "003"]})
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    events = []
    run = e.retry(first, on_event=events.append)
    r = run.result(timeout=10)
    run._core.dispatcher.join(5)
    assert run.state == RunState.COMPLETED and r.complete and not sent_by(e, run.id)
    assert isinstance(events[-1], RunFinished) and events[-1].complete is True


@pytest.mark.parametrize("stage", ["listing", "executing"])
def test_run_finished_says_what_the_result_says(make, stage):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", *[Retryable()] * 4)
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    gate = Gate()
    case.on("lookup" if stage == "listing" else "data", Stall(gate))
    events = []
    run = e.retry(first, on_event=events.append)
    assert gate.wait_entered(5)
    run.cancel()
    r = run.result(timeout=10)
    run._core.dispatcher.join(5)
    assert events[-1].complete == r.complete and events[-1].summary.complete == r.complete


# --------------------------------------------------------------------------
# Budgets
# --------------------------------------------------------------------------


def test_budgets_apply_to_a_retry_as_to_a_first_run(make):
    case = tract_case("44", {"001": 2, "003": 1, "005": 1})
    case.on("lookup", *[Retryable()] * 4)
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    run = e.retry(first, settings=RunSettings(budgets=Budgets(partitions=1)))
    with pytest.raises(PlanLimitError) as info:
        run.result(timeout=10)
    assert run.state == RunState.FAILED and info.value.codes == ("plan.too_large",)
    assert not [s for s in sent_by(e, run.id) if s.kind == "data"]
    # A first run is held to the same budget.
    fresh = e.start(case.query, settings=RunSettings(budgets=Budgets(partitions=1)))
    assert fresh.wait(10) and fresh.state == RunState.FAILED
    assert e.retry(first, settings=RunSettings(budgets=Budgets(partitions=4))).result(timeout=10).complete


# --------------------------------------------------------------------------
# Eligibility and a refused key
# --------------------------------------------------------------------------


def test_eligibility_answers_for_each_partition_and_the_result(make):
    # Boundaries the capability map does not have: trying again cannot help
    # ("no"); a request that failed: it can ("yes").
    case = county_case({"10": ["001"], "44": ["001"]}, geometry=True)
    case.capabilities = (None,)
    case.on("data", *[Retryable()] * 4, where={"state": "10"})
    e = make(case)
    r = e.start(case.query).result(timeout=10)
    answer = r.retry_eligibility()
    by = {p.partition: p for p in answer.partitions}
    assert answer.answer == "yes" and answer.outstanding
    no = [p for p in by.values() if p.answer == "no"]
    assert len(no) == 1 and no[0].reason == "geometry_unsupported" and not no[0].data
    assert answer.ids("no") == (no[0].partition,)
    assert answer.for_partition("p999999") is None
    again = e.retry(r).result(timeout=10)
    assert any(n.code == "retry.not_retryable" and no[0].partition in n.message for n in again.notices)
    assert again.retry_eligibility().answer == "no"
    assert not [s for s in sent_by(e, again.run_id) if no[0].partition in s.partitions]


def test_a_complete_result_has_nothing_outstanding(make):
    case = county_case({"10": ["001"]})
    r = make(case).start(case.query).result(timeout=10)
    answer = r.retry_eligibility()
    assert not answer.outstanding and answer.partitions == () and answer.answer == "no"


def test_a_lookup_refused_for_the_key_says_so_and_stops_keyed_requests(make):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", Fatal(kind="invalid_key", status=302))
    e = make(case)
    run = e.start(case.query)
    r = run.result(timeout=10)
    (f,) = r.failures
    assert (f.kind, f.cause, f.retryable) == ("lookup_failed", "invalid_key", False)
    assert r.retry_eligibility().answer == "after_new_key"
    again = e.retry(r).result(timeout=10)
    assert not sent_by(e, again.run_id) and any("invalid_key" in n.message for n in again.notices)
    e.set_credential(Credential("Z" * 32))
    assert e.retry(again).result(timeout=10).complete


def test_after_a_refused_key_unstarted_lookups_are_not_sent(make):
    from cendat.contracts import Clause, Query

    case = tract_case("44", {"001": 2})
    case.query = Query(targets=case.query.targets, scope=(Clause(where={"state": ["44", "45"]}),), options=case.query.options)
    case.on("lookup", Fatal(kind="invalid_key", status=302), where={"state": "44"})
    e = make(case)
    run = e.start(case.query)
    r = run.result(timeout=10)
    lookups = [w for w in r.coverage.work if w.work.kind == "lookup"]
    assert [w.state for w in lookups] == ["failed", "not_attempted"]
    assert all(w.failure.cause == "invalid_key" for w in lookups)
    assert len([s for s in sent_by(e, run.id) if s.kind == "lookup"]) == 1


def test_a_confirmation_refused_for_the_key_keeps_its_kind_and_names_the_cause(make):
    case = county_case({"10": ["001", "003"], "44": ["001"]}, codes={"10": ["001", "999"], "44": ["001"]})
    case.on("confirm", Fatal(kind="invalid_key", status=302))
    e = make(case)
    run = e.start(case.query, settings=RunSettings(max_workers=1))
    r = run.result(timeout=10)
    kinds = {(f.kind, f.cause) for f in r.failures}
    assert kinds == {("code_unconfirmed", "invalid_key"), ("not_attempted", "invalid_key")}
    assert [s.kind for s in sent_by(e, run.id)] == ["data", "confirm"]  # the sibling batch was not sent
    assert {p.answer for p in r.retry_eligibility().partitions} == {"after_new_key"}
    e.set_credential(Credential(TEST_KEY))  # the same key in a new object is not a new key
    again = e.retry(r).result(timeout=10)
    assert not sent_by(e, again.run_id)


def test_a_refused_key_stops_the_whole_retry_until_it_is_replaced(make):
    case = county_case({"01": ["001"], "10": ["001"], "44": ["001"]})
    case.on("data", *[Retryable()] * 4, where={"state": "01"})
    case.on("data", Fatal(kind="invalid_key", status=302), where={"state": "10"})
    e = make(case)
    r = e.start(case.query).result(timeout=10)
    assert {(f.kind, f.cause) for f in r.failures} == {("server_error", None), ("invalid_key", None), ("not_attempted", "invalid_key")}
    answer = r.retry_eligibility()
    assert answer.answer == "after_new_key"
    assert {(p.answer, p.reason) for p in answer.partitions} == {("after_new_key", "invalid_key")} and len(answer.partitions) == 3
    # The same key: nothing at all is sent, not even for the partition that failed of a server error.
    again = conserved(e.retry(r).result(timeout=10), r)
    assert not sent_by(e, again.run_id) and again.retry_eligibility().answer == "after_new_key"
    assert len([n for n in again.notices if n.code == "retry.not_retryable"]) == 3
    # A replaced key: everything eligible is sent.
    e.set_credential(Credential("Z" * 32))
    third = conserved(e.retry(again).result(timeout=10), r)
    assert third.complete and third[0].n_rows == 3 and len(sent_by(e, third.run_id)) == 3


# --------------------------------------------------------------------------
# History stays honest
# --------------------------------------------------------------------------


def test_attempts_belong_to_the_run_that_made_them(make):
    case = county_case(DE_RI)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    again = e.retry(first).result(timeout=10)
    runs = {w.work.id: w.run for w in again.coverage.work}
    assert all(runs[w.work.id] == first.run_id for w in first.coverage.work)
    assert [w.run for w in again.coverage.work[len(first.coverage.work):]] == [again.run_id]


def test_a_failure_is_listed_only_while_it_is_the_latest_word(make):
    case = tract_case("44", {"001": 2, "003": 3, "005": 1})
    case.on("lookup", *[Retryable()] * 4)
    case.on("data", *[Retryable()] * 4, where={"county": "003"})
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    assert [f.kind for f in first.failures] == ["lookup_failed"]
    second = e.retry(first).result(timeout=10)
    # The old lookup failure is history: the retry listed the branch again.
    assert [f.kind for f in second.failures] == ["server_error"]
    summary = second.coverage.summary()
    assert summary.outstanding == 1 and summary.work_unresolved == 2


def test_notices_that_still_apply_are_kept(make):
    case = county_case({"10": ["001", "003"], "44": ["001"]}, codes={"10": ["001", "999"], "44": ["001"]})
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    kept = [n for n in first.notices if n.code == "scope.code_returned_nothing"]
    assert kept
    again = e.retry(first).result(timeout=10)
    assert again.complete and all(n in again.notices for n in kept)
    assert len(again.notices) == len(set(again.notices))


def test_the_summary_counts_outstanding_partitions_apart_from_failed_work(make):
    case = county_case(DE_RI)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    first = e.start(case.query).result(timeout=10)
    assert first.coverage.summary().outstanding == 1
    again = e.retry(first).result(timeout=10)
    s = again.coverage.summary()
    assert s.outstanding == 0 and s.work_unresolved == 1 and again.complete and not again.failures


# --------------------------------------------------------------------------
# What a retry of a loaded result may request
# --------------------------------------------------------------------------


def _edit(folder, change):
    """``change`` an archive's files (an :class:`Edit`), its bookkeeping made
    to agree."""
    with Edit(folder) as e:
        change(e)


def test_a_manifest_with_a_segment_removed_is_refused_on_load(make, tmp_path):
    case = county_case(DE_RI, geometry=True)
    r = make(case).start(case.query).result(timeout=10)
    r.save(tmp_path / "a")

    def drop(e):
        # The second reply's rows taken out of the index (and the counts).
        m, s, ranges = e.manifest, e.manifest["sets"][0], e.layout(0)["ranges"]
        gone = array("I", bytes(e.data(0)[ranges["offset"]:ranges["offset"] + 4 * ranges["count"]]))[5:10]
        ranges["count"] -= 5
        s["ranges"] -= 1
        s["n_rows"] -= gone[4]
        m["n_rows"] -= gone[4]
        s["geometry"] = None
        m["n_features"] = 0

    _edit(tmp_path / "a", drop)
    with pytest.raises(QueryFileError):
        load_result(tmp_path / "a")


def test_a_manifest_with_its_fragments_removed_cannot_give_a_result_padded_with_nulls(make, tmp_path):
    case = wide_case(60, {"10": ["001", "003"], "44": ["001"]})
    case.on("data", Fatal(), where={"state": "44"}, chunk=2)
    e = make(case)
    r = e.start(case.query).result(timeout=10)
    r.save(tmp_path / "a")
    _edit(tmp_path / "a", lambda e: (e.layout(0).__setitem__("fragments", []), e.manifest["sets"][0].update(fragments=0, fragment_rows=0)))
    try:
        loaded = load_result(tmp_path / "a")
    except QueryFileError:
        return  # refused on load: nothing can be retried from it
    with loaded:  # pragma: no cover - the layout check refuses it today
        child = e.retry(loaded).result(timeout=10)
        assert not any(c is None for row in child[0].page(0, child[0].n_rows).rows for c in row)


def test_a_parent_without_its_fragments_is_fetched_again_in_full(make):
    case = wide_case(60, {"10": ["001", "003"], "44": ["001"]})
    case.on("data", Fatal(), where={"state": "44"}, chunk=2)
    e = make(case)
    r = e.start(case.query).result(timeout=10)
    assert r[0].fragments
    # The same result without its fragments: a re-join would pad with nulls.
    sets = tuple(StoredSet(target=s.target, columns=s.columns, segments=s.segments, fragments=(), state=s.state) for s in r.sets)
    bare = StoredResult(run_id=r.run_id, parent_run_id=None, query=r.query, plan_digest=r.plan_digest,
                        catalog_generation=r.catalog_generation, started_at=r.started_at, finished_at=r.finished_at, sets=sets,
                        coverage=r.coverage, failures=r.failures, notices=r.notices, policy=r.policy,
                        policy_version=r.policy_version, capability_version=r.capability_version, resolution=r.resolution)
    assert not ledger.rows_problems(bare)
    child = conserved(e.retry(bare).result(timeout=10), r)
    assert child.complete and child[0].n_rows == 3
    assert not any(c is None for row in child[0].page(0, 3).rows for c in row)
    assert len(sent_by(e, child.run_id)) == 2  # both chunks again, then the join


def test_a_manifest_that_moves_a_failed_partition_and_renames_a_column_sends_nothing(make, tmp_path):
    case = county_case(DE_RI, codes={"10": ["001", "003"], "44": ["001"]})
    case.on("data", Fatal(), where={"state": "10"})
    e = make(case)
    r = e.start(case.query).result(timeout=10)
    r.save(tmp_path / "a")
    failed = next(pc.id for pc in r.coverage.partitions if pc.unresolved)

    def retarget(e, codes=True, column=True):
        if codes:
            for pc in e.ledger["partitions"]:
                if pc["partition"]["id"] == failed:
                    pc["partition"]["codes"] = ["005"]
                    pc["partition"]["expect"] = []
            for w in e.ledger["work"]:
                if failed in w["work"]["partitions"]:
                    w["work"]["expects"]["codes"] = ["005"]
                    w["work"]["expects"]["expect"] = []
                    w["work"]["request"]["for"] = ["county", ["005"]]
        if column:
            for c in e.manifest["sets"][0]["columns"]:
                if c["name"] == "B01001_002E":
                    c["name"] = "EXTRA"

    # A ledger that is not what the query owes, or columns other than the
    # query's: the saved result is refused when it is loaded, so nothing of
    # it can be retried.
    for codes, column in ((True, True), (True, False), (False, True)):
        folder = tmp_path / f"t{codes}{column}"
        r.save(folder)
        _edit(folder, lambda e: retarget(e, codes, column))
        before = len(e.sent)
        with pytest.raises(QueryFileError) as info:
            load_result(folder)
        assert info.value.codes == ("file.damaged",)
        assert len(e.sent) == before


def test_a_loaded_result_whose_failed_lookup_is_unresolved_lists_it_again(make, tmp_path):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", *[Retryable()] * 4)
    e = make(case)
    r = e.start(case.query).result(timeout=10)
    r.save(tmp_path / "a")
    with load_result(tmp_path / "a") as loaded:
        child = e.retry(loaded).result(timeout=10)
        assert child.complete
        assert [s.kind for s in sent_by(e, child.run_id)][0] == "lookup"


# --------------------------------------------------------------------------
# retry() returns at once; the catalog is read on the run's thread
# --------------------------------------------------------------------------


def _group_engine(key):
    from cendat.contracts import Group, ProductRecord, Query, Target, VariableRecord
    from cendat.testing import ACS5_2023, COUNTY

    case = county_case({"10": ["001", "003"], "44": ["001"]}, names=False, geoids=False, name="group")
    target = Target(product=ACS5_2023, level=COUNTY, measures=Group(name="B01001"))
    case.query = Query(targets=(target,), scope=case.query.scope, options=case.query.options)
    records = tuple(VariableRecord(product=ACS5_2023, name=n, label=n, groups=("B01001",)) for n in ("B01001_001E", "B01001_002E"))
    scenario = Scenario(case, products=(ProductRecord.make(ref=ACS5_2023, title="ACS"),), variables=records)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = ReferenceEngine(scenario, key)
    first = e.start(case.query).result(timeout=10)
    assert not first.complete and first[0].n_rows == 2
    return e, case, first


def _catalog_engine():
    """An engine made by ``create_engine`` over the fake services, and the
    fake transport: its metadata is read by its catalog, through the
    transport, where a fault can hold it."""
    from cendat.engine import create_engine
    from cendat.engine.clock import VirtualClock
    from cendat.testing.fake_api import FakeCensusAPI
    from cendat.testing.transport import FakeTransport
    from cendat.testing.world import World

    clock = VirtualClock()
    transport = FakeTransport(FakeCensusAPI(World()), clock=clock)
    return create_engine(Credential(TEST_KEY), transport=transport, clock=clock), transport


@pytest.mark.parametrize("ending", ["release", "cancel", "close"])
def test_retry_returns_before_a_slow_catalog_answers(ending):
    from cendat.testing.harness import Fault
    from cendat.testing.world import case_query

    e, transport = _catalog_engine()
    try:
        failing = transport.inject(Fault("data", "fail", path={"state": "44"}))
        first = e.start(case_query("counties")).result(timeout=10)
        failing.lift()
        assert not first.complete and first[0].n_rows == 3
        # A new generation: the retry's facts are read again, and the read
        # is held at the transport.
        e.catalog.refresh()
        held = transport.inject(Fault("metadata", "stall"))
        run = e.retry(first)  # returns while the catalog is still to answer
        assert held.wait_entered(5) and not run.state.terminal
        assert not [s for s in transport.sends() if s.run == run.id]
        if ending == "release":
            held.lift()
            r = conserved(run.result(timeout=10), first)
            assert run.state == RunState.COMPLETED and r[0].n_rows == 7 and r.catalog_generation == 2
            r.close()
            first.close()
            return
        if ending == "cancel":
            run.cancel()
        else:
            # The run ends at once; the catalog's fetch it waited for is
            # still on the wire, and close() names it.
            assert e.close(0.2) == ("cendat-fetch-products-g2", "cendat-send-fetch-products-g2-1")
            held.lift()
        r = conserved(run.result(timeout=10), first)
        assert run.state == RunState.CANCELLED and not [s for s in transport.sends() if s.run == run.id]
        assert r.plan_digest == first.plan_digest and r[0].n_rows == 3
        assert first._leases == 0 and first[0].n_rows == 3
        r.close()
        first.close()
    finally:
        transport.lift_all()
        assert e.close(5) == ()


def test_a_group_retry_is_checked_against_the_members_its_facts_give(key):
    import dataclasses

    e, case, first = _group_engine(key)
    try:
        # What the metadata now says of the group: one member fewer.
        kept = [c for c in case.columns[0] if c.name != "B01001_002E"]
        case.columns = (tuple(dataclasses.replace(c, index=i) for i, c in enumerate(kept)),)
        run = e.retry(first)
        with pytest.raises(RunStateError) as info:
            run.result(timeout=10)
        assert info.value.codes == ("retry.incompatible",) and not sent_by(e, run.id)
    finally:
        e.close()
