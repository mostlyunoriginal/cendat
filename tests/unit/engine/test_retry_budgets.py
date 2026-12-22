"""Rows count across a retry's sets and boundaries count within each set."""

import re
from contextlib import closing

import pytest

from cendat.contracts import Budgets, PlanLimitError, RunSettings, RunState
from cendat.engine.budget import Account
from cendat.testing import Fault, ReferenceEngine, Retryable, Scenario, county_case

WAIT = 60


def _contents(result):
    return tuple(
        (s.page(0, s.n_rows).rows, frozenset(s.geometry.features()))
        for s in result.sets
    )


def _minimums(result):
    return {
        "rows": sum(s.n_rows for s in result.sets),
        "features": max(s.geometry.n_features for s in result.sets),
    }


@pytest.mark.parametrize("partial", [False, True], ids=["complete", "partial"])
@pytest.mark.parametrize("budget", ["rows", "features"])
def test_retry_refuses_too_little_room_for_carried_data_before_sending(
    harness, partial, budget
):
    if partial:
        harness.inject(
            Fault("data", "fail", level="county", path={"state": "44"}, times=1)
        )
        # Leave some tracts without boundaries so the largest set by rows
        # differs from the largest set by features.
        harness.inject(Fault("geometry", "fail", level="tract", path={"state": "44"}))
    run = harness.engine.start(harness.query("app"), settings=RunSettings(retries=0))
    with closing(run.result(timeout=WAIT)) as parent:
        assert parent.complete == (not partial)
        before = _contents(parent)
        sent = len(harness.sends())
        minimum = _minimums(parent)[budget]
        # At one, several sets exceed the feature limit. The error should
        # name the minimum that fits all of them.
        limit = minimum - 1 if partial else 1
        settings = RunSettings(budgets=Budgets(**{budget: limit}))
        retry = harness.engine.retry(parent, settings=settings)
        with pytest.raises(PlanLimitError) as error:
            retry.result(timeout=WAIT).close()
        assert retry.state == RunState.FAILED
        assert len(harness.sends()) == sent
        (issue,) = error.value.issues
        assert issue.code == "plan.too_large" and issue.path == ("budgets", budget)
        assert re.search(rf"\b{minimum}\b", issue.message)
        assert _contents(parent) == before


@pytest.mark.parametrize("limit_bytes", [False, True])
def test_retry_reports_every_insufficient_limit_without_charging_anything(
    harness, monkeypatch, limit_bytes
):
    run = harness.engine.start(harness.query("app"))
    with closing(run.result(timeout=WAIT)) as parent:
        minimums = _minimums(parent)
        if limit_bytes:
            minimums["retained_bytes"] = parent.retained_bytes
        budgets = Budgets(**{name: 1 for name in minimums})
        account = Account.for_budgets(budgets)
        monkeypatch.setattr(
            Account, "for_budgets", classmethod(lambda cls, budgets: account)
        )
        retry = harness.engine.retry(parent, settings=RunSettings(budgets=budgets))
        with pytest.raises(PlanLimitError) as error:
            retry.result(timeout=WAIT).close()
        issues = error.value.issues
        assert len(issues) == len(minimums)
        assert {i.path for i in issues} == {("budgets", name) for name in minimums}
        for issue in issues:
            assert issue.code == "plan.too_large"
            assert f"{minimums[issue.path[1]]:,}" in issue.message
        assert account.outstanding() == {}
        assert account.used("rows") == account.used("retained_bytes") == 0
        assert all(account.used(("features", i)) == 0 for i in range(len(parent.sets)))


def test_retry_fits_exactly_at_total_rows_and_largest_feature_set(harness):
    run = harness.engine.start(harness.query("app"))
    with closing(run.result(timeout=WAIT)) as parent:
        assert parent.complete
        before = _contents(parent)
        settings = RunSettings(budgets=Budgets(**_minimums(parent)))
        with closing(
            harness.engine.retry(parent, settings=settings).result(timeout=WAIT)
        ) as child:
            assert child.complete and _contents(child) == before
        assert _contents(parent) == before


@pytest.mark.parametrize("limit", [3, 5])
def test_carried_rows_consume_room_for_new_rows(key, limit):
    case = county_case({"10": ["001", "003", "005"], "44": ["001", "003"]})
    case.on("data", Retryable(), where={"state": "44"})
    with ReferenceEngine(Scenario(case), key) as engine:
        run = engine.start(case.query, settings=RunSettings(retries=0))
        with closing(run.result(timeout=WAIT)) as parent:
            assert not parent.complete and parent[0].n_rows == 3
            before = parent[0].page(0, 3).rows
            retry = engine.retry(
                parent, settings=RunSettings(budgets=Budgets(rows=limit))
            )
            with closing(retry.result(timeout=WAIT)) as child:
                assert child[0].n_rows == limit
                assert child.complete == (limit == 5)
                if limit == 3:
                    assert child[0].page(0, 3).rows == before
                    assert any(
                        f.kind == "limit_exceeded" and f.limit == "rows"
                        for f in child.failures
                    )
            assert parent[0].n_rows == 3 and parent[0].page(0, 3).rows == before


def test_retry_of_retry_charges_the_boundaries_in_each_carried_set(harness):
    engine = harness.engine
    with engine.start(harness.query("app")).result(timeout=WAIT) as original:
        with engine.retry(original).result(timeout=WAIT) as parent:
            assert parent.complete and len(parent.sets) > 1
            before = len(harness.sends())
            with engine.retry(parent).result(timeout=WAIT) as child:
                assert child.complete and len(harness.sends()) == before
                for i, table in enumerate(parent.sets):
                    assert child._account.used(("features", i)) == table.geometry.n_features > 0
