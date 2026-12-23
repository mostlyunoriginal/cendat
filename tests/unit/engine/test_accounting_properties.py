"""Random limits and random refusals over the fixed test world, seeded and
bounded: a result never says complete while a place or a column the query
owes is missing, the run's account is never left with something reserved
after the run ended, and no counted limit is ever passed."""

import random

import pytest

from cendat.contracts import Budgets, CendatError, Clause, Options, Query, RunSettings, RunState
from cendat.testing import ReferenceHarness
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2023, COUNTY, SERIES, _target, case_query

from . import acceptance as A

WAIT = 60
SEEDS = range(40)

CASES = {
    "split": Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": "10", "county": ["001", "003", "005", "999"]}),),
                   options=Options(names=True, geoids=True)),
    "chunked": Query(targets=(_target(ACS5_2023, COUNTY, SERIES[:60]),),
                     scope=(Clause(where={"state": "44", "county": ["001", "003", "005", "007", "999"]}),),
                     options=Options(names=True, geoids=True)),
    "batches": case_query("batches"),
    "geometry": Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": "44", "county": ["001", "003", "005", "007"]}),),
                      options=Options(names=True, geometry=True)),
}


@pytest.fixture(scope="module")
def h():
    harness = ReferenceHarness()
    for name, query in CASES.items():
        harness.add_case(f"prop_{name}", query)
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


def _limits(rng) -> dict:
    out = {}
    for name, high in (("partitions", 12), ("work", 20), ("attempts", 20), ("rows", 12), ("features", 6)):
        if rng.random() < 0.4:
            out[name] = rng.randint(1, high)
    return out


def _faults(rng, query) -> list:
    out = []
    state = dict(query.scope[0].where)["state"][0]
    named = [c for c in dict(query.scope[0].where).get("county", ()) if c != "999"]
    if named and rng.random() < 0.6:
        out.append(Fault("data", "withhold", path={"state": state}, withhold=tuple(rng.sample(named, rng.randint(1, len(named)))),
                         times=rng.randint(1, 2)))
    measures = query.targets[0].measures.names
    if rng.random() < 0.5:
        out.append(Fault("data", "too_long", columns=(rng.choice(measures),), times=rng.randint(1, 2)))
    if rng.random() < 0.3:
        out.append(Fault("data", "fail", times=1))
    return out


@pytest.mark.parametrize("seed", SEEDS)
def test_random_limits_and_refusals_never_give_a_false_complete_or_pass_a_limit(h, accounts, seed):
    rng = random.Random(seed)
    name = rng.choice(sorted(CASES))
    query = CASES[name]
    limits = _limits(rng)
    faults = [h.inject(f) for f in _faults(rng, query)]
    accounts.clear()
    try:
        run = h.engine.start(query, settings=RunSettings(retries=rng.randint(0, 2), budgets=Budgets(**limits)))
        assert run.wait(WAIT)
        sends = [x for x in h.sends() if x.run == run.id]
        account = accounts[0] if accounts else None
        assert all(a.outstanding() == {} for a in accounts), (seed, [a.outstanding() for a in accounts])
        if "attempts" in limits:
            assert len(sends) <= limits["attempts"], seed
        if run.state == RunState.FAILED:
            with pytest.raises(CendatError) as info:
                run.result(timeout=WAIT)
            assert info.value.codes == ("plan.too_large",), (seed, info.value.codes)
            return
        result = run.result(timeout=WAIT)
        try:
            A.check_result(result, h.expected(f"prop_{name}"))
            if result.complete:
                assert result.failures == () and result.data_complete
            mine = [r for r in result.coverage.work if r.run == run.id and r.work.kind != "lookup"]
            refusals = [r for r in mine if r.work.kind == "confirm" and r.work.parent and not r.attempts
                        and r.state == "limit_exceeded" and r.failure.limit == "work"]
            for limit, used in (("partitions", len(result.coverage.partitions)), ("work", len(mine) - len(refusals)),
                                ("rows", sum(s.n_rows for s in result.sets))):
                if limit in limits:
                    assert used <= limits[limit], (seed, limit, used)
                if account is not None:
                    assert account.used(limit) <= account.limit(limit), (seed, limit)
            if "features" in limits:
                for s in result.sets:
                    if s.geometry is not None:
                        assert s.geometry.n_features <= limits["features"], seed
        finally:
            result.close()
    finally:
        for f in faults:
            f.lift()
