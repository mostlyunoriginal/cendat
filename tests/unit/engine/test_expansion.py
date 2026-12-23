"""Expansion is made whole or not at all.

What a run adds (the split of a batch whose reply left codes out, with a
confirmation for each; the division of a leaf whose request is too long) is
counted before construction. Its partitions, work, first sends and share
of the planned item's allowance are reserved together. If any does not fit,
nothing is created and the item ends ``limit_exceeded`` naming the limit.
A leaf whose request is too long is divided whole: each half is asked for
again with every column the leaf owes, so the result equals the healthy one
cell for cell, whichever chunk of columns met the refusal."""

from contextlib import closing

import pytest

from cendat.contracts import Budgets, Clause, Options, Partition, PlanPolicy, Query, RunSettings, Work
from cendat.engine import execute as execute_module
from cendat.testing import ReferenceHarness
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2023, COUNTY, SERIES, _target

WAIT = 60
COUNTIES = ["001", "003", "005", "007"]


@pytest.fixture
def h():
    harness = ReferenceHarness()
    yield harness
    harness.close()


@pytest.fixture
def accounts(monkeypatch):
    made = []
    try:
        from cendat.engine import budget as B
    except ImportError:  # an engine without the account: nothing to record
        return made
    real = B.Account.for_budgets.__func__

    def recording(cls, budgets):
        account = real(cls, budgets)
        made.append(account)
        return account

    monkeypatch.setattr(B.Account, "for_budgets", classmethod(recording))
    return made


def wide_query(counties=COUNTIES, measures=SERIES[:60]):
    """Sixty measures of named counties of state 44: two chunks of columns
    and their join for each leaf."""
    return Query(targets=(_target(ACS5_2023, COUNTY, measures),), scope=(Clause(where={"state": "44", "county": counties}),),
                 options=Options(names=True, geoids=True))


def cells(result):
    s = result.sets[0]
    names = [c.name for c in s.columns]
    return sorted((tuple(zip(names, row)) for row in s.page(0, s.n_rows).rows), key=repr)


def healthy(h, query):
    result = h.engine.start(query).result(timeout=WAIT)
    try:
        assert result.complete
        return cells(result)
    finally:
        result.close()


def single_query():
    return Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": "10", "county": ["001", "003", "999"]}),),
                 options=Options(names=True, geoids=True))


# --------------------------------------------------------------------------
# First sends of a replacement
# --------------------------------------------------------------------------


@pytest.mark.parametrize("short", [False, True], ids=["exact", "one-short"])
@pytest.mark.parametrize(
    "shape, sends, rows",
    [("confirm", 3, 2), ("wildcard", 2, 3), ("chunked-confirm", 4, 4), ("divide-first", 5, 4), ("divide-second", 6, 4)],
)
def test_a_split_needs_every_first_send_but_none_for_a_join(h, accounts, shape, sends, rows, short):
    if shape in ("confirm", "wildcard"):
        plan = h.engine.plan(single_query() if shape == "confirm" else h.query("asserted"))
        h.inject(Fault("data", "withhold", withhold=("003",), times=1))
    elif shape == "chunked-confirm":
        plan = h.engine.plan(wide_query(COUNTIES + ["999"]))
    else:
        plan = h.engine.plan(wide_query())
        measure = SERIES[0] if shape == "divide-first" else SERIES[55]
        h.inject(Fault("data", "too_long", columns=(measure,), times=1))
    accounts.clear()
    settings = RunSettings(retries=0, budgets=Budgets(attempts=sends - int(short)))
    run = h.engine.start(plan, settings=settings)
    with closing(run.result(timeout=WAIT)) as result:
        (account,) = accounts
        sent = [s for s in h.sends() if s.run == run.id]
        assert account.used("attempts") == account.used("planned_sends") == len(sent)
        assert account.outstanding() == {}
        if short and shape in ("wildcard", "confirm", "chunked-confirm"):
            # The reply's rows are kept (paid for and checked); its check,
            # which the limit refused, is recorded, never sent.
            assert not result.complete and result[0].n_rows == (rows if shape == "chunked-confirm" else rows - 1)
            assert len(result.coverage.partitions) == len(plan.partitions)
            planned = [w.id for w in plan.work]
            assert [r.work.id for r in result.coverage.work][:len(planned)] == planned
            (limited,) = [r for r in result.coverage.work if r.state == "limit_exceeded"]
            assert limited.work.kind == "confirm" and limited.attempts == () and limited.failure.limit == "attempts"
            assert [n.path for n in result.notices if n.code == "plan.too_large"] == [("budgets", "attempts")]
        elif short:
            assert not result.complete and result[0].n_rows == 0
            assert len(result.coverage.partitions) == len(plan.partitions)
            assert [r.work.id for r in result.coverage.work] == [w.id for w in plan.work]
            (limited,) = [r for r in result.coverage.work if r.state == "limit_exceeded"]
            assert limited.failure.limit == "attempts" and limited.children == ()
            assert [n.path for n in result.notices if n.code == "plan.too_large"] == [("budgets", "attempts")]
        else:
            assert result.complete and result[0].n_rows == rows and len(sent) == sends


