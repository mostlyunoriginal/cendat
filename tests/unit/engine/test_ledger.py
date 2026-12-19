"""Ledger operations: numbering, splitting, deriving outcomes, carrying
settled partitions into a retry, and what a retry must do. The ledger is
checked for conservation after every operation."""

import pytest

from cendat.contracts import (
    ALL,
    Attempt,
    Expectation,
    FailureRecord,
    Intent,
    Issue,
    Partition,
    QueryError,
    Request,
    RetrySelector,
    WorkRecord,
    Work,
    assert_conserved,
    check_conservation,
)
from cendat.engine import ledger as L

from .helpers import ACS5


def part(pid, path=(("state", "10"),), codes=ALL, target=0, **kw):
    return Partition(id=pid, target=target, clauses=(0,), path=path, codes=codes, **kw)


def request(codes=ALL, get=("A",)):
    return Request(endpoint="data", product=ACS5, get=get, for_=("county", codes), in_=(("state", ("10",)),))


def record(wid, pids, state, kind="data", depends_on=(), columns=(), parent=None, children=(), failure_kind=None, attempts=1):
    work = Work(
        id=wid,
        kind=kind,
        partitions=tuple(pids),
        parent=parent,
        depends_on=tuple(depends_on),
        request=None if kind == "join" else request(),
        expects=Expectation(columns=tuple(columns)),
    )
    failure = None
    if state in ("failed", "cancelled", "not_attempted", "limit_exceeded"):
        default = "server_error" if state == "failed" else state
        failure = FailureRecord(stage="data", kind=failure_kind or default, reason="r", work_id=wid)
        if state == "not_attempted":
            attempts = 0
    tries = tuple(Attempt(n=i + 1, at=0.0, seconds=0.0, outcome="ok" if state == "answered" else "fatal",
                          kind=None if state == "answered" else "server_error") for i in range(attempts if kind != "join" else 0))
    return WorkRecord(work=work, state=state, attempts=tries, children=tuple(children), failure=failure)


INTENT = (Intent(id="i0001", target=0, clauses=(0,)),)
GEO_INTENT = (Intent(id="i0001", target=0, clauses=(0,), geometry=True),)


# --------------------------------------------------------------------------
# Numbering and order
# --------------------------------------------------------------------------


def test_number_partitions_orders_by_target_then_path_then_codes():
    drafts = [
        part("p000009", path=(("state", "44"),)),
        part("p000008", path=(("state", "10"),), codes=("003",)),
        part("p000007", path=(("state", ALL),), target=2),
        part("p000006", path=(("state", "01"),), target=1),
        part("p000005", path=(("state", "10"),), codes=("001",)),
    ]
    out = L.number_partitions(drafts)
    assert [p.id for p in out] == ["p000001", "p000002", "p000003", "p000004", "p000005"]
    assert [(p.target, p.path[0][1], p.codes) for p in out] == [
        (0, "10", ("001",)), (0, "10", ("003",)), (0, "44", ALL), (1, "01", ALL), (2, ALL, ALL)
    ]
    intended = L.intended_regions(out)
    assert_conserved(intended, out)
    with pytest.raises(ValueError):
        L.number_partitions([part("p000001.1", split_from="p000001")])


def test_ledger_order_places_children_after_their_parent():
    p = part("p000001", codes=("001", "002", "003", "004"))
    q = part("p000002", path=(("state", "44"),))
    kids = L.split_explicit(p, [["001", "002"], ["003"], ["004"]])
    grandkids = L.split_explicit(kids[0], [["001"], ["002"]])
    ordered = L.ledger_order([q, *grandkids, p, *reversed(kids)])
    assert [x.id for x in ordered] == ["p000002", "p000001", "p000001.1", "p000001.1.1", "p000001.1.2", "p000001.2", "p000001.3"]
    assert [x.id for x in L.leaves(ordered)] == ["p000002", "p000001.1.1", "p000001.1.2", "p000001.2", "p000001.3"]
    assert L.parents_of(ordered) == {"p000001", "p000001.1"}
    assert_conserved({0: [(p.path, p.codes), (q.path, q.codes)]}, ordered)


# --------------------------------------------------------------------------
# Splitting
# --------------------------------------------------------------------------


