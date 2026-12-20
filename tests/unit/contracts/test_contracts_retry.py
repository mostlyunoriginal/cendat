"""Retry eligibility and what a retry may request, as pure functions; the
fields a retry relies on."""

import pytest

from cendat.contracts import (
    ALL,
    Attempt,
    Issue,
    Clause,
    Coverage,
    Expectation,
    FailureRecord,
    Intent,
    Options,
    Partition,
    PartitionCoverage,
    PlanPolicy,
    QueryFileError,
    Request,
    Result,
    RetryEligibility,
    RunSettings,
    Work,
    WorkRecord,
    query_columns,
    retry_eligibility,
    retry_scope_problems,
)
from cendat.contracts.retry import PartitionRetry

from .contracts_helpers import ACS5, COUNTY, PLACE, TRACT, query, target

INTENT = Intent(id="i0001", target=0, clauses=(0,))
UNLISTABLE = Issue(code="scope.parent_not_listable", message="A parent of this branch cannot be listed.")


def part(pid="p000001", path=(("state", "10"),), codes=ALL, **kw):
    return Partition(id=pid, target=0, clauses=(0,), path=path, codes=codes, **kw)


def record(wid, p, state, *, run=None, kind=None, cause=None, failure_kind="server_error"):
    request = Request(endpoint="data", product=ACS5, get=("A",), for_=("county", p.codes),
                      in_=tuple((n, ALL if c is ALL else (c,)) for n, c in p.path))
    work = Work(id=wid, kind=kind or "data", partitions=(p.id,), request=request, expects=Expectation(path=p.path, codes=p.codes))
    failure = None
    attempts = ()
    if state == "failed":
        failure = FailureRecord(stage="data", kind=failure_kind, reason="x", work_id=wid, cause=cause)
        attempts = (Attempt(n=1, at=0.0, seconds=0.0, outcome="fatal", kind=failure_kind),)
    elif state == "not_attempted":
        failure = FailureRecord(stage="data", kind="not_attempted", reason="x", work_id=wid, cause=cause)
    else:
        attempts = (Attempt(n=1, at=0.0, seconds=0.0, outcome="ok", rows=1),)
    return WorkRecord(work=work, state=state, attempts=attempts, failure=failure, run=run, rows=1 if state == "answered" else None)


def coverage(*pairs):
    """``(partition, work record or None, reason)`` per root leaf."""
    parts, work = [], []
    for p, rec, reason in pairs:
        if rec is not None:
            work.append(rec)
        if rec is not None and rec.state == "answered":
            parts.append(PartitionCoverage(partition=p, data="answered", rows=1, work=(rec.work.id,)))
        else:
            parts.append(PartitionCoverage(partition=p, data="unresolved", reason=reason, work=(rec.work.id,) if rec else ()))
    return Coverage(intents=(INTENT,), partitions=tuple(parts), work=tuple(work))


# --------------------------------------------------------------------------
# Eligibility
# --------------------------------------------------------------------------


def test_without_a_refused_key_eligibility_answers_yes_or_no():
    a = part("p000001", (("state", "10"),))
    c = part("p000003", (("state", "12"),), state="unresolved", reason=UNLISTABLE)
    answer = retry_eligibility(coverage((a, record("w000001", a, "failed"), "server_error"), (c, None, "scope.parent_not_listable")))
    assert [(p.partition, p.answer, p.reason) for p in answer.partitions] == [
        ("p000001", "yes", "server_error"),
        ("p000003", "no", "scope.parent_not_listable"),
    ]
    assert answer.answer == "yes" and answer.ids("no") == ("p000003",)


