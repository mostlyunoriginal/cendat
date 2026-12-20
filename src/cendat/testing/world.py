"""The world the acceptance exercise asks about, and its expected answers.

Engine-neutral and plain: nothing here knows how an engine resolves,
plans, batches, checks or stores anything. A :class:`World` is a small
enumerated geography (states, counties, tracts) with the rows each product
holds for each place, the boundaries that exist, and which parent levels
the API lets stay a wildcard. Every harness answers its engine's requests
from one; :func:`expected_answer` answers a query from one by brute force.

**Expected answers.** For each target of a query: the places it asks for
(every place of the target's level in the world, and every place a clause
names outright whether or not it exists, kept if some clause that applies
to the target contains it), the places a clause named explicitly, the rows
those places hold (a multiset: a place of a microdata-like product holds
identical rows that count separately), the column names in order, and the
identifiers of the rows that have a boundary when boundaries are asked for.
A clause applies to a target when every level it names is the target's
level or one of its parents and, when it lists levels, the target's level
is among them (in every product that has that level). Columns are the
target's measures as listed, then ``NAME`` when the options ask for it,
``GEO_ID`` when they ask for it or for boundaries (boundaries are joined to
rows by it), then the geography, outermost first.

The named cases (:data:`CASE_NAMES`, :func:`case_query`) are the queries
the exercise runs by name; generated cases build their own queries over the
same world.
"""

from __future__ import annotations

import itertools
import json
import zlib
from dataclasses import dataclass, field
from typing import Any, Optional

from cendat.contracts import (
    ALL,
    Clause,
    Feature,
    LevelRef,
    Options,
    ProductRef,
    Query,
    Target,
    Variables,
)

ACS5_2022 = ProductRef(dataset="acs/acs5", vintage=2022)
ACS5_2023 = ProductRef(dataset="acs/acs5", vintage=2023)
#: A microdata-like product: some places hold identical rows, each a
#: separate observation.
MICRO = ProductRef(dataset="test/micro", vintage=2023)
#: A product with many tracts, for paging and the combined view.
LARGE_2022 = ProductRef(dataset="test/large", vintage=2022)
LARGE_2023 = ProductRef(dataset="test/large", vintage=2023)

STATE = LevelRef(name="state", sumlev="040", requires=())
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
LEVELS = {"state": STATE, "county": COUNTY, "tract": TRACT}

#: Three states, two to four counties each, one to three tracts per county.
GEOGRAPHY = {
    "10": {"001": ("000100", "000200"), "003": ("000100", "000200", "000300"), "005": ("000100",)},
    "44": {"001": ("000100", "000200"), "003": ("000100",), "005": ("000100", "000200"), "007": ("000100", "000400")},
    "72": {"001": ("000100",), "009": ("000100", "000200")},
}

#: Places of the microdata-like product that hold two identical rows.
REPEATED = frozenset({("44", "003"), ("44", "007")})

#: The boundaries that do not exist: (product, GEO_ID).
NO_BOUNDARY = frozenset({(ACS5_2022, "0500000US72009")})

#: The named cases, by name (see :func:`case_query`).
CASE_NAMES = (
    "counties",
    "counties_listed",
    "batches",
    "tracts",
    "tracts_two_states",
    "tracts_nowhere",
    "asserted",
    "wide",
    "geometry",
    "boundary_gap",
    "micro",
    "app",
    "large",
)

WIDE_MEASURES = tuple(f"B{k:05d}_001E" for k in range(1, 8))
POPULATION = ("B01001_001E", "B01001_002E")


def _cell(product: ProductRef, place: tuple, measure: str) -> Optional[str]:
    h = zlib.crc32(f"{product.dataset}@{product.vintage}|{'/'.join(place)}|{measure}".encode("utf-8"))
    return None if h % 17 == 0 else str(h % 1_000_000)


