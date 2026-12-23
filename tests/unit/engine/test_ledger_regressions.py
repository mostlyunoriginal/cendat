"""Regressions: each one an experiment that once broke the ledger, and the
behavior that now prevents it."""

from __future__ import annotations

import collections
import dataclasses
import hashlib
import inspect
import json

import pytest

from cendat.contracts import (
    ALL,
    Attempt,
    Clause,
    Coverage,
    Expectation,
    FailureRecord,
    Intent,
    Issue,
    Partition,
    PartitionCoverage,
    PlanLimitError,
    PlanPolicy,
    QueryFileError,
    Request,
    RunSettings,
    RunState,
    Work,
    WorkRecord,
    assert_conserved,
    check_conservation,
)
from cendat.contracts.scope_walk import walk
from cendat.contracts.records import LevelRecord
from cendat.engine import ledger as L
from cendat.engine import load_result
from cendat.testing import Fatal, ReferenceEngine, Retryable, Rows, Scenario, county_case, tract_case, wide_case
from cendat.testing.builders import COUNTY

from .helpers import ACS5

RUN1, RUN2 = "r-0000000000000001", "r-0000000000000002"
S10 = (("state", "10"),)


def part(pid, path=S10, codes=ALL, **kw):
    return Partition(id=pid, target=0, clauses=(0,), path=path, codes=codes, **kw)


def data(wid, p, state, *, run=None, kind="data", depends_on=(), columns=(), children=()):
    if kind == "join":
        request = None
    else:
        request = Request(endpoint="data", product=ACS5, get=("A",), for_=("county", p.codes),
                          in_=tuple((n, ALL if c is ALL else (c,)) for n, c in p.path))
    work = Work(id=wid, kind=kind, partitions=(p.id,), request=request, depends_on=tuple(depends_on),
                expects=Expectation(columns=tuple(columns), path=p.path, codes=p.codes))
    failure = None
    if state in ("failed", "not_attempted", "cancelled"):
        failure = FailureRecord(stage="data", kind="server_error" if state == "failed" else state, reason="r", work_id=wid)
    attempts = () if state == "not_attempted" or kind == "join" else (
        Attempt(n=1, at=0.0, seconds=0.0, outcome="ok" if state in ("answered", "expanded") else "fatal",
                kind=None if state in ("answered", "expanded") else "server_error"),)
    return WorkRecord(work=work, state=state, attempts=attempts, failure=failure, run=run, children=tuple(children))


def lookup(wid, level, path, found, run=None):
    work = Work(id=wid, kind="lookup", partitions=(),
                request=Request(endpoint="data", product=ACS5, get=("NAME",), for_=(level, ALL), in_=tuple((n, (c,)) for n, c in path)),
                expects=Expectation(path=path))
    return WorkRecord(work=work, state="answered", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="ok"),), found=found, run=run)


INTENT = (Intent(id="i0001", target=0, clauses=(0,)),)


@pytest.fixture
def engine(key):
    engines = []

    def build(*cases, **kw):
        e = ReferenceEngine(Scenario(*cases), key, **kw)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


def conserved(result, origin=None):
    from cendat.contracts import obligation_problems, obligations

    owed = obligations((origin or result).query, result.resolution, result.coverage.discoveries)
    assert obligation_problems(owed, result.coverage.partitions, result.coverage.work) == ()
    assert L.rows_problems(result) == ()
    return result


# --------------------------------------------------------------------------
# Work that settles what it never asked for
# --------------------------------------------------------------------------


def test_two_requests_serving_one_partition_in_one_run_are_refused():
    p = part("p000001", codes=("001", "003"))
    one = data("w000001", p, "failed")
    two = data("w000002", p, "answered")
    with pytest.raises(ValueError, match="more than one request deciding"):
        L.build_coverage(INTENT, [p], [one, two], rows={"p000001": 1})


def test_a_request_for_part_of_a_partition_is_refused():
    p = part("p000001", codes=("001", "003"))
    narrow = data("w000001", part("p000001", codes=("001",)), "answered")
    with pytest.raises(ValueError, match="other than those of partition p000001"):
        L.build_coverage(INTENT, [p], [narrow], rows={"p000001": 1})