def test_a_resend_cannot_take_the_first_send_of_another_confirmation(h, accounts):
    plan = h.engine.plan(single_query())
    h.inject(Fault("data", "withhold", withhold=("003",), times=1))
    h.inject(Fault("data", "fail", codes=("003",), times=1))
    run = h.engine.start(plan, settings=RunSettings(retries=1, budgets=Budgets(attempts=3)))
    with closing(run.result(timeout=WAIT)) as result:
        sent = [s.codes for s in h.sends() if s.run == run.id]
        assert sent[1:] == [("003",), ("999",)]
        confirmations = [r for r in result.coverage.work if r.work.kind == "confirm"]
        assert [r.state for r in confirmations] == ["limit_exceeded", "empty"]
        assert confirmations[0].failure.limit == "attempts"
        assert all(a.outstanding() == {} for a in accounts)


def test_cancelling_a_confirmation_releases_its_siblings_unused_send(h, accounts):
    plan = h.engine.plan(single_query())
    h.inject(Fault("data", "withhold", withhold=("003",), times=1))
    gate = h.barrier("submitted", "data", codes=("003",))
    accounts.clear()
    run = h.engine.start(plan, settings=RunSettings(max_workers=1))
    try:
        assert gate.wait_entered(WAIT)
        (account,) = accounts
        committed = account.used("attempts") + account.reserved("attempts")
        dispatched = (account.used("attempts"), account.used("planned_sends"))
    finally:
        run.cancel()
        gate.lift()
    run.result(timeout=WAIT).close()
    assert committed == 3  # the batch, the blocked send and its sibling
    assert dispatched == (2, 2)  # the transport has already entered the second send
    assert account.used("attempts") == 2
    assert account.outstanding() == {}


def test_a_nested_division_reuses_the_first_send_of_a_retired_chunk(h, accounts):
    plan = h.engine.plan(wide_query())
    h.inject(Fault("data", "too_long", columns=(SERIES[0],), times=2))
    # Two refusals, then three surviving leaves of two chunks each.
    run = h.engine.start(plan, settings=RunSettings(budgets=Budgets(attempts=8)))
    with closing(run.result(timeout=WAIT)) as result:
        assert result.complete and result[0].n_rows == 4
        assert len([s for s in h.sends() if s.run == run.id]) == 8
        assert all(a.outstanding() == {} for a in accounts)


@pytest.mark.parametrize("divide", [False, True], ids=["missing-codes", "too-long"])
def test_a_thousand_codes_with_no_room_for_work_build_no_replacements(h, accounts, monkeypatch, divide):
    query = wide_query([f"{i:03d}" for i in range(1000)])
    plan = h.engine.plan(query, settings=RunSettings(plan=PlanPolicy(url_budget=7000)))
    assert len(plan.partitions) == 1 and len(plan.work) == 3
    if divide:
        h.inject(Fault("data", "too_long", times=1))
    built = {"partitions": 0, "work": 0}

    def watch(cls, parent, name):
        original = cls.__post_init__

        def count(obj):
            if getattr(obj, parent) is not None:
                built[name] += 1
            original(obj)

        monkeypatch.setattr(cls, "__post_init__", count)

    watch(Partition, "split_from", "partitions")
    watch(Work, "parent", "work")
    run = h.engine.start(plan, settings=RunSettings(budgets=Budgets(work=len(plan.work))))
    with closing(run.result(timeout=WAIT)) as result:
        (limited,) = [r for r in result.coverage.work if r.state == "limit_exceeded"]
        assert limited.failure.limit == "work"
        assert built == {"partitions": 0, "work": 0 if divide else 1}
        if not divide:
            assert limited.work.kind == "confirm" and not limited.attempts
        assert all(a.outstanding() == {} for a in accounts)


