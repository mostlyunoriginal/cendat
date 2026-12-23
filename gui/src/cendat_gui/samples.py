"""The sample queries the home screen offers, written with the contracts.
No Qt here.

Each is a :class:`Sample`: a title, one line saying what it fetches, and the
:class:`~cendat.contracts.Query`. They stand in, for now, for the query
builder that comes later: choosing one opens a tab with that query.
"""

from __future__ import annotations

from dataclasses import dataclass

from cendat.contracts import Clause, Group, LevelRef, Options, ProductRef, Query, Target, Variables

ACS5_2023 = ProductRef(dataset="acs/acs5", vintage=2023)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
PUMS_2023 = ProductRef(dataset="acs/acs1/pums", vintage=2023)
STATE = LevelRef(name="state", sumlev="040", requires=())


@dataclass(frozen=True)
class Sample:
    title: str
    detail: str
    query: Query
    name: str  # the tab's name when opened


def county_population() -> Sample:
    query = Query(
        targets=(Target(product=ACS5_2023, level=COUNTY, measures=Variables(names=("B01001_001E",))),),
        scope=(Clause(where={"state": "10"}),),
        options=Options(names=True, geoids=True),
    )
    return Sample("Total population of Delaware's counties",
                  "ACS 5-year 2023 · B01001_001E · every county of state 10", query, "Delaware counties")


def tract_group() -> Sample:
    query = Query(
        targets=(Target(product=ACS5_2023, level=TRACT, measures=Group(name="B19013")),),
        scope=(Clause(where={"state": "44", "county": "007"}),),
        options=Options(names=True),
    )
    return Sample("Median household income for the tracts of one county",
                  "ACS 5-year 2023 · group B19013 · tracts of county 007, state 44", query, "Providence tracts")


def microdata() -> Sample:
    query = Query(
        targets=(Target(product=PUMS_2023, level=STATE, measures=Variables(names=("AGEP", "SEX", "PWGTP"))),),
        scope=(Clause(where={"state": "44"}),),
    )
    return Sample("A small microdata request",
                  "ACS 1-year PUMS 2023 · AGEP, SEX, PWGTP · state 44", query, "Rhode Island PUMS")


def samples() -> tuple:
    return (county_population(), tract_group(), microdata())
