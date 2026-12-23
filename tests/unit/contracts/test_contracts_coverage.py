"""Coverage records, derived completeness, and conservation of the ledger."""

import dataclasses

import pytest
from .contracts_helpers import ACS5, COUNTY, data_request, query, supporting_work

from cendat.contracts import (
    ALL,
    Attempt,
    Expectation,
    Coverage,
    FailureRecord,
    Intent,
    Issue,
    Partition,
    PartitionCoverage,
    ResolvedQuery,
    Work,
    WorkRecord,
    assert_conserved,
    check_conservation,
    is_complete,
    is_data_complete,
)
from cendat.contracts.scope_walk import Discovery

REASON = Issue(code="failure.lookup_failed", message="The lookup failed.")
#: The listing of the states of a county target.
LISTED = Discovery(level="county", parents=("state",), prefix=(), listed="state", clauses=(0,), outcome="found", found=("10",))
INTENT = Intent(id="i0001", target=0, clauses=(0,))


def P(pid, path, codes, split_from=None, expect=(), state="resolved", target=0):
    return Partition(
        id=pid,
        target=target,
        clauses=(0,),
        path=tuple((n, ALL if c == "*" else c) for n, c in path),
        codes=ALL if codes == "*" else tuple(codes),
        expect=expect,
        split_from=split_from,
        state=state,
        reason=REASON if state == "unresolved" else None,
    )


def C(partition, data="answered", geometry="not_owed", reason=None, **kw):
    return PartitionCoverage(partition=partition, data=data, geometry=geometry, reason=reason, **kw)


def work(wid="w000001", partition=None):
    """A data item asking for exactly ``partition`` (state 10, county 001 by
    default)."""
    if partition is None:
        return Work(id=wid, kind="data", partitions=("p000001",), request=data_request(),
                    expects=Expectation(path=(("state", "10"),), codes=("001",)))
    return Work(id=wid, kind="data", partitions=(partition.id,),
                request=data_request(codes=partition.codes, parents=tuple((n, ALL if c is ALL else (c,)) for n, c in partition.path)),
                expects=Expectation(path=partition.path, codes=partition.codes))


def failure(kind="server_error", wid="w000001"):
    return FailureRecord(stage="data", kind=kind, reason="HTTP 503", work_id=wid, attempts=4, retryable=True)


# Attempt and WorkRecord ---------------------------------------------------


def test_attempt_rules():
    Attempt(n=1, at=0.5, seconds=0.2, outcome="retryable", status=503, kind="server_error", wait_before_next=2.0)
    for kw in (
        dict(n=0),
        dict(at=-1),
        dict(seconds=float("inf")),
        dict(outcome="maybe"),
        dict(outcome="ok", kind="server_error"),
        dict(kind="nope", outcome="fatal"),
        dict(status="200"),
        dict(rows=-1),
        dict(bytes=1.5),
        dict(wait_before_next=-1),
    ):
        fields = dict(n=1, at=0.0, seconds=0.1, outcome="ok")
        fields.update(kw)
        with pytest.raises(ValueError):
            Attempt(**fields)


def test_work_record_rules():
    a1 = Attempt(n=1, at=0, seconds=1, outcome="retryable", kind="server_error")
    a2 = Attempt(n=2, at=3, seconds=1, outcome="ok", rows=5)
    record = WorkRecord(work=work(), state="answered", attempts=[a1, a2], rows=5)
    assert record.attempts == (a1, a2)
    WorkRecord(work=work(), state="failed", attempts=(a1,), failure=failure())
    WorkRecord(work=work(), state="not_attempted", failure=failure("not_attempted"))
    WorkRecord(work=work(), state="expanded", children=("w000002", "w000003"))
    bad = [
        dict(state="done"),
        dict(state="answered", attempts=(a2,)),  # numbered from 1
        dict(state="not_attempted", attempts=(a1,), failure=failure("not_attempted")),
        dict(state="expanded"),
        dict(state="answered", children=("w000002",)),
        dict(state="failed"),
        dict(state="answered", failure=failure()),
        dict(state="failed", failure=failure(wid="w000009")),
        dict(state="answered", rows=-1),
        dict(state="answered", children=("x",)),
        dict(state="answered", attempts=("a",)),
        dict(state="failed", failure={"kind": "server_error"}),
    ]
    for kw in bad:
        with pytest.raises(ValueError):
            WorkRecord(work=work(), **kw)
    with pytest.raises(ValueError):
        WorkRecord(work="w000001", state="answered")


