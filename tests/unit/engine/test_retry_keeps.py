"""A retry never holds less than the result it retried without saying so.

* A root that differs from an earlier one only in its expected places (a
  listing that failed before answers now) is the same leaf asked a new
  question: it keeps its id, takes the new expected places, is asked again
  where a new root would be, and keeps its earlier rows until a validated
  reply covers them. ``retry.rows_omitted`` is kept for a branch the new
  listing no longer holds, and says what happened when an earlier root that
  was divided cannot be carried.
* Earlier rows a retry holds come with the boundaries its parent held for
  them, however they got there, unless the retry fetched the row's
  boundary itself.
* A retry whose result cannot be assembled at all publishes nothing: it
  ends ``FAILED`` with ``engine.internal`` and the result it retried is
  unchanged. A first run still publishes its placeholder.

Every interleaving is set up with a gate or a barrier; no test sleeps.
"""

from __future__ import annotations

import collections
import dataclasses
import types

import pytest

from cendat.contracts import (
    ALL,
    Budgets,
    CendatError,
    Clause,
    Options,
    RetrySelector,
    RunSettings,
    RunState,
    Variables,
)
from cendat.engine import budget as B
from cendat.engine import driver as driver_module
from cendat.engine import execute as execute_module
from cendat.engine import ledger as ledger_module
from cendat.engine import load_result
from cendat.engine import store as S
from cendat.testing import Gate, ReferenceHarness, Stall, TableUniverse
from cendat.testing.builders import set_columns, square
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2023, World

from . import scope_drive as D
from .test_scope_walk_engine import FailingData, _engine, _sends
from .test_shared_discovery import tree

WAIT = 20.0
ONCE = RunSettings(retries=0)
GEOMETRY = RetrySelector(what="geometry")
OMITTED = "retry.rows_omitted"
L3 = ("state", "county", "tract")


def addrs(result):
    """The addresses of the rows of set 0, sorted, duplicates kept."""
    return sorted("".join(p) for p in D.result_places(result, L3))


def witnessed(result):
    return sorted({"".join(a) for w in result.coverage.witnesses for a in w.addresses})


def codes(result):
    return collections.Counter(n.code for n in result.notices)


def sent(engine, result):
    return collections.Counter(s.kind for s in _sends(engine, result.run_id) if s.kind != "metadata")


def leaves(result):
    return [pc for pc in result.coverage.partitions if pc.is_leaf]


class Lineage:
    """Saves and loads each result when ``roundtrip`` is set."""

    def __init__(self, tmp_path, roundtrip):
        self.tmp_path, self.roundtrip, self.k, self.opened = tmp_path, roundtrip, 0, []

    def __call__(self, result):
        if not self.roundtrip:
            return result
        self.k += 1
        path = self.tmp_path / f"r{self.k}"
        result.save(path)
        loaded = load_result(path)
        self.opened.append(loaded)
        return loaded

    def close(self):
        for r in self.opened:
            r.close()


# --------------------------------------------------------------------------
# A. A listing that answers at last does not retire the leaf it describes
# --------------------------------------------------------------------------


class HeldData(FailingData):
    """While ``gate`` is set every data request stalls on it."""

    gate = None

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        if kind == "data" and self.gate is not None:
            return Stall(self.gate)
        return super().next_outcome(kind, target, path, codes, chunk, request)


WORLDS = {
    # The first clause asks for every tract of state 1, the second for tract
    # 1 of each county: once the counties are listed, the wildcard leaf
    # expects tract 1 of each.
    "first": (("111", "112", "121"), [{"state": "1"}, {"state": "1", "tract": "1"}]),
    "variant": (("111", "121", "122"), [{"state": "1"}, {"state": "1", "tract": "2"}]),
}


def _listing_fails_first(world, *, drop=()):
    places, clauses = WORLDS[world]
    case = HeldData(tree(*places), clauses, wildcards=("county",))
    case.armed, case.faults = True, D.Faults(sequence=("fail",), drop=frozenset(drop))
    return case


def _parent(e, case):
    a = e.start(case.query, settings=ONCE).result(timeout=WAIT)
    (leaf,) = leaves(a)
    assert leaf.id == "p000001" and leaf.data == "answered" and leaf.partition.expect == ()
    assert [d.outcome for d in a.coverage.discoveries] == ["failed"] and not a.complete
    return a