def test_an_explicit_partition_splits_into_explicit_children():
    p = part("p000001", codes=("001", "003", "999"), asserted=(("10", "003"),))
    kids = L.split_explicit(p, [["003", "001"], ["999"]])
    assert [k.codes for k in kids] == [("001", "003"), ("999",)]
    assert [k.split_from for k in kids] == ["p000001", "p000001"]
    assert kids[0].asserted == (("10", "003"),) and kids[1].asserted == ()
    assert_conserved({0: [(p.path, p.codes)]}, [p, *kids])


@pytest.mark.parametrize(
    "groups",
    [[["001", "003"]], [["001"], []], [["001"], ["001", "003"]], [["001"], ["002"]], [["001"]]],
)
def test_a_split_must_cover_the_codes_exactly_once(groups):
    p = part("p000001", codes=("001", "003"))
    with pytest.raises(ValueError):
        L.split_explicit(p, groups)


def test_a_wildcard_partition_splits_into_a_remainder_and_carved_codes():
    p = part("p000001")
    kids = L.split_wildcard(p, ["003", "005"])
    assert kids[0].codes is ALL and kids[0].path == p.path
    assert [k.codes for k in kids[1:]] == [("003",), ("005",)]
    assert_conserved({0: [(p.path, p.codes)]}, [p, *kids])


def test_a_wildcard_partition_splits_off_its_asserted_entries():
    p = part("p000001", path=(("state", ALL),), asserted=(("10", "003"), ("44", "001")))
    kids = L.split_wildcard(p, [("10", "003")])
    assert kids[0].asserted == (("44", "001"),)
    assert kids[1].path == (("state", "10"),) and kids[1].codes == ("003",)
    assert_conserved({0: [(p.path, p.codes)]}, [p, *kids])
    # The remainder can split again on what it still asserts.
    more = L.split_wildcard(kids[0], [("44", "001")])
    assert_conserved({0: [(p.path, p.codes)]}, [p, *kids, *more])


def test_wildcard_split_refusals():
    p = part("p000001", path=(("state", ALL),), asserted=(("10", "003"),))
    with pytest.raises(ValueError):
        L.split_wildcard(p, [])
    with pytest.raises(ValueError):
        L.split_wildcard(p, ["003"])  # a bare code needs an explicit path
    with pytest.raises(ValueError):
        L.split_wildcard(p, [("44", "001")])  # not asserted
    with pytest.raises(ValueError):
        L.split_wildcard(p, [("10", "003"), ("10", "003")])
    with pytest.raises(ValueError):
        L.split_wildcard(part("p000002", codes=("001",)), ["001"])
    with pytest.raises(ValueError):
        L.split_explicit(part("p000003"), [["001"], ["002"]])
    q = part("p000004", path=(("state", ALL),), asserted=((ALL, ALL),))
    with pytest.raises(ValueError):
        L.split_wildcard(q, [(ALL, ALL)])
    r = part("p000005")
    with pytest.raises(ValueError):
        L.split_wildcard(r, ["001", "001"])


def test_a_broken_split_is_caught_by_the_checker():
    p = part("p000001", codes=("001", "003"))
    kids = L.split_explicit(p, [["001"], ["003"]])
    problems = check_conservation({0: [(p.path, p.codes)]}, [p, kids[0]])
    assert problems and "003" in problems[0]


# --------------------------------------------------------------------------
# Deriving outcomes
# --------------------------------------------------------------------------


def outcome(partitions, work, intents=INTENT, **kw):
    cov = L.build_coverage(intents, partitions, work, **kw)
    roots = [p for p in partitions if p.split_from is None]
    assert_conserved({0: [(p.path, p.codes) for p in roots]}, cov.partitions)
    return {pc.id: pc for pc in cov.partitions}, cov