# PartitionCoverage -----------------------------------------------------------


def test_partition_coverage_rules():
    p = P("p000001", [("state", "10")], "*")
    C(p, rows=3)
    C(p, data="unresolved", reason="lookup_failed")
    C(p, data="unresolved", reason="failure.server_error", columns_unresolved=("B01001_002E",))
    C(p, geometry="unresolved", reason="incomplete_geometry", rows=3, rows_without_geometry=2, missing_geoids=("0500000US10001",))
    C(p, data="empty", geometry="not_owed")
    C(p, data="split", geometry="split")
    bad = [
        dict(data="maybe"),
        dict(geometry="maybe"),
        dict(data="split"),
        dict(geometry="split"),
        dict(data="empty", geometry="unresolved", reason="x"),
        dict(data="unresolved"),
        dict(data="unresolved", reason="not a code"),
        dict(columns_unresolved=("X",)),
        dict(columns_unresolved=("",), data="unresolved", reason="lookup_failed"),
        dict(rows=-1),
        dict(rows=1, rows_without_geometry=2),
        dict(geometry="answered", rows=2, rows_without_geometry=1),
        dict(rows=2, rows_without_geometry=1, missing_geoids=("a", "b")),
        dict(missing_geoids=(1,)),
        dict(work=("x",)),
    ]
    for kw in bad:
        with pytest.raises(ValueError):
            C(p, **kw)
    with pytest.raises(ValueError):
        PartitionCoverage(partition="p000001", data="answered")


def test_missing_geoids_are_capped():
    p = P("p000001", [("state", "10")], "*")
    C(p, geometry="unresolved", reason="incomplete_geometry", rows=5000, rows_without_geometry=5000, missing_geoids=tuple(str(i) for i in range(1000)))
    with pytest.raises(ValueError):
        C(p, geometry="unresolved", reason="incomplete_geometry", rows=5000, rows_without_geometry=5000, missing_geoids=tuple(str(i) for i in range(1001)))


# Completeness ------------------------------------------------------------------


def test_complete_and_data_complete_are_derived():
    p1 = P("p000001", [("state", "10")], "*")
    p2 = P("p000002", [("state", "44")], "*")
    answered = C(p1, rows=3, geometry="answered")
    missing_shapes = C(p2, rows=5, geometry="unresolved", reason="incomplete_geometry", rows_without_geometry=1)
    missing_data = C(p2, data="unresolved", reason="lookup_failed")
    assert is_complete([answered]) and is_data_complete([answered])
    assert not is_complete([answered, missing_shapes]) and is_data_complete([answered, missing_shapes])
    assert not is_complete([answered, missing_data]) and not is_data_complete([answered, missing_data])

    owed = Intent(id="i0001", target=0, clauses=(0,), geometry=True)
    cov = Coverage(intents=(owed,), partitions=(answered, missing_shapes), work=supporting_work((answered, missing_shapes)))
    assert not cov.complete and cov.data_complete
    assert cov.unresolved() == (missing_shapes,)
    t = cov.for_target(0)
    assert (t.answered, t.unresolved, t.geometry_unresolved, t.rows, t.rows_without_geometry) == (2, 0, 1, 8, 1)
    assert cov.for_target(1).partitions == ()