# --------------------------------------------------------------------------
# Splitting a batch
# --------------------------------------------------------------------------


def test_a_split_of_a_batch_with_two_codes_missing_fits_the_partitions_its_codes_counted(h, accounts):
    """The walk counts an explicit leaf and each of its codes against
    budgets.partitions, so a split for the codes a reply missed (the leaf,
    the codes returned, and each code missing) never needs more: at exactly
    that count the split is made and each missing code confirmed."""
    query = single_query()  # county 999 does not exist
    h.inject(Fault("data", "withhold", path={"state": "10"}, withhold=("003",), times=1))
    result = h.engine.start(query, settings=RunSettings(budgets=Budgets(partitions=4))).result(timeout=WAIT)
    try:
        assert len(result.coverage.partitions) == 4 and result.complete
        (record,) = [r for r in result.coverage.work if r.work.kind == "data"]
        assert record.state == "expanded" and len(record.children) == 2
        assert not [n for n in result.notices if n.code == "plan.too_large"]
        assert all(a.outstanding() == {} for a in accounts)
    finally:
        result.close()


def test_codes_left_out_of_joined_chunks_are_kept_for_inspection_when_their_split_does_not_fit(h):
    query = wide_query(["001", "003", "999"])
    plan = h.engine.plan(query)
    result = h.engine.start(plan, settings=RunSettings(budgets=Budgets(work=len(plan.work)))).result(timeout=WAIT)
    try:
        (join,) = [r for r in result.coverage.work if r.work.kind == "join"]
        assert join.state == "answered" and join.rows == 2
        (limited,) = [r for r in result.coverage.work if r.state == "limit_exceeded"]
        assert limited.work.parent == join.work.id and "budgets.work" in limited.failure.reason
        assert result[0].n_rows == 2 and not result.sets[0].fragments
        assert len(result.coverage.partitions) == len(plan.partitions)
    finally:
        result.close()


# --------------------------------------------------------------------------
# Dividing a leaf whose request is too long
# --------------------------------------------------------------------------


@pytest.mark.parametrize("chunk", [0, 1], ids=["first-chunk", "second-chunk"])
def test_a_request_too_long_for_the_service_divides_the_leaf_whole(h, chunk):
    query = wide_query()
    want = healthy(h, query)
    measure = SERIES[0] if chunk == 0 else SERIES[55]
    h.inject(Fault("data", "too_long", columns=(measure,), times=1))
    mark = len(h.sends())
    result = h.engine.start(query).result(timeout=WAIT)
    try:
        assert result.complete and cells(result) == want
        leaves = [pc for pc in result.coverage.partitions if pc.is_leaf]
        assert len(leaves) == 2 and all(len(pc.partition.codes) == 2 for pc in leaves)
        # Each half asked for again whole: two chunks and a join.
        assert [r.work.kind for r in result.coverage.work if r.work.parent is not None] == ["data", "data", "join"] * 2
        retired = [r for r in result.coverage.work if r.work.parent is None and r.state == "not_attempted"]
        assert {r.work.kind for r in retired} <= {"data", "join"} and "join" in {r.work.kind for r in retired}
        assert result.failures == ()
        data = [x for x in h.sends()[mark:] if x.kind == "data"]
        assert len(data) == (5 if chunk == 0 else 6)
    finally:
        result.close()


@pytest.mark.parametrize("chunk", [0, 1], ids=["first-chunk", "second-chunk"])
def test_a_leaf_too_long_with_no_room_to_divide_ends_limit_exceeded_and_nothing_is_half_made(h, accounts, chunk):
    query = wide_query()
    plan = h.engine.plan(query)
    measure = SERIES[0] if chunk == 0 else SERIES[55]
    h.inject(Fault("data", "too_long", columns=(measure,), times=1))
    result = h.engine.start(plan, settings=RunSettings(budgets=Budgets(work=len(plan.work)))).result(timeout=WAIT)
    try:
        assert not result.complete and result[0].n_rows == 0
        assert len(result.coverage.partitions) == len(plan.partitions)
        assert sorted(r.work.id for r in result.coverage.work if r.run == result.run_id) == sorted(w.id for w in plan.work)
        limited = [r for r in result.coverage.work if r.state == "limit_exceeded"]
        assert len(limited) == 1 and "budgets.work" in limited[0].failure.reason
        # The chunk that did arrive is kept for inspection only.
        assert len(result.sets[0].fragments) == 1
        assert all(a.outstanding() == {} for a in accounts)
    finally:
        result.close()


