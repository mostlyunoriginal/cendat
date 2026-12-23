"""Admission and accounting at the boundary between walks and runs."""

import dataclasses

import pytest

from cendat.contracts import Budgets, PlanLimitError, PlanPolicy, RetrySelector, RunSettings, RunStateError, Variables
from cendat.contracts import scope_walk as S
from cendat.engine import load_result
from cendat.testing import ACS5_2023, Gate, Stall, TableUniverse
from cendat.testing.metadata import case_facts
from cendat.testing.world import World
from cendat.testing.world_harness import WorldHarness

from . import scope_drive as D
from . import scope_oracles as O
from .test_scope_walk_engine import WAIT, FailingData, _engine, _sends
from .test_shared_discovery import GEOMETRY, ONCE, geometry_case, places, same_product, tree


@pytest.mark.parametrize("which", [GEOMETRY, RetrySelector(what="data"), RetrySelector(partitions=("p000001",))])
def test_unfinished_resolution_requires_unrestricted_retry(which, tmp_path):
    case = geometry_case()
    gate = Gate()
    case.on("lookup", Stall(gate))
    with _engine(case) as engine:
        run = engine.start(case.query)
        assert gate.wait_entered(5)
        run.cancel()
        with run.result(timeout=WAIT) as first:
            first.save(tmp_path / "early")
        mark = len(engine.sent)
        with load_result(tmp_path / "early") as loaded:
            with pytest.raises(RunStateError, match="retry everything"):
                engine.retry(loaded, which=which).result(timeout=WAIT)
            assert len(engine.sent) == mark
            assert engine.retry(loaded).result(timeout=WAIT).data_complete


def test_complete_after_refresh_needs_no_metadata(tmp_path):
    h = WorldHarness()
    try:
        with h.engine.start(h.query("counties")).result(timeout=WAIT) as first:
            first.save(tmp_path / "complete")
        h.engine.catalog.refresh()
        mark = len(h.sends())
        with load_result(tmp_path / "complete") as parent:
            with h.engine.retry(parent).result(timeout=WAIT) as result:
                assert result.complete and result[0].n_rows == parent[0].n_rows
                assert len(h.sends()) == mark
    finally:
        h.close()


@pytest.mark.parametrize("n", [5, 10, 20, 40])
def test_count_skips_covered_subtrees_without_expectations(n, monkeypatch):
    names = D.LEVEL_NAMES[:5]
    clauses = [{}] + [{k: str(i)} for k in names[:-1] for i in range(n)]
    case = D.TreeCase(O.Tree(names, []), clauses, wildcards=names[:-1])
    cost = S._Walk.explicit_cost
    steps = 0

    def counted(*args, **kw):
        nonlocal steps
        steps += 1
        assert steps <= len(clauses) * len(names)
        return cost(*args, **kw)

    monkeypatch.setattr(S._Walk, "explicit_cost", counted)
    walk = S.walk(case_facts(case).targets[0].level, list(enumerate(case.query.scope)), lambda *_: (), budget=1)
    assert len(walk.leaves) == steps == 1 and not walk.expectations() and not walk.discoveries


@pytest.mark.parametrize("clauses", [
    [{"state": "1"}, {"state": "1", "county": ["1", "2"]}],
    [{}, {"state": list("1234")}],
])
def test_count_includes_required_listings_below_named_parents(clauses):
    case = D.TreeCase(tree("111"), clauses)
    with _engine(case) as engine, pytest.raises(PlanLimitError):
        engine.plan(case.query, settings=RunSettings(budgets=Budgets(partitions=2)))
    assert not case.trace