def _expected(world):
    places, clauses = WORLDS[world]
    tract = clauses[1]["tract"]
    counties = sorted({p[1] for p in places})
    return tuple(("1", c, tract) for c in counties)


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
@pytest.mark.parametrize("world, ending", [("first", "cancelled"), ("first", "healthy"), ("variant", "cancelled")])
def test_a_listing_that_answers_at_last_keeps_the_leaf_it_describes(world, ending, roundtrip, tmp_path):
    rt = Lineage(tmp_path, roundtrip)
    case = _listing_fails_first(world)
    try:
        with _engine(case) as e:
            a = _parent(e, case)
            held = addrs(a)
            a = rt(a)
            case.armed = False
            if ending == "cancelled":
                case.gate = Gate()
            run = e.retry(a)
            if ending == "cancelled":
                assert case.gate.wait_entered(WAIT), "the retry's data request never reached the gate"
                run.cancel()
            b = run.result(timeout=WAIT)
            case.gate = None
            (leaf,) = leaves(b)
            assert leaf.id == "p000001" and leaf.partition.expect == _expected(world)
            assert sent(e, b) == {"lookup": 1, "data": 1}
            assert addrs(b) == held and witnessed(b) == []
            assert OMITTED not in codes(b)
            if ending == "cancelled":
                assert run.state == RunState.CANCELLED
                assert leaf.data == "unresolved" and leaf.reason == "cancelled" and not b.complete
            else:
                assert run.state == RunState.COMPLETED and b.complete
                assert leaf.data == "answered" and dict(codes(b)) == {}
            b = rt(b)
            c = e.retry(b).result(timeout=WAIT)
            assert c.complete and addrs(c) == held and len(set(addrs(c))) == len(held)
            assert [pc.id for pc in leaves(c)] == ["p000001"] and OMITTED not in codes(c)
    finally:
        rt.close()


@pytest.mark.parametrize("cancel", [False, True], ids=["healthy", "cancelled"])
def test_a_listing_that_was_short_and_is_whole_now_keeps_the_leaf_it_describes(cancel):
    # The first listing left county 3 out, and the reply contradicted it;
    # the new listing has every county, so the leaf expects one more place.
    case = HeldData(tree("111", "112", "121", "131"), WORLDS["first"][1], wildcards=("county",))
    case.armed, case.faults = True, D.Faults(sequence=(("3",),))
    with _engine(case) as e:
        a = e.start(case.query, settings=ONCE).result(timeout=WAIT)
        (leaf,) = leaves(a)
        assert leaf.data == "answered" and leaf.partition.expect == (("1", "1", "1"), ("1", "2", "1"))
        assert [d.outcome for d in a.coverage.discoveries] == ["conflict"]
        case.armed = False
        if cancel:
            case.gate = Gate()
        run = e.retry(a)
        if cancel:
            assert case.gate.wait_entered(WAIT), "the retry's data request never reached the gate"
            run.cancel()
        b = run.result(timeout=WAIT)
        case.gate = None
        (leaf,) = leaves(b)
        assert leaf.id == "p000001" and leaf.partition.expect == (("1", "1", "1"), ("1", "2", "1"), ("1", "3", "1"))
        assert addrs(b) == addrs(a) == ["111", "112", "121", "131"] and witnessed(b) == [] and OMITTED not in codes(b)
        assert (run.state, leaf.data, b.complete) == ((RunState.CANCELLED, "unresolved", False) if cancel else
                                                      (RunState.COMPLETED, "answered", True))
        c = e.retry(b).result(timeout=WAIT)
        assert c.complete and addrs(c) == addrs(a)


@pytest.mark.parametrize("ending", ["cancelled", "failed"])
def test_a_leaf_whose_earlier_checks_cannot_settle_its_new_places_is_asked_again_as_a_new_branch(ending):
    # The first listing left county 3 out, and the wildcard reply lacked
    # tract 1 of county 2 (checked alone, and found) and of county 3. The
    # new listing has county 3: the leaf now expects a place its earlier
    # work neither showed nor checked. Were it carried, a new request that
    # does not answer would leave it claiming that place: the earlier leaf
    # is not carried, the branch is asked for whole as a new partition, and
    # the notice says where the earlier rows are.
    case = HeldData(tree("111", "112", "121", "131", "211"),
                    [{"state": "1"}, {"state": "1", "tract": "1"}, {"state": "2", "county": "1"}], wildcards=("county",))
    case.armed, case.failing = True, {("2", "1")}
    case.faults = D.Faults(listings={("county", ("1",)): ("3",)}, drop=frozenset({("1", "2", "1"), ("1", "3", "1")}))
    with _engine(case) as e:
        a = e.start(case.query, settings=ONCE).result(timeout=WAIT)
        by = {pc.id: pc for pc in leaves(a)}
        assert by["p000001"].data == "answered" and by["p000001"].partition.expect == (("1", "1", "1"), ("1", "2", "1"))
        assert sent(e, a)["confirm"] == 1 and addrs(a) == ["111", "112", "121"]
        case.faults = D.Faults()
        if ending == "cancelled":
            case.failing, case.gate = set(), Gate()
        else:
            case.failing = {("1",)}
        run = e.retry(a, settings=ONCE)
        if ending == "cancelled":
            assert case.gate.wait_entered(WAIT), "the retry's data request never reached the gate"
            run.cancel()
        b = run.result(timeout=WAIT)
        case.gate = None
        assert run.state == (RunState.CANCELLED if ending == "cancelled" else RunState.INCOMPLETE)
        by = {pc.id: pc for pc in leaves(b)}
        assert by["p000003"].data == "unresolved" and "p000001" not in by
        assert by["p000003"].partition.expect == (("1", "1", "1"), ("1", "2", "1"), ("1", "3", "1"))
        assert witnessed(b) == ["111", "112", "121"]
        assert addrs(b) == ([] if ending == "cancelled" else ["211"])
        (notice,) = [n for n in b.notices if n.code == OMITTED]
        assert notice.message == (
            "The new listing changed the places expected in a branch of set 0 at state=1. The branch is partition "
            "p000003 in this result, asked for again whole in this retry. Partition p000001, which held rows of this "
            f"branch before, is not carried: parent result {a.run_id} still holds its 3 row(s) and 0 fragment(s).")
        case.armed = False
        c = e.retry(b).result(timeout=WAIT)
        assert c.complete and addrs(c) == ["111", "112", "121", "131", "211"]


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_failing_new_request_keeps_the_earlier_rows_unresolved_for_its_reason(roundtrip, tmp_path):
    rt = Lineage(tmp_path, roundtrip)
    case = _listing_fails_first("first")
    try:
        with _engine(case) as e:
            a = rt(_parent(e, case))
            held = addrs(a)
            case.faults, case.failing = D.Faults(), {("1",)}  # the wildcard request under state 1 fails
            run = e.retry(a, settings=ONCE)
            b = run.result(timeout=WAIT)
            assert run.state == RunState.INCOMPLETE and sent(e, b) == {"lookup": 1, "data": 1}
            (leaf,) = leaves(b)
            assert leaf.id == "p000001" and leaf.data == "unresolved" and leaf.reason not in (None, "cancelled")
            assert leaf.partition.expect == _expected("first")
            assert addrs(b) == held and witnessed(b) == [] and OMITTED not in codes(b)
            assert [f.kind for f in b.failures if f.stage == "data"] == [leaf.reason]
            case.armed = False
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert c.complete and addrs(c) == held
    finally:
        rt.close()