def test_a_refused_key_in_the_latest_run_makes_every_retryable_partition_wait_for_a_new_key():
    a = part("p000001", (("state", "10"),))
    b = part("p000002", (("state", "11"),))
    c = part("p000003", (("state", "12"),), state="unresolved", reason=UNLISTABLE)
    d = part("p000004", (("state", "13"),))
    cov = coverage(
        (a, record("w000001", a, "failed"), "server_error"),
        (b, record("w000002", b, "failed", failure_kind="invalid_key"), "invalid_key"),
        (c, None, "scope.parent_not_listable"),
        (d, record("w000003", d, "not_attempted", cause="invalid_key"), "not_attempted"),
    )
    answer = retry_eligibility(cov)
    assert [(p.partition, p.answer, p.reason) for p in answer.partitions] == [
        ("p000001", "after_new_key", "invalid_key"),  # it failed of something else, but the key was refused
        ("p000002", "after_new_key", "invalid_key"),
        ("p000003", "no", "scope.parent_not_listable"),
        ("p000004", "after_new_key", "invalid_key"),
    ]
    assert answer.answer == "after_new_key" and answer.outstanding
    assert answer.ids("after_new_key") == ("p000001", "p000002", "p000004")
    assert answer.for_partition("p000003").data


def test_the_result_answer_is_the_best_partition_answer():
    b = part("p000002", (("state", "11"),))
    cov = coverage((b, record("w000002", b, "failed", failure_kind="invalid_key"), "invalid_key"))
    assert retry_eligibility(cov).answer == "after_new_key"
    c = part("p000003", (("state", "12"),), state="unresolved", reason=UNLISTABLE)
    assert retry_eligibility(coverage((c, None, "parent_not_listable"))).answer == "no"


def test_a_refusal_in_an_earlier_run_no_longer_counts():
    a = part("p000001")
    refused = record("w000001", a, "failed", failure_kind="invalid_key", run="r-0000000000000001")
    later = record("w000002", a, "failed", run="r-0000000000000002")
    cov = Coverage(intents=(INTENT,), partitions=(PartitionCoverage(partition=a, data="unresolved", reason="server_error",
                                                                   work=("w000001", "w000002")),), work=(refused, later))
    assert retry_eligibility(cov).answer == "yes"


def test_a_complete_coverage_has_nothing_outstanding():
    a = part()
    answer = retry_eligibility(coverage((a, record("w000001", a, "answered"), None)))
    assert answer == RetryEligibility(answer="no", outstanding=False, partitions=())


def test_answers_are_checked():
    with pytest.raises(ValueError):
        PartitionRetry(partition="p000001", answer="maybe", reason=None, data=True)
    with pytest.raises(ValueError):
        RetryEligibility(answer="maybe", outstanding=False)


def test_the_result_interface_has_the_retry_answer():
    assert hasattr(Result, "retry_eligibility")


# --------------------------------------------------------------------------
# What a retry may request
# --------------------------------------------------------------------------


def test_query_columns_come_from_the_query_and_the_level():
    q = query(target(level=TRACT, names=("B01001_001E", "B01001_002E")), options=Options(names=True, geometry=True))
    assert query_columns(q, 0) == {"B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county", "tract"}
    plain = query(target())
    assert query_columns(plain, 0) == {"B01001_001E", "state", "county"}
    attrs = query(target(), options=Options(attributes=True))
    assert query_columns(attrs, 0, attributes=("B01001_001EA",)) == {"B01001_001E", "B01001_001EA", "state", "county"}
    group = query(target(group="B01001"))
    with pytest.raises(ValueError):
        query_columns(group, 0)
    assert query_columns(group, 0, members=("B01001_001E", "B01001_002E")) == {"B01001_001E", "B01001_002E", "state", "county"}