def test_two_batches_of_one_partition_with_one_failing_end_incomplete_with_the_failed_codes_outstanding(engine):
    codes = [f"{i:03d}" for i in range(1, 80, 2)]
    case = county_case({"10": codes}, codes={"10": codes})
    tight = RunSettings(plan=PlanPolicy(url_budget=256))
    e = engine(case)
    plan = e.plan(case.query, settings=tight)
    leaves = L.leaves(plan.partitions)
    assert len(leaves) >= 2 and all(len([w for w in plan.work if w.partitions == (leaf.id,)]) == 1 for leaf in leaves)
    failing = leaves[-1]
    case.on("data", *[Fatal()], codes=failing.codes)
    run = e.start(plan)
    r = conserved(run.result(timeout=10))
    assert run.state == RunState.INCOMPLETE and not r.complete
    (open_leaf,) = r.coverage.unresolved()
    assert open_leaf.partition.codes == failing.codes and open_leaf.reason == "error_object"
    assert r[0].n_rows == len(codes) - len(failing.codes)


def test_an_older_join_does_not_override_a_newer_unchunked_retry():
    p = part("p000001")
    work = [
        data("w000001", p, "answered", run=RUN1, columns=("A", "state", "county")),
        data("w000002", p, "failed", run=RUN1, columns=("B", "state", "county")),
        data("w000003", p, "not_attempted", run=RUN1, kind="join", depends_on=("w000001", "w000002")),
        data("w000004", p, "answered", run=RUN2, columns=("A", "B", "state", "county")),
    ]
    cov = L.build_coverage(INTENT, [p], work, rows={"p000001": 3})
    assert cov.partitions[0].data == "answered" and cov.complete


def test_a_retry_under_wider_columns_is_decided_by_its_own_unchunked_request(engine):
    case = county_case({"10": ["001", "003"]}, variables=("B01001_001E", "B01001_002E", "B01001_003E"), names=False, geoids=True)
    case.on("data", Fatal(), chunk=2)
    e = engine(case)
    first = e.start(case.query, settings=RunSettings(plan=PlanPolicy(max_columns=2))).result(timeout=10)
    assert not first.complete and first.coverage.partitions[0].columns_unresolved
    # The wider column limit is given explicitly: a retry otherwise keeps its parent's.
    second = e.retry(first, settings=RunSettings(plan=PlanPolicy())).result(timeout=10)
    conserved(second, first)
    assert second.complete and second[0].n_rows == 2
    # The newer run asked once, unchunked; the older run's join no longer decides.
    newer = [w for w in second.coverage.work if w.run == second.run_id and w.work.kind in ("data", "join")]
    assert [w.work.kind for w in newer] == ["data"] and len(newer[0].work.request.get) == 4


def test_children_of_a_partition_split_after_its_reply_are_not_settled_by_it():
    p = part("p000001", codes=("001", "003"))
    kids = L.split_explicit(p, [["001"], ["003"]])
    cov = L.build_coverage(INTENT, [p, *kids], [data("w000001", p, "answered")], rows={"p000001.1": 1})
    by = {pc.id: pc for pc in cov.partitions}
    assert by["p000001.1"].data == "unresolved" and by["p000001.2"].data == "unresolved" and not cov.complete


def test_only_the_one_child_without_work_is_settled_by_an_expanded_reply():
    p = part("p000001", codes=("001", "003", "005"))
    kids = L.split_explicit(p, [["001"], ["003"], ["005"]])
    expanded = data("w000001", p, "expanded", children=("w000002",))
    confirm = dataclasses.replace(data("w000002", kids[2], "empty", kind="confirm"),
                                  work=dataclasses.replace(data("w000002", kids[2], "empty").work, kind="confirm", parent="w000001"))
    with pytest.raises(ValueError, match="can settle only one of its children"):
        L.build_coverage(INTENT, [p, *kids], [expanded, confirm])


# --------------------------------------------------------------------------
# Coverage that covers no query
# --------------------------------------------------------------------------


def test_coverage_with_intents_and_no_evidence_is_refused():
    with pytest.raises(ValueError, match="target 0 has no root partition and no listing"):
        Coverage(intents=INTENT, partitions=(), work=())


def test_coverage_of_no_target_owes_nothing():
    # Completeness is what is owed, not whether there is a partition: a
    # target whose listings all found nothing has none and is complete.
    empty = Coverage(intents=(), partitions=(), work=())
    assert empty.complete and empty.data_complete


def test_a_partition_split_from_itself_is_refused_when_read():
    p = part("p000001", codes=("001",))
    cov = L.build_coverage(INTENT, [p], [data("w000001", p, "answered")], rows={"p000001": 1})
    doc = cov.to_json()
    doc["partitions"][0]["partition"]["split_from"] = "p000001"
    doc["partitions"][0]["data"] = "split"
    doc["partitions"][0]["geometry"] = "split"
    with pytest.raises(QueryFileError):
        Coverage.from_json(json.dumps(doc))