def _two_roots(*, wildcard_fails):
    """A wildcard leaf under state 1 (whose county listing fails at first)
    and an explicit leaf under state 2 whose data fails at first."""
    case = FailingData(tree("111", "112", "121", "211"), [{"state": "1"}, {"state": "1", "tract": "1"}, {"state": "2", "county": "1"}],
                       wildcards=("county",))
    case.armed, case.faults = True, D.Faults(sequence=("fail",))
    case.failing = {("2", "1")} | ({("1",)} if wildcard_fails else set())
    return case


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_retry_naming_the_leaf_asks_it_again_and_one_naming_another_leaf_does_not(roundtrip, tmp_path):
    rt = Lineage(tmp_path, roundtrip)
    try:
        # Named: the wildcard leaf, unresolved in the parent, is asked again
        # with the expected places the listing now gives.
        case = _two_roots(wildcard_fails=True)
        with _engine(case) as e:
            a = rt(e.start(case.query, settings=ONCE).result(timeout=WAIT))
            assert [(pc.id, pc.data) for pc in leaves(a)] == [("p000001", "unresolved"), ("p000002", "unresolved")]
            case.faults, case.failing = D.Faults(), set()
            b = e.retry(a, which=RetrySelector(partitions=("p000001",))).result(timeout=WAIT)
            by = {pc.id: pc for pc in leaves(b)}
            assert sorted(by) == ["p000001", "p000002"] and OMITTED not in codes(b)
            assert by["p000001"].data == "answered" and by["p000001"].partition.expect == (("1", "1", "1"), ("1", "2", "1"))
            assert by["p000002"].data == "unresolved"
            assert [s.path for s in _sends(e, b.run_id, "data")] == [(("state", "1"), ("county", ALL))]
            assert addrs(b) == ["111", "112", "121"]
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert c.complete and addrs(c) == ["111", "112", "121", "211"]
        # Not named: the wildcard leaf, answered in the parent, takes the new
        # expected places, keeps its rows and is not asked again.
        case = _two_roots(wildcard_fails=False)
        with _engine(case) as e:
            a = rt(e.start(case.query, settings=ONCE).result(timeout=WAIT))
            assert [(pc.id, pc.data) for pc in leaves(a)] == [("p000001", "answered"), ("p000002", "unresolved")]
            case.faults, case.failing = D.Faults(), set()
            b = e.retry(a, which=RetrySelector(partitions=("p000002",))).result(timeout=WAIT)
            by = {pc.id: pc for pc in leaves(b)}
            assert sorted(by) == ["p000001", "p000002"] and OMITTED not in codes(b)
            assert by["p000001"].data == "answered" and by["p000001"].partition.expect == (("1", "1", "1"), ("1", "2", "1"))
            assert [s.path[0] for s in _sends(e, b.run_id, "data")] == [("state", "2")]
            assert b.complete and addrs(b) == ["111", "112", "121", "211"]
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert c.complete and addrs(c) == addrs(b) and not _sends(e, c.run_id, "data")
    finally:
        rt.close()