@pytest.mark.parametrize(
    "state,data,reason",
    [
        ("answered", "answered", None),
        ("empty", "empty", None),
        ("failed", "unresolved", "server_error"),
        ("cancelled", "unresolved", "cancelled"),
        ("not_attempted", "unresolved", "not_attempted"),
        ("limit_exceeded", "unresolved", "limit_exceeded"),
    ],
)
def test_a_leaf_takes_the_outcome_of_its_data_work(state, data, reason):
    p = part("p000001")
    by, cov = outcome([p], [record("w000001", ["p000001"], state, failure_kind="server_error" if state == "failed" else None)],
                      rows={"p000001": 5 if data == "answered" else 0})
    assert by["p000001"].data == data and by["p000001"].reason == reason
    assert by["p000001"].rows == (5 if data == "answered" else 0)
    assert by["p000001"].work == ("w000001",)
    assert cov.complete == (data != "unresolved")


def test_the_latest_data_work_decides_so_a_retry_supersedes_a_failure():
    p = part("p000001")
    by, cov = outcome([p], [record("w000001", ["p000001"], "failed"), record("w000007", ["p000001"], "answered")], rows={"p000001": 2})
    assert by["p000001"].data == "answered" and cov.complete


def test_children_of_a_split_inherit_the_reply_that_covered_them():
    p = part("p000001", codes=("001", "003", "999"))
    kids = L.split_explicit(p, [["001", "003"], ["999"]])
    work = [
        record("w000001", ["p000001"], "expanded", children=("w000002",)),
        record("w000002", ["p000001.2"], "empty", kind="confirm", parent="w000001"),
    ]
    by, cov = outcome([p, *kids], work, rows={"p000001.1": 2})
    assert by["p000001"].data == "split" and by["p000001"].geometry == "split"
    assert by["p000001.1"].data == "answered" and by["p000001.1"].rows == 2
    assert by["p000001.2"].data == "empty"
    assert cov.complete and cov.summary().split == 1


def test_a_confirmation_that_fails_leaves_one_code_unresolved():
    p = part("p000001", codes=("001", "999"))
    kids = L.split_explicit(p, [["001"], ["999"]])
    work = [
        record("w000001", ["p000001"], "expanded", children=("w000002",)),
        record("w000002", ["p000001.2"], "failed", kind="confirm", parent="w000001", failure_kind="code_unconfirmed"),
    ]
    by, cov = outcome([p, *kids], work, rows={"p000001.1": 1})
    assert by["p000001.1"].data == "answered"
    assert by["p000001.2"].data == "unresolved" and by["p000001.2"].reason == "code_unconfirmed"
    assert [pc.id for pc in cov.unresolved()] == ["p000001.2"]


def test_chunks_and_their_join():
    p = part("p000001")
    chunks = [record("w000001", ["p000001"], "answered", columns=("A", "GEO_ID", "state", "county")),
              record("w000002", ["p000001"], "answered", columns=("B", "GEO_ID", "state", "county"))]
    join = record("w000003", ["p000001"], "answered", kind="join", depends_on=("w000001", "w000002"))
    by, _ = outcome([p], chunks + [join], rows={"p000001": 3})
    assert by["p000001"].data == "answered"

    failed_join = record("w000003", ["p000001"], "failed", kind="join", depends_on=("w000001", "w000002"), failure_kind="chunk_join_failed")
    by, _ = outcome([p], chunks + [failed_join])
    assert by["p000001"].data == "unresolved" and by["p000001"].reason == "chunk_join_failed"
    assert by["p000001"].columns_unresolved == ()

    chunks[1] = record("w000002", ["p000001"], "failed", columns=("B", "GEO_ID", "state", "county"), failure_kind="server_error")
    blocked = record("w000003", ["p000001"], "not_attempted", kind="join", depends_on=("w000001", "w000002"))
    by, _ = outcome([p], chunks + [blocked])
    assert by["p000001"].reason == "server_error" and by["p000001"].columns_unresolved == ("B",)

    empty_join = record("w000003", ["p000001"], "empty", kind="join", depends_on=("w000001", "w000002"))
    by, _ = outcome([p], chunks + [empty_join])
    assert by["p000001"].data == "empty"


def test_a_rejoin_in_a_retry_decides_over_the_earlier_join():
    p = part("p000001")
    work = [
        record("w000001", ["p000001"], "answered", columns=("A", "state", "county")),
        record("w000002", ["p000001"], "failed", columns=("B", "state", "county")),
        record("w000003", ["p000001"], "not_attempted", kind="join", depends_on=("w000001", "w000002")),
        record("w000004", ["p000001"], "answered", columns=("B", "state", "county")),
        record("w000005", ["p000001"], "answered", kind="join", depends_on=("w000004",)),
    ]
    by, cov = outcome([p], work, rows={"p000001": 4})
    assert by["p000001"].data == "answered" and cov.complete


