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
