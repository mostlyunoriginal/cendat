"""The world the acceptance exercise asks about, and its expected answers.

Engine-neutral and plain: nothing here knows how an engine resolves,
plans, batches, checks or stores anything. A :class:`World` is a small
enumerated geography (states, counties, tracts) and the **facts** stored
about it: which products exist and what kind each is, which levels,
variables and groups each has, the value of each cell, each place's name
and identifier, how many identical rows a microdata place holds, which
parent levels the API lets stay a wildcard, and the boundary of each place
in each vintage's boundary layers.

Two parties read those facts, each with its own code:

* the fake Census API (:mod:`cendat.testing.fake_api`) answers a request,
  as received, by selecting, projecting, ordering and shaping a reply;
* :func:`expected_answer` answers a query by brute force: it enumerates
  every place, decides which the query asks for, and writes out the rows
  and boundaries the result must hold. It never calls the fake API's
  routines.

A mistake in the stored facts would agree on both sides; the hand-written
answers in the tests check the facts themselves.

**Expected answers.** For each target of a query: the places it asks for
(every place of the target's level in the world, and every place a clause
names outright whether or not it exists, kept if some clause that applies
to the target contains it), the places a clause named explicitly, the rows
those places hold (a multiset: a place of a microdata product holds
identical rows that count separately), the column names in order, and the
boundaries (identifier, geometry, bounds) of the rows that have one when
boundaries are asked for. A clause applies to a target when every level it
names is the target's level or one of its parents and, when it lists
levels, the target's level is among them. Columns: for variables, the
names as listed, then ``NAME`` when the options ask for it, ``GEO_ID`` when
they ask for it or for boundaries; for a group, its members sorted by name,
then ``GEO_ID`` for boundaries when it is not a member; last the geography,
outermost first.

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
    Group,
    LevelRecord,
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
#: An aggregate product whose tracts need their county named (no parent of
#: a tract may stay a wildcard, as a block group's tract must be named in
#: the real service): an engine lists the counties before it asks for
#: their tracts.
LISTED = ProductRef(dataset="test/listed", vintage=2023)
#: An aggregate product without a ``NAME`` column (as 217 products of the
#: real service have none), whose tracts need their county named: a listing
#: of its counties must ask for a column it has (``GEO_ID``).
UNNAMED = ProductRef(dataset="test/unnamed", vintage=2023)
#: Every product of the world, and its kind.
PRODUCTS = {ACS5_2022: "aggregate", ACS5_2023: "aggregate", MICRO: "microdata", LARGE_2022: "aggregate",
            LARGE_2023: "aggregate", LISTED: "aggregate", UNNAMED: "aggregate"}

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

#: Places of the microdata product that hold two identical rows.
REPEATED = frozenset({("44", "003"), ("44", "007")})

#: Boundaries that do not exist: (vintage, GEO_ID).
NO_BOUNDARY = frozenset({(2022, "0500000US72009")})

#: The boundary layer of each level in a vintage's boundary service.
BOUNDARY_LAYERS = {"state": 80, "county": 82, "tract": 8}
#: The vintages that have a boundary service.
BOUNDARY_VINTAGES = (2022, 2023)

#: The named cases, by name (see :func:`case_query`).
CASE_NAMES = (
    "counties",
    "counties_listed",
    "batches",
    "tracts",
    "tracts_two_states",
    "tracts_nowhere",
    "tracts_open",
    "tracts_named",
    "asserted",
    "wide",
    "many",
    "group",
    "geometry",
    "boundary_gap",
    "micro",
    "two_products",
    "app",
    "large",
    "tracts_unnamed",
)

#: Seventy measures of the ACS products: more than one request may carry.
SERIES = tuple(f"B{k:05d}_001E" for k in range(1, 71))
WIDE_MEASURES = SERIES[:7]
POPULATION = ("B01001_001E", "B01001_002E")
#: A variable whose name has the shape of a key: the exercise gives the
#: engine this text as its key while a run that asks for it is held.
KEY_LIKE_VARIABLE = "fedcba9876543210fedcba9876543210"
MICRO_MEASURES = ("P0001", "P0002", "P0003")
GROUP = "B01001"


def _cell(product: ProductRef, place: tuple, measure: str) -> Optional[str]:
    h = zlib.crc32(f"{product.dataset}@{product.vintage}|{'/'.join(place)}|{measure}".encode("utf-8"))
    return None if h % 17 == 0 else str(h % 1_000_000)


@dataclass(frozen=True)
class World:
    """The geography and the facts every fake service answers from.

    ``geography`` maps a state to its counties and each county to its
    tracts. ``large_tracts`` is the number of tracts in each of eight
    counties of state ``06`` in the large products. ``wildcard`` names, per
    level, the parents the API lets stay a wildcard; every other parent must
    be named. By default it is what ACS 5-year 2023 says of its levels
    (recorded ``api_data_2023_acs_acs5_geography_json_525bb63284.json``: a
    county under every state, a tract under every county of a named state).
    ``product_wildcard`` overrides it for one product's levels: the
    microdata product lets no parent of a county stay open, and the listed
    product (:data:`LISTED`) and the product without names
    (:data:`UNNAMED`) no parent of a tract. Each product's level
    records (:meth:`level_record`) are the one statement of these rules:
    the fake services enforce them and the engines' catalog reads them.
    ``repeated`` names the places of the microdata product that hold
    ``repeat`` identical rows (records) each; a microdata world whose every
    state is repeated answers a listing of its states with each state
    ``repeat`` times, as the real service names a place once per record."""

    geography: dict = field(default_factory=lambda: GEOGRAPHY)
    large_tracts: int = 1875
    repeated: frozenset = REPEATED
    repeat: int = 2
    no_boundary: frozenset = NO_BOUNDARY
    wildcard: dict = field(default_factory=lambda: {"state": (), "county": ("state",), "tract": ("county",)})
    product_wildcard: dict = field(default_factory=lambda: {MICRO: {"county": ()}, LISTED: {"tract": ()},
                                                            UNNAMED: {"tract": ()}})
    _cache: dict = field(default_factory=dict, compare=False, repr=False)

    def _cached(self, key: tuple, make: Any) -> Any:
        try:
            return self._cache[key]
        except KeyError:
            value = self._cache[key] = make()
            return value

    # -- products, levels, variables and groups --------------------------------

    @property
    def products(self) -> tuple:
        """Every product of the world."""
        return tuple(PRODUCTS)

    @staticmethod
    def kind(product: ProductRef) -> Optional[str]:
        """``aggregate`` or ``microdata``; None for a product the world does
        not hold."""
        return PRODUCTS.get(product)

    def levels_of(self, product: ProductRef) -> tuple:
        """The level names the product has data for."""
        if product not in PRODUCTS:
            return ()
        if product.dataset == "test/micro":
            return ("state", "county")
        return ("state", "county", "tract")

    def variables(self, product: ProductRef) -> tuple:
        """The product's variables, as its variable list gives them (the
        identifiers ``NAME`` and ``GEO_ID`` are offered besides)."""
        if product.dataset == "acs/acs5":
            extra = ("B01001_003E", KEY_LIKE_VARIABLE) if product.vintage == 2023 else ()
            return SERIES + POPULATION + extra
        if product.dataset == "test/large":
            return SERIES[:8]
        if product.dataset == "test/micro":
            return MICRO_MEASURES
        if product in (LISTED, UNNAMED):
            return POPULATION
        return ()

    @staticmethod
    def identifiers(product: ProductRef) -> tuple:
        """The identifier columns a product offers (the product without
        names only ``GEO_ID``)."""
        if product == UNNAMED:
            return ("GEO_ID",)
        return ("NAME", "GEO_ID") if product in PRODUCTS else ()

    def groups(self, product: ProductRef) -> dict:
        """The product's groups: each name and its members as the group's
        own metadata lists them (not sorted)."""
        if product.dataset != "acs/acs5":
            return {}
        members = ("NAME", "B01001_002E", "GEO_ID", "B01001_001E")
        if product.vintage == 2023:
            members += ("B01001_003E",)
        return {GROUP: members}

    def wildcards(self, product: ProductRef, level: str) -> tuple:
        """The parents of ``level`` that ``product`` lets stay a wildcard."""
        own = self.product_wildcard.get(product, {})
        return tuple(own[level]) if level in own else tuple(self.wildcard.get(level, ()))

    def level_record(self, product: ProductRef, level: str) -> LevelRecord:
        """The record of one level of a product: its parents and those it
        lets stay a wildcard, as its geography metadata states them. The
        fake services enforce it; the engines' catalog is made from it."""
        wild = self.wildcards(product, level)
        return LevelRecord(product=product, level=LEVELS[level], wildcard=wild,
                           optional_with_wildcard_for=wild[-1] if wild else None)

    def has_variable(self, product: ProductRef, name: str) -> bool:
        return name in self.variables(product) or name in self.identifiers(product)

    # -- places --------------------------------------------------------------

    def tree(self, product: ProductRef) -> dict:
        """The product's geography: states, their counties, their tracts."""
        if product.dataset == "test/large":
            tracts = tuple(f"{k:06d}" for k in range(1, self.large_tracts + 1))
            return {"06": {f"{c:03d}": tracts for c in range(1, 9)}}
        return self.geography if product in PRODUCTS else {}

    def boundary_tree(self, vintage: int) -> dict:
        """The geography of a vintage's boundary layers: every place of
        every product of that vintage."""
        return self._cached(("tree", vintage), lambda: self._boundary_tree(vintage))

    def _boundary_tree(self, vintage: int) -> dict:
        out: dict = {}
        for product in PRODUCTS:
            if product.vintage != vintage:
                continue
            for s, counties in self.tree(product).items():
                own = out.setdefault(s, {})
                for c, tracts in counties.items():
                    own[c] = tuple(sorted(set(own.get(c, ())) | set(tracts)))
        return out

    def places(self, product: ProductRef, level: str) -> tuple:
        """Every place of ``level`` the product has, as code tuples
        (outermost first), sorted."""
        if level not in self.levels_of(product):
            return ()
        return self._cached(("places", product, level), lambda: _places(self.tree(product), level))

    def has_place(self, product: ProductRef, level: str, place: tuple) -> bool:
        """Whether the product has the place at ``level``."""
        return place in self._cached(("place-set", product, level), lambda: frozenset(self.places(product, level)))

    def children(self, product: ProductRef, path: tuple) -> tuple:
        """The codes listed one level below ``path`` (explicit codes,
        outermost first)."""
        node: Any = self.tree(product)
        for code in path:
            if not isinstance(node, dict) or code not in node:
                return ()
            node = node[code]
        return tuple(sorted(node)) if isinstance(node, (dict, tuple)) else ()

    # -- facts of a place ----------------------------------------------------

    @staticmethod
    def geoid(level: LevelRef, place: tuple) -> str:
        return f"{level.sumlev}0000US{''.join(place)}"

    @staticmethod
    def name(level: LevelRef, place: tuple) -> str:
        return f"{level.name.title()} {'/'.join(place)}"

    @staticmethod
    def cell(product: ProductRef, place: tuple, measure: str) -> Optional[str]:
        """The value of one measure at one place."""
        return _cell(product, place, measure)

    def copies(self, product: ProductRef, place: tuple) -> int:
        """How many identical rows the place holds (``repeat`` for a
        repeated place of the microdata product)."""
        return self.repeat if self.kind(product) == "microdata" and place in self.repeated else 1

    def row(self, product: ProductRef, level: LevelRef, place: tuple, columns: tuple) -> tuple:
        """One row of the place, with ``columns`` (any measure name, ``NAME``,
        ``GEO_ID`` and the geography). For the expected answers only."""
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
                out.append(self.cell(product, place, c))
        return tuple(out)

    # -- boundaries ----------------------------------------------------------

    @staticmethod
    def boundary_service(vintage: int) -> Optional[str]:
        """The name of the vintage's boundary service, or None."""
        return f"tigerWMS_ACS{vintage}" if vintage in BOUNDARY_VINTAGES else None

    @staticmethod
    def boundary_layer(level: str) -> Optional[int]:
        """The layer of ``level`` in every boundary service, or None."""
        return BOUNDARY_LAYERS.get(level)

    def boundary(self, vintage: int, level: LevelRef, place: tuple) -> Optional[dict]:
        """The place's boundary in the vintage's layer, a GeoJSON geometry
        object (a fresh copy), or None where it has none."""
        if self.boundary_service(vintage) is None or level.name not in BOUNDARY_LAYERS:
            return None
        if place not in self._cached(("layer", vintage, level.name), lambda: frozenset(_places(self.boundary_tree(vintage), level.name))):
            return None
        if (vintage, self.geoid(level, place)) in self.no_boundary:
            return None
        n = int("".join(place)) % 10_007
        x = -100.0 + (n % 101) * 0.02 + (vintage - 2020) * 0.001
        y = 30.0 + (n // 101) * 0.02
        size = 0.01
        ring = [[x, y], [x + size, y], [x + size, y + size], [x, y + size], [x, y]]
        return {"type": "Polygon", "coordinates": [ring]}

    def feature(self, product: ProductRef, level: LevelRef, place: tuple) -> Optional[Feature]:
        """The boundary of a place of ``product``, as a feature, or None."""
        if not self.has_place(product, level.name, place):
            return None
        geometry = self.boundary(product.vintage, level, place)
        if geometry is None:
            return None
        ring = geometry["coordinates"][0]
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        return Feature(geoid=self.geoid(level, place), geojson=json.dumps(geometry, separators=(",", ":")),
                       bounds=(min(xs), min(ys), max(xs), max(ys)))


def _places(tree: dict, level: str) -> tuple:
    if level == "state":
        return tuple((s,) for s in sorted(tree))
    if level == "county":
        return tuple((s, c) for s in sorted(tree) for c in sorted(tree[s]))
    if level == "tract":
        return tuple((s, c, t) for s in sorted(tree) for c in sorted(tree[s]) for t in tree[s][c])
    return ()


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
    (empty when boundaries are not asked for) and ``boundaries`` each one's
    geometry (a GeoJSON object) and bounds; ``complete_possible`` whether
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
    boundaries: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Expected:
    """The expected answer of a case: one entry per target, in the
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


def expected_columns(world: World, query: Query, target: Target) -> tuple:
    """The columns a target's result set holds, in order (see the module
    docstring)."""
    hierarchy = tuple(target.level.hierarchy)
    if isinstance(target.measures, Group):
        names = sorted(world.groups(target.product).get(target.measures.name, ()))
        if query.options.geometry and "GEO_ID" not in names:
            names.append("GEO_ID")
        return tuple(n for n in names if n not in hierarchy) + hierarchy
    names = list(target.measures.names)
    if query.options.names:
        names.append("NAME")
    if query.options.geoids or query.options.geometry:
        names.append("GEO_ID")
    return tuple(dict.fromkeys(n for n in names if n not in hierarchy)) + hierarchy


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
        columns = expected_columns(world, query, target)
        real = sorted(p for p in region if p in places)
        rows = []
        for p in real:
            rows.extend([world.row(target.product, level, p, columns)] * world.copies(target.product, p))
        boundaries = {}
        possible = True
        if query.options.geometry:
            for p in real:
                geometry = world.boundary(target.product.vintage, level, p)
                if geometry is None:
                    continue
                ring = geometry["coordinates"][0]
                bounds = (min(q[0] for q in ring), min(q[1] for q in ring), max(q[0] for q in ring), max(q[1] for q in ring))
                boundaries[world.geoid(level, p)] = (geometry, bounds)
            possible = len(boundaries) == len(real)
        targets.append(
            TargetExpected(
                target=t, product=target.product, level=level.name, hierarchy=hierarchy, universe=universe,
                places=region, named=frozenset(named & region), columns=columns,
                rows=tuple(sorted(rows, key=lambda r: tuple("" if c is None else c for c in r))),
                geoids=frozenset(boundaries), geometry=query.options.geometry, complete_possible=possible,
                boundaries=boundaries,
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
    * ``tracts``: every tract of state 44 in the listed product, its
      counties listed first;
    * ``tracts_two_states``: every tract of states 10 and 44, likewise;
    * ``tracts_nowhere``: the tracts of state 99, which has none, likewise;
    * ``tracts_open``: every tract of state 44 in ACS 5-year 2023, whose
      tracts let the county stay a wildcard;
    * ``tracts_named``: tract ``000100`` of every county of state 44 in ACS
      5-year 2023 (a code under a wildcard parent is refused, so the
      counties are listed);
    * ``asserted``: every county of state 10, and county 003 of it named
      again (an assertion);
    * ``wide``: seven measures of the counties of state 10, for runs whose
      plan policy allows three columns to a request;
    * ``many``: sixty measures of the counties of state 44, more than one
      request may carry;
    * ``group``: the group ``B01001`` of the counties of state 10, with
      boundaries;
    * ``geometry``: counties of states 10 and 44 with boundaries;
    * ``boundary_gap``: counties of state 72 in 2022 with boundaries, one of
      which does not exist;
    * ``micro``: the microdata product's counties of state 44, some
      holding identical rows;
    * ``two_products``: every county, in ACS 5-year 2023 (which lets the
      state stay open) and in the microdata product (which does not: its
      states are listed first);
    * ``app``: counties and tracts of states 10 and 44, in 2022 and 2023,
      2023 with a measure 2022 lacks, with boundaries;
    * ``large``: two vintages of the large product's tracts;
    * ``tracts_unnamed``: every tract of state 44 in the product without
      names (its counties are listed first, by a column it has), with
      identifiers.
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
        return Query(targets=(_target(LISTED, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": "44"}),), options=names)
    if name == "tracts_two_states":
        return Query(targets=(_target(LISTED, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": ["10", "44"]}),),
                     options=names)
    if name == "tracts_nowhere":
        return Query(targets=(_target(LISTED, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": "99"}),), options=names)
    if name == "tracts_open":
        return Query(targets=(_target(ACS5_2023, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": "44"}),), options=names)
    if name == "tracts_named":
        return Query(targets=(_target(ACS5_2023, TRACT, ("B01001_001E",)),),
                     scope=(Clause(where={"state": "44", "tract": "000100"}),), options=names)
    if name == "asserted":
        scope = (Clause(where={"state": "10"}), Clause(where={"state": "10", "county": "003"}))
        return Query(targets=(_target(ACS5_2023, COUNTY),), scope=scope, options=names)
    if name == "wide":
        return Query(targets=(_target(ACS5_2023, COUNTY, WIDE_MEASURES),), scope=(Clause(where={"state": "10"}),),
                     options=Options(geoids=True))
    if name == "many":
        return Query(targets=(_target(ACS5_2023, COUNTY, SERIES[:60]),), scope=(Clause(where={"state": "44"}),), options=names)
    if name == "group":
        target = Target(product=ACS5_2023, level=COUNTY, measures=Group(name=GROUP))
        return Query(targets=(target,), scope=(Clause(where={"state": "10"}),), options=Options(geometry=True))
    if name == "geometry":
        return Query(targets=(_target(ACS5_2023, COUNTY),), scope=(Clause(where={"state": ["10", "44"]}),),
                     options=Options(names=True, geometry=True))
    if name == "boundary_gap":
        return Query(targets=(_target(ACS5_2022, COUNTY),), scope=(Clause(where={"state": "72"}),),
                     options=Options(names=True, geometry=True))
    if name == "micro":
        return Query(targets=(_target(MICRO, COUNTY, ("P0001",)),), scope=(Clause(where={"state": "44"}),), options=names)
    if name == "two_products":
        targets = (_target(ACS5_2023, COUNTY, ("B01001_001E",)), _target(MICRO, COUNTY, ("P0001",)))
        return Query(targets=targets, scope=(Clause(where=()),), options=names)
    if name == "app":
        targets = (
            _target(ACS5_2022, COUNTY, POPULATION),
            _target(ACS5_2023, COUNTY, POPULATION + ("B01001_003E",)),
            _target(ACS5_2022, TRACT, ("B01001_001E",)),
            _target(ACS5_2023, TRACT, ("B01001_001E", "B01001_003E")),
        )
        return Query(targets=targets, scope=(Clause(where={"state": ["10", "44"]}),), options=Options(names=True, geometry=True))
    if name == "large":
        measures = SERIES[:8]
        counties = [f"{k:03d}" for k in range(1, 9)]
        targets = tuple(_target(p, TRACT, measures) for p in (LARGE_2022, LARGE_2023))
        return Query(targets=targets, scope=(Clause(where={"state": "06", "county": counties}),), options=names)
    if name == "tracts_unnamed":
        return Query(targets=(_target(UNNAMED, TRACT, ("B01001_001E",)),), scope=(Clause(where={"state": "44"}),),
                     options=Options(geoids=True))
    raise KeyError(f"no case called {name!r}")