def test_a_partition_without_an_intent_or_with_clauses_that_do_not_apply_is_refused():
    p = part("p000001", codes=("001",))
    other = Partition(id="p000002", target=3, clauses=(0,), path=S10, codes=("003",))
    with pytest.raises(ValueError, match="no intent"):
        L.build_coverage(INTENT, [p, other], [])
    wrong = Partition(id="p000001", target=0, clauses=(0, 4), path=S10, codes=("001",))
    with pytest.raises(ValueError, match="do not apply"):
        L.build_coverage(INTENT, [wrong], [])


def test_a_cyclic_ledger_ends_every_traversal():
    a = part("p000001", codes=("001",), split_from="p000002")
    b = part("p000002", codes=("001",), split_from="p000001")
    assert any("cycle" in m for m in check_conservation([[part("p000009", codes=("001",))]], [a, b]))
    assert L.ledger_order([a, b]) == () and L.leaves([a, b]) == ()
    with pytest.raises(ValueError, match="cycle"):
        Coverage(intents=INTENT, partitions=tuple(PartitionCoverage(partition=x, data="split", geometry="split") for x in (a, b)), work=())


# --------------------------------------------------------------------------
# The walk of the geography
# --------------------------------------------------------------------------


def test_a_failed_broad_listing_beside_a_named_county_fetches_nothing_twice(engine):
    case = tract_case("44", {"001": 3, "003": 4, "005": 2})
    case.query = dataclasses.replace(case.query, scope=case.query.scope + (Clause(where={"state": "44", "county": "001"}),))
    case.on("lookup", *[Retryable()] * 4)
    e = engine(case)
    first = conserved(e.start(case.query).result(timeout=10))
    # The named county is walked whatever the listing says; the rest is owed.
    assert first[0].n_rows == 3 and not first.complete
    assert [pc.partition.path for pc in first.coverage.partitions] == [(("state", "44"), ("county", "001"))]
    (owed,) = first.coverage.owed_discoveries()
    assert (owed.listed, owed.outcome, owed.prefix) == ("county", "failed", ("44",))
    second = conserved(e.retry(first).result(timeout=10), first)
    assert second.complete and second[0].n_rows == 9
    rows = second[0].page(0, 9).rows
    assert len(set(rows)) == 9
    # The leaf of county 001 was carried: asked for once in all.
    asks = [s for s in e.sent if s.kind == "data" and ("county", "001") in s.path]
    assert len(asks) == 1


def test_each_clause_is_attributed_to_its_own_index():
    case = county_case(codes={"10": ["001", "003"], "44": ["005"]})
    e = ReferenceEngine(Scenario(case, requires_key=False), None)
    try:
        plan = e.plan(case.query)
    finally:
        e.close()
    assert [(p.path, p.clauses) for p in plan.partitions] == [(S10, (0,)), ((("state", "44"),), (1,))]


def test_an_expected_county_missing_from_a_wildcard_reply_is_checked_for_the_same_leaf(engine):
    case = county_case(scope=(Clause(where=()), Clause(where={"state": "44", "county": "003"})))
    case.levels = (("state",),)
    rows = tuple(r for r in case.universes[0].rows if not (r[-2] == "44" and r[-1] == "003"))
    case.on("data", Rows(case.universes[0].names[:2] + ("NAME", "GEO_ID", "state", "county"), rows))
    e = engine(case)
    run = e.start(case.query)
    r = conserved(run.result(timeout=10))
    assert run.state == RunState.COMPLETED and r.complete
    # One leaf, no child partition: the check is more evidence for it.
    (pc,) = r.coverage.partitions
    assert pc.partition.codes is ALL and pc.partition.expect == (("44", "003"),) and pc.data == "answered"
    checks = [w for w in r.coverage.work if w.work.kind == "confirm"]
    assert [(w.work.partitions, w.work.expects.codes, w.state) for w in checks] == [((pc.id,), ("003",), "answered")]
    assert r[0].n_rows == len(case.universes[0].rows)


def test_the_count_before_any_listing_includes_named_places():
    level = LevelRecord(product=ACS5, level=COUNTY, wildcard=("state",))
    asked = []
    big = Clause(where={"state": [f"{i:02d}" for i in range(50)], "county": [f"{i:03d}" for i in range(200)]})
    with pytest.raises(PlanLimitError):
        walk(level, [(0, Clause(where=())), (1, big)], lambda *a: asked.append(a), budget=5_000)
    assert asked == []