def test_without_work_a_partition_keeps_its_resolver_state():
    a = part("p000001", state="empty")
    b = part("p000002", path=(("state", "44"),), state="unresolved",
             reason=Issue(code="scope.parent_not_listable", message="cannot list"))
    c = part("p000003", path=(("state", "72"),))
    by, _ = outcome([a, b, c], [])
    assert by["p000001"].data == "empty"
    assert by["p000002"].data == "unresolved" and by["p000002"].reason == "scope.parent_not_listable"
    assert by["p000003"].data == "unresolved" and by["p000003"].reason == "not_attempted"


def test_a_lookup_decides_a_leaf_that_has_no_data_work():
    failed = part("p000001", state="unresolved", reason=Issue(code="failure.lookup_failed", message="x"))
    empty = part("p000002", path=(("state", "44"),), state="empty")
    work = [
        record("w000001", ["p000001"], "failed", kind="lookup", failure_kind="lookup_failed"),
        record("w000002", ["p000002"], "empty", kind="lookup"),
    ]
    by, _ = outcome([failed, empty], work)
    assert by["p000001"].reason == "lookup_failed" and by["p000002"].data == "empty"
    # A retry's lookup that finds nothing settles the branch as empty.
    by, cov = outcome([failed, empty], work + [record("w000003", ["p000001"], "empty", kind="lookup")])
    assert by["p000001"].data == "empty" and cov.complete


@pytest.mark.parametrize(
    "facts,geometry,reason,without",
    [
        (L.GeometryFacts(), "answered", None, 0),
        (L.GeometryFacts(rows_without=2, missing_geoids=("g1", "g2")), "unresolved", "incomplete_geometry", 2),
        (L.GeometryFacts(kind="geometry_unavailable"), "unresolved", "geometry_unavailable", 3),
        (None, "unresolved", "not_attempted", 3),
    ],
)
def test_geometry_outcomes(facts, geometry, reason, without):
    p = part("p000001")
    by, cov = outcome([p], [record("w000001", ["p000001"], "answered")], intents=GEO_INTENT, rows={"p000001": 3},
                      geometry={} if facts is None else {"p000001": facts})
    pc = by["p000001"]
    assert (pc.geometry, pc.reason, pc.rows_without_geometry) == (geometry, reason, without)
    assert cov.data_complete and cov.complete == (geometry == "answered")


def test_geometry_is_not_owed_to_empty_data_and_unresolved_with_unresolved_data():
    a = part("p000001")
    b = part("p000002", path=(("state", "44"),))
    by, _ = outcome([a, b], [record("w000001", ["p000001"], "empty"), record("w000002", ["p000002"], "failed")], intents=GEO_INTENT)
    assert by["p000001"].geometry == "not_owed"
    assert by["p000002"].geometry == "unresolved" and by["p000002"].reason == "server_error"
    by, _ = outcome([a], [record("w000001", ["p000001"], "answered")], rows={"p000001": 1})
    assert by["p000001"].geometry == "not_owed"


# --------------------------------------------------------------------------
# Retry
# --------------------------------------------------------------------------


