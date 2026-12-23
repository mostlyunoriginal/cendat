"""The demo: the app over the test kit's fake Census API. No Qt here.

``cendat-gui --demo`` runs the real engine (the test kit's
:class:`~cendat.testing.ReferenceEngine`) over a scenario defined here,
with the kit's fabricated key, a throwaway data directory and a keychain
held in memory: no network, no system keychain, nothing of the user's
touched. It is how the app is shown and pictured without a key.

The scenario's queries, offered on the home screen in place of the samples:

* **Large**: tracts of one state in two vintages, enough rows to scroll
  and sort;
* **Ends incomplete**: counties of two states, one state's data refused
  once (not retried automatically), so the result is incomplete and
  "Retry what failed" completes it;
* **Slow**: counties of many states, a few of whose requests are held until
  the run is cancelled (or the app closes), so a run can be watched and
  cancelled;
* **Quick**: total population of three counties.

The query pane works on the demo's catalog: the products, levels,
variables and groups of the test kit's world (acs/acs5 2022 and 2023, a
microdata product, a large product and two more), and a query built there
is answered from the world's facts, as the fake Census API answers it.
"""

from __future__ import annotations

import dataclasses
import threading
from typing import Any

from cendat.engine import CatalogMetadata, Credential
from cendat.contracts import GroupRecord, VariableRecord, Variables
from cendat.testing import TEST_KEY, Fatal, Gate, ReferenceEngine, Scenario, Stall, county_case, large_case
from cendat.testing.world import World
from cendat.testing.world_case import world_scenario

from .samples import Sample

#: How many runs of the slow query are held (each run consumes one hold per
#: held request).
SLOW_HOLDS = 50
SLOW_STATES = ("08", "09", "11")

#: Labels for the demo's columns, as the Census API's variable list gives
#: them (one of them long), so the table shows label over identifier.
LABELS = {
    "B01001_001E": "Total population",
    "B01001_002E": "Total population: Male",
    "B00000_001E": "Total population",
    "B00001_001E": "Total housing units",
    "B00002_001E": "Median household income in the past 12 months (in 2023 inflation-adjusted dollars)",
    "B00003_001E": "Median age",
    "B00004_001E": "Households",
    "B00005_001E": "Occupied housing units: Owner occupied",
    "B00006_001E": "Population 25 years and over: Bachelor's degree or higher",
    "B00007_001E": "Workers 16 years and over",
    "NAME": "Geographic area name",
    "GEO_ID": "Geography identifier",
}


#: Titles of the world's tables, as the pane shows them.
GROUP_TITLES = {"B01001": "Sex by age"}


def sample_variables(cases: tuple, known: tuple) -> tuple:
    """Catalog records of every variable the samples ask for, in every
    vintage they ask for it, that the world's catalog lacks: the demo
    checks a query's names against its own catalog, so a sample asking for
    a name it does not list would be refused."""
    have = {(v.product, v.name) for v in known}
    out: dict = {}
    for case in cases:
        for target in case.query.targets:
            if not isinstance(target.measures, Variables):
                continue
            for name in target.measures.names:
                key = (target.product, name)
                if key not in have and key not in out:
                    out[key] = VariableRecord(product=target.product, name=name, label=LABELS.get(name, name),
                                              declared_type="int")
    return tuple(out.values())


def with_labels(variables: tuple) -> tuple:
    """The catalog's records, each whose label only repeats its identifier
    (the world's catalog labels every variable ``Estimate!!<name>``) given
    its label from :data:`LABELS` where there is one: the pane's chips and
    suggestions then say what the table's columns say."""
    return tuple(dataclasses.replace(v, label=LABELS[v.name])
                 if v.name in LABELS and v.label in (v.name, f"Estimate!!{v.name}") else v for v in variables)


def labelled(case: Any) -> Any:
    """The case with its columns' labels set from :data:`LABELS`."""
    case.columns = tuple(
        tuple(dataclasses.replace(c, label=LABELS.get(c.name, c.label)) for c in columns) for columns in case.columns
    )
    return case