def test_coverage_with_splits_and_summary():
    parent = P("p000001", [("state", "10")], ["001", "999"])
    a = P("p000001.1", [("state", "10")], ["001"], split_from="p000001")
    b = P("p000001.2", [("state", "10")], ["999"], split_from="p000001")
    a1 = Attempt(n=1, at=0, seconds=1, outcome="ok", rows=1)
    # The batch came back without 999: its reply settles 001, a confirmation settles 999.
    confirm = WorkRecord(work=dataclasses.replace(work("w000002", partition=b), kind="confirm", parent="w000001"), state="empty",
                         attempts=(Attempt(n=1, at=1, seconds=1, outcome="empty"),))
    cov = Coverage(
        intents=[INTENT],
        partitions=[C(parent, data="split", geometry="split"), C(a, rows=1), C(b, data="empty")],
        work=[WorkRecord(work=work(partition=parent), state="expanded", attempts=(a1,), rows=1, children=("w000002",)), confirm],
    )
    assert cov.complete
    s = cov.summary()
    assert (s.partitions, s.answered, s.empty, s.split, s.rows, s.work, s.attempts, s.work_unresolved) == (3, 1, 1, 1, 1, 2, 2, 0)
    assert s.complete and s.data_complete


@pytest.mark.parametrize(
    "build",
    [
        lambda p, c: dict(intents=("i",), partitions=()),
        lambda p, c: dict(intents=(), partitions=("p",)),
        lambda p, c: dict(intents=(), partitions=(c, c)),
        lambda p, c: dict(intents=(), partitions=(c,), work=("w",)),
        lambda p, c: dict(intents=(), partitions=(c,), work=(WorkRecord(work=work(), state="answered"),) * 2),
        lambda p, c: dict(intents=(), partitions=(C(p, data="split", geometry="split"),)),
        lambda p, c: dict(intents=(), partitions=(c, C(P("p000002", [("state", "10")], ["001"], split_from="p000001")))),
        lambda p, c: dict(intents=(), partitions=(C(P("p000002", [("state", "10")], ["001"], split_from="p000009")),)),
    ],
)
def test_coverage_rules(build):
    p = P("p000001", [("state", "10")], ["001"])
    with pytest.raises(ValueError):
        Coverage(**build(p, C(p)))


def test_resolved_query():
    q = query()
    lookup = Work(id="w000001", kind="lookup", partitions=(), request=data_request())
    rq = ResolvedQuery(
        query=q,
        catalog_generation=1,
        capability_version=1,
        intents=[INTENT],
        columns=[["B01001_001E"]],
        partitions=[P("p000001", [("state", "10")], "*")],
        lookups=[WorkRecord(work=lookup, state="answered")],
        notices=[Issue(code="scope.code_returned_nothing", message="m")],
        discoveries=[LISTED],
    )
    assert rq.columns == (("B01001_001E",),) and rq.discoveries == (LISTED,)
    bad = [
        dict(query="q"),
        dict(catalog_generation=-1),
        dict(capability_version=None),
        dict(intents=()),
        dict(columns=()),
        dict(columns=((1,),)),
        dict(partitions=("p",)),
        dict(partitions=(P("p000001", [("state", "10")], "*"),) * 2),
        dict(partitions=(P("p000001", [("state", "10")], "*", target=3),)),
        dict(lookups=(WorkRecord(work=work(), state="answered"),)),
        dict(notices=("n",)),
        dict(discoveries=("d",)),
    ]
    base = dict(query=q, catalog_generation=1, capability_version=1, intents=(INTENT,), columns=(("X",),), partitions=())
    for kw in bad:
        with pytest.raises(ValueError):
            ResolvedQuery(**{**base, **kw})


# Conservation -------------------------------------------------------------------

S10 = [("state", "10")]


def test_conserved_ledger_has_no_problems():
    intended = {0: [(S10, ["001", "003"]), ([("state", "44")], "*")]}
    ledger = [P("p000001", S10, ["001", "003"]), P("p000002", [("state", "44")], "*")]
    assert check_conservation(intended, ledger) == ()
    assert_conserved(intended, ledger)
    # A sequence is read as targets 0, 1, ...
    assert check_conservation([[(S10, ["001", "003"]), ([("state", "44")], "*")]], ledger) == ()


def test_gap_is_reported_precisely():
    problems = check_conservation({0: [(S10, ["001", "003"])]}, [P("p000001", S10, ["001"])])
    assert problems == ("target 0: gap: state=10 <target>=003 is intended but no leaf partition covers it",)
    with pytest.raises(AssertionError, match="gap: state=10 <target>=003"):
        assert_conserved({0: [(S10, ["001", "003"])]}, [P("p000001", S10, ["001"])])


