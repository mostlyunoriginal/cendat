"""Ledger operations: numbering, splitting, deriving outcomes, carrying
settled partitions into a retry, and what a retry must do. The ledger is
checked for conservation after every operation."""

import dataclasses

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


RUN1, RUN2 = "r-0000000000000001", "r-0000000000000002"


def record(wid, pids, state, kind="data", depends_on=(), columns=(), parent=None, children=(), failure_kind=None, attempts=1,
           run=None, found=()):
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
    return WorkRecord(work=work, state=state, attempts=tries, children=tuple(children), failure=failure, run=run, found=tuple(found))


def roots_of(partitions):
    """A hand-built ledger's roots, by target, as what was intended (these
    ledgers have no query to compute it from)."""
    out: dict = {}
    for p in partitions:
        if p.split_from is None:
            out.setdefault(p.target, []).append(p)
    return out


def fitted(work, partitions):
    """The records with every data, confirmation and join item asking for
    exactly the partition it serves, as a planner makes them."""
    by_id = {p.id: p for p in partitions}
    out = []
    for r in work:
        w = r.work
        if w.kind in ("data", "confirm", "join") and w.partitions[0] in by_id:
            p = by_id[w.partitions[0]]
            req = None if w.request is None else Request(
                endpoint="data", product=ACS5, get=w.request.get,
                for_=("tract" if "county" in p.names else "county", p.codes),
                in_=tuple((n, ALL if c is ALL else (c,)) for n, c in p.path))
            w = dataclasses.replace(w, request=req, expects=dataclasses.replace(w.expects, path=p.path, codes=p.codes))
            r = dataclasses.replace(r, work=w)
        out.append(r)
    return out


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
    intended = roots_of(out)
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
    # An assertion that is one of a child's own codes is that code: the code itself is owed.
    assert kids[0].asserted == () and kids[1].asserted == ()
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
        L.split_wildcard(part("p000009", path=(("state", "10"),)), [("44", "001")])  # outside the partition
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
    assert problems and any("003" in m for m in problems)


# --------------------------------------------------------------------------
# Deriving outcomes
# --------------------------------------------------------------------------


def outcome(partitions, work, intents=INTENT, **kw):
    cov = L.build_coverage(intents, partitions, fitted(work, partitions), **kw)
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
    by, cov = outcome([p], [record("w000001", ["p000001"], "failed", run=RUN1), record("w000007", ["p000001"], "answered", run=RUN2)],
                      rows={"p000001": 2})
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

    # A join stands only with every chunk it combines: not after a failed one.
    empty_join = record("w000003", ["p000001"], "empty", kind="join", depends_on=("w000001", "w000002"))
    with pytest.raises(ValueError, match="ended empty, but w000001"):
        outcome([p], chunks + [empty_join])
    assert L.decide_leaves([p], chunks + [empty_join])["p000001"].data == "unresolved"
    empty_chunks = [dataclasses.replace(record(c.work.id, ["p000001"], "empty", columns=c.work.expects.columns), attempts=())
                    for c in chunks]
    by, _ = outcome([p], empty_chunks + [empty_join])
    assert by["p000001"].data == "empty"


def test_a_rejoin_in_a_retry_decides_over_the_earlier_join():
    p = part("p000001")
    work = [
        record("w000001", ["p000001"], "answered", columns=("A", "state", "county"), run=RUN1),
        record("w000002", ["p000001"], "failed", columns=("B", "state", "county"), run=RUN1),
        record("w000003", ["p000001"], "not_attempted", kind="join", depends_on=("w000001", "w000002"), run=RUN1),
        record("w000004", ["p000001"], "answered", columns=("B", "state", "county"), run=RUN2),
        record("w000005", ["p000001"], "answered", kind="join", depends_on=("w000004",), run=RUN2),
    ]
    by, cov = outcome([p], work, rows={"p000001": 4})
    assert by["p000001"].data == "answered" and cov.complete


def test_without_data_work_a_partition_keeps_its_resolver_state():
    a = part("p000001", state="empty")
    b = part("p000002", path=(("state", "44"),), state="unresolved",
             reason=Issue(code="scope.parent_not_listable", message="cannot list"))
    c = part("p000003", path=(("state", "72"),))
    by, _ = outcome([a, b, c], [record("w000001", ["p000001"], "empty", kind="lookup")])
    assert by["p000001"].data == "empty"
    # An empty partition needs the lookup that found it empty.
    with pytest.raises(ValueError, match="no work on record found it empty"):
        outcome([a, b, c], [])
    assert by["p000002"].data == "unresolved" and by["p000002"].reason == "scope.parent_not_listable"
    assert by["p000003"].data == "unresolved" and by["p000003"].reason == "not_attempted"