# --------------------------------------------------------------------------
# One allowance for everything descended from a planned item
# --------------------------------------------------------------------------


def test_a_planned_items_allowance_counts_the_work_it_admitted(h, accounts):
    from cendat.engine import budget as B

    query = wide_query()
    plan = h.engine.plan(query)
    (join,) = [w for w in plan.work if w.kind == "join"]
    h.inject(Fault("data", "too_long", columns=(SERIES[0],), times=1))
    accounts.clear()
    result = h.engine.start(plan).result(timeout=WAIT)
    try:
        (account,) = accounts
        added = [r for r in result.coverage.work if r.work.parent is not None]
        assert account.used((B.EXPANSION, join.id)) == len(added) == 6
        assert account.limit((B.EXPANSION, join.id)) == (len(COUNTIES) + 8) * 3
        assert account.used("work") == len(plan.work) + 6 and account.used("partitions") == len(plan.partitions) + 2
    finally:
        result.close()


def test_a_refused_expansion_takes_nothing_from_the_allowance(h, accounts):
    from cendat.engine import budget as B

    query = wide_query()
    plan = h.engine.plan(query)
    (join,) = [w for w in plan.work if w.kind == "join"]
    h.inject(Fault("data", "too_long", columns=(SERIES[0],), times=1))
    accounts.clear()
    result = h.engine.start(plan, settings=RunSettings(budgets=Budgets(work=len(plan.work) + 5))).result(timeout=WAIT)
    try:
        (account,) = accounts
        assert account.used((B.EXPANSION, join.id)) == 0 and account.used("work") == len(plan.work)
        assert account.outstanding() == {}
    finally:
        result.close()


def test_an_allowance_too_small_for_the_whole_expansion_makes_none_of_it(h, monkeypatch):
    query = wide_query()
    plan = h.engine.plan(query)
    h.inject(Fault("data", "too_long", columns=(SERIES[0],), times=1))
    # Room for five work items: the division needs six.
    monkeypatch.setattr(execute_module.P, "allowance", lambda work, kind=None: 5 if work.may_expand else 0)
    result = h.engine.start(plan).result(timeout=WAIT)
    try:
        assert len(result.coverage.partitions) == len(plan.partitions) and not result.complete
        (limited,) = [r for r in result.coverage.work if r.state == "limit_exceeded"]
        assert "allowance" in limited.failure.reason
        assert [n.value for n in result.notices if n.code == "plan.too_large"] == ["expansion"]
    finally:
        result.close()


# --------------------------------------------------------------------------
# The work that decides a leaf covers every column it owes
# --------------------------------------------------------------------------


def test_a_leaf_decided_by_work_without_a_column_it_owes_is_a_failure_not_nulls(h, monkeypatch):
    """A confirmation that asks for fewer columns than its leaf owes (as a
    division that copied one chunk's request into its halves would) and is
    checked against those fewer columns: its rows must not settle the
    leaf with nulls in place of the column it lacks."""
    query = Query(targets=(_target(ACS5_2023, COUNTY, ("B01001_001E", "B01001_002E")),),
                  scope=(Clause(where={"state": "10", "county": ["001", "003"]}),), options=Options(names=True))
    real = execute_module._Execution._confirmations

    def short(self, w, target, t, children):
        items = real(self, w, target, t, children)
        cut = []
        for item in items:
            get = tuple(n for n in item.request.get if n != "B01001_002E")
            columns = tuple(n for n in item.expects.columns if n != "B01001_002E")
            cut.append(execute_module.replace(item, request=execute_module.replace(item.request, get=get),
                                              expects=execute_module.replace(item.expects, columns=columns)))
        return cut

    monkeypatch.setattr(execute_module._Execution, "_confirmations", short)
    h.inject(Fault("data", "withhold", path={"state": "10"}, withhold=("003",), times=1))
    result = h.engine.start(query).result(timeout=WAIT)
    try:
        assert not result.complete
        (failed,) = [r for r in result.coverage.work if r.state == "failed"]
        assert failed.work.kind == "confirm" and failed.failure.kind == "schema_mismatch"
        s = result.sets[0]
        column = [c.name for c in s.columns].index("B01001_002E")
        assert all(row[column] is not None for row in s.page(0, s.n_rows).rows)
    finally:
        result.close()


# --------------------------------------------------------------------------
# Boundaries after a leaf is divided
# --------------------------------------------------------------------------


