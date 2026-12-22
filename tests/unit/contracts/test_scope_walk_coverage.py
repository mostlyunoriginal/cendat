"""Listings still owed count in coverage and in retry: an owed discovery
makes the data incomplete, is among what is unresolved and among the
failures, and makes a result eligible for a retry; a coverage without
discoveries is judged exactly as before."""

from __future__ import annotations

import json

import pytest

from cendat.contracts import (
    ALL,
    DISCOVERY_OUTCOMES,
    OWED_OUTCOMES,
    Attempt,
    Coverage,
    Discovery,
    DiscoveryRetry,
    Expectation,
    FailureRecord,
    Intent,
    Partition,
    PartitionCoverage,
    Request,
    Work,
    WorkRecord,
    discovery_failure,
    failure_records,
    retry_eligibility,
)

from .contracts_helpers import ACS5, TRACT, query, target

INTENT = Intent(id="i0001", target=0, clauses=(0,))
PARTITION = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL)
REQUEST = Request(endpoint="data", product=ACS5, get=("A",), for_=("county", ALL), in_=(("state", ("10",)),))
WORK = Work(id="w000001", kind="data", partitions=("p000001",), request=REQUEST, expects=Expectation(path=PARTITION.path, codes=ALL))
QUERY = query(target(level=TRACT))


def answered(run=None, failure=None):
    if failure is not None:
        record = WorkRecord(work=WORK, state="failed", run=run, failure=failure,
                            attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="fatal", kind=failure.kind),))
        return record, PartitionCoverage(partition=PARTITION, data="unresolved", reason=failure.kind, work=(WORK.id,))
    record = WorkRecord(work=WORK, state="answered", rows=1, run=run, attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="ok", rows=1),))
    return record, PartitionCoverage(partition=PARTITION, data="answered", rows=1, work=(WORK.id,))


def listing(outcome, prefix=(), target=0):
    reason = {"failed": "lookup_failed", "unlistable": "scope.parent_not_listable", "conflict": "listing_conflict"}.get(outcome)
    parents = ("state", "county")
    return Discovery(level="tract", parents=parents, prefix=prefix, listed=parents[len(prefix)], clauses=(0,), outcome=outcome,
                     found=("10",) if outcome == "found" else (), reason=reason, target=target)


def coverage(*discoveries, failure=None):
    record, pc = answered(failure=failure)
    return Coverage(intents=(INTENT,), partitions=(pc,), work=(record,), discoveries=discoveries)


def test_the_outcomes_and_which_are_owed():
    assert DISCOVERY_OUTCOMES == ("pending", "found", "empty", "failed", "unlistable", "conflict")
    assert set(OWED_OUTCOMES) == set(DISCOVERY_OUTCOMES) - {"found", "empty"}


def test_a_coverage_without_discoveries_is_judged_as_before():
    plain = coverage()
    assert plain.complete and plain.data_complete and plain.owed_discoveries() == ()
    assert "discoveries" not in plain.to_json()
    assert Coverage.from_json(json.dumps(plain.to_json())) == plain
    s = plain.summary()
    assert (s.outstanding, s.discoveries_owed, s.complete) == (0, 0, True)
    assert failure_records(plain, QUERY) == ()
    r = retry_eligibility(plain)
    assert (r.answer, r.outstanding, r.partitions, r.discoveries) == ("no", False, (), ())


@pytest.mark.parametrize("outcome", ["found", "empty"])
def test_a_settled_discovery_leaves_the_result_complete(outcome):
    cov = coverage(listing(outcome))
    assert cov.complete and cov.data_complete and not cov.owed_discoveries()
    assert failure_records(cov, QUERY) == ()
    assert retry_eligibility(cov).answer == "no"
    assert Coverage.from_json(json.dumps(cov.to_json())) == cov


@pytest.mark.parametrize("outcome", list(OWED_OUTCOMES))
def test_an_owed_discovery_makes_the_data_incomplete_and_is_unresolved(outcome):
    d = listing(outcome)
    cov = coverage(d)
    assert not cov.complete and not cov.data_complete
    assert cov.owed_discoveries() == (d,)
    s = cov.summary()
    assert (s.discoveries_owed, s.outstanding, s.complete, s.data_complete, s.unresolved) == (1, 1, False, False, 0)
    (rec,) = failure_records(cov, QUERY)
    assert (rec.stage, rec.target_index, rec.partition_ids, rec.level) == ("discovery", 0, (), TRACT)
    assert rec == discovery_failure(d, QUERY)
    assert Coverage.from_json(json.dumps(cov.to_json())) == cov


@pytest.mark.parametrize("outcome, answer, kind, retryable", [
    ("pending", "yes", "not_attempted", True),
    ("failed", "yes", "lookup_failed", True),
    ("conflict", "yes", "listing_conflict", True),
    ("unlistable", "no", "parent_not_listable", False),
])
def test_what_a_retry_can_do_for_an_owed_discovery(outcome, answer, kind, retryable):
    d = listing(outcome)
    r = retry_eligibility(coverage(d))
    assert r.outstanding and r.answer == answer and r.partitions == ()
    assert r.discoveries == (DiscoveryRetry(discovery=d, answer=answer, reason=d.reason or outcome),)
    rec = discovery_failure(d, QUERY)
    assert (rec.kind, rec.retryable) == (kind, retryable)


def test_a_conflict_never_ends_complete():
    cov = coverage(listing("found"), listing("conflict", prefix=("10",)))
    assert not cov.complete and [d.outcome for d in cov.owed_discoveries()] == ["conflict"]


def test_a_refused_key_makes_an_owed_discovery_wait_for_a_new_key():
    refused = FailureRecord(stage="data", kind="invalid_key", reason="x", work_id=WORK.id)
    cov = coverage(listing("failed"), failure=refused)
    r = retry_eligibility(cov)
    assert r.answer == "after_new_key"
    assert [(x.answer, x.reason) for x in r.discoveries] == [("after_new_key", "invalid_key")]
    assert [x.answer for x in r.partitions] == ["after_new_key"]


def test_the_best_answer_wins_across_partitions_and_discoveries():
    r = retry_eligibility(coverage(listing("unlistable"), listing("failed", prefix=("10",))))
    assert r.answer == "yes" and [x.answer for x in r.discoveries] == ["no", "yes"]


def test_failures_keep_their_stage_order():
    failure = FailureRecord(stage="data", kind="server_error", reason="x", work_id=WORK.id)
    records = failure_records(coverage(listing("failed"), failure=failure), QUERY)
    assert [r.stage for r in records] == ["discovery", "data"]


def test_coverage_refuses_discoveries_it_cannot_place():
    record, pc = answered()
    with pytest.raises(ValueError):
        Coverage(intents=(INTENT,), partitions=(pc,), work=(record,), discoveries=(listing("failed", target=3),))
    with pytest.raises(ValueError):
        Coverage(intents=(INTENT,), partitions=(pc,), work=(record,), discoveries=(listing("failed"), listing("found")))
    with pytest.raises(ValueError):
        Coverage(intents=(INTENT,), partitions=(pc,), work=(record,), discoveries=("not a discovery",))
    with pytest.raises(ValueError):
        discovery_failure(listing("found"), QUERY)
    with pytest.raises(ValueError):
        DiscoveryRetry(discovery=listing("failed"), answer="maybe", reason=None)