def test_explicit_codes_never_cover_a_wildcard():
    problems = check_conservation({0: [(S10, "*")]}, [P("p000001", S10, ["001", "003"])])
    assert problems == ("target 0: gap: state=10 <target>=* is intended but no leaf partition covers it",)


def test_overlap_of_equal_codes():
    ledger = [P("p000001", S10, ["001", "003"]), P("p000002", S10, ["003"])]
    assert check_conservation({0: [(S10, ["001", "003"])]}, ledger) == (
        "target 0: partitions p000001 and p000002 overlap: both cover state=10 <target>=003",
    )


def test_overlap_of_wildcard_and_explicit_code():
    ledger = [P("p000001", S10, "*"), P("p000002", S10, ["003"])]
    assert check_conservation({0: [(S10, "*")]}, ledger) == (
        "target 0: partitions p000001 and p000002 overlap: both cover state=10 <target>=003",
    )


def test_overlap_through_a_wildcard_parent_position():
    intended = {0: [([("state", "10"), ("county", "*")], "*")]}
    ledger = [
        P("p000001", [("state", "10"), ("county", "*")], "*"),
        P("p000002", [("state", "10"), ("county", "001")], "*"),
    ]
    assert check_conservation(intended, ledger) == (
        "target 0: partitions p000001 and p000002 overlap: both cover state=10 county=001 <target>=*",
    )


def test_coverage_beyond_the_intent():
    ledger = [P("p000001", S10, ["001", "999"])]
    assert check_conservation({0: [(S10, ["001"])]}, ledger) == (
        "target 0: partition p000001 covers state=10 <target>=999, which was not intended",
    )


def test_an_expected_place_is_held_by_the_root_that_expects_it():
    # [{"state": "10"}, {"state": "10", "county": "003"}] -> one wildcard leaf expecting 003
    region = P("p000001", S10, "*", expect=(("10", "003"),))
    assert check_conservation({0: [region]}, [region]) == ()
    problems = check_conservation({0: [region]}, [P("p000001", S10, "*")])
    assert any("state=10 <target>=003 is expected" in m and "no root partition expects it" in m for m in problems)


def test_batch_split_into_answered_and_unconfirmed_children():
    intended = {0: [(S10, ["001", "999"])]}
    ledger = [
        C(P("p000001", S10, ["001", "999"]), data="split", geometry="split"),
        C(P("p000001.1", S10, ["001"], split_from="p000001"), rows=1),
        C(P("p000001.2", S10, ["999"], split_from="p000001"), data="empty"),
    ]
    assert check_conservation(intended, ledger) == ()


def test_subdivided_children_must_cover_their_parent_exactly():
    intended = {0: [(S10, ["001", "003", "005"])]}
    ledger = [
        P("p000001", S10, ["001", "003", "005"]),
        P("p000001.1", S10, ["001", "003"], split_from="p000001"),
        P("p000001.2", S10, ["007"], split_from="p000001"),
    ]
    problems = check_conservation(intended, ledger)
    assert "target 0: partition p000001.2 (split from p000001) covers state=10 <target>=007, which its parent does not cover" in problems
    assert "target 0: partition p000001 is split, but none of its children (p000001.1, p000001.2) covers state=10 <target>=005" in problems
    assert any("gap: state=10 <target>=005" in m for m in problems)
    assert any("<target>=007, which was not intended" in m for m in problems)