def test_a_failed_listing_is_owed_and_a_retry_walks_it_with_the_codes_asked_for(engine):
    case = tract_case("44", {"001": 3, "003": 4})
    case.query = dataclasses.replace(case.query, scope=(Clause(where={"state": "44", "tract": ["000100", "000300"]}),))
    case.on("lookup", *[Retryable()] * 4)
    e = engine(case)
    first = conserved(e.start(case.query).result(timeout=10))
    # No placeholder partition: the listing is owed.
    assert first.coverage.partitions == () and not first.complete
    (owed,) = first.coverage.owed_discoveries()
    assert owed.prefix == ("44",) and owed.listed == "county" and first.failures[0].stage == "discovery"
    second = conserved(e.retry(first).result(timeout=10), first)
    assert {pc.partition.codes for pc in second.coverage.partitions} == {("000100", "000300")} and second.complete
    assert sorted(r[-1] for r in second[0].page(0, second[0].n_rows).rows) == ["000100", "000100", "000300", "000300"]


# --------------------------------------------------------------------------
# Rows that disagree with the ledger
# --------------------------------------------------------------------------


def test_a_result_whose_rows_disagree_with_its_ledger_is_published_incomplete(engine, monkeypatch):
    case = county_case({"10": ["001", "003"]})
    e = engine(case)
    real = L.rows_problems
    calls = []

    def once(result):
        calls.append(1)
        if len(calls) == 1:
            leaf = next(pc.id for pc in result.coverage.partitions if pc.is_leaf)
            return ((leaf, "a check that failed"),)
        return real(result)

    monkeypatch.setattr(L, "rows_problems", once)
    run = e.start(case.query)
    r = run.result(timeout=10)
    assert run.state == RunState.INCOMPLETE and not r.complete and r[0].n_rows == 0
    assert [(f["kind"], "a check that failed" in f["reason"]) for f in r.failures] == [("exception", True)]


def test_stored_rows_are_checked_against_the_ledger():
    from cendat.engine.store import Segment, StoredResult, StoredSet
    from cendat.testing.builders import set_columns

    case = county_case({"10": ["001", "003"]}, codes={"10": ["001", "003"]}, names=False, geoids=False)
    q = case.query
    p = Partition(id="p000001", target=0, clauses=(0,), path=S10, codes=("001", "003"))
    rec = data("w000001", p, "answered")
    cols = set_columns(COUNTY, ("B01001_001E", "B01001_002E"))
    cov = L.build_coverage((Intent(id="i0001", target=0, clauses=(0,)),), [p], [rec], rows={"p000001": 2})

    def result(rows, work="w000001"):
        seg = Segment.from_rows(rows, range(4), partition="p000001", work=work)
        return StoredResult(run_id="r-0000000000000001", parent_run_id=None, query=q, plan_digest=None, catalog_generation=1,
                            started_at=None, finished_at=None, sets=(StoredSet(target=q.targets[0], columns=cols, segments=[seg]),),
                            coverage=cov)

    assert L.rows_problems(result([("1", "2", "10", "001"), ("3", "4", "10", "003")])) == ()
    for rows, work, words in [
        ([("1", "2", "10", "001"), ("3", "4", "10", "005")], "w000001", "outside its extent"),
        ([("1", "2", "10", "001"), ("3", "4", "10", "001")], "w000001", "holds no row for them"),
        ([("1", "2", "10", "001"), ("3", "4", "44", "003")], "w000001", "outside its extent"),
        ([("1", "2", "10", "001"), ("3", "4", "10", "003")], "w000009", "not a reply that settled it"),
        ([("1", "2", "10", "001")], "w000001", "the ledger says 2"),
    ]:
        problems = L.rows_problems(result(rows, work))
        assert any(words in m for _, m in problems), (words, problems)