@pytest.mark.parametrize("budget", [dict(partitions=9), dict(partitions=1), dict(rows=1), dict(retained_bytes=1)])
def test_retry_counts_parent_and_unselected_target_before_first_send(budget):
    clauses = [{"state": "1"}, {"state": "1", "county": list("12"), "tract": list("12")}]
    case = same_product(clauses)
    case.parts[0] = FailingData(tree("111", "121"), clauses)
    case.parts[0].armed, case.parts[0].failing = True, {tuple("11")}
    with _engine(case) as engine:
        first = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        case.disarm()
        run = engine.retry(first, settings=RunSettings(budgets=Budgets(**budget)))
        with pytest.raises(PlanLimitError) as exc:
            run.result(timeout=WAIT)
        assert exc.value.issues[0].path == ("budgets", next(iter(budget)))
        assert not _sends(engine, run.id)


def test_retry_counts_held_boundaries_before_listing():
    with _engine(case := geometry_case()) as engine:
        first = engine.start(case.query).result(timeout=WAIT)
        run = engine.retry(first, settings=RunSettings(budgets=Budgets(features=1)))
        with pytest.raises(PlanLimitError):
            run.result(timeout=WAIT)
        assert not _sends(engine, run.id)


def test_named_batch_keeps_validated_rows_when_split_refused(tmp_path):
    case = D.TreeCase(tree("111", "112"), [{"state": "1", "county": "1", "tract": list("1235")}])
    with _engine(case) as engine:
        first = engine.start(case.query, settings=RunSettings(budgets=Budgets(work=1))).result(timeout=WAIT)
        assert not first.complete and [f.limit for f in first.failures] == ["work"]
        assert places(first) == {"111", "112"}
        first.save(tmp_path / "batch")
        with load_result(tmp_path / "batch") as loaded:
            healthy = engine.retry(loaded).result(timeout=WAIT)
            assert healthy.complete and places(healthy) == places(first)


def test_boundary_retry_uses_each_targets_layout():
    h = WorldHarness(world=World(geography={"10": {"003": ("000100",)}, "44": {"001": ("000100", "000200", "000300")}}, no_boundary=frozenset()))
    try:
        query = h.query("geometry")
        target = query.targets[0]
        measures = Variables(names=tuple(h.world.variables(ACS5_2023)[:7]))
        query = dataclasses.replace(query, targets=(target, dataclasses.replace(target, measures=measures)))
        with h.engine.start(query, settings=ONCE).result(timeout=WAIT) as first:
            with h.engine.retry(first).result(timeout=WAIT) as result:
                # Boundary service wiring is optional in the production assembly.
                assert result.data_complete and result.complete == first.complete
                assert [s.n_rows for s in result.sets] == [2, 2]
                assert [s.geometry.n_features for s in result.sets] == [s.geometry.n_features for s in first.sets]
                assert {f.kind for f in result.failures} <= {"geometry_unsupported"}
    finally:
        h.close()


def test_different_listing_columns_require_separate_lookups():
    case = same_product([{"state": "1"}])
    case.universes = (case.universes[0], TableUniverse(("B00002_001E", "GEO_ID", "state", "county", "tract"),
                                                      [("1", "x", "1", "1", "1"), ("2", "y", "1", "2", "1")]))
    case.arm(0, D.Faults(sequence=(("2",),)))
    with _engine(case) as engine:
        result = engine.start(case.query, settings=ONCE).result(timeout=WAIT)
        assert len(_sends(engine, result.run_id, "lookup")) == 2
        assert [d.outcome for d in result.coverage.discoveries] == ["conflict", "found"]


def test_fresh_run_rejects_unknown_policy_before_sending():
    with _engine(case := geometry_case()) as engine:
        with pytest.raises(RunStateError, match="policy"):
            engine.start(case.query, settings=RunSettings(plan=PlanPolicy(version=22))).result(timeout=WAIT)
        assert not engine.sent


def test_preview_with_foreign_policy_cannot_be_started():
    with _engine(case := geometry_case()) as engine:
        plan = engine.plan(case.query, settings=RunSettings(plan=PlanPolicy(version=22)))
        mark = len(engine.sent)
        with pytest.raises(RunStateError, match="policy"):
            engine.start(plan).result(timeout=WAIT)
        assert len(engine.sent) == mark