class _OneGeneration:
    """The demo's catalog as the real catalog's reader asks for it: a
    snapshot of one generation (the scenario's catalog never changes under
    a call), and the identifier columns a product offers."""

    def __init__(self, catalog: Any) -> None:
        self._catalog = catalog

    def snapshot(self) -> Any:
        return self

    def identifiers(self, product: Any, level: Any, *, cancel: Any = None) -> tuple:
        names = {r.name for r in self._catalog.variables(product, cancel=cancel)}
        return tuple(n for n in ("NAME", "GEO_ID") if n in names)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._catalog, name)


class CheckedMetadata:
    """The scenario's metadata source, with every name of a query checked
    first against the demo's catalog as the real catalog checks it
    (:class:`~cendat.engine.CatalogMetadata`): a product, level, group or
    variable the catalog lacks is refused, as the service refuses it."""

    def __init__(self, source: Any, catalog: Any) -> None:
        self._source = source
        self._catalog_source = CatalogMetadata(_OneGeneration(catalog), requires_key=source.requires_key)

    def facts(self, query: Any, *, cancel: Any = None) -> Any:
        self._catalog_source.facts(query, cancel=cancel)  # raises SelectionError with every problem
        return self._source.facts(query, cancel=cancel)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._source, name)


class DemoEngine(ReferenceEngine):
    """The test kit's engine over the demo's scenario, its metadata checked
    against the demo's catalog (:class:`CheckedMetadata`)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._metadata = CheckedMetadata(self._metadata, self.catalog)


class Demo:
    """The demo's scenario, its samples and its key check."""

    def __init__(self, *, large_rows: int = 50_000) -> None:
        self.gate = Gate("demo-slow", safety_net=False)
        large = large_case(large_rows, n_measures=8, vintages=(2022, 2023), counties=10, name="demo-large")
        incomplete = county_case({"12": ["001", "003", "005", "007"], "13": ["001", "003", "005"]}, name="demo-incomplete")
        incomplete.on("data", Fatal(), where={"state": "13"})
        slow_states = {f"{s:02d}": ["001", "003", "005"] for s in range(1, 9)}
        slow_states.update({s: ["001", "003"] for s in SLOW_STATES})
        slow = county_case(slow_states, name="demo-slow")
        for state in SLOW_STATES:
            slow.on("data", *[Stall(self.gate) for _ in range(SLOW_HOLDS)], where={"state": state})
        quick = county_case({"10": ["001", "003", "005"]}, variables=("B01001_001E",), name="demo-quick")
        self.cases = tuple(labelled(case) for case in (large, incomplete, slow, quick))
        world = world_scenario(World())
        groups = {(g, v.product) for v in world.variables for g in v.groups}
        self.scenario = Scenario(
            *self.cases, products=world.products, levels=world.levels,
            variables=with_labels(tuple(world.variables)) + sample_variables(self.cases, tuple(world.variables)),
            groups=tuple(GroupRecord(product=p, name=g, description=GROUP_TITLES.get(g, f"Table {g}"))
                         for g, p in sorted(groups, key=lambda x: (x[1].dataset, x[1].vintage, x[0]))),
            source=world.source)
        self.samples = (
            Sample("Large: tracts in two vintages", f"{2 * large_rows:,} rows · 8 measures · scroll and sort",
                   large.query, "Demo: large"),
            Sample("Ends incomplete", "One state's data is refused once; Retry what failed completes it",
                   incomplete.query, "Demo: incomplete"),
            Sample("Slow: cancel it", "A few requests are held until the run is cancelled", slow.query, "Demo: slow"),
            Sample("Quick: three counties", "Total population, three rows", quick.query, "Demo: quick"),
        )
        self._lock = threading.Lock()

    def engine(self, settings: Any = None) -> ReferenceEngine:
        kwargs = {} if settings is None else {"settings": settings}
        return DemoEngine(self.scenario, Credential(TEST_KEY), **kwargs)

    @staticmethod
    def check_key(credential: Credential) -> bool:
        """The demo's stand-in for the one request that checks a key: the
        kit's fabricated key is accepted, any other refused."""
        return credential.same_as(Credential(TEST_KEY))

    def release(self) -> None:
        """Let held requests go (at exit)."""
        self.gate.release()