def test_an_archive_whose_rows_disagree_with_its_ledger_is_refused(engine, tmp_path):
    case = county_case({"10": ["001", "003", "005"], "44": ["001", "003"]})
    e = engine(case)
    r = e.start(case.query).result(timeout=10)
    # The same result without the last leaf's rows, saved: the writer keeps
    # only the rows the index holds, so every count and byte is consistent
    # and only the ledger can tell.
    from cendat.engine.store import StoredResult, StoredSet

    s = r.sets[0]
    trimmed = StoredSet(target=s.target, columns=s.columns, segments=s.pieces[:-1], fragments=s.fragments)
    StoredResult(run_id=r.run_id, parent_run_id=None, query=r.query, plan_digest=r.plan_digest,
                 catalog_generation=r.catalog_generation, started_at=r.started_at, finished_at=r.finished_at,
                 sets=(trimmed,), coverage=r.coverage, failures=r.failures, notices=r.notices, policy=r.policy,
                 policy_version=r.policy_version, capability_version=r.capability_version,
                 resolution=r.resolution).save(tmp_path / "a")
    assert json.loads((tmp_path / "a" / "manifest.json").read_text(encoding="utf-8"))["n_rows"] == r[0].n_rows - s.pieces[-1].n_rows
    with pytest.raises(QueryFileError) as info:
        load_result(tmp_path / "a")
    assert info.value.codes == ("file.damaged",) and "not what its query and evidence give" in str(info.value)


def test_coverage_reports_every_structural_problem_at_once():
    p = part("p000001", codes=("001",))
    orphan = part("p000002", codes=("003",), split_from="p000009")
    stray = data("w000001", p, "answered")
    two = (Intent(id="i0001", target=0, clauses=(0,)), Intent(id="i0002", target=1, clauses=(0,)))
    with pytest.raises(ValueError) as info:
        Coverage(intents=two, partitions=(PartitionCoverage(partition=p, data="answered", work=("w000007",)),
                                          PartitionCoverage(partition=orphan, data="answered")), work=(stray,))
    text = str(info.value)
    for words in ("lists work w000007", "split_from names p000009", "target 1 has no root partition and no listing"):
        assert words in text


# --------------------------------------------------------------------------
# Outcomes and geometry need evidence where coverage is built
# --------------------------------------------------------------------------


def _cover(partitions, work=(), intents=INTENT):
    return Coverage(intents=intents, partitions=tuple(partitions), work=tuple(work))


def test_an_answered_leaf_without_a_reply_that_answered_it_is_refused():
    p = part("p000001", codes=("001",))
    with pytest.raises(ValueError, match="answered, but no work on record answered it"):
        _cover([PartitionCoverage(partition=p, data="answered", rows=1)])
    with pytest.raises(ValueError, match="answered, but no work on record answered it"):
        _cover([PartitionCoverage(partition=p, data="answered", rows=1)], [data("w000001", p, "failed")])
    _cover([PartitionCoverage(partition=p, data="answered", rows=1)], [data("w000001", p, "answered")])


def test_an_empty_leaf_needs_an_empty_reply():
    p = part("p000001", codes=("001",))
    with pytest.raises(ValueError, match="empty, but no work on record found it empty"):
        _cover([PartitionCoverage(partition=p, data="empty")])
    with pytest.raises(ValueError, match="empty, but no work on record found it empty"):
        _cover([PartitionCoverage(partition=p, data="empty")], [data("w000001", p, "answered")])
    _cover([PartitionCoverage(partition=p, data="empty")], [data("w000001", p, "empty")])


def test_an_unresolved_leaf_whose_deciding_reply_settled_it_is_refused():
    p = part("p000001", codes=("001",))
    with pytest.raises(ValueError, match="unresolved, but its deciding work"):
        _cover([PartitionCoverage(partition=p, data="unresolved", reason="server_error")], [data("w000001", p, "answered")])
    # A leaf whose stored rows failed the check against the ledger is the exception.
    _cover([PartitionCoverage(partition=p, data="unresolved", reason="exception")], [data("w000001", p, "answered")])


def test_the_child_left_without_work_by_an_expanded_reply_is_answered_by_it():
    p = part("p000001", codes=("001", "003"))
    kids = L.split_explicit(p, [["001"], ["003"]])
    expanded = data("w000001", p, "expanded", children=("w000002",))
    confirm = data("w000002", kids[1], "empty")
    confirm = dataclasses.replace(confirm, work=dataclasses.replace(confirm.work, kind="confirm", parent="w000001"))
    cov = L.build_coverage(INTENT, [p, *kids], [expanded, confirm], rows={"p000001.1": 1})
    assert [pc.data for pc in cov.partitions] == ["split", "answered", "empty"]


def test_every_outcome_disagreement_is_reported_at_once():
    a = part("p000001", codes=("001",))
    b = Partition(id="p000002", target=0, clauses=(0,), path=(("state", "44"),), codes=("003",))
    with pytest.raises(ValueError) as info:
        _cover([PartitionCoverage(partition=a, data="answered", rows=1), PartitionCoverage(partition=b, data="empty")])
    assert "p000001" in str(info.value) and "p000002" in str(info.value)


