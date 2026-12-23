"""The engine on the walk of the geography: what a result owes, and what a
retry does, from the walk's leaves and listings.

* A target is accounted for by its leaves, its listings, or both: a walk
  whose listings all found nothing is complete with no rows; a target with
  no evidence at all is refused.
* A listing that data contradicts is ``conflict`` at once: nothing is
  listed again within the run, the contradiction is derived from the rows
  and the listing's answer, and a saved result whose mark disagrees with
  its rows is refused.
* A named place a wildcard leaf expects is checked by a request of its own
  for the same leaf, whatever its reply showed, an empty reply included.
* A retry walks every target with data owed afresh, carries only roots
  identical to fresh ones, and never builds a request from a row.
* A reply over the run's ceiling while resolving names
  ``budgets.reply_bytes``.

Every interleaving here is set up with gates and the virtual clock; no
test sleeps.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from cendat.contracts import (
    ALL,
    Budgets,
    Clause,
    Coverage,
    PlanLimitError,
    QueryFileError,
    RetrySelector,
    RunSettings,
    RunState,
    RunStateError,
)
from cendat.contracts.records import LevelRecord, ProductRecord
from cendat.engine import Credential, load_result
from cendat.engine import driver as driver_module
from cendat.engine import ledger as L
from cendat.testing import ACS5_2022, ACS5_2023, TEST_KEY, Case, Fatal, ReferenceEngine, Rows, Scenario, county_case, tract_case

from . import scope_drive as D
from . import scope_oracles as O
from .fixtures.archives.editing import Edit

L3 = ("state", "county", "tract")
WAIT = 20.0


def _sends(engine, run_id, kind=None):
    return [s for s in engine.sent if s.run_id == run_id and (kind is None or s.kind == kind)]


def _rows(result, i=0):
    s = result.sets[i]
    return list(s.page(0, s.n_rows).rows) if s.n_rows else []


# --------------------------------------------------------------------------
# A case of several targets, each over a tree of its own
# --------------------------------------------------------------------------


class Trees(Case):
    """Targets of one level over two products, each answered from a tree
    of its own (:class:`.scope_drive.TreeCase`), with one scope: target
    ``i``'s listings and replies are its tree's, and its faults its own."""

    def __init__(self, trees, clauses, *, wildcards=(), measures=1):
        self.parts = [D.TreeCase(tree, clauses, wildcards=wildcards, measures=measures) for tree in trees]
        products = (ACS5_2023, ACS5_2022)
        first = self.parts[0].query
        targets = tuple(dataclasses.replace(p.query.targets[0], product=products[i]) for i, p in enumerate(self.parts))
        query = dataclasses.replace(first, targets=targets)
        super().__init__(query, columns=tuple(p.columns[0] for p in self.parts), universes=tuple(p.universes[0] for p in self.parts),
                         levels=tuple(p.levels[0] for p in self.parts), name="trees")

    def arm(self, target, faults):
        part = self.parts[target]
        part.faults, part.armed = faults, True

    def disarm(self):
        for part in self.parts:
            part.armed = False

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        return self.parts[target].next_outcome(kind, 0, path, codes, chunk, request)


def _engine(*cases):
    return ReferenceEngine(Scenario(*cases), Credential(TEST_KEY))


# --------------------------------------------------------------------------
# a. A target accounted for by its listings alone
# --------------------------------------------------------------------------


EMPTY_TOP = O.Tree(L3, [])  # the listing of states finds none
EMPTY_BELOW = O.Tree(L3, [], extra=[("44",), ("45",)])  # states found, no county under either
SOME = O.Tree(L3, [("10", "001", "000100"), ("10", "003", "000100"), ("44", "001", "000200")])


@pytest.mark.parametrize("tree", [EMPTY_TOP, EMPTY_BELOW], ids=["top listing empty", "listings below all empty"])
def test_a_target_whose_listings_find_nothing_is_complete_with_no_rows_and_no_leaf(tree, tmp_path):
    case = D.TreeCase(tree, [{}])
    with _engine(case) as e:
        run = e.start(case.query, settings=RunSettings(retries=0))
        r = run.result(timeout=WAIT)
        assert run.state == RunState.COMPLETED and r.complete and r.data_complete
        assert r.coverage.partitions == () and r[0].n_rows == 0 and r[0].state == "empty" and r.failures == ()
        assert r.coverage.discoveries and not r.coverage.owed_discoveries()
        assert {d.outcome for d in r.coverage.discoveries} <= {"found", "empty"}
        assert any(d.outcome == "empty" for d in r.coverage.discoveries)
        assert not _sends(e, run.id, "data")
        r.save(tmp_path / "a")
        with load_result(tmp_path / "a") as loaded:
            assert loaded.complete and loaded.coverage == r.coverage and loaded[0].state == "empty"
            again = e.retry(loaded)
            assert again.result(timeout=WAIT).complete and not _sends(e, again.id)


def test_beside_a_failed_target_and_a_mixed_one_each_target_reads_its_own_state(tmp_path):
    # Target 0: no state; target 1: the listing of states fails.
    first = Trees([EMPTY_TOP, SOME], [{}])
    first.arm(1, D.Faults(listings={("state", ()): "fail"}))
    # Target 0: states, no counties; target 1: county 003 of 10 listed, the
    # counties of 44 failing.
    mixed = Trees([EMPTY_BELOW, SOME], [{}], measures=2)
    mixed.arm(1, D.Faults(listings={("county", ("44",)): "fail"}))
    with _engine(first, mixed) as e:
        for case, states, owed in ((first, ("empty", "unresolved"), ()), (mixed, ("empty", "partial"), ("44",))):
            run = e.start(case.query, settings=RunSettings(retries=0))
            r = run.result(timeout=WAIT)
            assert run.state == RunState.INCOMPLETE and not r.complete and not r.data_complete
            assert tuple(s.state for s in r.sets) == states
            (d,) = r.coverage.owed_discoveries()
            assert d.target == 1 and d.prefix == owed and d.outcome == "failed"
            # One failure, stage discovery, for target 1 alone, naming its lookup.
            assert [(f.stage, f.kind, f.target_index, f.work_id) for f in r.failures] == [("discovery", "lookup_failed", 1, d.work)]
            assert L.retry_needs(r.coverage).walk == (1,)
            folder = tmp_path / f"case{len(owed)}"
            r.save(folder)
            with load_result(folder) as loaded:
                assert loaded.coverage == r.coverage and loaded.failures == r.failures
                assert tuple(s.state for s in loaded.sets) == states
                case.disarm()
                retry = e.retry(loaded)
                done = retry.result(timeout=WAIT)
            # Only target 1 is listed again; target 0 is carried as recorded.
            assert done.complete and {s.target for s in _sends(e, retry.id, "lookup")} == {1}
            assert done[1].n_rows == 3
            again = e.retry(done)
            assert again.result(timeout=WAIT).complete and not _sends(e, again.id)


def test_a_target_with_no_evidence_at_all_is_refused(tmp_path):
    case = Trees([EMPTY_TOP, SOME], [{}])
    with _engine(case) as e:
        r = e.start(case.query).result(timeout=WAIT)
        cov = r.coverage
        without = tuple(d for d in cov.discoveries if d.target != 0)
        with pytest.raises(ValueError, match="target 0 has no root partition and no listing"):
            Coverage(intents=cov.intents, partitions=cov.partitions, work=cov.work, discoveries=without)
        r.save(tmp_path / "a")
        with Edit(tmp_path / "a") as edit:
            edit.ledger["discoveries"] = [x for x in edit.ledger["discoveries"] if x["target"] != 0]
        with pytest.raises(QueryFileError):
            load_result(tmp_path / "a")


# --------------------------------------------------------------------------
# b. A listing that data contradicts
# --------------------------------------------------------------------------


FORTY_FOUR = O.Tree(L3, [("44", c, t) for c in ("001", "003", "005") for t in ("000100", "000200")])


def _conflict_case(serves):
    if serves == "expectations":
        # 44/*/* with tract 000100 of each county named: the counties are
        # listed for the named places only.
        return D.TreeCase(FORTY_FOUR, [{"state": "44"}, {"state": "44", "tract": "000100"}], wildcards=("county",))
    # The counties of 44 are listed for the leaves; 005 is named as well.
    return D.TreeCase(FORTY_FOUR, [{"state": "44"}, {"state": "44", "county": "005", "tract": "000100"}])


@pytest.mark.parametrize("serves", ["expectations", "children"])
def test_a_listing_a_reply_contradicts_is_conflict_at_once_and_a_saved_mark_cannot_be_cleared(serves, tmp_path):
    case = _conflict_case(serves)
    case.faults, case.armed = D.Faults(listings={("county", ("44",)): ("005",)}), True
    with _engine(case) as e:
        run = e.start(case.query, settings=RunSettings(retries=0))
        r = run.result(timeout=WAIT)
        (d,) = r.coverage.discoveries
        assert (d.serves, d.outcome, d.found, d.reason, d.evidence) == (serves, "conflict", ("001", "003"), "listing_conflict",
                                                                      (("005", run.id, "rows"),))
        assert run.state == RunState.INCOMPLETE and not r.complete and not r.data_complete
        assert [(f.stage, f.kind) for f in r.failures] == [("discovery", "listing_conflict")]
        # Nothing is listed again within the run.
        assert len(_sends(e, run.id, "lookup")) == 1
        # The rows that showed it are held (the place is in the result).
        assert any(row[-2] == "005" for row in _rows(r))
        r.save(tmp_path / "a")
        with load_result(tmp_path / "a") as loaded:
            assert loaded.coverage.discoveries == r.coverage.discoveries
        # An archive edited to clear the mark while the row remains.
        with Edit(tmp_path / "a") as edit:
            (x,) = edit.ledger["discoveries"]
            x.pop("evidence")
            x.update(outcome="found", reason=None)
            edit.ledger["failures"] = [f for f in edit.ledger["failures"] if f["kind"] != "listing_conflict"]
            edit.manifest["complete"] = True
        with pytest.raises(QueryFileError) as info:
            load_result(tmp_path / "a")
        assert info.value.codes == ("file.damaged",)


def test_a_mark_with_neither_a_row_nor_evidence_is_refused():
    discovery = _conflict_case("expectations")
    with _engine(discovery) as e:
        r = e.start(discovery.query).result(timeout=WAIT)
        (d,) = r.coverage.discoveries
        assert d.outcome == "found"
        marked = dataclasses.replace(d, outcome="conflict", reason="listing_conflict")
        with_evidence = dataclasses.replace(marked, evidence=(("007", r.run_id, "rows"),))
        for claim in (marked, with_evidence):
            derived, _, _ = L.place_evidence(r.query, r.coverage.intents, (claim,),
                                             [p.partition for p in r.coverage.partitions], r.coverage.work, r.sets)
            assert derived == (d,)


# --------------------------------------------------------------------------
# c. A check of a wildcard leaf is more evidence for the same leaf
# --------------------------------------------------------------------------


class FailingChecks(D.TreeCase):
    """A tree case whose checks (confirmations) fail while armed."""

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        if kind == "confirm" and self.armed:
            self._log(D.Sent(self.phase, kind, request.for_[0], request.for_[1], tuple(request.in_), frozenset(), True))
            return Fatal()
        return super().next_outcome(kind, target, path, codes, chunk, request)


def test_an_empty_wildcard_reply_does_not_settle_a_named_place():
    case = D.TreeCase(O.Tree(L3, [("03", "01", "01")]), [{}, {"tract": "01"}], wildcards=("state", "county"))
    case.faults, case.armed = D.Faults(drop=frozenset({("03", "01", "01")})), True
    with _engine(case) as e:
        r = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
    wild = [s for s in case.trace if s.kind == "data" and s.codes is ALL]
    checks = [s for s in case.trace if s.kind == "confirm"]
    assert len(wild) == 1 and not wild[0].answered  # the wildcard reply came back empty
    assert [(s.codes, s.within) for s in checks] == [(("01",), (("state", ("03",)), ("county", ("01",))))]
    assert r.complete and D.result_places(r, L3) == [("03", "01", "01")]
    (pc,) = r.coverage.partitions
    assert pc.partition.codes is ALL and pc.data == "answered"


def test_a_failed_check_leaves_the_leaf_unresolved_with_its_rows_and_a_retry_fetches_it_whole(tmp_path):
    tree = O.Tree(L3, [("44", "001", "000100"), ("44", "001", "000200")])
    case = FailingChecks(tree, [{"state": "44"}, {"state": "44", "county": "001", "tract": "000100"}], wildcards=("county",))
    case.faults, case.armed = D.Faults(drop=frozenset({("44", "001", "000100")})), True
    with _engine(case) as e:
        first = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
        (pc,) = first.coverage.partitions
        assert (pc.data, pc.reason, pc.rows) == ("unresolved", "code_unconfirmed", 1)
        assert first[0].state == "partial" and D.result_places(first, L3) == [("44", "001", "000200")]
        assert [(f.stage, f.kind) for f in first.failures] == [("data", "code_unconfirmed")]
        first.save(tmp_path / "a")
        with load_result(tmp_path / "a") as loaded:
            assert D.result_places(loaded, L3) == [("44", "001", "000200")]
            case.armed = False
            retry = e.retry(loaded)
            second = retry.result(timeout=WAIT)
        # The leaf is asked for whole again: its earlier rows are not kept.
        data = _sends(e, retry.id, "data")
        assert [(s.codes, s.path) for s in data] == [(ALL, (("state", "44"), ("county", ALL)))]
        assert second.complete and sorted(D.result_places(second, L3)) == sorted(tree.places)


def test_a_partly_answered_batch_of_checks_asks_the_rest_one_by_one():
    tree = O.Tree(L3, [("44", "001", "000100"), ("44", "001", "000200")])
    case = D.TreeCase(tree, [{"state": "44"}, {"state": "44", "county": "001", "tract": ["000100", "000300"]}],
                      wildcards=("county",))
    case.faults, case.armed = D.Faults(drop=frozenset({("44", "001", "000100")})), True
    with _engine(case) as e:
        r = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
    checks = [(s.codes, bool(s.answered)) for s in case.trace if s.kind == "confirm"]
    assert checks == [(("000100", "000300"), True), (("000300",), False)]
    assert r.complete and sorted(D.result_places(r, L3)) == sorted(tree.places)
    assert ("44", "001", "000300") in case.answered_none(("first",))


def test_rows_of_two_producers_of_one_leaf_may_not_share_a_place_and_microdata_keeps_its_repeats():
    from cendat.contracts import Partition

    from .test_ledger import _seg, check_record, fitted, record

    p = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL, expect=(("10", "005"),))
    (primary,) = fitted([record("w000001", ["p000001"], "answered")], [p])
    check = check_record("w000002", ("005",), "answered")
    decision = L.decide_leaves([p], [primary, check])["p000001"]
    assert decision.producers == ("w000001", "w000002") and decision.data == "answered"
    records = {"w000001": primary, "w000002": check}
    reply = [_seg("p000001", "w000001", [("1", "g1", "10", "001")])]
    once = {"w000001": reply, "w000002": [_seg("p000001", "w000002", [("5", "g5", "10", "005")])]}
    twice = {"w000001": reply, "w000002": [_seg("p000001", "w000002", [("5", "g5", "10", "005"), ("6", "g5", "10", "005")])]}
    shared = {"w000001": [_seg("p000001", "w000001", [("1", "g1", "10", "001"), ("5", "g5", "10", "005")])],
              "w000002": [_seg("p000001", "w000002", [("5", "g5", "10", "005")])]}
    geo = [2, 3]
    assert L._leaf_rows_problem(p, decision, once, records, geo, 2, unique=True, complete=True) is None
    # Aggregate data: one row per place, whatever produced it.
    assert "twice" in L._leaf_rows_problem(p, decision, twice, records, geo, 2, unique=True, complete=True)
    # Microdata keeps its repeats within one producer.
    assert L._leaf_rows_problem(p, decision, twice, records, geo, 2, unique=False, complete=True) is None
    # Never a place two producers both hold.
    for unique in (True, False):
        assert "already showed" in L._leaf_rows_problem(p, decision, shared, records, geo, 2, unique=unique, complete=True)


# --------------------------------------------------------------------------
# d. Retry
# --------------------------------------------------------------------------


def test_a_retry_after_one_failed_batch_of_many_sends_one_batch_and_a_second_retry_sends_nothing():
    from cendat.contracts import PlanPolicy

    codes = [f"{i:03d}" for i in range(1, 240, 2)]
    case = county_case({"10": codes}, codes={"10": codes})
    tight = RunSettings(plan=PlanPolicy(url_budget=256), retries=0)
    with _engine(case) as e:
        plan = e.plan(case.query, settings=tight)
        leaves = L.leaves(plan.partitions)
        assert len(leaves) >= 3
        case.on("data", Fatal(), codes=leaves[1].codes)
        first = e.start(plan).result(timeout=WAIT)
        assert not first.complete
        retry = e.retry(first, settings=tight)
        second = retry.result(timeout=WAIT)
        assert second.complete and len(_sends(e, retry.id)) == 1
        assert [s.codes for s in _sends(e, retry.id)] == [leaves[1].codes]
        again = e.retry(second, settings=tight)
        assert again.result(timeout=WAIT).complete and _sends(e, again.id) == []


def test_a_retry_of_boundaries_only_lists_again_and_sends_no_data():
    case = county_case({"10": ["001", "003"], "44": ["001"]}, geometry=True, without_features=("0500000US44001",))
    case.levels = ((),)  # the states are listed
    case.query = dataclasses.replace(case.query, scope=(Clause(where=()),))
    with _engine(case) as e:
        first = e.start(case.query).result(timeout=WAIT)
        assert first.data_complete and not first.complete
        retry = e.retry(first, which=RetrySelector(what="geometry"))
        second = retry.result(timeout=WAIT)
        kinds = {s.kind for s in _sends(e, retry.id)}
        assert kinds == {"lookup", "geometry_page"}
        (d,) = second.coverage.discoveries
        (earlier,) = first.coverage.discoveries
        assert d.work != earlier.work and dataclasses.replace(d, work=earlier.work) == earlier


class FailingData(D.TreeCase):
    """A tree case whose data requests under the parents in ``failing``
    fail while armed."""

    failing: set = set()

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        if kind == "data" and self.armed and request is not None:
            given = dict(request.in_)
            parents = tuple(given[n][0] for n in self.tree.levels[:-1] if n in given and given[n] is not ALL)
            if parents in self.failing:
                return Fatal()
        return super().next_outcome(kind, target, path, codes, chunk, request)


def test_a_retry_naming_partitions_fetches_only_those_and_records_a_newly_listed_place_unattempted():
    tree = O.Tree(L3, [("44", "001", "000100"), ("45", "001", "000100"), ("45", "003", "000100")])
    case = FailingData(tree, [{"state": ["44", "45"]}])
    case.failing = {("44", "001")}
    case.faults, case.armed = D.Faults(listings={("county", ("45",)): "fail"}), True
    with _engine(case) as e:
        first = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
        (leaf,) = first.coverage.partitions
        assert leaf.partition.path == (("state", "44"), ("county", "001")) and leaf.data == "unresolved"
        assert [d.prefix for d in first.coverage.owed_discoveries()] == [("45",)]
        case.armed = False
        retry = e.retry(first, which=RetrySelector(partitions=(leaf.id,)))
        second = retry.result(timeout=WAIT)
        # The walk is made again (both listings), but only the named leaf is fetched.
        assert {s.kind for s in _sends(e, retry.id)} == {"lookup", "data"}
        assert [s.path for s in _sends(e, retry.id, "data")] == [(("state", "44"), ("county", "001"))]
        by = {pc.partition.path: pc for pc in second.coverage.partitions}
        assert by[(("state", "44"), ("county", "001"))].data == "answered"
        new = [pc for path, pc in by.items() if path[0] == ("state", "45")]
        assert len(new) == 2 and all(pc.data == "unresolved" and pc.reason == "not_attempted" for pc in new)
        assert not second.complete and second.retry_eligibility().answer == "yes"
        third = e.retry(second).result(timeout=WAIT)
        assert third.complete and sorted(D.result_places(third, L3)) == sorted(tree.places)


def test_a_root_the_fresh_walk_does_not_make_is_not_carried_and_its_listing_is_conflict_with_evidence(tmp_path):
    """The earlier result holds the rows of county 003; the retry's listing
    leaves 003 out. The new result holds none of 003's rows, says the
    listing is contradicted by the earlier run's rows, and keeps that
    evidence through a save and a load without the earlier result; a
    further retry lists afresh and builds nothing from the evidence."""
    tree = O.Tree(L3, [("44", "001", "000100"), ("44", "003", "000100")])
    case = FailingData(tree, [{"state": "44"}])
    case.failing = {("44", "001")}
    case.armed = True
    folder = tmp_path / "retry"
    with _engine(case) as e:
        first = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
        assert [pc.data for pc in first.coverage.partitions] == ["unresolved", "answered"]
        case.failing = set()
        case.faults = D.Faults(listings={("county", ("44",)): ("003",)})
        retry = e.retry(first)
        second = retry.result(timeout=WAIT)
        (d,) = second.coverage.discoveries
        assert (d.outcome, d.found, d.evidence) == ("conflict", ("001",), (("003", first.run_id, "rows"),))
        assert [f.kind for f in second.failures] == ["listing_conflict"] and "003" in second.failures[0].reason
        assert not second.complete and D.result_places(second, L3) == [("44", "001", "000100")]
        second.save(folder)
        second.close()
        first.close()
        del first, second
    with load_result(folder) as loaded:
        (d,) = loaded.coverage.discoveries
        assert d.outcome == "conflict" and d.evidence and not loaded.complete
        assert all(row[-2] != "003" for row in _rows(loaded))
        # A further retry, the listing still leaving 003 out: a fresh
        # listing is sent, and no request names 003.
        with _engine(case) as e:
            retry = e.retry(loaded)
            third = retry.result(timeout=WAIT)
            sent = _sends(e, retry.id)
            assert [s.kind for s in sent if s.kind == "lookup"] == ["lookup"]
            assert all(("county", "003") not in s.path and (s.codes in (None, ALL) or "003" not in s.codes) for s in sent)
            assert not third.complete and third.coverage.discoveries[0].outcome == "conflict"
            third.close()


def test_an_archive_with_an_invented_listing_gains_nothing_from_a_retry(tmp_path):
    case = tract_case("44", {"001": 2})
    with _engine(case) as e:
        r = e.start(case.query).result(timeout=WAIT)
        r.save(tmp_path / "a")
        r.close()
    # The listing alone says county 999 exists: no leaf of the ledger asks
    # for it, so the replay of the walk does not make this ledger.
    with Edit(tmp_path / "a") as edit:
        (x,) = edit.ledger["discoveries"]
        x["found"] = ["001", "999"]
    with pytest.raises(QueryFileError) as info:
        load_result(tmp_path / "a")
    assert info.value.codes == ("file.damaged",)


def test_a_forged_archive_with_a_listing_and_rows_for_a_place_that_does_not_exist_gains_nothing(tmp_path):
    """The forgery is complete: an archive whose listing of 44's counties
    holds county 999, a leaf for 44/999 and its rows, every count, digest,
    ledger record and row consistent with every other (made the way the
    most careful forger would: by the engine itself, against a world in
    which 999 exists, with county 001 failing so that the result is
    incomplete and worth retrying). It loads: no check of a saved result
    can tell. Retried against the real world, it gains nothing: the target
    is listed afresh, no request carries 999, the root for 44/999 is not
    carried, the new result holds only the rows the fresh walk asked for,
    and the listing is marked contradicted, its evidence naming the forged
    run, which remains evidence on every further short listing."""
    forged_world = O.Tree(L3, [("44", "001", "000100"), ("44", "999", "000100")])
    real_world = O.Tree(L3, [("44", "001", "000100")])
    forger = FailingData(forged_world, [{"state": "44"}])
    forger.failing, forger.armed = {("44", "001")}, True
    with _engine(forger) as e:
        forged = e.start(forger.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
        (listing,) = forged.coverage.discoveries
        assert listing.found == ("001", "999") and ("44", "999", "000100") in D.result_places(forged, L3)
        forged.save(tmp_path / "forged")
        forged_run = forged.run_id
        forged.close()
    real = D.TreeCase(real_world, [{"state": "44"}])
    with load_result(tmp_path / "forged") as loaded, _engine(real) as e:
        assert ("44", "999", "000100") in D.result_places(loaded, L3)
        retry = e.retry(loaded)
        after = retry.result(timeout=WAIT)
        sent = _sends(e, retry.id)
        assert {s.kind for s in sent} == {"lookup", "data"}
        assert all(("county", "999") not in s.path and (s.codes in (None, ALL) or "999" not in s.codes) for s in sent)
        assert [pc.partition.path for pc in after.coverage.partitions] == [(("state", "44"), ("county", "001"))]
        assert D.result_places(after, L3) == [("44", "001", "000100")]
        (d,) = after.coverage.discoveries
        assert (d.outcome, d.found, d.evidence) == ("conflict", ("001",), (("999", forged_run, "rows"),))
        again = e.retry(after)
        last = again.result(timeout=WAIT)
        assert [s.kind for s in _sends(e, again.id)] == ["lookup"] and not last.complete
        assert last.coverage.discoveries[0].evidence == (("999", forged_run, "rows"),)
        assert D.result_places(last, L3) == [("44", "001", "000100")]


@pytest.mark.parametrize("fact", ["wildcards", "product kind", "columns", "boundaries", "resolver", "hierarchy"])
def test_a_retry_whose_facts_changed_is_incompatible_before_any_lookup(fact, monkeypatch):
    case = tract_case("44", {"001": 2, "003": 1})
    case.on("lookup", *[Fatal()] * 2)
    scenario = Scenario(case)
    with ReferenceEngine(scenario, Credential(TEST_KEY)) as e:
        first = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
        assert not first.complete
        if fact == "wildcards":
            case.levels = (("county",),)
            words = "may leave a wildcard"
        elif fact == "product kind":
            scenario.products = (ProductRecord.make(ref=ACS5_2023, title="Changed", kind="microdata"),)
            words = "kind of product"
        elif fact == "columns":
            cols = list(case.columns[0])
            cols[0] = dataclasses.replace(cols[0], declared_type="float")
            case.columns = (tuple(cols),)
            words = "columns of set 0"
        elif fact == "boundaries":
            case.capabilities = (None,)
            words = "boundaries are available"
        elif fact == "resolver":
            monkeypatch.setattr(driver_module, "RESOLVER_VERSION", 2)
            words = "resolver version"
        else:
            level = case.query.targets[0].level
            monkeypatch.setattr(case, "level_record", lambda t: LevelRecord(
                product=ACS5_2023, level=dataclasses.replace(level, requires=("state",)), wildcard=()))
            words = "hierarchy"
        retry = e.retry(first)
        with pytest.raises(RunStateError) as info:
            retry.result(timeout=WAIT)
        assert info.value.codes == ("retry.incompatible",) and words in str(info.value)
        assert retry.state == RunState.FAILED and not _sends(e, retry.id)
        first.close()


def test_a_retry_records_the_resolver_version_and_ignores_the_catalog_generation():
    case = tract_case("44", {"001": 2})
    case.on("lookup", Fatal())
    with _engine(case) as e:
        first = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
        assert first.resolution.resolver == driver_module.RESOLVER_VERSION
        second = e.retry(first).result(timeout=WAIT)
        assert second.complete and second.resolution.resolver == driver_module.RESOLVER_VERSION


# --------------------------------------------------------------------------
# e. A reply over the ceiling while resolving
# --------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["metadata", "lookup"])
def test_a_reply_over_the_ceiling_while_resolving_names_budgets_reply_bytes(kind):
    case = county_case({"10": ["001"]}) if kind == "metadata" else tract_case("44", {"001": 2, "003": 3})
    case.on(kind, Fatal("reply_too_large"))
    with _engine(case) as e:
        run = e.start(case.query, settings=RunSettings(retries=2))
        with pytest.raises(PlanLimitError) as info:
            run.result(timeout=WAIT)
        assert run.state == RunState.FAILED
        assert [i.path for i in info.value.issues] == [("budgets", "reply_bytes")]
        # Never sent again: the ceiling is not a failure trying again cures.
        assert len(_sends(e, run.id, kind)) == (1 if kind == "lookup" else 0)


def test_a_listing_larger_than_a_small_ceiling_names_budgets_reply_bytes():
    case = tract_case("44", {"001": 2, "003": 3})
    with _engine(case) as e:
        run = e.start(case.query, settings=RunSettings(retries=2, budgets=Budgets(reply_bytes=1)))
        with pytest.raises(PlanLimitError) as info:
            run.result(timeout=WAIT)
        assert [i.path for i in info.value.issues] == [("budgets", "reply_bytes")]
        assert len(_sends(e, run.id, "lookup")) == 1


def test_the_walks_own_refusal_names_budgets_partitions():
    case = D.TreeCase(O.Tree(L3, [("44", "001", "000100")]), [{"tract": [f"{i:06d}" for i in range(1, 30)]}])
    with _engine(case) as e:
        run = e.start(case.query, settings=RunSettings(budgets=Budgets(partitions=5)))
        with pytest.raises(PlanLimitError) as info:
            run.result(timeout=WAIT)
        assert [i.path for i in info.value.issues] == [("budgets", "partitions")]


def test_a_coverage_of_intents_and_listings_reads_back(tmp_path):
    # The listing record of the ledger is a kind of its own, counted in the
    # manifest, and read back.
    case = Trees([EMPTY_BELOW, SOME], [{}])
    with _engine(case) as e:
        r = e.start(case.query).result(timeout=WAIT)
        r.save(tmp_path / "a")
    manifest = json.loads((tmp_path / "a" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == 5 and manifest["ledger"]["discoveries"] == len(r.coverage.discoveries) > 0
    lines = (tmp_path / "a" / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert sum(1 for x in lines if x.startswith('{"discovery":')) == len(r.coverage.discoveries)
    with load_result(tmp_path / "a") as loaded:
        assert loaded.coverage.discoveries == r.coverage.discoveries


def test_a_reply_whose_checks_do_not_fit_keeps_its_rows_and_a_retry_with_room_completes(tmp_path):
    tree = O.Tree(L3, [("44", "001", "000100"), ("44", "001", "000200")])
    case = D.TreeCase(tree, [{"state": "44"}, {"state": "44", "county": "001", "tract": "000100"}], wildcards=("county",))
    case.faults, case.armed = D.Faults(drop=frozenset({("44", "001", "000100")})), True
    with _engine(case) as e:
        plan = e.plan(case.query)
        tight = RunSettings(retries=0, budgets=Budgets(work=len(plan.work)))
        run = e.start(case.query, settings=tight)
        first = run.result(timeout=WAIT)
        (pc,) = first.coverage.partitions
        # Unresolved for the limit, the reply's rows kept and readable.
        assert run.state == RunState.INCOMPLETE and (pc.data, pc.reason, pc.rows) == ("unresolved", "limit_exceeded", 1)
        assert D.result_places(first, L3) == [("44", "001", "000200")] and first[0].state == "partial"
        (check,) = [w for w in first.coverage.work if w.work.kind == "confirm"]
        assert check.state == "limit_exceeded" and check.attempts == () and check.failure.limit == "work"
        assert not [s for s in _sends(e, run.id) if s.kind == "confirm"]
        assert [n.path for n in first.notices if n.code == "plan.too_large"] == [("budgets", "work")]
        assert [(f.kind, f.limit) for f in first.failures] == [("limit_exceeded", "work")]
        first.save(tmp_path / "a")
        with load_result(tmp_path / "a") as loaded:
            assert D.result_places(loaded, L3) == [("44", "001", "000200")]
            case.armed = False
            second = e.retry(loaded).result(timeout=WAIT)
        assert second.complete and sorted(D.result_places(second, L3)) == sorted(tree.places)


# --------------------------------------------------------------------------
# A named state with nothing under it, which the state listing leaves out
# --------------------------------------------------------------------------

NAMED_02 = [{"state": "02"}, {"county": "09", "tract": "09"}]
COMBINATIONS = [(cover, wildcards) for cover in (False, True) for wildcards in ((), ("state", "county"))]
IDS = [f"{'and everything' if c else 'two clauses'}-{'wildcards' if w else 'listed'}" for c, w in COMBINATIONS]


@pytest.mark.parametrize("cover, wildcards", COMBINATIONS, ids=IDS)
def test_a_named_place_under_a_state_the_listing_left_out_is_asked_for_and_answered_none(cover, wildcards):
    """State 02 exists with nothing under it; the state listing leaves it
    out. The wildcard reply is empty, (02, 09, 09) is asked for by itself
    and answered "none": the result is complete and right, a retry sends
    nothing, and a fresh healthy run agrees."""
    tree = O.Tree(L3, [], extra=[("02",)])
    case = D.TreeCase(tree, NAMED_02 + ([{}] if cover else []), wildcards=wildcards)
    out = D.run_case(case, D.Faults(listings={("state", ()): ("02",)}))
    problems, summary = D.convergence(out)
    assert not problems, (summary, problems)
    first = [s for s in case.trace if s.phase == "first"]
    wild = [s for s in first if s.kind == "data"]
    checks = [s for s in first if s.kind == "confirm"]
    assert wild and all(not s.answered for s in wild)
    assert [(s.codes, s.within[-2:]) for s in checks] == [(("09",), (("state", ("02",)), ("county", ("09",))))]
    assert ("02", "09", "09") in case.answered_none(("first",))
    assert out.first.complete and D.result_places(out.first, L3) == []
    assert out.retry_sends[0] == 0 and out.fresh.complete


@pytest.mark.parametrize("cover, wildcards", COMBINATIONS, ids=IDS)
def test_the_named_place_existing_under_a_state_the_listing_left_out_contradicts_the_listing(cover, wildcards):
    """The twin: (02, 09, 09) exists, and the state listing still leaves 02
    out. Rows under 02 arrive, so the listing is contradicted: incomplete,
    ``listing_conflict``, the row held; a retry with a truthful listing
    completes with it."""
    tree = O.Tree(L3, [("02", "09", "09")])
    case = D.TreeCase(tree, NAMED_02 + ([{}] if cover else []), wildcards=wildcards)
    out = D.run_case(case, D.Faults(listings={("state", ()): ("02",)}), retries=1)
    first = out.first
    assert not first.complete and D.result_places(first, L3) == [("02", "09", "09")]
    (d,) = [d for d in first.coverage.discoveries if d.listed == "state"]
    assert (d.outcome, d.found, d.reason) == ("conflict", (), "listing_conflict")
    assert [f.kind for f in first.failures] == ["listing_conflict"]
    (retry,) = out.retries
    assert retry.complete and D.result_places(retry, L3) == [("02", "09", "09")]
    problems, summary = D.convergence(out)
    assert not problems, (summary, problems)


# --------------------------------------------------------------------------
# The allowance for checks
# --------------------------------------------------------------------------

TWELVE = tuple(f"{k:06d}" for k in range(101, 113))


class PartialBatch(D.TreeCase):
    """A tree case whose checks of more than one code are answered with
    rows for the first three codes asked only (the rest left out)."""

    def next_outcome(self, kind, target, path=(), codes=None, chunk=None, request=None):
        if kind == "confirm" and request is not None and request.for_[1] is not ALL and len(request.for_[1]) > 1:
            asked = request.for_[1][:3]
            given = dict(request.in_)
            parents = tuple(given[n][0] for n in self.tree.levels[:-1])
            self._log(D.Sent(self.phase, kind, request.for_[0], request.for_[1], tuple(request.in_),
                             frozenset(parents + (c,) for c in asked), False))
            header = tuple(request.get) + tuple(n for n, _ in request.in_) + (request.for_[0],)
            rows = tuple(tuple(self._value(parents + (c,), n) for n in request.get) + parents + (c,) for c in asked)
            return Rows(header, rows)
        return super().next_outcome(kind, target, path, codes, chunk, request)


def test_a_partly_answered_batch_of_twelve_checks_asks_the_rest_singly_within_the_allowance():
    """Twelve tracts named under county 44/009, which the listing of 44's
    counties (made for the first of them, named in every county) does not
    find: each is an expectation of the one leaf for all of 44. The reply
    for all of 44 cannot show them; one batch of twelve checks is answered
    for three, and the nine left out are each asked for alone, within the
    plan's allowance; nothing ends limit_exceeded. The walk counted the
    twelve places once each, before any expansion: a budget one short of
    its count refuses the query before anything is sent."""
    from cendat.engine import planner as P

    tree = O.Tree(L3, [("44", "001", "000100"), ("44", "003", "000200")])
    clauses = [{"state": "44"}, {"state": "44", "county": "009", "tract": list(TWELVE)}, {"state": "44", "tract": TWELVE[0]}]
    case = PartialBatch(tree, clauses, wildcards=("county",))
    with _engine(case) as e:
        plan = e.plan(case.query)
        (leaf,) = plan.partitions
        expected = tuple(("44", "009", t) for t in TWELVE)
        assert set(expected) <= set(leaf.expect) and len(leaf.expect) == 12 + 2  # and the first under 001 and 003
        (primary,) = [w for w in plan.work if w.kind == "data"]
        assert P.allowance(primary, "confirm") >= 1 + 12  # one batch and up to twelve single requests
        # The walk's count: the leaf, the listing of counties, each named place once.
        count = 1 + 1 + len(leaf.expect)
        refused = e.start(case.query, settings=RunSettings(budgets=Budgets(partitions=count - 1)))
        with pytest.raises(PlanLimitError) as info:
            refused.result(timeout=WAIT)
        assert [i.path for i in info.value.issues] == [("budgets", "partitions")] and not _sends(e, refused.id, "data")
        run = e.start(case.query, settings=RunSettings(retries=0, budgets=Budgets(partitions=count)))
        r = run.result(timeout=WAIT)
    checks = [s for s in case.trace if s.kind == "confirm"]
    by_parent = {}
    for s in checks:
        by_parent.setdefault(tuple(c[0] for _, c in s.within), []).append(s.codes)
    assert by_parent[("44", "009")] == [TWELVE] + [(t,) for t in TWELVE[3:]]
    assert not [w for w in r.coverage.work if w.state == "limit_exceeded"]
    assert sorted(p for p in D.result_places(r, L3) if p[1] == "009") == [("44", "009", t) for t in TWELVE[:3]]
    # Every check settled the leaf; the rows the batch showed under 009,
    # which the listing of counties left out, contradict that listing.
    (pc,) = r.coverage.partitions
    assert pc.data == "answered" and run.state == RunState.INCOMPLETE
    assert [(d.prefix, d.outcome) for d in r.coverage.owed_discoveries()] == [(("44",), "conflict")]
    assert [f.kind for f in r.failures] == ["listing_conflict"]