def test_a_check_of_a_wildcard_leaf_is_more_evidence_for_the_same_leaf():
    leaf = P("p000001", S10, "*", expect=(("10", "003"), ("10", "005")))
    primary = WorkRecord(work=work("w000001", partition=leaf), state="answered", attempts=(Attempt(n=1, at=0, seconds=0, outcome="ok"),),
                         rows=2)

    def check(wid, codes, state, **kw):
        w = Work(id=wid, kind="confirm", partitions=("p000001",), parent="w000001",
                 request=data_request(codes=codes, parents=(("state", ("10",)),)), expects=Expectation(path=S10, codes=codes))
        outcome = {"answered": "ok", "empty": "empty"}.get(state, "fatal")
        attempts = () if state == "not_attempted" else (Attempt(n=1, at=0, seconds=0, outcome=outcome, kind=None if outcome in ("ok", "empty") else "server_error"),)
        fail = failure(wid=wid) if state in ("failed", "not_attempted") else None
        return WorkRecord(work=w, state=state, attempts=attempts, failure=fail, **kw)

    # The reply showed 005; 003 was checked alone and the service has none.
    settled = (primary, check("w000002", ("003",), "empty"))
    cov = Coverage(intents=(INTENT,), partitions=(C(leaf, rows=2),), work=settled)
    assert cov.complete and check_conservation({0: [leaf]}, [leaf]) == ()
    # A check that failed leaves the leaf unresolved, with the check's failure.
    failed = (primary, check("w000002", ("003",), "failed"))
    cov = Coverage(intents=(INTENT,), partitions=(C(leaf, data="unresolved", reason="server_error", rows=2),), work=failed)
    assert not cov.complete
    with pytest.raises(ValueError, match="no work on record answered it"):
        Coverage(intents=(INTENT,), partitions=(C(leaf, rows=2),), work=failed)
    # A check asks only for places the leaf expects, under an explicit path.
    stray = (primary, check("w000002", ("007",), "empty"))
    with pytest.raises(ValueError, match="does not expect"):
        Coverage(intents=(INTENT,), partitions=(C(leaf, rows=2),), work=stray)
    # Checks without the leaf's own request are not evidence of it.
    with pytest.raises(ValueError, match="but no request for it"):
        Coverage(intents=(INTENT,), partitions=(C(leaf, data="empty"),), work=(check("w000002", ("003", "005"), "empty"),))


def test_a_wildcard_partition_is_never_split():
    intended = {0: [(S10, "*")]}
    parent = P("p000001", S10, "*", expect=(("10", "003"),))
    carved = P("p000001.1", S10, ["003"], split_from="p000001")
    rest = P("p000001.2", S10, "*", split_from="p000001")
    problems = check_conservation(intended, [C(parent, data="split", geometry="split"), C(carved), C(rest)])
    assert any("only explicit codes are split" in m for m in problems)
    assert any("overlap" in m for m in problems)


def test_partition_without_exactly_one_outcome():
    intended = {0: [(S10, ["001"])]}
    parent = P("p000001", S10, ["001"])
    child = P("p000001.1", S10, ["001"], split_from="p000001")
    problems = check_conservation(intended, [C(parent), C(child)])
    assert (
        "target 0: partition p000001 is split into p000001.1 but has its own outcome 'answered'; "
        "a split partition's data outcome is 'split'"
    ) in problems
    problems = check_conservation(intended, [C(parent, data="split", geometry="split")])
    assert "target 0: partition p000001 is marked 'split' but has no children, so it has no outcome" in problems


def test_ledger_structure_problems():
    intended = {0: [(S10, ["001"])]}
    p = P("p000001", S10, ["001"])
    assert "partition p000001: the id appears more than once in the ledger" in check_conservation(intended, [p, p])
    orphan = P("p000002", S10, ["001"], split_from="p000009")
    assert "partition p000002: split_from names p000009, which is not in the ledger" in check_conservation(intended, [orphan])
    other = P("p000002", S10, ["001"], split_from="p000001", target=1)
    problems = check_conservation({0: [(S10, ["001"])], 1: [(S10, ["001"])]}, [p, other])
    assert "partition p000002: belongs to target 1 but was split from p000001 of target 0" in problems
    a = P("p000001", S10, ["001"], split_from="p000002")
    b = P("p000002", S10, ["001"], split_from="p000001")
    problems = check_conservation(intended, [a, b])
    assert "partition p000001: split_from forms a cycle" in problems
    assert "partition p000002: split_from forms a cycle" in problems