def test_a_lookup_decides_a_leaf_that_has_no_data_work():
    failed = part("p000001", path=(("state", ALL),), state="unresolved", reason=Issue(code="failure.lookup_failed", message="x"),
                  excluding=(("44", ALL),))
    empty = part("p000002", path=(("state", "44"),), state="empty")
    work = [
        lookup_record("w000001", "p000001", "state", (), (), state="failed"),
        record("w000002", ["p000002"], "empty", kind="lookup"),
    ]
    by, _ = outcome([failed, empty], work)
    assert by["p000001"].reason == "lookup_failed" and by["p000002"].data == "empty"
    # A retry's listing of the branch that finds nothing settles it as empty.
    by, cov = outcome([failed, empty], work + [lookup_record("w000003", "p000001", "state", (), (), state="empty", run=RUN2)])
    assert by["p000001"].data == "empty" and cov.complete
    # A lookup that is not the listing the branch needs settles nothing.
    by, cov = outcome([failed, empty], work + [record("w000003", ["p000001"], "empty", kind="lookup", run=RUN2)])
    assert by["p000001"].data == "unresolved" and not cov.complete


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
    cov = L.build_coverage(GEO_INTENT, ps + list(kids), fitted(work, ps + list(kids)), rows={"p000001": 4, "p000003.1": 1, "p000008": 2}, geometry=facts)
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
    assert_conserved(roots_of(carried.partitions), carried.partitions)


def test_retry_needs_for_all():
    needs = L.retry_needs(ledger_with_everything(), RetrySelector(), key_replaced=True)
    assert needs.data == ("p000003.2", "p000004", "p000006", "p000007")
    assert needs.relookup == ("p000006",)
    assert needs.geometry == ("p000008",)
    assert dict(needs.left) == {"p000005": "scope.parent_not_listable"}
    assert set(needs.carried) == {"p000001", "p000002", "p000003.1", "p000008"}
    assert not needs.empty


def test_a_key_refused_in_the_latest_run_stops_the_whole_retry_until_it_is_replaced():
    needs = L.retry_needs(ledger_with_everything(), RetrySelector(), key_replaced=False)
    assert needs.data == () and needs.geometry == () and needs.empty
    left = dict(needs.left)
    assert left.pop("p000005") == "scope.parent_not_listable"
    assert set(left) == {"p000003.2", "p000004", "p000006", "p000007", "p000008"} and set(left.values()) == {"invalid_key"}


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


def test_a_leaf_whose_chunks_only_partly_arrived_is_fetched_again_whole():
    p = part("p000001")
    work = [
        record("w000001", ["p000001"], "answered", columns=("A", "state", "county")),
        record("w000002", ["p000001"], "failed", columns=("B", "state", "county")),
        record("w000003", ["p000001"], "not_attempted", kind="join", depends_on=("w000001", "w000002")),
    ]
    cov = L.build_coverage(INTENT, [p], fitted(work, [p]))
    needs = L.retry_needs(cov)
    assert needs.data == ("p000001",) and not hasattr(needs, "rejoin")
    # A join that names kept fragments is not evidence: they are for inspection only.
    join = dataclasses.replace(work[2], state="answered", failure=None,
                               work=dataclasses.replace(work[2].work, fragments=("f000001",)))
    from cendat.contracts.ledger_rules import join_problems

    assert any("kept fragments" in m for m in join_problems(join, {r.work.id: r for r in work}))


def test_nothing_to_do_for_a_complete_result():
    p = part("p000001")
    cov = L.build_coverage(INTENT, [p], fitted([record("w000001", ["p000001"], "answered")], [p]), rows={"p000001": 1})
    needs = L.retry_needs(cov)
    assert needs.empty and needs.carried == ("p000001",)
    assert L.carry_settled(L.build_coverage(INTENT, [p], [])).next_work == 1


# --------------------------------------------------------------------------
# Refinement of a branch a lookup could not list before
# --------------------------------------------------------------------------


def failed_branch(pid="p000001"):
    return part(pid, path=(("state", "44"), ("county", ALL)), state="unresolved",
                reason=Issue(code="failure.lookup_failed", message="x"))


