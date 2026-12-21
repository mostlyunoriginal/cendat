"""Generated acceptance cases, run through the engine under test.

For each case a seeded generator writes a query over the harness's world:
a product and vintage (two vintages of an aggregate product, and a
microdata product), counties or tracts; one variable, a few, or more than
one request may carry (past the API's limit of fifty), or a whole group;
names and identifiers on or off, boundaries on or off; explicit codes,
wildcards, overlapping clauses, parents left out, codes that do not exist.
It scripts random faults through the harness (failures that clear after a
few attempts or once lifted, malformed, HTML and wrong replies, shortened
headers, echoes, over-long requests, codes a clause named withheld from a
reply, boundaries withheld), and runs it. Some runs are cancelled at a
random moment (a send held when submitted, or its reply held before it is
delivered), some results are saved and loaded before they are retried;
the case is retried until nothing more can be done.

Every intermediate result is checked against the expected answer (coverage,
rows, columns, boundaries) and against the trace (requests, attempts and
replies), and, unless it was cancelled, every place it left unresolved must
be one that a faulted request of that run asked about; every retry asks
only for what was outstanding and, unless cancelled, for all of it; the
final result is the expected answer.

Run with other seeds by setting ``CENDAT_ACCEPTANCE_SEED`` (an integer, the
first seed of the batch); ``CENDAT_ACCEPTANCE_CASES`` sets how many cases.
The run prints how many cases made at least one lookup and how many
lookups they made in all (a third of the cases ask for tracts whose
counties must be listed). A generated case known to fail for a defect of the engine
(:data:`KNOWN_ENGINE_DEFECTS`) is run on its own, as an expected failure
that must fail that way, with the smallest case of the defect beside it.
"""

from __future__ import annotations

import os
import random

import pytest

from cendat.contracts import Clause, Group, Options, Query, Target, Variables
from cendat.engine import PlanPolicy, RetrySelector, RunSettings, RunState, retry_eligibility
from cendat.testing.harness import FAILING_BEHAVIORS, Fault

from . import acceptance as A

SEED = int(os.environ.get("CENDAT_ACCEPTANCE_SEED", "20261219"))
CASES = int(os.environ.get("CENDAT_ACCEPTANCE_CASES", "300"))

#: A defect of the engine, not of the exercise: on a retry, a partition
#: split from a root with carve-outs is asked for in chunks of columns; every
#: row of its chunks belongs to a carved-out pattern, so its join ends empty
#: while its chunks ended answered; the ledger refuses that coverage ("join
#: ... ended empty, but ... (chunk) ended answered") and the run publishes an
#: empty INCOMPLETE result without its work records (the exercise first sees
#: the listings' events with no listing on record).
JOIN_LEFT_EMPTY = ("engine defect: a join left empty after its rows were set aside for carve-outs is refused by the "
                   "ledger, and the retry publishes an empty result")
#: Generated cases that fail for that defect: (seed, case). They are run on
#: their own below, as expected failures, and skipped in the batch.
KNOWN_ENGINE_DEFECTS = {(710, 1300): JOIN_LEFT_EMPTY, (710, 1347): JOIN_LEFT_EMPTY}
MAX_RETRIES = 8
#: The group the aggregate products offer.
GROUP = "B01001"


def _codes(rng, pool, missing):
    roll = rng.random()
    if roll < 0.35:
        return None  # omitted
    if roll < 0.5:
        return "*"
    choices = sorted(set(pool)) + [missing]
    return sorted(rng.sample(choices, k=min(len(choices), rng.randint(1, 3))))


def _measures(rng, h, product, microdata, group=True):
    """Variables of the product: one, a few, or more than a request may
    carry (as many as it has); or, for a product with the group, the
    group."""
    offered = [v for v in h.variables(product) if v.upper() == v]
    if microdata:
        return Variables(names=tuple(rng.sample(offered, k=rng.randint(1, min(3, len(offered))))))
    roll = rng.random()
    if roll < 0.2 and group:
        return Group(name=GROUP)
    k = rng.randint(40, 60) if roll < 0.35 else rng.randint(1, 3)
    return Variables(names=tuple(rng.sample(offered, k=min(k, len(offered)))))


#: The share of generated cases asking for the tracts of the product that
#: lets no parent of a tract stay a wildcard: their counties are listed.
LISTED_SHARE = 1 / 3