class GeoTree(D.TreeCase):
    """A tree case whose query asks for boundaries; every place has one
    but those in ``missing``."""

    def __init__(self, t, clauses, *, missing=(), **kw):
        super().__init__(t, clauses, geoids=True, **kw)
        self.query = dataclasses.replace(self.query, options=Options(geoids=True, geometry=True))
        level = self.query.targets[0].level
        self.columns = (set_columns(level, self.measure_names, geoids=True, geometry=True),)
        table = {}
        for k, p in enumerate(sorted(t.places)):
            g = self._value(p, "GEO_ID")
            if p not in missing:
                table[g] = square(g, -10.0 - k, 30.0 + k)
        self.features = (table,)


def _geometry_parent(e, case):
    a = e.start(case.query, settings=ONCE).result(timeout=WAIT)
    (leaf,) = leaves(a)
    assert leaf.data == "answered" and leaf.geometry == "unresolved" and leaf.partition.expect == ()
    return a


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_boundary_only_retry_keeps_the_leaf_and_asks_no_data(roundtrip, tmp_path):
    rt = Lineage(tmp_path, roundtrip)
    case = GeoTree(tree("111", "112", "121"), WORLDS["first"][1], wildcards=("county",), missing=[("1", "2", "1")])
    case.armed, case.faults = True, D.Faults(sequence=("fail",))
    try:
        with _engine(case) as e:
            a = rt(_geometry_parent(e, case))
            case.armed = False
            b = e.retry(a, which=GEOMETRY).result(timeout=WAIT)
            (leaf,) = leaves(b)
            assert leaf.id == "p000001" and leaf.data == "answered" and leaf.partition.expect == _expected("first")
            assert set(sent(e, b)) == {"lookup", "geometry_page"} and OMITTED not in codes(b)
            assert addrs(b) == ["111", "112", "121"] and witnessed(b) == []
            assert b.data_complete and b.sets[0].geometry.n_features == 2
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert addrs(c) == ["111", "112", "121"] and c.data_complete and not _sends(e, c.run_id, "data")
    finally:
        rt.close()


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_boundary_only_retry_whose_listing_expects_a_place_the_rows_lack_says_so(roundtrip, tmp_path):
    # The first reply lost a place nobody expected yet; the listing now
    # expects it. A retry that asks no data cannot carry the leaf for it:
    # the branch is recorded anew, and the notice says what happened.
    rt = Lineage(tmp_path, roundtrip)
    case = GeoTree(tree("111", "112", "121"), WORLDS["first"][1], wildcards=("county",), missing=[("1", "1", "2")])
    case.armed, case.faults = True, D.Faults(sequence=("fail",), drop=frozenset({("1", "2", "1")}))
    try:
        with _engine(case) as e:
            a = rt(_geometry_parent(e, case))
            assert addrs(a) == ["111", "112"]
            case.armed = False
            b = e.retry(a, which=GEOMETRY).result(timeout=WAIT)
            assert not _sends(e, b.run_id, "data")
            (leaf,) = leaves(b)
            assert leaf.id == "p000002" and leaf.data == "unresolved" and leaf.reason == "not_attempted"
            (notice,) = [n for n in b.notices if n.code == OMITTED]
            assert notice.message == (
                "The new listing changed the places expected in a branch of set 0 at state=1. The branch is partition "
                "p000002 in this result, not asked for in this retry; a retry of all data asks for it. Partition p000001, "
                f"which held rows of this branch before, is not carried: parent result {a.run_id} still holds its 2 row(s) "
                "and 0 fragment(s).")
            assert witnessed(b) == ["111", "112"]
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert c.data_complete and addrs(c) == ["111", "112", "121"]
    finally:
        rt.close()


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_listing_that_adds_a_place_the_rows_lack_asks_the_leaf_again_and_the_place_arrives(roundtrip, tmp_path):
    rt = Lineage(tmp_path, roundtrip)
    case = _listing_fails_first("first", drop=[("1", "2", "1")])
    try:
        with _engine(case) as e:
            a = _parent(e, case)
            assert addrs(a) == ["111", "112"]
            a = rt(a)
            case.armed = False
            b = e.retry(a).result(timeout=WAIT)
            (leaf,) = leaves(b)
            assert leaf.id == "p000001" and leaf.data == "answered" and b.complete
            assert addrs(b) == ["111", "112", "121"] and OMITTED not in codes(b)
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert c.complete and addrs(c) == ["111", "112", "121"] and not _sends(e, c.run_id, "data")
    finally:
        rt.close()


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_listing_that_really_omits_a_branch_still_says_so_in_the_same_words(roundtrip, tmp_path):
    rt = Lineage(tmp_path, roundtrip)
    case = FailingData(tree("111", "121"), [{"state": "1"}])
    case.armed, case.failing = True, {("1", "2")}
    try:
        with _engine(case) as e:
            a = rt(e.start(case.query, settings=ONCE).result(timeout=WAIT))
            assert addrs(a) == ["111"]
            case.failing, case.faults = set(), D.Faults(sequence=(("1",),))  # the listing leaves county 1 out
            b = e.retry(a).result(timeout=WAIT)
            (notice,) = [n for n in b.notices if n.code == OMITTED]
            assert notice.message == (
                "The new listing omitted or changed a branch of set 0 at state=1, county=1. This result omits partition "
                f"p000001. Parent result {a.run_id} still holds its 1 row(s) and 0 fragment(s). Retry all data to check "
                "this branch again.")
            assert addrs(b) == ["121"]
            case.armed = False
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert c.complete and addrs(c) == ["111", "121"]
    finally:
        rt.close()


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_divided_root_whose_expected_places_changed_is_asked_again_whole_and_the_notice_says_so(roundtrip, tmp_path,
                                                                                                 monkeypatch):
    """No walk the test kit can drive produces a divided root whose expected
    places change (only roots with explicit codes divide, and those are made
    one per listed parent), so the earlier root is marked divided here.

    Its tree is not carried: the branch is a new partition, asked for
    whole, and the notice says so."""
    rt = Lineage(tmp_path, roundtrip)
    case = _listing_fails_first("first")
    real = ledger_module.carry_settled

    def divided(coverage):
        carried = real(coverage)
        (root,) = [p for p in carried.partitions if p.split_from is None]
        child = dataclasses.replace(root, id=f"{root.id}.1", split_from=root.id)
        return dataclasses.replace(carried, partitions=carried.partitions + (child,))

    try:
        with _engine(case) as e:
            parent = _parent(e, case)
            a = rt(parent)
            case.armed = False
            monkeypatch.setattr(ledger_module, "carry_settled", divided)
            b = e.retry(a).result(timeout=WAIT)
            monkeypatch.setattr(ledger_module, "carry_settled", real)
            (leaf,) = leaves(b)
            assert leaf.id == "p000002" and leaf.data == "answered" and b.complete
            assert addrs(b) == ["111", "112", "121"] and sent(e, b) == {"lookup": 1, "data": 1}
            (notice,) = [n for n in b.notices if n.code == OMITTED]
            assert notice.message == (
                "The new listing changed the places expected in a branch of set 0 at state=1. The branch is partition "
                "p000002 in this result, asked for again whole in this retry. Partition p000001, which held rows of this "
                f"branch before, is not carried: parent result {parent.run_id} still holds its 3 row(s) and 0 fragment(s).")
            c = e.retry(rt(b)).result(timeout=WAIT)
            assert c.complete and addrs(c) == ["111", "112", "121"] and not _sends(e, c.run_id, "data")
    finally:
        rt.close()