def lookup_record(wid, pid, level, path, found, state="answered", run=None):
    work = Work(id=wid, kind="lookup", partitions=(pid,),
                request=Request(endpoint="data", product=ACS5, get=("NAME",), for_=(level, ALL),
                                in_=tuple((n, (c,)) for n, c in path)),
                expects=Expectation(path=path))
    failure = FailureRecord(stage="discovery", kind="lookup_failed", reason="r", work_id=wid) if state == "failed" else None
    outcome = {"answered": "ok", "empty": "empty"}.get(state, "fatal")
    return WorkRecord(work=work, state=state, attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome=outcome,
                                                                 kind=None if outcome in ("ok", "empty") else "server_error"),),
                      found=tuple(found) if state == "answered" else (), failure=failure, run=run)


def test_split_refined_lists_one_child_per_code_the_lookup_found():
    p = failed_branch()
    look = lookup_record("w000009", "p000001", "county", (("state", "44"),), ("003", "001"))
    kids = L.split_refined(p, look)
    assert [k.path for k in kids] == [(("state", "44"), ("county", "001")), (("state", "44"), ("county", "003"))]
    assert {k.found_by for k in kids} == {"w000009"} and all(k.codes is ALL and k.state == "resolved" for k in kids)
    assert_conserved({0: [(p.path, p.codes)]}, [p, *kids], work=[look])
    # The children keep the partition's own target codes; none can be passed in.
    explicit = part("p000004", path=(("state", "44"), ("county", ALL)), codes=("000100",), state="unresolved",
                    reason=Issue(code="failure.lookup_failed", message="x"))
    kid = L.split_refined(explicit, lookup_record("w000010", "p000004", "county", (("state", "44"),), ("001",)))
    assert kid[0].codes == ("000100",) and kid[0].path == (("state", "44"), ("county", "001"))
    wildcard_path = part("p000002", path=(("state", "44"), ("county", ALL)))
    look = lookup_record("w000011", "p000002", "county", (("state", "44"),), ("005",))
    assert L.split_refined(wildcard_path, look)[0].path == (("state", "44"), ("county", "005"))


@pytest.mark.parametrize(
    "call",
    [
        lambda p: L.split_refined(p, lookup_record("w000009", "p000001", "county", (("state", "44"),), (), state="failed")),
        lambda p: L.split_refined(p, lookup_record("w000009", "p000007", "county", (("state", "44"),), ("001",))),
        lambda p: L.split_refined(p, lookup_record("w000009", "p000001", "state", (), ("44",))),
        lambda p: L.split_refined(p, lookup_record("w000009", "p000001", "county", (("state", "45"),), ("001",))),
        lambda p: L.split_refined(part("p000002", codes=("001",)), lookup_record("w000009", "p000002", "county", (("state", "10"),), ("001",))),
        lambda p: L.split_refined(part("p000003", path=(("state", "44"), ("county", ALL))),
                                  lookup_record("w000009", "p000003", "tract", (("state", "44"),), ("1",))),
        lambda p: L.split_refined(p, "w000009"),
    ],
    ids=["failed", "for_another_partition", "an_explicit_level", "another_path", "explicit_codes", "wrong_level", "no_record"],
)
def test_split_refined_refusals(call):
    with pytest.raises((ValueError, TypeError)):
        call(failed_branch())


def test_a_listing_that_finds_nothing_leaves_only_the_codes_asserted_there_to_confirm():
    empty = lookup_record("w000009", "p000001", "county", (("state", "44"),), (), state="empty")
    assert L.split_refined(failed_branch(), empty) == ()
    asserted = dataclasses.replace(failed_branch(), asserted=(("44", "007", ALL),))
    (kid,) = L.split_refined(asserted, empty)
    assert kid.path == (("state", "44"), ("county", "007")) and kid.found_by == "w000009"
    assert check_conservation(roots_of([asserted]), [asserted, kid], work=[empty]) == ()


