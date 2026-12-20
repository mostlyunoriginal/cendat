"""Builders that write a scenario case in a few lines.

* :func:`county_case`: counties of some states, one wildcard partition per
  state; optional explicit codes (with codes that do not exist), any other
  scope, names, identifiers and boundaries.
* :func:`tract_case`: tracts of one state, found by listing its counties
  first (a lookup).

Every case resolves from its query's own clauses, through the shared scope
merge; a level's ``levels`` entry names the parents the API lets stay a
wildcard (a county under every state; a tract's county is listed here, so
that the lookups are exercised).
* :func:`wide_case`: more columns than one request may carry, so each
  partition is fetched in chunks and joined.
* :func:`large_case`: a generated table of any size, one or more vintages.
* :func:`recorded_cases`: cases answered from recorded live replies.

Every builder returns a :class:`~cendat.testing.Case`; put cases in a
:class:`~cendat.testing.Scenario` and give it to a
:class:`~cendat.testing.ReferenceEngine`. Script faults with
:meth:`Case.on`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional, Sequence

from cendat.contracts import (
    Clause,
    Column,
    Feature,
    LevelRecord,
    LevelRef,
    Options,
    ProductRecord,
    ProductRef,
    Query,
    Target,
    VariableRecord,
    Variables,
)

from cendat.engine.checks import IdentifierLayout

from .scenario import Case, Scenario, SyntheticUniverse, TableUniverse

ACS5_2023 = ProductRef(dataset="acs/acs5", vintage=2023)
ACS5_2022 = ProductRef(dataset="acs/acs5", vintage=2022)
STATE = LevelRef(name="state", sumlev="040", requires=())
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))


def set_columns(level: LevelRef, measures: Sequence[str], *, names: bool = False, geoids: bool = False,
                types: Optional[dict] = None, labels: Optional[dict] = None, geometry: bool = False) -> tuple:
    """A result set's columns: the measures, then ``NAME`` and ``GEO_ID`` when
    asked, then the geography, outermost first. With ``geometry`` and
    without ``geoids``, ``GEO_ID`` is there all the same, marked as added
    for the boundaries (``added_for="geometry"``)."""
    types = types or {}
    labels = labels or {}
    out = []
    for m in measures:
        out.append(Column(index=len(out), name=m, role="measure", declared_type=types.get(m, "int"),
                          effective_type=types.get(m, "int") or "string", label=labels.get(m)))
    if names:
        out.append(Column(index=len(out), name="NAME", role="name", declared_type="string"))
    if geoids or geometry:
        out.append(Column(index=len(out), name="GEO_ID", role="geoid", declared_type="string",
                          added_for=None if geoids else "geometry"))
    for g in level.hierarchy:
        out.append(Column(index=len(out), name=g, role="geography"))
    return tuple(out)


def square(geoid: str, x: float, y: float, size: float = 0.1) -> Feature:
    """A square boundary at (x, y), as GeoJSON text."""
    ring = [[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]
    geojson = json.dumps({"type": "Polygon", "coordinates": [ring]}, separators=(",", ":"))
    return Feature(geoid=geoid, geojson=geojson, bounds=(x, y, x + size, y + size))


def _value(state: str, county: str, k: int) -> str:
    return str((int(state) * 1000 + int(county)) * 10 + k)


def county_case(
    states: Optional[dict] = None,
    *,
    variables: Sequence[str] = ("B01001_001E", "B01001_002E"),
    codes: Optional[dict] = None,
    names: bool = True,
    geoids: bool = True,
    geometry: bool = False,
    without_features: Sequence[str] = (),
    product: ProductRef = ACS5_2023,
    scope: Optional[Sequence[Clause]] = None,
    name: str = "counties",
) -> Case:
    """Counties of ``states`` (``{"10": ["001", "003", "005"]}``).

    With ``codes`` (``{"10": ["001", "999"]}``) the query asks for those
    explicit codes in those states instead of every county; a code that is
    not among the state's counties does not exist. ``scope`` gives the
    clauses outright instead. With ``geometry`` every county has a square
    boundary except those whose ``GEO_ID`` is in ``without_features``.
    """
    states = states or {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"]}
    target = Target(product=product, level=COUNTY, measures=Variables(names=tuple(variables)))
    if scope is not None:
        scope = tuple(scope)
    elif codes:
        scope = tuple(Clause(where={"state": s, "county": list(c)}) for s, c in sorted(codes.items()))
    else:
        scope = (Clause(where={"state": sorted(states)}),)
    query = Query(targets=(target,), scope=scope, options=Options(names=names, geoids=geoids, geometry=geometry))
    columns = set_columns(COUNTY, variables, names=names, geoids=geoids, geometry=geometry)
    universe_names = tuple(variables) + ("NAME", "GEO_ID", "state", "county")
    rows = []
    features = {}
    for s in sorted(states):
        for c in states[s]:
            geoid = f"0500000US{s}{c}"
            rows.append(tuple(_value(s, c, k) for k in range(len(variables))) + (f"County {c}, State {s}", geoid, s, c))
            if geoid not in without_features:
                features[geoid] = square(geoid, -int(s) - int(c) / 1000.0, 30.0 + int(c) / 100.0)
    return Case(
        query,
        columns=(columns,),
        levels=(("state",),),
        universes=(TableUniverse(universe_names, rows),),
        features=(features if geometry else None,),
        layouts=(IdentifierLayout("0500000US", ("state", "county")),),
        name=name,
    )


def tract_case(state: str = "44", counties: Optional[dict] = None, *, variables: Sequence[str] = ("B01001_001E",),
               product: ProductRef = ACS5_2023, name: str = "tracts") -> Case:
    """Every tract of ``state``, found by listing its counties first:
    ``counties`` maps a county code to its number of tracts."""
    counties = counties or {"001": 3, "003": 4, "005": 2}
    target = Target(product=product, level=TRACT, measures=Variables(names=tuple(variables)))
    query = Query(targets=(target,), scope=(Clause(where={"state": state}),), options=Options(names=True))
    columns = set_columns(TRACT, variables, names=True)
    universe_names = tuple(variables) + ("NAME", "state", "county", "tract")
    rows = []
    for c, n in sorted(counties.items()):
        for k in range(n):
            tract = f"{(k + 1) * 100:06d}"
            rows.append(tuple(_value(state, c, j + k) for j in range(len(variables))) + (f"Tract {tract}, County {c}", state, c, tract))
    return Case(
        query,
        columns=(columns,),
        levels=((),),
        universes=(TableUniverse(universe_names, rows),),
        name=name,
    )


def wide_case(n_measures: int = 60, states: Optional[dict] = None, *, name: str = "wide") -> Case:
    """Counties with ``n_measures`` variables and ``GEO_ID``: more than one
    request carries, so every partition comes in chunks that are joined."""
    variables = tuple(f"B{k:05d}_001E" for k in range(n_measures))
    return county_case(states or {"10": ["001", "003", "005"]}, variables=variables, names=False, geoids=True, name=name)


def large_case(rows_per_vintage: int = 50_000, *, n_measures: int = 10, vintages: Sequence[int] = (2023,),
               counties: int = 10, name: str = "large") -> Case:
    """A generated table: tracts of one state, ``counties`` partitions per
    vintage, ``rows_per_vintage`` rows each, ``n_measures`` integer
    measures plus ``NAME`` and ``GEO_ID``. One target per vintage."""
    per_county = max(1, rows_per_vintage // counties)
    measures = tuple(f"B{k:05d}_001E" for k in range(n_measures))
    targets = tuple(
        Target(product=ProductRef(dataset="acs/acs5", vintage=v), level=TRACT, measures=Variables(names=measures))
        for v in vintages
    )
    county_codes = [f"{k + 1:03d}" for k in range(counties)]
    query = Query(targets=targets, scope=(Clause(where={"state": "06", "county": county_codes}),),
                  options=Options(names=True, geoids=True))
    columns = set_columns(TRACT, measures, names=True, geoids=True)

    def universe(v: int) -> SyntheticUniverse:
        return SyntheticUniverse(
            ("state", "county", "tract"),
            (1, counties, per_county),
            measures,
            value=lambda i, m, v=v: None if (i + len(m)) % 97 == 0 else str((i * 31 + v + len(m) * 7) % 250_000),
            geoid_prefix="1400000US",
            top=("06",),
        )

    universes = tuple(universe(v) for v in vintages)
    layout = IdentifierLayout("1400000US", ("state", "county", "tract"))
    return Case(query, columns=(columns,) * len(targets), levels=(("county",),) * len(targets), universes=universes,
                layouts=(layout,) * len(targets), name=name)


# --------------------------------------------------------------------------
# Recorded replies
# --------------------------------------------------------------------------


def _recordings(folder: Path) -> list:
    out = []
    for path in sorted(Path(folder).glob("*.json")):
        with open(path, encoding="utf-8") as f:
            out.append(json.load(f))
    return out


def _find(recordings: list, url_end: str, **params: str) -> Any:
    for r in recordings:
        if r.get("url", "").endswith(url_end) and all(r.get("params", {}).get(k) == v for k, v in params.items()):
            return r
    raise LookupError(f"no recording of {url_end} with {params}")


def recorded_cases(folder: Any) -> Scenario:
    """A scenario answered from recorded live replies of the ACS 5-year 2023
    product (the recordings under ``tests/unit/fixtures/recorded``):

    * ``"ri_tracts"``: the tracts of Rhode Island with ``NAME``, found by
      listing its counties first (the recorded county lookup, then the
      recorded tract reply of each county);
    * ``"de_counties"``: total population (``B01001_001E``) of Delaware's
      counties, with its declared type from the recorded variable list.
    """
    recs = _recordings(Path(folder))
    variables = _find(recs, "/2023/acs/acs5/variables.json")["body"]["variables"]
    population = variables["B01001_001E"]
    labels = {"B01001_001E": population.get("label")}

    lookup = _find(recs, "/2023/acs/acs5", get="NAME", **{"for": "county:*", "in": "state:44"})["body"]
    tract_rows = []
    for row in lookup[1:]:
        county = row[lookup[0].index("county")]
        reply = _find(recs, "/2023/acs/acs5", get="NAME", **{"for": "tract:*", "in": f"state:44 county:{county}"})["body"]
        h = reply[0]
        for r in reply[1:]:
            tract_rows.append((r[h.index("NAME")], r[h.index("state")], r[h.index("county")], r[h.index("tract")]))
    tract_target = Target(product=ACS5_2023, level=TRACT, measures=Variables(names=("NAME",)))
    tract_query = Query(targets=(tract_target,), scope=(Clause(where={"state": "44"}),))
    tract_columns = (
        Column(index=0, name="NAME", role="name", declared_type="string"),
        Column(index=1, name="state", role="geography"),
        Column(index=2, name="county", role="geography"),
        Column(index=3, name="tract", role="geography"),
    )
    tracts = Case(
        tract_query,
        columns=(tract_columns,),
        levels=((),),
        universes=(TableUniverse(("NAME", "state", "county", "tract"), tract_rows),),
        name="ri_tracts",
    )

    de = _find(recs, "/2023/acs/acs5", get="B01001_001E", **{"for": "county:*", "in": "state:10"})["body"]
    county_target = Target(product=ACS5_2023, level=COUNTY, measures=Variables(names=("B01001_001E",)))
    county_query = Query(targets=(county_target,), scope=(Clause(where={"state": "10"}),))
    declared = population.get("predicateType")
    counties = Case(
        county_query,
        columns=(set_columns(COUNTY, ("B01001_001E",), types={"B01001_001E": declared}, labels=labels),),
        levels=(("state",),),
        universes=(TableUniverse(tuple(de[0]), [tuple(r) for r in de[1:]]),),
        name="de_counties",
    )

    product = ProductRecord.make(ref=ACS5_2023, title="American Community Survey: 5-Year Estimates: Detailed Tables 5-Year")
    levels = (
        LevelRecord(product=ACS5_2023, level=STATE),
        LevelRecord(product=ACS5_2023, level=COUNTY, wildcard=("state",), optional_with_wildcard_for="state"),
        LevelRecord(product=ACS5_2023, level=TRACT, wildcard=("county",), optional_with_wildcard_for="county"),
    )
    records = tuple(
        VariableRecord(product=ACS5_2023, name=n, label=v.get("label", ""), concept=v.get("concept"),
                       groups=(v["group"],) if v.get("group") not in (None, "N/A") else (),
                       declared_type=v.get("predicateType") if v.get("predicateType") in ("int", "float", "string") else None)
        for n, v in sorted(variables.items())
        if n in ("B01001_001E", "NAME", "GEO_ID")
    )
    return Scenario(tracts, counties, products=(product,), levels=levels, variables=records)