def random_query(rng, h):
    """A query over the world: counties or tracts of one product and
    vintage. A fifth ask for the microdata product's counties (its states
    are listed), a third for the tracts of the product whose counties must
    be named (its counties are listed), the rest for an ACS 5-year vintage
    (whose tracts let the county stay a wildcard)."""
    app = h.query("app").targets
    micro = h.query("micro").targets[0]
    listed = h.query("tracts").targets[0]
    county, tract = app[0].level, app[2].level
    choice = rng.random()
    if choice < 0.2:
        product, level = micro.product, county
    elif choice < 0.2 + LISTED_SHARE:
        product, level = listed.product, tract
    else:
        product = rng.choice([app[0].product, app[1].product])
        level = rng.choice([county, county, tract])
    microdata = product == micro.product
    states = [p[0] for p in h.places(product, "state")]
    counties = [p[1] for p in h.places(product, "county")]
    tracts = [p[2] for p in h.places(product, "tract")]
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
    options = Options(names=rng.random() < 0.5, geoids=rng.random() < 0.5, geometry=rng.random() < 0.35)
    measures = _measures(rng, h, product, microdata, group=product in (app[0].product, app[1].product))
    return Query(targets=(Target(product=product, level=level, measures=measures),), scope=tuple(clauses), options=options)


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
            behavior = rng.choice(["fail", "fail", "malformed", "html", "withhold"])
            if behavior == "withhold":
                geoids = sorted(te.geoids)
                if not geoids:
                    continue
                faults.append(Fault("geometry", "withhold", path=path, withhold=tuple(rng.sample(geoids, k=min(2, len(geoids)))),
                                    times=times))
                continue
            faults.append(Fault("geometry", behavior, path=path, times=times))
            continue
        if kind == "lookup":
            faults.append(Fault("lookup", rng.choice(["fail", "fail", "malformed", "fail_final", "html"]), path=path, times=times))
            continue
        behavior = rng.choice(["fail", "fail", "malformed", "wrong_columns", "fail_final", "echo_key", "too_long", "withhold",
                               "html", "short_header"])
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
    """A send held when submitted, or its reply held before delivery."""
    te = ex.targets[0]
    kinds = ["data", "data", "metadata"] + (["lookup", "lookup"] if te.level == "tract" else []) + (["geometry"] if te.geometry else [])
    kind = rng.choice(kinds)
    states = sorted({p[0] for p in te.places})
    path = {"state": rng.choice(states)} if states and kind != "metadata" and rng.random() < 0.6 else {}
    return Fault(kind, "stall" if rng.random() < 0.7 else "hold_reply", path=path, times=1, skip=rng.choice([0, 0, 1]))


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
    """Run one generated case to its end; the number of lookups its runs
    sent."""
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
    return sum(1 for x in s.sends() if x.kind == "lookup")


def test_generated_cases_end_at_the_expected_answer(harness, tmp_path):
    with_lookups = lookups = 0
    for case in range(CASES):
        if (SEED, case) in KNOWN_ENGINE_DEFECTS:
            continue  # run on its own, as an expected failure
        rng = random.Random(SEED * 1_000_003 + case)
        try:
            n = one_case(harness, rng, f"generated-{SEED}-{case}", tmp_path / f"c{case}")
        except A.AcceptanceFailure as failure:
            raise A.AcceptanceFailure(failure.check, f"seed {SEED} case {case}: {failure}") from failure
        finally:
            A.close_sessions()
        with_lookups += n > 0
        lookups += n
    print(f"seed {SEED}, {CASES} cases: {with_lookups} made at least one lookup, {lookups} lookups in all")


@pytest.mark.xfail(strict=True, raises=A.AcceptanceFailure, reason=JOIN_LEFT_EMPTY)
@pytest.mark.parametrize("seed,case", sorted(KNOWN_ENGINE_DEFECTS), ids=lambda v: str(v))
def test_generated_cases_that_meet_a_known_engine_defect(seed, case, harness, tmp_path):
    try:
        one_case(harness, random.Random(seed * 1_000_003 + case), f"generated-{seed}-{case}", tmp_path / f"c{case}")
    except A.AcceptanceFailure as failure:
        _is_the_known_defect(failure)
        raise
    finally:
        A.close_sessions()


def _is_the_known_defect(failure):
    """The defect shows as a published empty result whose stream holds the
    listings' events and no listing on record; any other failure is not
    this defect, and fails the test."""
    if not (failure.check == "events" and "before PlanReady" in str(failure)):
        pytest.fail(f"not the known defect: {failure}")


@pytest.mark.xfail(strict=True, raises=A.AcceptanceFailure, reason=JOIN_LEFT_EMPTY)
def test_the_smallest_case_of_the_known_engine_defect(harness, tmp_path):
    """Every tract of ACS 5-year 2023, the tracts of counties 001 and 009,
    and tract 000100, everywhere; two measures and the identifier, two
    columns to a request; one listing answered with an HTML page and no
    retries; then a retry."""
    s = A.Session(harness)
    target = harness.query("tracts_open").targets[0]
    query = Query(targets=(Target(product=target.product, level=target.level,
                                  measures=Variables(names=("B00001_001E", "B00002_001E"))),),
                  scope=(Clause(where={"county": ["001", "009"]}), Clause(where={"tract": ["000100"]}), Clause(where=())),
                  options=Options(geoids=True))
    name = "known-defect-join-left-empty"
    harness.add_case(name, query)
    ex = harness.expected(name)
    settings = RunSettings(retries=0, plan=PlanPolicy(max_columns=2))
    try:
        listing = harness.inject(Fault("lookup", "html", times=1))
        first = s.finish(s.start(query, settings=settings))
        A.check_result(first, ex)
        listing.lift()
        tracked = s.retry(first, settings=settings)
        after = s.finish(tracked)
        A.check_retry_sends(first, tracked.sends, ex)
        A.check_result(after, ex, final=True)
    except A.AcceptanceFailure as failure:
        _is_the_known_defect(failure)
        raise
    finally:
        A.close_sessions()