def refined_ledger():
    p = failed_branch()
    look = lookup_record("w000002", "p000001", "county", (("state", "44"),), ("001", "003", "005"), run=RUN2)
    kids = L.split_refined(p, look)
    work = [
        record("w000001", ["p000001"], "failed", kind="lookup", failure_kind="lookup_failed", run=RUN1),
        look,
        record("w000003", ["p000001.1"], "answered", run=RUN2),
        record("w000004", ["p000001.2"], "failed", failure_kind="server_error", run=RUN2),
    ]
    cov = L.build_coverage(INTENT, [p, *kids], fitted(work, [p, *kids]), rows={"p000001.1": 3})
    assert_conserved({0: [(p.path, p.codes)]}, cov.partitions, work=cov.work)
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
    assert_conserved(roots_of(carried.partitions), carried.partitions, work=carried.work)
    # Without the lookup's record the refinement is not accepted.
    assert any("not among the work records" in m for m in check_conservation(roots_of(carried.partitions), carried.partitions))


def test_a_lookup_that_finds_nothing_on_retry_settles_the_branch_empty_without_children():
    p = failed_branch()
    work = [lookup_record("w000001", "p000001", "county", (("state", "44"),), (), state="failed"),
            lookup_record("w000002", "p000001", "county", (("state", "44"),), (), state="empty")]
    cov = L.build_coverage(INTENT, [p], work)
    assert cov.partitions[0].data == "empty" and cov.complete
    # A lookup for another place, or of another level, settles nothing.
    for other in (lookup_record("w000002", "p000001", "county", (("state", "10"),), (), state="empty"),
                  lookup_record("w000002", "p000001", "state", (), (), state="empty")):
        cov = L.build_coverage(INTENT, [p], work[:1] + [other])
        assert cov.partitions[0].data == "unresolved"


# --------------------------------------------------------------------------
# Rows agree with the ledger
# --------------------------------------------------------------------------


def _stored(partitions, work, segments, *, intents=INTENT, columns=None, features=None, fragments=(), rows=None):
    from cendat.contracts import Column, Options, Query, Target, Variables, scope_from_within
    from cendat.engine.store import StoredResult, StoredSet

    from .helpers import COUNTY

    q = Query(targets=(Target(product=ACS5, level=COUNTY, measures=Variables(names=("A",))),),
              scope=scope_from_within({"state": "10"}), options=Options(geoids=True, geometry=intents[0].geometry))
    if columns is None:
        columns = (Column(index=0, name="A", role="measure"), Column(index=1, name="GEO_ID", role="geoid"),
                   Column(index=2, name="state", role="geography"), Column(index=3, name="county", role="geography"))
    rows = rows if rows is not None else {s.partition: s.n_rows for s in segments}
    totals: dict = {}
    for s in segments:
        totals[s.partition] = totals.get(s.partition, 0) + s.n_rows
    cov = L.build_coverage(intents, partitions, fitted(work, partitions), rows=totals,
                           geometry={p.id: L.GeometryFacts() for p in partitions})
    return StoredResult(run_id="r-0000000000000001", parent_run_id=None, query=q, plan_digest=None, catalog_generation=1,
                        started_at=None, finished_at=None,
                        sets=(StoredSet(target=q.targets[0], columns=columns, segments=list(segments), fragments=fragments,
                                        features=features),),
                        coverage=cov)


def _seg(pid, wid, rows):
    from cendat.engine.store import Segment

    return Segment.from_rows(rows, range(4), partition=pid, work=wid)


def _messages(result):
    return "\n".join(m for _, m in L.rows_problems(result))


def test_rows_of_a_wildcard_leaf_lie_in_its_extent_and_include_its_assertions():
    p = part("p000001", asserted=(("10", "003"),), excluding=(("10", "009"),))
    good = _stored([p], [record("w000001", ["p000001"], "answered")],
                   [_seg("p000001", "w000001", [("1", "g1", "10", "001"), ("2", "g3", "10", "003")])])
    assert L.rows_problems(good) == ()
    lacking = _stored([p], [record("w000001", ["p000001"], "answered")], [_seg("p000001", "w000001", [("1", "g1", "10", "001")])])
    assert "no row for its assertion 10/003" in _messages(lacking)
    excluded = _stored([p], [record("w000001", ["p000001"], "answered")],
                       [_seg("p000001", "w000001", [("1", "g3", "10", "003"), ("1", "g9", "10", "009")])])
    assert "outside its extent (10 009)" in _messages(excluded)
    blank = _stored([p], [record("w000001", ["p000001"], "answered")], [_seg("p000001", "w000001", [("1", "g3", "10", None)])])
    assert "without a complete geography" in _messages(blank)