# --------------------------------------------------------------------------
# B. Earlier rows come back with their boundaries
# --------------------------------------------------------------------------


GEOGRAPHY = {"10": {"001": ("000100", "000200", "000300"), "003": ("000100",)}, "44": {"001": ("000100",)}}


@pytest.fixture
def harness():
    h = ReferenceHarness(world=World(geography=GEOGRAPHY, no_boundary=frozenset()))
    yield h
    h.close()


def _two_targets(h, states=("10",)):
    """Two targets of one product and level, boundaries asked for: the
    first measure's replies are the ones a fault withholds from; the second
    target's rows prove the withheld county exists."""
    q = h.query("geometry")
    t = q.targets[0]
    wide = dataclasses.replace(t, measures=Variables(names=tuple(h.world.variables(ACS5_2023)[:7])))
    q = dataclasses.replace(q, scope=tuple(Clause(where={"state": s}) for s in states), targets=(t, wide))
    h.add_case("probe", q)
    return q


def held(result, i=0):
    """Set ``i``'s rows by GEO_ID, and its boundaries' identifiers."""
    s = result.sets[i]
    names = [c.name for c in s.columns] if s.columns is not None else []
    rows = sorted(r[names.index("GEO_ID")] for r in s.page(0, s.n_rows).rows) if s.n_rows else []
    g = s.geometry
    return rows, sorted(f.geoid for f in g.features()) if g is not None else None