def test_geometry_agrees_with_the_intent():
    p = part("p000001", codes=("001",))
    answered = [data("w000001", p, "answered")]
    owed = (Intent(id="i0001", target=0, clauses=(0,), geometry=True),)
    with pytest.raises(ValueError, match="owes geometry"):
        _cover([PartitionCoverage(partition=p, data="answered", rows=1, geometry="not_owed")], answered, intents=owed)
    with pytest.raises(ValueError, match="does not owe geometry"):
        _cover([PartitionCoverage(partition=p, data="answered", rows=1, geometry="answered")], answered)
    with pytest.raises(ValueError, match="empty data"):
        _cover([PartitionCoverage(partition=p, data="empty", geometry="empty")], [data("w000001", p, "empty")], intents=owed)
    _cover([PartitionCoverage(partition=p, data="answered", rows=1, geometry="answered")], answered, intents=owed)
    _cover([PartitionCoverage(partition=p, data="empty")], [data("w000001", p, "empty")], intents=owed)


def test_a_listing_never_settles_a_partition():
    """A lookup serves a listing of the walk, never a partition: a leaf
    without data work of its own is not settled, whatever was listed."""
    p = part("p000001", path=(("state", ALL),))
    looked = lookup("w000001", "state", (), ("10",))
    looked = dataclasses.replace(looked, state="empty", found=(), attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="empty"),))
    assert L.decide_leaves([p], [looked])["p000001"].data == "unresolved"
    with pytest.raises(ValueError, match="no work on record found it empty"):
        Coverage(intents=INTENT, partitions=(PartitionCoverage(partition=p, data="empty"),), work=(looked,))
    with pytest.raises(ValueError, match="serves a listing"):
        dataclasses.replace(looked.work, partitions=("p000001",))


def test_a_retry_that_walks_again_after_a_failed_county_listing_completes():
    """End to end: tracts of every state, beside narrower clauses; the
    listing of one state's counties fails, so that listing is owed; a retry
    walks the target again with fresh listings and completes, instead of
    leaving the listing owed for every later retry."""
    from cendat.contracts import Options, Query, Target, Variables
    from cendat.testing import Fault, ReferenceHarness

    harness = ReferenceHarness()
    try:
        tract = harness.query("tracts").targets[0]
        scope = (Clause(where={"state": "44", "county": ["001", "009"]}), Clause(where={"state": "*", "county": "*"}),
                 Clause(where={"state": ["10", "72", "99"]}))
        q = Query(targets=(Target(product=tract.product, level=tract.level, measures=Variables(names=("B01001_001E",))),),
                  scope=scope, options=Options(geoids=True))
        harness.add_case("carved", q)
        harness.inject(Fault("lookup", "fail_final", path={"state": "44"}, times=1))
        first = harness.engine.start(q).result(timeout=10)
        assert not first.complete
        again = harness.engine.retry(first).result(timeout=10)
        assert again.complete, [(pc.id, pc.reason) for pc in again.coverage.unresolved()]
        expected = harness.expected("carved").targets[0]
        assert collections.Counter(again[0].page(0, again[0].n_rows).rows) == collections.Counter(expected.rows)
    finally:
        harness.close()


def test_a_retry_whose_listing_finds_a_named_state_empty_completes():
    from cendat.contracts import Options, Query, Target, Variables
    from cendat.testing import Fault, ReferenceHarness

    harness = ReferenceHarness()
    try:
        tract = harness.query("tracts").targets[0]
        scope = (Clause(where={"state": ["44", "72", "99"], "county": "*"}), Clause(where={"county": "*"}))
        q = Query(targets=(Target(product=tract.product, level=tract.level, measures=Variables(names=("B01001_001E",))),),
                  scope=scope, options=Options(geoids=True))
        harness.add_case("unfound", q)
        failing = harness.inject(Fault("lookup", "fail"))
        first = harness.engine.start(q, settings=RunSettings(retries=0)).result(timeout=10)
        assert not first.complete
        failing.lift()
        again = harness.engine.retry(first).result(timeout=10)
        assert again.complete, [(pc.id, pc.reason) for pc in again.coverage.unresolved()]
        expected = harness.expected("unfound").targets[0]
        assert collections.Counter(again[0].page(0, again[0].n_rows).rows) == collections.Counter(expected.rows)
    finally:
        harness.close()