def boundaries(result):
    """Each row's boundary, by the row's cells, and what the coverage says
    of boundaries."""
    s = result.sets[0]
    names = [c.name for c in s.columns]
    out = []
    rows = s.page(0, s.n_rows).rows
    for row in range(s.n_rows):
        cells_ = tuple(zip(names, rows[row]))
        feature = s.geometry.feature(s.geoid(row))
        out.append((cells_, None if feature is None else feature.geojson))
    leaves = [pc for pc in result.coverage.partitions if pc.is_leaf]
    summary = result.coverage.summary()
    return (sorted(out, key=repr), sorted(pc.geometry for pc in leaves), sum(pc.rows_without_geometry for pc in leaves),
            summary.rows_without_geometry, s.geometry.n_features, s.geometry.unmatched_rows)


@pytest.mark.parametrize("shape", ["chunked-first", "chunked-second", "one-request"])
def test_a_divided_leaf_ends_with_the_boundary_of_every_row_it_holds(h, shape):
    measures = SERIES[:60] if shape.startswith("chunked") else ("B01001_001E",)
    query = Query(targets=(_target(ACS5_2023, COUNTY, measures),), scope=(Clause(where={"state": "44", "county": COUNTIES}),),
                  options=Options(names=True, geometry=True))
    first = h.engine.start(query).result(timeout=WAIT)
    try:
        assert first.complete
        want = boundaries(first)
    finally:
        first.close()
    if shape == "one-request":
        h.inject(Fault("data", "too_long", path={"state": "44"}, times=1))
    else:
        h.inject(Fault("data", "too_long", columns=(SERIES[0] if shape == "chunked-first" else SERIES[55],), times=1))
    result = h.engine.start(query).result(timeout=WAIT)
    try:
        assert len([pc for pc in result.coverage.partitions if pc.is_leaf]) == 2  # the leaf was divided
        got = boundaries(result)
        # Every row with the boundary the healthy run gave it; one leaf
        # there, two here, each with every boundary.
        assert got[0] == want[0] and got[2:] == want[2:] and result.complete and result.failures == ()
        assert want[1] == ["answered"] and got[1] == ["answered", "answered"] and got[2] == got[3] == 0
        # The boundary work is the planned one, for the parent's codes: its
        # features, keyed by GEO_ID, cover the rows of both halves.
        (page,) = [r for r in result.coverage.work if r.work.kind == "geometry_page"]
        divided = next(pc for pc in result.coverage.partitions if not pc.is_leaf)
        assert page.work.partitions == (divided.id,) and page.state == "answered"
    finally:
        result.close()


def test_a_confirmation_returns_its_unused_first_send_before_teardown(h, accounts, monkeypatch):
    plan = h.engine.plan(single_query())
    h.inject(Fault("data", "withhold", withhold=("003",), times=1))
    gate = h.barrier("submitted", "data", codes=("003",))
    observed = []
    end = execute_module._Execution._end

    def record(self, ws, state, **kwargs):
        end(self, ws, state, **kwargs)
        if ws.work.kind == "confirm" and not ws.attempts:
            observed.append((self.account.reserved("attempts"), self.account.reserved("planned_sends")))

    monkeypatch.setattr(execute_module._Execution, "_end", record)
    run = h.engine.start(plan, settings=RunSettings(max_workers=1))
    try:
        assert gate.wait_entered(WAIT)
        run.cancel()
        with run.result(timeout=WAIT):
            assert observed == [(0, 0)]
    finally:
        gate.lift()


