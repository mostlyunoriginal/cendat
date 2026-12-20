"""Shared builders for the engine tests."""

from cendat.contracts import (
    ALL,
    Clause,
    LevelRef,
    Partition,
    Plan,
    PlanEstimates,
    ProductRef,
    Query,
    Request,
    Target,
    Variables,
    Work,
    intents_for,
)

ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))


def query(level=COUNTY, names=("B01001_001E",), scope=None, **kw):
    return Query(
        targets=(Target(product=ACS5, level=level, measures=Variables(names=tuple(names))),),
        scope=scope if scope is not None else (Clause(where={"state": "10"}),),
        **kw,
    )


def simple_plan(q=None):
    """A one-target, one-partition, one-work plan."""
    q = q or query()
    partition = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL)
    work = Work(
        id="w000001",
        kind="data",
        partitions=("p000001",),
        request=Request(endpoint="data", product=ACS5, get=("B01001_001E",), for_=("county", ALL), in_=(("state", ("10",)),)),
    )
    return Plan(
        query=q,
        query_digest=q.digest(),
        catalog_generation=1,
        intents=intents_for(q),
        columns=(("B01001_001E", "state", "county"),),
        partitions=(partition,),
        work=(work,),
        estimates=PlanEstimates(requests_exact=1, requests_estimated=1),
    )


def supporting_work(partitions, first=1):
    """One data record per answered or empty leaf, asking for exactly its
    pattern and ending as the leaf did: the evidence a coverage needs."""
    from cendat.contracts import Attempt, Expectation, Request, Work, WorkRecord

    out = []
    for pc in partitions:
        if not pc.is_leaf or pc.data not in ("answered", "empty"):
            continue
        p = pc.partition
        level = "tract" if "county" in p.names else "county"
        wid = f"w{first + len(out):06d}"
        request = Request(endpoint="data", product=ACS5, get=("A",), for_=(level, p.codes),
                          in_=tuple((n, ALL if c is ALL else (c,)) for n, c in p.path))
        work = Work(id=wid, kind="data", partitions=(p.id,), request=request, expects=Expectation(path=p.path, codes=p.codes))
        outcome = "ok" if pc.data == "answered" else "empty"
        out.append(WorkRecord(work=work, state=pc.data, attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome=outcome),)))
    return tuple(out)


# --------------------------------------------------------------------------
# Timing without depending on the machine's speed
# --------------------------------------------------------------------------

#: A guard against a hang only; promptness is judged by order of events and
#: complexity by growth, never by a number of seconds.
HANG_CEILING_SECONDS = 60.0
#: The ratio a size four times larger must stay under: linear work gives
#: about 4, quadratic about 16.
GROWTH_LIMIT = 8.0


def best_time(fn, repeat=3):
    """The shortest of ``repeat`` timings of ``fn()``, with the garbage
    collector held off while it runs, so one scheduling hiccup cannot
    decide a test."""
    import gc
    import time

    best = None
    for _ in range(repeat):
        gc.collect()
        gc.disable()
        try:
            started = time.perf_counter()
            fn()
            took = time.perf_counter() - started
        finally:
            gc.enable()
        best = took if best is None else min(best, took)
    return best


def growth(prepare, sizes=(15_000, 60_000), repeat=3):
    """How the time of some work grows with its size: ``prepare(n)`` builds
    the inputs outside the timing and returns a callable doing the work.
    Returns ``(ratio, small, large)``."""
    small, large = (best_time(prepare(n), repeat) for n in sizes)
    assert large < HANG_CEILING_SECONDS, f"{large:.0f} s at {sizes[1]:,}: the work hangs"
    return large / max(small, 1e-9), small, large