@pytest.mark.parametrize("withheld, mode, roundtrip", [("003", "cancel", False), ("003", "fail", False), ("001", "cancel", True)])
def test_earlier_rows_put_back_come_with_their_boundaries(harness, withheld, mode, roundtrip, tmp_path):
    h = harness
    q = _two_targets(h)
    fault = h.inject(Fault("data", "withhold", columns=("B01001_001E",), withhold=(withheld,)))
    a = h.engine.start(q, settings=ONCE).result(timeout=WAIT)
    fault.lift()
    rows, features = held(a)
    assert len(rows) == 1 and features == rows
    opened = []
    parent = a
    if roundtrip:
        a.save(tmp_path / "a")
        parent = load_result(tmp_path / "a")
        opened.append(parent)
    lifts = []
    gate = None
    if mode == "cancel":
        gate = h.barrier("submitted", "data")
        lifts.append(gate)
    else:
        lifts += [h.inject(Fault("data", "fail_final")), h.inject(Fault("geometry", "fail_final"))]
    try:
        run = h.engine.retry(parent, settings=ONCE)
        if gate is not None:
            assert gate.wait_entered(WAIT), "the retry's data request never reached the barrier"
            run.cancel()
        b = run.result(timeout=WAIT)
    finally:
        for x in lifts:
            x.lift()
    try:
        assert run.state == (RunState.CANCELLED if mode == "cancel" else RunState.INCOMPLETE)
        assert held(b) == (rows, features) and held(b, 1) == held(a, 1)
        (leaf, other) = [pc for pc in b.coverage.partitions if pc.is_leaf]
        assert leaf.data == "unresolved" and leaf.rows == 1 and leaf.geometry == a.coverage.partitions[0].geometry
        assert not [f for f in b.failures if f.kind == "incomplete_geometry"]
        b.save(tmp_path / "b")
        bz = load_result(tmp_path / "b")
        opened.append(bz)
        assert held(bz) == (rows, features)
        # A later retry of boundaries only asks for nothing it holds.
        g = h.engine.retry(bz, which=GEOMETRY, settings=ONCE).result(timeout=WAIT)
        opened.append(g)
        assert not [s for s in h.sends() if s.run == g.run_id and s.kind == "geometry"]
        c = h.engine.retry(bz, settings=ONCE).result(timeout=WAIT)
        opened.append(c)
        assert c.complete and held(c)[0] == held(c)[1] and len(held(c)[0]) == 2
    finally:
        for r in opened + [a, b]:
            r.close()


def test_a_boundary_this_retry_fetched_stands_over_the_parents(harness):
    h = harness
    q = _two_targets(h)
    fault = h.inject(Fault("data", "withhold", columns=("B01001_001E",), withhold=("003",)))
    a = h.engine.start(q, settings=ONCE).result(timeout=WAIT)
    fault.lift()
    failing = h.inject(Fault("data", "fail_final"))
    try:
        b = h.engine.retry(a, settings=ONCE).result(timeout=WAIT)
    finally:
        failing.lift()
    try:
        assert [s.kind for s in h.sends() if s.run == b.run_id] == ["data", "geometry"]
        rows, features = held(b)
        assert rows == held(a)[0] and features == sorted(set(features))
        mine = {f.geoid: f for f in b.sets[0].geometry.features()}
        theirs = {f.geoid: f for f in a.sets[0].geometry.features()}
        (g,) = rows
        assert mine[g] is not theirs[g] and mine[g] == theirs[g]  # one copy, the one fetched now
    finally:
        a.close()
        b.close()


def test_boundaries_put_back_are_charged_as_carried_ones_and_a_limit_they_pass_fails_the_retry(harness):
    # Set 0 holds county 10/001 and its boundary, owes 10/003, and lacks
    # state 44 (its data failed). The retry's request for state 10 fails,
    # state 44 arrives: the result holds the parent's 10/001 with its
    # boundary, put back, and the new rows. A limit on retained bytes one
    # byte below that ends the retry as a put-back piece that does not fit
    # ends it: FAILED, naming the limit, nothing published.
    h = harness
    q = _two_targets(h, states=("10", "44"))
    first = [h.inject(Fault("data", "fail_final", path=(("state", "44"),), columns=("B01001_001E",))),
             h.inject(Fault("data", "withhold", columns=("B01001_001E",), withhold=("003",)))]
    a = h.engine.start(q, settings=ONCE).result(timeout=WAIT)
    for f in first:
        f.lift()
    assert held(a) == (["0500000US10001"], ["0500000US10001"])

    def retry(budgets):
        faults = [h.inject(Fault("data", "fail_final", path=(("state", "10"),), columns=("B01001_001E",))),
                  h.inject(Fault("geometry", "fail_final", path=(("state", "10"),)))]
        try:
            run = h.engine.retry(a, settings=RunSettings(retries=0, budgets=budgets))
            assert run.wait(WAIT)
            return run
        finally:
            for f in faults:
                f.lift()

    try:
        run = retry(Budgets())
        b = run.result(timeout=WAIT)
        assert held(b) == (["0500000US10001", "0500000US44001"], ["0500000US10001", "0500000US44001"])
        size = b.retained_bytes
        b.close()
        run = retry(Budgets(retained_bytes=size - 1))
        assert run.state == RunState.FAILED
        with pytest.raises(CendatError) as info:
            run.result(timeout=WAIT)
        assert info.value.codes == ("plan.too_large",)
        assert [i.path for i in info.value.issues] == [("budgets", "retained_bytes")]
        run = retry(Budgets(retained_bytes=size))
        b = run.result(timeout=WAIT)
        assert run.state == RunState.INCOMPLETE and b.retained_bytes == size
        b.close()
        assert held(a) == (["0500000US10001"], ["0500000US10001"])
    finally:
        a.close()


class _Column:
    def __init__(self, index, role):
        self.index, self.role = index, role


class _Piece:
    def __init__(self, columns):
        self.columns = columns

    def cells(self, j):
        return self.columns[j]