@pytest.mark.parametrize("fault", ["partition", "second-item", "storage", "charge", "stored", "event"])
def test_fault_during_expansion_keeps_earlier_leaf_and_work_history(key, monkeypatch, fault):
    from cendat.testing import Drop, ReferenceEngine, Scenario, county_case

    states = {"10": ["001", "003"], "44": ["001", "003", "005", "007"]}
    case = county_case(states, codes=states)
    case.on("data", Drop(("005", "007")), where={"state": "44"})
    execution = execute_module._Execution
    method = {"partition": "_add_partitions", "second-item": "_add", "storage": "commit", "charge": "_held_changed",
              "stored": "_store", "event": "_emit"}[fault]
    owner = execute_module.B.Reservation if fault == "storage" else execution
    original = getattr(owner, method)
    seen = []

    def interrupt(self, arg=None, *args, **kwargs):
        if fault == "storage":
            if "rows" in self.left:
                seen.append(arg)
                if len(seen) == 2:
                    raise MemoryError("interrupted row charge")
            return original(self, arg)
        if fault in ("charge", "stored"):
            outcome = original(self, arg, *args, **kwargs)
            seen.append(arg)
            if len(seen) == 2:
                raise MemoryError("interrupted storage publication")
            return outcome
        if fault == "partition" or (fault == "second-item" and arg.kind == "confirm") or (
                fault == "event" and arg is execute_module.WorkAdded):
            seen.append(arg)
            if len(seen) == (2 if fault == "second-item" else 1):
                if fault == "partition":
                    original(self, arg[:1])
                raise MemoryError("interrupted expansion")
        return original(self, arg, *args, **kwargs)

    monkeypatch.setattr(owner, method, interrupt)
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=WAIT) as result:
            assert seen and not result.complete
            records = result.coverage.work
            if fault in ("charge", "stored", "event"):
                assert result[0].column("state") == ("10", "10", "44", "44")
                assert [r.state for r in records] == ["answered", "expanded", "not_attempted", "not_attempted"]
                assert records[1].children == tuple(r.work.id for r in records[2:])
            else:
                assert result[0].column("state") == ("10", "10")
                assert [r.state for r in records] == ["answered", "failed"]
                assert records[1].failure.kind == "exception"
            assert {p.segment.n_rows for p in result[0].pieces} == {result[0].n_rows}
            assert result._account.used("retained_bytes") == result.retained_bytes
            assert result._account.outstanding() == {}


@pytest.mark.parametrize("method", ["_store", "commit", "_held_changed", "_end", "_emit"])
def test_plain_leaf_commit_and_answer_survive_the_same_fault(key, monkeypatch, method):
    from cendat.testing import ReferenceEngine, Scenario, county_case

    case = county_case({"10": ["001", "003", "005"], "44": ["001", "003", "005", "007"]})
    owner = execute_module.SegmentBuilder if method == "commit" else execute_module._Execution
    original = getattr(owner, method)
    calls = []

    def interrupt(self, *args, **kwargs):
        if method == "_emit" and args[0] is not execute_module.WorkFinished:
            return original(self, *args, **kwargs)
        calls.append(method)
        if len(calls) == 2 and method in ("_end", "_emit"):
            raise MemoryError("before recording progress")
        outcome = original(self, *args, **kwargs)
        if len(calls) == 2:
            raise MemoryError("after storing rows")
        return outcome

    monkeypatch.setattr(owner, method, interrupt)
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=WAIT) as result:
            assert len(calls) >= 2
            assert result[0].column("state") == ("10",) * 3 + ("44",) * 4
            assert [(r.state, r.rows) for r in result.coverage.work] == [("answered", 3), ("answered", 4)]
            assert result.complete and not result._account.outstanding()
            assert result.retained_bytes == result._account.used("retained_bytes")


@pytest.mark.parametrize("split", [False, True])
def test_last_consistent_leaf_survives_when_both_assemblies_reject_the_next_one(key, monkeypatch, split):
    from cendat.testing import Drop, ReferenceEngine, Scenario, county_case

    states = {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007"]}
    case = county_case(states, codes=states)
    if split:
        case.on("data", Drop(("007",)), where={"state": "44"})
    execution = execute_module._Execution
    build = execution._build
    emit = execution._emit
    rejected = []

    def reject(self, *args, **kwargs):
        result = build(self, *args, **kwargs)
        if result[0].n_rows > 3:
            rejected.append(result[0].n_rows)
            result.close()
            raise MemoryError("cannot publish the newest leaf")
        return result

    def interrupt(self, event, **kwargs):
        if event is execute_module.WorkAdded:
            raise MemoryError("stop before the new work starts")
        return emit(self, event, **kwargs)

    monkeypatch.setattr(execution, "_build", reject)
    monkeypatch.setattr(execution, "_emit", interrupt)
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=WAIT) as result:
            assert len(rejected) >= 2
            assert result[0].column("state") == ("10",) * 3
            first, second = result.coverage.work
            assert first.state == "answered" and first.rows == 3
            assert second.state == "failed" and second.failure.kind == "exception" and not second.children
            assert len(result.coverage.partitions) == 2
            assert result[0].pieces[0].segment.n_rows == 3
            assert result._account.used("rows") == 3
            assert not result.complete and not result._account.outstanding()
            assert result.retained_bytes == result._account.used("retained_bytes")
