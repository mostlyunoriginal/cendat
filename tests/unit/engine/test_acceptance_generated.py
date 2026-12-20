"""Generated acceptance cases, run through the engine under test.

For each case a seeded generator writes a query over the harness's small
world (counties or tracts; explicit codes, wildcards, overlapping clauses,
omitted parents, codes that do not exist; names, identifiers and
boundaries at random), scripts random faults through the harness (failures
that clear after a few attempts or once lifted, malformed and wrong replies,
echoes, over-long requests, codes a clause named withheld from a reply,
boundaries withheld), and runs it. Some runs are cancelled at a random
boundary, some results are saved and loaded before they are retried; the
case is retried until nothing more can be done.

Every intermediate result is checked against the expected answer (coverage,
rows, columns, boundaries), and, unless it was cancelled, every place it
left unresolved must be one that a faulted request of that run asked about;
every retry asks only for what was outstanding and, unless cancelled, for
all of it; the final result is the expected answer.

Run with other seeds by setting ``CENDAT_ACCEPTANCE_SEED`` (an integer, the
first seed of the batch); ``CENDAT_ACCEPTANCE_CASES`` sets how many cases.
"""

from __future__ import annotations

import os
import random

from cendat.contracts import Clause, Options, Query, Target, Variables
from cendat.engine import RetrySelector, RunSettings, RunState, retry_eligibility
from cendat.testing.harness import FAILING_BEHAVIORS, Fault

from . import acceptance as A

SEED = int(os.environ.get("CENDAT_ACCEPTANCE_SEED", "20261219"))
CASES = int(os.environ.get("CENDAT_ACCEPTANCE_CASES", "300"))
MAX_RETRIES = 8
MEASURES = ("B01001_001E", "B01001_002E")


def _codes(rng, pool, missing):
    roll = rng.random()
    if roll < 0.35:
        return None  # omitted
    if roll < 0.5:
        return "*"
    choices = sorted(set(pool)) + [missing]
    return sorted(rng.sample(choices, k=min(len(choices), rng.randint(1, 3))))


def random_query(rng, h):
    """A query over the world: counties or tracts of one product."""
    county = h.query("counties").targets[0]
    tract = h.query("tracts").targets[0]
    level = rng.choice([county.level, county.level, tract.level])
    product = county.product
    world = h.world
    states = [p[0] for p in world.places(product, "state")]
    counties = [p[1] for p in world.places(product, "county")]
    tracts = [p[2] for p in world.places(product, "tract")]
    clauses = []
    for _ in range(rng.randint(1, 3)):
        where = {}
        for name, pool, missing in (("state", states, "99"), ("county", counties, "999"), ("tract", tracts, "999999")):
            if name not in level.hierarchy:
                continue
            codes = _codes(rng, pool, missing)
            if codes is not None:
                where[name] = codes
        clauses.append(Clause(where=where) if where else Clause(where=()))
    geometry = rng.random() < 0.3
    options = Options(names=rng.random() < 0.5, geoids=geometry or rng.random() < 0.5, geometry=geometry)
    measures = tuple(rng.sample(MEASURES, k=rng.randint(1, 2)))
    return Query(targets=(Target(product=product, level=level, measures=Variables(names=measures)),), scope=tuple(clauses),
                 options=options)


def random_faults(rng, h, ex):
    """Faults that a retry can always get past."""
    te = ex.targets[0]
    states = sorted({p[0] for p in te.places}) or ["10"]
    faults = []
    for _ in range(rng.choice([0, 1, 1, 2, 3])):
        kinds = ["data", "data", "data"] + (["lookup"] if te.level == "tract" else []) + (["geometry"] if te.geometry else [])
        kind = rng.choice(kinds)
        path = {"state": rng.choice(states)} if rng.random() < 0.7 else {}
        times = rng.choice([1, 1, 2, 3, None])
        if kind == "geometry":
            behavior = rng.choice(["fail", "fail", "malformed", "withhold"])
            if behavior == "withhold":
                geoids = sorted(te.geoids)
                if not geoids:
                    continue
                faults.append(Fault("geometry", "withhold", path=path, withhold=tuple(rng.sample(geoids, k=min(2, len(geoids)))),
                                    times=times))
                continue
            faults.append(Fault("geometry", behavior if behavior != "malformed" else "fail", path=path, times=times))
            continue
        if kind == "lookup":
            faults.append(Fault("lookup", rng.choice(["fail", "fail", "malformed", "fail_final"]), path=path, times=times))
            continue
        behavior = rng.choice(["fail", "fail", "malformed", "wrong_columns", "fail_final", "echo_key", "too_long", "withhold"])
        if behavior == "withhold":
            # Only a code whose every place a clause named can be withheld (a
            # reply leaves the code out under every parent it covers): the
            # engine can tell it is missing, from the batch or from the
            # assertion. A code nobody named is missing silently.
            existing = {A.row_place(r, te) for r in te.rows}
            named = sorted(p for p in te.named & existing
                           if all(q in te.named for q in existing if q[-1] == p[-1]))
            if not named:
                continue
            place = rng.choice(named)
            faults.append(Fault("data", "withhold", path=dict(zip(te.hierarchy[:-1], place[:-1])), withhold=(place[-1],), times=1))
            continue
        faults.append(Fault("data", behavior, path=path, times=1 if behavior == "too_long" else times))
    return faults