def ledger_with_everything():
    """Answered, empty, split (one child unresolved), failed, unlistable,
    lookup failed, invalid key, geometry missing."""
    ps = [
        part("p000001", path=(("state", "01"),)),
        part("p000002", path=(("state", "02"),)),
        part("p000003", path=(("state", "10"),), codes=("001", "999")),
        part("p000004", path=(("state", "44"),)),
        part("p000005", path=(("state", "50"),), state="unresolved", reason=Issue(code="scope.parent_not_listable", message="x")),
        part("p000006", path=(("state", "60"),), state="unresolved", reason=Issue(code="failure.lookup_failed", message="x")),
        part("p000007", path=(("state", "70"),)),
        part("p000008", path=(("state", "72"),)),
    ]
    kids = L.split_explicit(ps[2], [["001"], ["999"]])
    work = [
        record("w000001", ["p000001"], "answered"),
        record("w000002", ["p000002"], "empty"),
        record("w000003", ["p000003"], "expanded", children=("w000004",)),
        record("w000004", ["p000003.2"], "failed", kind="confirm", parent="w000003", failure_kind="code_unconfirmed"),
        record("w000005", ["p000004"], "failed", failure_kind="server_error"),
        record("w000006", ["p000006"], "failed", kind="lookup", failure_kind="lookup_failed"),
        record("w000007", ["p000007"], "failed", failure_kind="invalid_key"),
        record("w000009", ["p000008"], "answered"),
    ]
    facts = {"p000001": L.GeometryFacts(), "p000003.1": L.GeometryFacts(), "p000008": L.GeometryFacts(rows_without=1, missing_geoids=("g",))}
    cov = L.build_coverage(GEO_INTENT, ps + list(kids), work, rows={"p000001": 4, "p000003.1": 1, "p000008": 2}, geometry=facts)
    assert_conserved({0: [(p.path, p.codes) for p in ps]}, cov.partitions)
    return cov


def test_carry_settled_keeps_the_ledger_and_every_attempt():
    cov = ledger_with_everything()
    carried = L.carry_settled(cov)
    assert [p.id for p in carried.partitions] == [pc.id for pc in cov.partitions]
    assert carried.work == cov.work
    assert set(carried.settled) == {"p000001", "p000002", "p000003.1", "p000008"}
    assert set(carried.unresolved) == {"p000003.2", "p000004", "p000005", "p000006", "p000007"}
    assert carried.next_work == 10
    assert_conserved(L.intended_regions(carried.partitions), carried.partitions)


def test_retry_needs_for_all():
    needs = L.retry_needs(ledger_with_everything(), RetrySelector(), key_replaced=False)
    assert needs.data == ("p000003.2", "p000004", "p000006")
    assert needs.relookup == ("p000006",)
    assert needs.geometry == ("p000008",)
    assert dict(needs.left) == {"p000005": "scope.parent_not_listable", "p000007": "invalid_key"}
    assert set(needs.carried) == {"p000001", "p000002", "p000003.1", "p000008"}
    assert not needs.empty


def test_a_replaced_key_makes_an_invalid_key_worth_retrying():
    needs = L.retry_needs(ledger_with_everything(), RetrySelector(), key_replaced=True)
    assert "p000007" in needs.data


def test_a_parent_not_listable_is_left_however_asked():
    cov = ledger_with_everything()
    pc = {p.id: p for p in cov.partitions}["p000005"]
    assert pc.reason == "scope.parent_not_listable"
    needs = L.retry_needs(cov, RetrySelector(partitions=("p000005",)))
    assert needs.data == () and needs.left == (("p000005", "scope.parent_not_listable"),)


def test_retry_needs_for_data_or_geometry_only():
    cov = ledger_with_everything()
    data = L.retry_needs(cov, RetrySelector(what="data"))
    assert data.geometry == () and "p000008" in data.excluded and "p000004" in data.data
    geo = L.retry_needs(cov, RetrySelector(what="geometry"))
    assert geo.data == () and geo.geometry == ("p000008",) and "p000004" in geo.excluded


def test_retry_needs_for_chosen_partitions_including_a_split_parent():
    cov = ledger_with_everything()
    needs = L.retry_needs(cov, RetrySelector(partitions=("p000003",)))
    assert needs.data == ("p000003.2",)
    assert "p000004" in needs.excluded
    with pytest.raises(QueryError) as info:
        L.retry_needs(cov, RetrySelector(partitions=("p000099",)))
    assert info.value.codes == ("settings.out_of_range",)
    with pytest.raises(TypeError):
        L.retry_needs(cov, "all")


def test_a_rejoin_is_needed_when_only_some_chunks_arrived():
    p = part("p000001")
    work = [
        record("w000001", ["p000001"], "answered", columns=("A", "state", "county")),
        record("w000002", ["p000001"], "failed", columns=("B", "state", "county")),
        record("w000003", ["p000001"], "not_attempted", kind="join", depends_on=("w000001", "w000002")),
    ]
    cov = L.build_coverage(INTENT, [p], work)
    needs = L.retry_needs(cov)
    assert needs.data == ("p000001",) and needs.rejoin == ("p000001",)