def test_targets_are_checked_separately():
    intended = {0: [(S10, ["001"])], 1: [(S10, "*")]}
    ledger = [P("p000001", S10, ["001"]), P("p000002", S10, "*", target=1)]
    assert check_conservation(intended, ledger) == ()
    assert check_conservation({0: [(S10, ["001"])]}, ledger) == (
        "target 1: nothing was intended, but the ledger holds p000002",
    )
    assert check_conservation({0: [(S10, ["001"])], 2: [(S10, ["001"])]}, ledger[:1] + [P("p000003", S10, ["001"], target=2)]) == ()
    assert "target 1: no region is intended" in check_conservation({0: [(S10, ["001"])], 1: []}, ledger)


def test_lookup_failure_leaves_a_shorter_path():
    # Tracts in state 10: county 001 was listed; the lookup under state 44 failed.
    intended = {
        0: [
            ([("state", "10"), ("county", "001")], "*"),
            ([("state", "44")], "*"),
        ]
    }
    ledger = [
        P("p000001", [("state", "10"), ("county", "001")], "*"),
        P("p000002", [("state", "44")], "*", state="unresolved"),
    ]
    assert check_conservation(intended, ledger) == ()


def test_inconsistent_paths_and_bad_regions():
    intended = {0: [([("state", "10"), ("county", "001")], "*")]}
    ledger = [P("p000001", [("county", "001")], "*")]
    assert check_conservation(intended, ledger) == ("target 0: path levels county do not follow state > county",)
    # A partition that can be requested has no explicit code below a padded wildcard.
    problems = check_conservation({0: [([("state", "10"), ("county", "001")], "*")]}, [P("p000001", [("state", "10")], ["001"])])
    assert problems[0] == "target 0: partition p000001 has an explicit code below a wildcard (state=10 county=* <target>=001)"
    # An intended region may have one: a branch that waits for a lookup.
    problems = check_conservation({0: [([("state", "10")], ["001"]), ([("state", "10"), ("county", "001")], "*")]}, [])
    assert all("explicit code below a wildcard" not in m for m in problems) and any("gap" in m for m in problems)


def test_intended_regions_are_validated():
    with pytest.raises(TypeError):
        check_conservation({0: ["x"]}, [])
    with pytest.raises(ValueError):
        check_conservation({0: [([("state", 10)], "*")]}, [])
    with pytest.raises(ValueError):
        check_conservation({0: [(S10, [])]}, [])
    with pytest.raises(TypeError):
        check_conservation({0: [(S10, "*")]}, ["p000001"])
    # Partitions and coverage records may stand for intended regions.
    p = P("p000001", S10, ["001"])
    assert check_conservation({0: [p]}, [C(p)]) == ()


def test_conservation_scales_to_many_partitions():
    codes = [f"{i:05d}" for i in range(20_000)]
    intended = {0: [(S10, codes)]}
    ledger = [P(f"p{i + 1:06d}", S10, [code]) for i, code in enumerate(codes)]
    assert check_conservation(intended, ledger) == ()
    assert ACS5 and COUNTY


def test_explicit_children_outside_the_parent_path_are_still_refused():
    intended = {0: [(S10, ["001", "005"])]}
    ledger = [
        C(P("p000001", S10, ["001", "005"]), data="split", geometry="split"),
        C(P("p000001.1", S10, ["001"], split_from="p000001")),
        C(P("p000001.2", [("state", "44")], ["005"], split_from="p000001")),
    ]
    problems = check_conservation(intended, ledger)
    assert any("p000001.2 (split from p000001) is not part of an explicit split" in m for m in problems)


def test_two_explicit_children_for_the_same_code_overlap():
    intended = {0: [(S10, ["001", "005"])]}
    ledger = [
        C(P("p000001", S10, ["001", "005"]), data="split", geometry="split"),
        C(P("p000001.1", S10, ["001"], split_from="p000001")),
        C(P("p000001.2", S10, ["005"], split_from="p000001")),
        C(P("p000001.3", S10, ["005"], split_from="p000001")),
    ]
    problems = set(check_conservation(intended, ledger))
    assert "target 0: partitions p000001.2 and p000001.3 overlap: both cover state=10 <target>=005" in problems


