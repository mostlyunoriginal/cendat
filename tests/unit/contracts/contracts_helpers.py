"""Shared builders for the contract tests."""

from cendat.contracts import (
    ALL,
    Clause,
    Group,
    Intent,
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
ACS1 = ProductRef(dataset="acs/acs1", vintage=2023)
STATE = LevelRef(name="state", sumlev="040", requires=())
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
PLACE = LevelRef(name="place", sumlev="160", requires=("state",))


def target(product=ACS5, level=COUNTY, names=("B01001_001E",), group=None):
    measures = Group(name=group) if group else Variables(names=tuple(names))
    return Target(product=product, level=level, measures=measures)


def query(*targets, scope=None, **kw):
    return Query(
        targets=targets or (target(),),
        scope=scope if scope is not None else (Clause(where={"state": "10"}),),
        **kw,
    )


def data_request(level="county", codes=("001",), parents=(("state", ("10",)),)):
    return Request(
        endpoint="data",
        product=ACS5,
        get=("B01001_001E",),
        for_=(level, codes),
        in_=parents,
    )


def simple_plan(q=None, **kw):
    """A one-target, one-partition, one-work plan for ``q``."""
    q = q or query()
    intents = intents_for(q)
    partition = Partition(
        id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL
    )
    work = Work(
        id="w000001",
        kind="data",
        partitions=("p000001",),
        request=data_request(codes=ALL),
    )
    fields = dict(
        query=q,
        query_digest=q.digest(),
        catalog_generation=1,
        intents=intents,
        columns=(("B01001_001E", "state", "county"),),
        partitions=(partition,),
        work=(work,),
        estimates=PlanEstimates(requests_exact=1, requests_estimated=1),
    )
    fields.update(kw)
    return Plan(**fields)


__all__ = ["ACS1", "ACS5", "COUNTY", "Intent", "PLACE", "STATE", "TRACT"]