def test_nothing_to_do_for_a_complete_result():
    p = part("p000001")
    cov = L.build_coverage(INTENT, [p], [record("w000001", ["p000001"], "answered")], rows={"p000001": 1})
    needs = L.retry_needs(cov)
    assert needs.empty and needs.carried == ("p000001",)
    assert L.carry_settled(L.build_coverage(INTENT, [p], [])).next_work == 1


# --------------------------------------------------------------------------
# Refinement of a branch a lookup could not list before
# --------------------------------------------------------------------------


def failed_branch(pid="p000001"):
    return part(pid, path=(("state", "44"),), state="unresolved", reason=Issue(code="failure.lookup_failed", message="x"))


def test_split_refined_lists_one_child_per_code_found():
    p = failed_branch()
    kids = L.split_refined(p, "county", ["003", "001"], "w000009")
    assert [k.path for k in kids] == [(("state", "44"), ("county", "001")), (("state", "44"), ("county", "003"))]
    assert {k.found_by for k in kids} == {"w000009"} and all(k.codes is ALL and k.state == "resolved" for k in kids)
    assert_conserved({0: [(p.path, p.codes)]}, [p, *kids])
    explicit = L.split_refined(p, "county", ["001"], "w000009", codes=("000100",))
    assert explicit[0].codes == ("000100",)
    wildcard_path = part("p000002", path=(("state", "44"), ("county", ALL)))
    assert L.split_refined(wildcard_path, "county", ["005"], "w000009")[0].path == (("state", "44"), ("county", "005"))


@pytest.mark.parametrize(
    "call",
    [
        lambda p: L.split_refined(p, "county", [], "w000009"),
        lambda p: L.split_refined(p, "county", ["001", "001"], "w000009"),
        lambda p: L.split_refined(p, "state", ["44"], "w000009"),
        lambda p: L.split_refined(part("p000002", codes=("001",)), "county", ["001"], "w000009"),
        lambda p: L.split_refined(part("p000003", path=(("state", "44"), ("county", ALL))), "tract", ["1"], "w000009"),
    ],
)
def test_split_refined_refusals(call):
    with pytest.raises(ValueError):
        call(failed_branch())


def refined_ledger():
    p = failed_branch()
    kids = L.split_refined(p, "county", ["001", "003", "005"], "w000002")
    work = [
        record("w000001", ["p000001"], "failed", kind="lookup", failure_kind="lookup_failed"),
        record("w000002", ["p000001"], "answered", kind="lookup"),
        record("w000003", ["p000001.1"], "answered"),
        record("w000004", ["p000001.2"], "failed", failure_kind="server_error"),
    ]
    cov = L.build_coverage(INTENT, [p, *kids], work, rows={"p000001.1": 3})
    assert_conserved({0: [(p.path, p.codes)]}, cov.partitions)
    return cov


def test_a_refined_ledger_derives_carries_and_retries():
    cov = refined_ledger()
    by = {pc.id: pc for pc in cov.partitions}
    assert by["p000001"].data == "split"
    assert (by["p000001.1"].data, by["p000001.2"].reason, by["p000001.3"].reason) == ("answered", "server_error", "not_attempted")
    carried = L.carry_settled(cov)
    assert carried.settled == ("p000001.1",) and carried.unresolved == ("p000001.2", "p000001.3")
    assert any(p.found_by == "w000002" for p in carried.partitions)
    needs = L.retry_needs(cov)
    assert needs.data == ("p000001.2", "p000001.3") and needs.relookup == () and needs.carried == ("p000001.1",)
    assert L.retry_needs(cov, RetrySelector(partitions=("p000001",))).data == ("p000001.2", "p000001.3")
    assert_conserved(L.intended_regions(carried.partitions), carried.partitions)


def test_a_lookup_that_finds_nothing_on_retry_settles_the_branch_empty_without_children():
    p = failed_branch()
    work = [record("w000001", ["p000001"], "failed", kind="lookup", failure_kind="lookup_failed"),
            record("w000002", ["p000001"], "empty", kind="lookup")]
    cov = L.build_coverage(INTENT, [p], work)
    assert cov.partitions[0].data == "empty" and cov.complete