def test_a_target_is_accounted_for_by_its_leaves_or_its_listings():
    # A walk whose listings all found nothing: no leaf, complete, no rows.
    none_there = dataclasses.replace(LISTED, outcome="empty", found=())
    cov = Coverage(intents=(INTENT,), partitions=(), discoveries=(none_there,))
    assert cov.complete and cov.data_complete and cov.summary().outstanding == 0
    # A listing still owed: incomplete, outstanding, and a failure of its own.
    failed = dataclasses.replace(LISTED, outcome="failed", found=(), reason="lookup_failed")
    cov = Coverage(intents=(INTENT,), partitions=(), discoveries=(failed,))
    assert not cov.complete and not cov.data_complete and cov.summary().discoveries_owed == 1
    # A target with no evidence at all is refused.
    with pytest.raises(ValueError, match="nothing accounts for it"):
        Coverage(intents=(INTENT,), partitions=())
    # A listing names a lookup on record.
    with pytest.raises(ValueError, match="not a lookup on record"):
        Coverage(intents=(INTENT,), partitions=(), discoveries=(dataclasses.replace(LISTED, work="w000009"),))
    lookup = WorkRecord(work=Work(id="w000009", kind="lookup", partitions=(), request=data_request()), state="answered",
                        found=("10",), attempts=(Attempt(n=1, at=0, seconds=0, outcome="ok"),))
    leaf = P("p000001", S10, "*")
    cov = Coverage(intents=(INTENT,), partitions=(C(leaf),), work=(lookup, WorkRecord(work=work(partition=leaf), state="answered")),
                   discoveries=(dataclasses.replace(LISTED, work="w000009"),))
    assert cov.complete and Coverage.from_json(cov.to_json()) == cov


# Internal consistency of Coverage -------------------------------------------


EXPECT = Expectation(path=(("state", "10"),), codes=("001",))


def _wr(wid, partitions=("p000001",), state="answered", children=(), depends_on=(), parent=None, kind="data"):
    if kind == "join":
        w = Work(id=wid, kind="join", partitions=partitions, depends_on=depends_on, parent=parent, expects=EXPECT)
    else:
        w = Work(id=wid, kind=kind, partitions=partitions, depends_on=depends_on, parent=parent, request=data_request(), expects=EXPECT)
    return WorkRecord(work=w, state=state, children=children)


def test_coverage_accepts_a_consistent_record():
    p = P("p000001", S10, ["001"])
    cov = Coverage(
        intents=(INTENT,),
        partitions=(C(p, work=("w000001", "w000002", "w000003")),),
        work=(
            _wr("w000001"),
            _wr("w000002"),
            _wr("w000003", kind="join", depends_on=("w000001", "w000002")),
        ),
    )
    assert cov.complete


def test_coverage_lists_every_inconsistency():
    p = P("p000001", S10, ["001"])
    with pytest.raises(ValueError) as info:
        Coverage(
            intents=(INTENT,),
            partitions=(C(p, work=("w000001", "w000009")),),
            work=(
                _wr("w000001", partitions=("p000001", "p000099"), state="expanded", children=("w000008",)),
                _wr("w000002", parent="w000007"),
                _wr("w000003", kind="join", depends_on=("w000006",)),
            ),
        )
    text = str(info.value)
    for fragment in (
        "partition p000001 lists work w000009, which is not in the work records",
        "work w000001 serves partition p000099, which is not in the ledger",
        "work w000001 lists child w000008, which is not in the work records",
        "work w000002 expands w000007, which is not in the work records",
        "work w000003 depends on w000006, which is not in the work records",
    ):
        assert fragment in text


def test_coverage_refuses_dependency_cycles():
    p = P("p000001", S10, ["001"])
    with pytest.raises(ValueError, match="dependency cycle: w000001 -> w000002 -> w000001"):
        Coverage(
            intents=(INTENT,),
            partitions=(C(p),),
            work=(
                _wr("w000001", kind="join", depends_on=("w000002",)),
                _wr("w000002", kind="join", depends_on=("w000001",)),
            ),
        )