def random_stall(rng, ex):
    te = ex.targets[0]
    kinds = ["data", "data", "metadata"] + (["lookup", "lookup"] if te.level == "tract" else []) + (["geometry"] if te.geometry else [])
    kind = rng.choice(kinds)
    states = sorted({p[0] for p in te.places})
    path = {"state": rng.choice(states)} if states and kind != "metadata" and rng.random() < 0.6 else {}
    return Fault(kind, "stall", path=path, times=1)


def run_maybe_cancelled(s, tracked, stall):
    """Wait until the stall holds a send (then cancel) or the run ends."""
    cancelled = False
    while stall is not None:
        if stall.wait_entered(0.002):
            tracked.run.cancel()
            cancelled = True
            break
        if tracked.run.wait(0.002):
            break
    result = s.finish(tracked)
    if cancelled:
        A.expect(tracked.run.state in (RunState.CANCELLED, RunState.COMPLETED), "cancel", f"ended {tracked.run.state.name}")
    return result, cancelled and tracked.run.state == RunState.CANCELLED


def check_implied(result, ex, sends, cancelled):
    """Coverage, rows and boundaries against the expected answer; and,
    unless cancelled, nothing unresolved that no faulted request of the run
    asked about."""
    A.check_result(result, ex)
    if cancelled:
        return
    te = ex.targets[0]
    where = A.leaf_map(result, te)
    unresolved = {p for p, pc in where.items() if pc.data == "unresolved"}
    faulted = A.faulted_places(sends, te, FAILING_BEHAVIORS + ("withhold",))
    A.expect(unresolved <= faulted, "missing", f"unresolved without a fault: {sorted(unresolved - faulted)[:3]}")
    no_boundary = {A.row_place(r, te) for r in te.rows if te.columns and "GEO_ID" in te.columns
                   and r[te.columns.index("GEO_ID")] not in te.geoids}
    lacking = A.lacking_boundaries(result, te) - faulted - no_boundary
    A.expect(not lacking, "missing", f"rows lacking boundaries without a fault: {sorted(lacking)[:3]}")


def one_case(h, rng, name, folder):
    s = A.Session(h)
    q = random_query(rng, h)
    h.add_case(name, q)
    ex = h.expected(name)
    handles = [h.inject(f) for f in random_faults(rng, h, ex)]
    stall = h.inject(random_stall(rng, ex)) if rng.random() < 0.4 else None
    settings = RunSettings(retries=rng.choice([0, 1, 2]))
    tracked = s.start(q, settings=settings)
    result, cancelled = run_maybe_cancelled(s, tracked, stall)
    check_implied(result, ex, tracked.sends, cancelled)
    for handle in handles + ([stall] if stall else []):
        handle.lift()
    for n in range(MAX_RETRIES):
        if result.complete or not retry_eligibility(result.coverage).outstanding:
            break
        parent = result
        loaded = None
        if rng.random() < 0.2:
            folder.mkdir(parents=True, exist_ok=True)
            loaded = A.save_and_load(result, folder / f"r{n}")
            parent = loaded
        try:
            stall = h.inject(random_stall(rng, ex)) if rng.random() < 0.15 else None
            tracked = s.retry(parent, settings=settings)
            result, cancelled = run_maybe_cancelled(s, tracked, stall)
            if stall is not None:
                stall.lift()
            A.check_retry_sends(parent, tracked.sends, ex, which=RetrySelector(), proceeds=not cancelled)
            check_implied(result, ex, tracked.sends, cancelled)
        finally:
            if loaded is not None:
                loaded.close()
    A.check_result(result, ex, final=True)


def test_generated_cases_end_at_the_expected_answer(harness, tmp_path):
    for case in range(CASES):
        rng = random.Random(SEED * 1_000_003 + case)
        try:
            one_case(harness, rng, f"generated-{SEED}-{case}", tmp_path / f"c{case}")
        except A.AcceptanceFailure as failure:
            raise A.AcceptanceFailure(failure.check, f"seed {SEED} case {case}: {failure}") from failure
        finally:
            A.close_sessions()