class _Lease:
    def __init__(self, columns, features):
        self._columns, self._features = columns, features

    def columns(self, i):
        return self._columns[i]

    def features(self, i):
        return self._features[i]


def test_carried_boundaries_use_each_targets_own_identifier_column():
    # Target 0 keeps GEO_ID in its first column, target 1 in its third. Each
    # boundary map holds, besides its own rows' identifiers, the value the
    # other target's position would read from its pieces.
    lease = _Lease(
        columns=((_Column(0, "geoid"), _Column(1, "geography"), _Column(2, "measure")),
                 (_Column(0, "measure"), _Column(1, "geography"), _Column(2, "geoid"))),
        features=({"A0": "a0", "B0": "b0-as-0", "B2": "b2-as-0"}, {"B2": "b2", "A2": "a2-as-1", "A0": "a0-as-1"}),
    )
    segments = {"p1": [_Piece([["A0"], ["x"], ["A2"]])], "p2": [_Piece([["B0"], ["y"], ["B2"]])]}
    by_id = {"p1": types.SimpleNamespace(target=0), "p2": types.SimpleNamespace(target=1)}
    intents = (types.SimpleNamespace(geometry=True), types.SimpleNamespace(geometry=True))
    out = driver_module._Driver._carried_features(intents, lease, segments, by_id)
    assert out == {0: {"A0": "a0"}, 1: {"B2": "b2"}}


# --------------------------------------------------------------------------
# C. A retry that cannot assemble its result publishes nothing
# --------------------------------------------------------------------------


NOT_ASSEMBLED = ("An internal error stopped this retry before its result could be put together, so nothing was published. "
                 "The result it retried is unchanged: retry it again, or run its query again.")


def _snapshot(result):
    s = result.sets[0]
    return dict(run_id=result.run_id, coverage=result.coverage, failures=result.failures, notices=result.notices,
                resolution=result.resolution, complete=result.complete, rows=list(s.page(0, s.n_rows).rows) if s.n_rows else [],
                columns=s.columns, retained=result.retained_bytes)


@pytest.fixture
def accounts(monkeypatch):
    made = []
    real = B.Account.for_budgets.__func__

    def recording(cls, budgets):
        account = real(cls, budgets)
        made.append(account)
        return account

    monkeypatch.setattr(B.Account, "for_budgets", classmethod(recording))
    return made


@pytest.fixture
def built(monkeypatch):
    """Every result the engine builds."""
    out = []
    real = execute_module.StoredResult

    def capture(*args, **kw):
        result = real(*args, **kw)
        out.append(result)
        return result

    monkeypatch.setattr(execute_module, "StoredResult", capture)
    return out


def _broken_coverage(monkeypatch, failures):
    """While ``armed[0]``, the first ``failures`` buildings of a coverage
    fail (None: every one)."""
    real = ledger_module.build_coverage
    armed = [False, 0]

    def broken(*args, **kw):
        if armed[0] and (failures is None or armed[1] < failures):
            armed[1] += 1
            raise RuntimeError("ledger broken")
        return real(*args, **kw)

    monkeypatch.setattr(ledger_module, "build_coverage", broken)
    return armed


@pytest.mark.parametrize("roundtrip", [False, True], ids=["in_memory", "saved"])
def test_a_retry_that_cannot_assemble_its_result_fails_and_leaves_its_parent_as_it_was(roundtrip, tmp_path, monkeypatch,
                                                                                         accounts, built, caplog):
    rt = Lineage(tmp_path, roundtrip)
    case = FailingData(tree("111", "121"), [{"state": "1"}])
    case.armed, case.failing = True, {("1", "2")}
    armed = _broken_coverage(monkeypatch, 3)  # the normal, the as-text and the restored assembly
    try:
        with _engine(case) as e:
            a = rt(e.start(case.query, settings=ONCE).result(timeout=WAIT))
            before = _snapshot(a)
            case.armed = False
            armed[0] = True
            accounts.clear()
            built.clear()
            run = e.retry(a, settings=ONCE)
            assert run.wait(WAIT)
            armed[0] = False
            assert armed[1] == 3 and run.state == RunState.FAILED
            with pytest.raises(CendatError) as info:
                run.result(timeout=WAIT)
            assert info.value.codes == ("engine.internal",)
            (issue,) = info.value.issues
            assert issue.message == NOT_ASSEMBLED and "ledger broken" not in str(info.value)
            assert any("ledger broken" in r.getMessage() or "ledger broken" in (r.exc_text or "") or
                       (r.exc_info and "ledger broken" in str(r.exc_info[1])) for r in caplog.records)
            # Nothing of the failed run is left: no lease on the parent, no
            # reservation, no result it built.
            assert a._leases == 0
            assert all(x.outstanding() == {} for x in accounts), [x.outstanding() for x in accounts]
            assert all(r.closed and r.retained_bytes == 0 for r in built)
            assert _snapshot(a) == before
            c = e.retry(a, settings=ONCE).result(timeout=WAIT)
            assert c.complete and addrs(c) == ["111", "121"]
            assert _snapshot(a) == before
    finally:
        rt.close()