def test_rows_where_the_ledger_has_none():
    p = part("p000001", codes=("001", "003"))
    kids = L.split_explicit(p, [["001"], ["003"]])
    empty = _stored([p, *kids], [record("w000002", ["p000001.1"], "empty"), record("w000003", ["p000001.2"], "answered")],
                    [_seg("p000001.1", "w000002", [("1", "g", "10", "001")]), _seg("p000001.2", "w000003", [("1", "g", "10", "003")]),
                     _seg("p000001", "w000003", [("1", "g", "10", "003")])])
    text = _messages(empty)
    assert "p000001.1 is empty but holds 1 row(s)" in text and "p000001 is split but holds rows" in text
    stranger = _stored([p, *kids], [record("w000002", ["p000001.1"], "answered"), record("w000003", ["p000001.2"], "answered")],
                       [_seg("p000001.1", "w000002", [("1", "g", "10", "001")]), _seg("p000001.2", "w000003", [("1", "g", "10", "003")]),
                        _seg("p000009", "w000003", [("1", "g", "10", "003")])])
    assert "not a partition of its target" in _messages(stranger)
    none = _stored([part("p000001", codes=("001",))], [record("w000001", ["p000001"], "answered")], [], rows={})
    assert "answered but holds no rows" in _messages(none)


def test_columns_geometry_and_fragments_are_checked():
    from cendat.contracts import Column, Feature

    from cendat.engine.store import StoredFragment

    p = part("p000001")
    seg = _seg("p000001", "w000001", [("1", "g1", "10", "001")])
    work = [record("w000001", ["p000001"], "answered")]
    no_geo = _stored([p], work, [seg], columns=(Column(index=0, name="A", role="measure"), Column(index=1, name="GEO_ID", role="geoid"),
                                                 Column(index=2, name="x", role="measure"), Column(index=3, name="y", role="measure")))
    assert "lacks the geography columns" in _messages(no_geo)
    owed = _stored([p], work, [seg], intents=GEO_INTENT, features=None)
    assert "owes boundaries but holds none" in _messages(owed)
    unowed = _stored([p], work, [seg], features={})
    assert "did not ask for" in _messages(unowed)
    lacking = _stored([p], work, [seg], intents=GEO_INTENT, features={"g9": Feature(geoid="g9", geojson='{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]]}', bounds=(0, 0, 1, 1))})
    assert "have no boundary" in _messages(lacking)
    frag = StoredFragment("w000001", "p000001", (Column(index=0, name="A"),), _seg("p000001", "w000001", [("1", "g", "10", "001")]))
    assert "not an unresolved leaf" in _messages(_stored([p], work, [seg], fragments=(frag,)))
    failed = [record("w000001", ["p000001"], "failed")]
    alien = StoredFragment("w000007", "p000001", (Column(index=0, name="A"),), _seg("p000001", "w000007", [("1", "g", "10", "001")]))
    assert "not a chunk on record that succeeded for p000001" in _messages(_stored([p], failed, [], fragments=(alien,)))
    from cendat.engine.store import StoredResult, StoredSet

    good = _stored([p], work, [seg])
    blind = StoredResult(run_id=good.run_id, parent_run_id=None, query=good.query, plan_digest=None, catalog_generation=1,
                         started_at=None, finished_at=None, sets=(StoredSet(target=good.query.targets[0], columns=None, segments=[seg]),),
                         coverage=good.coverage)
    assert "columns were never learned" in _messages(blind)


def test_a_refined_branch_whose_lookup_found_only_excluded_codes_is_empty():
    p = part("p000001", path=(("state", "44"), ("county", ALL)), state="unresolved", excluding=(("44", "001", ALL),),
             reason=Issue(code="failure.lookup_failed", message="x"))
    look = lookup_record("w000002", "p000001", "county", (("state", "44"),), ("001",))
    assert L.split_refined(p, look) == ()
    cov = L.build_coverage(INTENT, [p], [look])
    assert cov.partitions[0].data == "empty"


def test_batching_and_carving_refusals():
    with pytest.raises(ValueError):
        L.split_for_batches(part("p000001"), [["001"], ["003"]])
    assert L.split_for_batches(part("p000001"), [ALL]) == (part("p000001"),)
    with pytest.raises(ValueError):
        L.split_wildcard(part("p000001"), [("10", "001", "000100")])
    with pytest.raises(ValueError):
        L.split_wildcard(part("p000001", path=(("state", ALL),)), [(ALL, "001")])