def _square(geoid: str, x: float, y: float, size: float = 0.01) -> Feature:
    ring = [[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]
    geojson = json.dumps({"type": "Polygon", "coordinates": [ring]}, separators=(",", ":"))
    return Feature(geoid=geoid, geojson=geojson, bounds=(x, y, x + size, y + size))


@dataclass(frozen=True)
class World:
    """The geography and data every harness answers from.

    ``geography`` maps a state to its counties and each county to its
    tracts. ``large_tracts`` is the number of tracts in each of eight
    counties of state ``06`` in the large products. ``wildcard`` names, per
    level, the parents the API lets stay a wildcard (a county under every
    state); every other parent must be listed first."""

    geography: dict = field(default_factory=lambda: GEOGRAPHY)
    large_tracts: int = 1875
    repeated: frozenset = REPEATED
    no_boundary: frozenset = NO_BOUNDARY
    wildcard: dict = field(default_factory=lambda: {"state": (), "county": ("state",), "tract": ()})

    # -- places -------------------------------------------------------------

    def _tree(self, product: ProductRef) -> dict:
        if product.dataset == "test/large":
            tracts = tuple(f"{k:06d}" for k in range(1, self.large_tracts + 1))
            return {"06": {f"{c:03d}": tracts for c in range(1, 9)}}
        return self.geography

    def levels_of(self, product: ProductRef) -> tuple:
        """The level names the product has data for."""
        if product.dataset == "test/micro":
            return ("county",)
        if product.dataset == "test/large":
            return ("tract",)
        return ("state", "county", "tract")

    def places(self, product: ProductRef, level: str) -> tuple:
        """Every place of ``level`` the product has, as code tuples
        (outermost first), sorted."""
        if level not in self.levels_of(product):
            return ()
        tree = self._tree(product)
        if level == "state":
            return tuple((s,) for s in sorted(tree))
        if level == "county":
            return tuple((s, c) for s in sorted(tree) for c in sorted(tree[s]))
        return tuple((s, c, t) for s in sorted(tree) for c in sorted(tree[s]) for t in tree[s][c])

    def children(self, product: ProductRef, path: tuple) -> tuple:
        """The codes listed one level below ``path`` (explicit codes,
        outermost first)."""
        node: Any = self._tree(product)
        for code in path:
            if not isinstance(node, dict) or code not in node:
                return ()
            node = node[code]
        return tuple(sorted(node)) if isinstance(node, (dict, tuple)) else ()

    # -- rows ---------------------------------------------------------------

    @staticmethod
    def geoid(level: LevelRef, place: tuple) -> str:
        return f"{level.sumlev}0000US{''.join(place)}"

    @staticmethod
    def name(level: LevelRef, place: tuple) -> str:
        return f"{level.name.title()} {'/'.join(place)}"

    def copies(self, product: ProductRef, place: tuple) -> int:
        """How many identical rows the place holds (two for a repeated place
        of the microdata-like product)."""
        return 2 if product.dataset == "test/micro" and place in self.repeated else 1

    def row(self, product: ProductRef, level: LevelRef, place: tuple, columns: tuple) -> tuple:
        """One row of the place, with ``columns`` (any measure name, ``NAME``,
        ``GEO_ID`` and the geography)."""
        geo = dict(zip(level.hierarchy, place))
        out = []
        for c in columns:
            if c in geo:
                out.append(geo[c])
            elif c == "NAME":
                out.append(self.name(level, place))
            elif c == "GEO_ID":
                out.append(self.geoid(level, place))
            else:
                out.append(_cell(product, place, c))
        return tuple(out)

    def feature(self, product: ProductRef, level: LevelRef, place: tuple) -> Optional[Feature]:
        """The place's boundary, or None where it does not exist."""
        if place not in self.places(product, level.name):
            return None
        geoid = self.geoid(level, place)
        if (product, geoid) in self.no_boundary:
            return None
        n = int("".join(place)) % 10_007
        return _square(geoid, -100.0 + (n % 101) * 0.02, 30.0 + (n // 101) * 0.02)


# --------------------------------------------------------------------------
# Expected answers
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetExpected:
    """What one target of a query should give.

    ``hierarchy`` names the positions of a place (parents, then the level);
    ``universe`` is every place the check enumerates (the world's places of
    the level and the places a clause names outright); ``places`` those the
    query asks for; ``named`` those a clause named explicitly; ``rows`` the
    expected rows (sorted, repeats included) with ``columns`` in order;
    ``geoids`` the identifiers of the expected rows that have a boundary
    (empty when boundaries are not asked for); ``complete_possible`` whether
    every expected row has a boundary when boundaries are asked for."""

    target: int
    product: ProductRef
    level: str
    hierarchy: tuple
    universe: frozenset
    places: frozenset
    named: frozenset
    columns: tuple
    rows: tuple
    geoids: frozenset
    geometry: bool
    complete_possible: bool


@dataclass(frozen=True)
class Expected:
    """The expected answer of a named case: one entry per target, in the
    query's order."""

    name: str
    query: Query
    targets: tuple

    @property
    def complete_possible(self) -> bool:
        return all(t.complete_possible for t in self.targets)


def _applies(clause: Clause, level: LevelRef) -> bool:
    keys = [name for name, _ in clause.where]
    if any(k not in level.hierarchy for k in keys):
        return False
    return clause.levels is None or any(lv == level for lv in clause.levels)


def _contains(clause: Clause, hierarchy: tuple, place: tuple) -> bool:
    where = dict(clause.where)
    for name, code in zip(hierarchy, place):
        wanted = where.get(name, ALL)
        if wanted is not ALL and code not in wanted:
            return False
    return True


def expected_answer(world: World, name: str, query: Query) -> Expected:
    """The expected answer to ``query`` over ``world``, by brute force."""
    targets = []
    for t, target in enumerate(query.targets):
        level = target.level
        hierarchy = tuple(level.hierarchy)
        clauses = [c for c in query.scope if _applies(c, level)]
        places = set(world.places(target.product, level.name))
        named = set()
        for c in clauses:
            where = dict(c.where)
            lists = [where.get(n, ALL) for n in hierarchy]
            if all(v is not ALL for v in lists):
                named.update(itertools.product(*lists))
        universe = frozenset(places | named)
        region = frozenset(p for p in universe if any(_contains(c, hierarchy, p) for c in clauses))
        measures = tuple(target.measures.names)
        identifiers = query.options.geoids or query.options.geometry
        columns = measures + (("NAME",) if query.options.names else ()) + (("GEO_ID",) if identifiers else ()) + hierarchy
        real = sorted(p for p in region if p in places)
        rows = []
        for p in real:
            rows.extend([world.row(target.product, level, p, columns)] * world.copies(target.product, p))
        geoids = frozenset()
        possible = True
        if query.options.geometry:
            geoids = frozenset(world.geoid(level, p) for p in real if world.feature(target.product, level, p) is not None)
            possible = len(geoids) == len(real)
        targets.append(
            TargetExpected(
                target=t, product=target.product, level=level.name, hierarchy=hierarchy, universe=universe,
                places=region, named=frozenset(named & region), columns=columns,
                rows=tuple(sorted(rows, key=lambda r: tuple("" if c is None else c for c in r))),
                geoids=geoids, geometry=query.options.geometry, complete_possible=possible,
            )
        )
    return Expected(name=name, query=query, targets=tuple(targets))


# --------------------------------------------------------------------------
# The named cases
# --------------------------------------------------------------------------


def _target(product: ProductRef, level: LevelRef, measures: tuple = POPULATION) -> Target:
    return Target(product=product, level=level, measures=Variables(names=measures))


def case_query(name: str) -> Query:
    """The query of a named case:

    * ``counties``: every county of states 10 and 44, with names and
      identifiers;
    * ``counties_listed``: listed counties, among them ``999``, which does
      not exist;
    * ``batches``: listed counties under three states, one batch each;
    * ``tracts``: every tract of state 44, its counties listed first;
    * ``tracts_two_states``: every tract of states 10 and 44;
    * ``tracts_nowhere``: the tracts of state 99, which has none;
    * ``asserted``: every county of state 10, and county 003 of it named
      again (an assertion);
    * ``wide``: seven measures of the counties of state 10, for runs whose
      plan policy allows three columns to a request;
    * ``geometry``: counties of states 10 and 44 with boundaries;
    * ``boundary_gap``: counties of state 72 in 2022 with boundaries, one of
      which does not exist;
    * ``micro``: the microdata-like product's counties of state 44, some
      holding identical rows;
    * ``app``: counties and tracts of states 10 and 44, in 2022 and 2023,
      2023 with a measure 2022 lacks, with boundaries;
    * ``large``: two vintages of the large product's tracts.
    """
    names = Options(names=True, geoids=True)
    if name == "counties":
        return Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": ["10", "44"]}),), options=names)
    if name == "counties_listed":
        scope = (Clause(where={"state": "10", "county": ["001", "003", "999"]}), Clause(where={"state": "44", "county": ["001", "005"]}))
        return Query(targets=(_target(ACS5_2023, COUNTY),), scope=scope, options=names)
    if name == "batches":
        scope = (
            Clause(where={"state": "10", "county": ["001", "003"]}),
            Clause(where={"state": "44", "county": ["001", "003", "005"]}),
            Clause(where={"state": "72", "county": ["001", "009"]}),
        )
        return Query(targets=(_target(ACS5_2023, COUNTY),), scope=scope, options=names)
    if name == "tracts":
        return Query(targets=(_target(ACS5_2023, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": "44"}),), options=names)
    if name == "tracts_two_states":
        return Query(targets=(_target(ACS5_2023, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": ["10", "44"]}),),
                     options=names)
    if name == "tracts_nowhere":
        return Query(targets=(_target(ACS5_2023, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": "99"}),), options=names)
    if name == "asserted":
        scope = (Clause(where={"state": "10"}), Clause(where={"state": "10", "county": "003"}))
        return Query(targets=(_target(ACS5_2023, COUNTY),), scope=scope, options=names)
    if name == "wide":
        return Query(targets=(_target(ACS5_2023, COUNTY, WIDE_MEASURES),), scope=(Clause(where={"state": "10"}),),
                     options=Options(geoids=True))
    if name == "geometry":
        return Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": ["10", "44"]}),),
                     options=Options(names=True, geometry=True))
    if name == "boundary_gap":
        return Query(targets=(_target(ACS5_2022, COUNTY),), scope=(Clause(where={"state": "72"}),),
                     options=Options(names=True, geometry=True))
    if name == "micro":
        return Query(targets=(_target(MICRO, COUNTY, ("P0001",)),), scope=(Clause(where={"state": "44"}),), options=names)
    if name == "app":
        targets = (
            _target(ACS5_2022, COUNTY, POPULATION),
            _target(ACS5_2023, COUNTY, POPULATION + ("B01001_003E",)),
            _target(ACS5_2022, TRACT, ("B01001_001E",)),
            _target(ACS5_2023, TRACT, ("B01001_001E", "B01001_003E")),
        )
        return Query(targets=targets, scope=(Clause(where={"state": ["10", "44"]}),), options=Options(names=True, geometry=True))
    if name == "large":
        measures = tuple(f"B{k:05d}_001E" for k in range(1, 9))
        counties = [f"{k:03d}" for k in range(1, 9)]
        targets = tuple(_target(p, TRACT, measures) for p in (LARGE_2022, LARGE_2023))
        return Query(targets=targets, scope=(Clause(where={"state": "06", "county": counties}),), options=names)
    raise KeyError(f"no case called {name!r}")