def test_a_first_run_that_cannot_assemble_its_result_still_publishes_the_placeholder(monkeypatch):
    case = FailingData(tree("111", "121"), [{"state": "1"}])
    armed = _broken_coverage(monkeypatch, 3)  # the normal, the as-text and the restored assembly
    armed[0] = True
    with _engine(case) as e:
        run = e.start(case.query, settings=ONCE)
        r = run.result(timeout=WAIT)
        assert run.state == RunState.INCOMPLETE and r.sets[0].n_rows == 0 and armed[1] == 3
        assert [(pc.id, pc.data, pc.reason) for pc in r.coverage.partitions] == [("p000001", "unresolved", "exception")]
        assert r.coverage.discoveries == () and r.coverage.witnesses == () and not r.resolution.finished


def test_a_listing_whose_column_changed_and_then_fails_ends_the_retry_with_its_parent_intact(tmp_path):
    from cendat.testing.metadata import case_facts

    case = FailingData(tree("111", "121"), [{"state": "1"}])
    case.armed, case.failing = True, {("1", "2")}
    assert case_facts(case).targets[0].listing_column("county") == "NAME"
    with _engine(case) as e:
        a = e.start(case.query, settings=ONCE).result(timeout=WAIT)
        a.save(tmp_path / "a")
    parent = load_result(tmp_path / "a")
    try:
        before = _snapshot(parent)
        case.universes = (TableUniverse(("B00001_001E", "GEO_ID", "state", "county", "tract"),
                                        [("1", "X", "1", "1", "1"), ("2", "Y", "1", "2", "1")]),)
        assert case_facts(case).targets[0].listing_column("county") == "GEO_ID"
        case.faults = D.Faults(sequence=("fail",))
        with _engine(case) as e:
            run = e.retry(parent, settings=ONCE)
            with pytest.raises(CendatError) as info:
                run.result(timeout=WAIT)
            assert run.state == RunState.FAILED and info.value.codes == ("engine.internal",)
            assert info.value.issues[0].message == NOT_ASSEMBLED
            assert _snapshot(parent) == before and parent._leases == 0
    finally:
        parent.close()


class _GeoFailing(GeoTree, FailingData):
    """A tree case asking for boundaries whose data requests under the
    parents in ``failing`` fail while armed."""


def test_a_leaf_kept_by_replaying_a_listing_that_fails_again_holds_its_boundaries_once(accounts, monkeypatch):
    # The wildcard leaf of state 1 holds three rows and their boundaries;
    # state 2's leaf failed. In the retry the county listing fails again: its
    # earlier answer is replayed to keep the leaf, which is carried before
    # execution and put back at assembly by its earlier work.
    case = _GeoFailing(tree("111", "112", "121", "211"),
                       [{"state": "1"}, {"state": "1", "tract": "1"}, {"state": "2", "county": "1"}], wildcards=("county",))
    case.armed, case.failing = True, {("2", "1")}
    put_back = []
    real = execute_module._Execution._reconcile

    def watching(self, records, segments, fragments, stack):
        out = real(self, records, segments, fragments, stack)
        put_back.append(out[3])
        return out

    monkeypatch.setattr(execute_module._Execution, "_reconcile", watching)
    with _engine(case) as e:
        a = e.start(case.query, settings=ONCE).result(timeout=WAIT)
        parent = {pc.id: pc for pc in leaves(a)}["p000001"]
        assert parent.data == "answered" and parent.geometry == "answered" and parent.rows == 3
        assert a.sets[0].geometry.n_features == 3
        case.failing, case.faults = set(), D.Faults(sequence=("fail",))
        accounts.clear()
        put_back.clear()
        b = e.retry(a, settings=ONCE).result(timeout=WAIT)
        assert [(d.outcome, d.backing is not None) for d in b.coverage.discoveries] == [("failed", True)]
        assert ("p000001",) in put_back
        leaf = {pc.id: pc for pc in leaves(b)}["p000001"]
        assert (leaf.data, leaf.geometry, leaf.rows, leaf.rows_without_geometry, leaf.missing_geoids) == (
            parent.data, parent.geometry, parent.rows, parent.rows_without_geometry, parent.missing_geoids)
        ids = [f.geoid for f in b.sets[0].geometry.features()]
        assert len(ids) == len(set(ids)) == 4 and addrs(b) == ["111", "112", "121", "211"]
        (account,) = [x for x in accounts if x.used("work")]
        # Charged once: what the result holds, nothing doubled.
        assert account.used(("features", 0)) == 4
        assert account.used("retained_bytes") == b.retained_bytes == S.retained_of(b)
        case.armed = False
        c = e.retry(b).result(timeout=WAIT)
        ids = [f.geoid for f in c.sets[0].geometry.features()]
        assert c.complete and addrs(c) == ["111", "112", "121", "211"] and len(ids) == len(set(ids)) == 4