@pytest.mark.parametrize(
    "scope, partition, ok",
    [
        ((Clause(where={"state": "10"}),), part(), True),
        ((Clause(where={"state": "10"}),), part(path=(("state", "11"),)), False),
        ((Clause(where={"state": "10", "county": ["001", "003"]}),), part(codes=("001",)), True),
        ((Clause(where={"state": "10", "county": ["001", "003"]}),), part(codes=("005",)), False),
        ((Clause(where={"state": "10", "county": ["001", "003"]}),), part(), False),
        # codes united from two clauses: each code lies inside one of them
        ((Clause(where={"state": "10", "county": "001"}), Clause(where={"state": "10", "county": "003"})), part(codes=("001", "003")), True),
        ((Clause(where={"state": ["10", "11"]}),), part(path=(("state", "11"),), codes=("009",)), True),
        ((Clause(where={"state": "10"}),), part(path=(("state", ALL),)), False),
        ((Clause(),), part(path=(("state", ALL),)), True),
        ((Clause(where={"state": "10"}),), part(path=()), False),
    ],
)
def test_a_partition_must_lie_inside_a_clause_that_applies(scope, partition, ok):
    q = query(target(), scope=scope)
    assert (retry_scope_problems(q, [partition]) == ()) is ok


def test_a_partition_of_another_target_or_shape_is_refused():
    q = query(target())
    wrong_target = Partition(id="p000001", target=3, clauses=(0,), path=(("state", "10"),), codes=ALL)
    assert retry_scope_problems(q, [wrong_target])
    wrong_path = Partition(id="p000001", target=0, clauses=(0,), path=(("county", "001"),), codes=ALL)
    assert retry_scope_problems(q, [wrong_path])
    clause_for_place = query(target(), target(level=PLACE), scope=(Clause(where={"state": "10"}, levels=(PLACE,)), Clause(where={"state": "11"}, levels=(COUNTY,))))
    assert retry_scope_problems(clause_for_place, [part(path=(("state", "10"),))])
    assert not retry_scope_problems(clause_for_place, [part(path=(("state", "11"),))])


def test_columns_must_be_exactly_the_querys():
    q = query(target(names=("A", "B")))
    allowed = {0: query_columns(q, 0)}
    assert retry_scope_problems(q, [], {0: ["A", "B", "state", "county"]}, allowed=allowed) == ()
    (problem,) = retry_scope_problems(q, [], {0: ["A", "EXTRA", "state", "county"]}, allowed=allowed)
    assert "EXTRA" in problem and "lacks B" in problem
    assert retry_scope_problems(q, [], {0: ["A"]}, allowed={})


def test_a_scope_that_does_not_fit_is_a_problem():
    q = query(target(level=TRACT), scope=(Clause(where={"tract": "000100"}),))
    assert retry_scope_problems(q, [part()])


# --------------------------------------------------------------------------
# Fields
# --------------------------------------------------------------------------


def test_a_failure_names_its_cause_and_writes_it_only_when_set():
    f = FailureRecord(stage="discovery", kind="lookup_failed", reason="x", cause="invalid_key")
    doc = f.to_json()
    assert doc["cause"] == "invalid_key" and FailureRecord.from_json(doc) == f
    plain = FailureRecord(stage="data", kind="server_error", reason="x")
    assert "cause" not in plain.to_json() and FailureRecord.from_json(plain.to_json()) == plain
    assert "cause" not in dict(plain)  # the mapping keeps 0.9.0's keys and the documented new ones
    with pytest.raises(ValueError):
        FailureRecord(stage="data", kind="server_error", reason="x", cause="bogus")
    with pytest.raises(QueryFileError):
        FailureRecord.from_json({**doc, "cause": 5})


def test_the_summary_counts_outstanding_partitions():
    a, b = part("p000001"), part("p000002", (("state", "11"),))
    cov = coverage((a, record("w000001", a, "answered"), None), (b, record("w000002", b, "failed"), "server_error"))
    s = cov.summary()
    assert s.outstanding == 1 and s.unresolved == 1 and s.work_unresolved == 1


def test_run_settings_say_whether_a_policy_was_given():
    assert not RunSettings().plan_given
    assert RunSettings(plan=PlanPolicy()).plan_given and RunSettings(plan=PlanPolicy(max_columns=3)).plan_given
    assert RunSettings().plan == PlanPolicy()
