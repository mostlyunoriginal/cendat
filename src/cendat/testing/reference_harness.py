"""The acceptance harness for the reference engine.

:class:`ReferenceHarness` implements
:class:`~cendat.testing.harness.AcceptanceHarness` over a
:class:`~cendat.testing.ReferenceEngine`: each case's query becomes a
scenario :class:`~cendat.testing.Case` answered from the
:class:`~cendat.testing.world.World`, and every attempt the engine makes
passes through one intercept (:attr:`Case.intercept`) that describes it as a
:class:`~cendat.testing.harness.Sent`, records it, and answers it with the
first matching fault, if any. Sends on the wire are counted by a
:class:`~cendat.testing.engine.Wire` shared by every engine the harness
makes; the engines share one :class:`~cendat.engine.clock.VirtualClock`.
"""

from __future__ import annotations

import dataclasses
import threading
import zlib
from typing import Any, Optional

from cendat.contracts import ALL, EngineSettings, LevelRecord, ProductRecord, Query
from cendat.engine import Credential
from cendat.engine.checks import IdentifierLayout
from cendat.engine.clock import VirtualClock

from .builders import set_columns
from .engine import ReferenceEngine, Wire
from .harness import TEST_KEY, Fault, Sent
from .scenario import (
    Case,
    Drop,
    Empty,
    Fatal,
    Features,
    Gate,
    MissingFeatures,
    Retryable,
    Rows,
    Scenario,
    Stall,
    TableUniverse,
    TooLong,
)
from .world import (
    ACS5_2022,
    ACS5_2023,
    CASE_NAMES,
    LARGE_2022,
    LARGE_2023,
    LEVELS,
    MICRO,
    World,
    case_query,
    expected_answer,
)

PRODUCTS = (ACS5_2022, ACS5_2023, MICRO, LARGE_2022, LARGE_2023)


class _FaultHandle:
    """An injected fault: its gate holds a stalled send until lifted."""

    def __init__(self, fault: Fault) -> None:
        self.fault = fault
        self.gate = Gate(f"fault:{fault.kind}:{fault.behavior}")
        self.active = True
        self._hits = 0
        self._left = fault.times

    def __repr__(self) -> str:
        return f"FaultHandle({self.fault!r}, hits={self._hits}, active={self.active})"

    def take(self) -> None:
        """Count a send this fault answers. Called under the harness lock."""
        self._hits += 1
        if self._left is not None:
            self._left -= 1
            if self._left <= 0:
                self.active = False

    @property
    def hits(self) -> int:
        return self._hits

    @property
    def entered(self) -> bool:
        return self.gate.entered

    def wait_entered(self, timeout: float) -> bool:
        return self.gate.wait_entered(timeout)

    def lift(self) -> None:
        self.active = False
        self.gate.release()


class _CatalogHold:
    """Every catalog call waits at the gate until lifted."""

    def __init__(self, harness: "ReferenceHarness") -> None:
        self.gate = Gate("catalog")
        self._harness = harness

    @property
    def hits(self) -> int:
        return self.gate.entries

    @property
    def entered(self) -> bool:
        return self.gate.entered

    def wait_entered(self, timeout: float) -> bool:
        return self.gate.wait_entered(timeout)

    def lift(self) -> None:
        self.gate.release()
        self._harness._unhold(self)


def _path_of(in_: tuple) -> tuple:
    return tuple((name, ALL if codes is ALL else codes[0]) for name, codes in in_)


class ReferenceHarness:
    """The acceptance harness for :class:`~cendat.testing.ReferenceEngine`
    (see :class:`~cendat.testing.harness.AcceptanceHarness`, method by
    method). ``settings`` are the settings of :attr:`engine`."""

    def __init__(self, *, world: Optional[World] = None, settings: EngineSettings = EngineSettings(),
                 dispatcher_options: Any = None) -> None:
        self.world = world or World()
        self.clock = VirtualClock()
        self.wire = Wire()
        # The microdata-like product says so: its rows are not one per place.
        products = tuple(ProductRecord.make(ref=p, title=f"Test product {p.dataset}", kind="microdata" if p == MICRO else "aggregate")
                         for p in PRODUCTS)
        levels = tuple(
            LevelRecord(product=p, level=LEVELS[name], wildcard=self.world.wildcard[name])
            for p in PRODUCTS for name in self.world.levels_of(p)
        )
        self.scenario = Scenario(products=products, levels=levels)
        self._lock = threading.Lock()
        self._faults: list = []
        self._sends: list = []
        self._queries: dict = {}
        self._expected: dict = {}
        self._holds: list = []
        self._engines: list = []
        self._dispatcher_options = dispatcher_options
        self.engine = self.make_engine(settings)

    # -- cases ---------------------------------------------------------------

    def query(self, name: str) -> Query:
        if name not in self._queries:
            if name not in CASE_NAMES:
                raise KeyError(f"no case called {name!r}")
            self.add_case(name, case_query(name))
        return self._queries[name]

    def expected(self, name: str) -> Any:
        if name not in self._expected:
            self._expected[name] = expected_answer(self.world, name, self.query(name))
        return self._expected[name]

    def add_case(self, name: str, query: Query) -> None:
        if name in self._queries and self._queries[name] != query:
            raise ValueError(f"a case called {name!r} already has another query")
        self._queries[name] = query
        if self.scenario.case_for(query) is None:
            self.scenario.add(self._case(name, query))

    def _case(self, name: str, query: Query) -> Case:
        world = self.world
        columns, universes, levels, features, layouts = [], [], [], [], []
        for t in query.targets:
            level = t.level
            measures = tuple(t.measures.names)
            columns.append(set_columns(level, measures, names=query.options.names, geoids=query.options.geoids,
                                       geometry=query.options.geometry))
            names = measures + ("NAME", "GEO_ID") + tuple(level.hierarchy)
            rows = []
            boundaries = {}
            for place in world.places(t.product, level.name):
                rows.extend([world.row(t.product, level, place, names)] * world.copies(t.product, place))
                if query.options.geometry:
                    f = world.feature(t.product, level, place)
                    if f is not None:
                        boundaries[f.geoid] = f
            universes.append(TableUniverse(names, rows))
            levels.append(world.wildcard.get(level.name, ()))
            features.append(boundaries if query.options.geometry else None)
            layouts.append(IdentifierLayout(f"{level.sumlev}0000US", tuple(level.hierarchy)))
        # The microdata-like product is not qualified for asking its columns
        # in chunks: its rows are not unique by geography.
        chunking = [t.product != MICRO for t in query.targets]
        case = Case(query, columns=columns, universes=universes, levels=levels, features=features, layouts=layouts,
                    chunking=chunking, name=name)
        case.intercept = self._intercept
        return case

    # -- engines -------------------------------------------------------------

    def make_engine(self, settings: EngineSettings = EngineSettings()) -> ReferenceEngine:
        engine = ReferenceEngine(self.scenario, Credential(TEST_KEY), settings=settings, clock=self.clock,
                                 dispatcher_options=self._dispatcher_options, wire=self.wire)
        with self._lock:
            self._engines.append(engine)
            if self._holds:
                engine.catalog.gate = self._holds[-1].gate
        return engine

    def advance_clock(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def key_text(self) -> str:
        return TEST_KEY

    # -- faults and the record -------------------------------------------------

    def inject(self, fault: Fault) -> _FaultHandle:
        if not isinstance(fault, Fault):
            raise TypeError("inject() takes a Fault")
        handle = _FaultHandle(fault)
        with self._lock:
            self._faults.append(handle)
        return handle

    def hold_catalog(self) -> _CatalogHold:
        hold = _CatalogHold(self)
        with self._lock:
            self._holds.append(hold)
            for engine in self._engines:
                engine.catalog.gate = hold.gate
        return hold

    def _unhold(self, hold: _CatalogHold) -> None:
        with self._lock:
            if hold in self._holds:
                self._holds.remove(hold)
            gate = self._holds[-1].gate if self._holds else None
            for engine in self._engines:
                engine.catalog.gate = gate

    def sends(self) -> tuple:
        with self._lock:
            return tuple(self._sends)

    def in_flight(self) -> int:
        return self.wire.in_flight()

    def peak_in_flight(self, *, reset: bool = False) -> int:
        return self.wire.peak(reset=reset)

    def _describe(self, case: Case, kind: str, target: int, path: tuple, codes: Any, request: Any) -> Sent:
        t = case.query.targets[target if 0 <= target < len(case.query.targets) else 0]
        if kind == "metadata" or request is None and kind != "geometry":
            return Sent("metadata", t.product, None, (), None)
        if kind == "lookup":
            return Sent("lookup", t.product, request.for_[0], _path_of(request.in_), ALL, tuple(request.get), request.keyed)
        if kind in ("data", "confirm"):
            return Sent("data", t.product, request.for_[0], _path_of(request.in_), request.for_[1], tuple(request.get),
                        request.keyed)
        return Sent("geometry", t.product, t.level.name, tuple(path), codes, (), False)

    def _intercept(self, case: Case, kind: str, target: int, path: tuple, codes: Any, chunk: Any, request: Any) -> Any:
        sent = self._describe(case, kind, target, path, codes, request)
        with self._lock:
            handle = next((h for h in self._faults if h.active and h.fault.matches(sent) and self._applies(h.fault, sent)), None)
            if handle is not None:
                handle.take()
                sent = dataclasses.replace(sent, fault=handle.fault.behavior)
            behavior = None if handle is None else handle.fault.behavior
            if sent.kind == "data" and behavior in (None, "withhold", "stall"):
                withheld = handle.fault.withhold if behavior == "withhold" else ()
                sent = dataclasses.replace(sent, reply=self._table(sent, withheld))
            self._sends.append(sent)
        if behavior == "stall" and sent.reply is not None:
            # Held until lifted; then the true reply.
            return Stall(handle.gate, Rows(*sent.reply))
        if sent.reply is not None:
            return Rows(*sent.reply)
        if handle is None:
            return None
        return self._outcome(handle, sent)

    def _table(self, sent: Sent, withheld: tuple) -> tuple:
        """The true reply to a data request, less the rows of ``withheld``
        codes: its header (the columns asked for, then the parents named,
        then the level) and its rows, in an order of its own: by a hash of
        each place, so neither sorted nor the world's order."""
        level = LEVELS[sent.level]
        hierarchy = level.hierarchy
        k = len(hierarchy) - 1
        header = tuple(sent.columns) + tuple(n for n, _ in sent.path) + (sent.level,)
        places = []
        for place in self.world.places(sent.product, sent.level):
            values = dict(zip(hierarchy, place))
            if any(c is not ALL and values.get(n) != c for n, c in sent.path):
                continue
            if sent.codes is not ALL and place[k] not in sent.codes:
                continue
            if place[k] in withheld:
                continue
            places.append(place)
        places.sort(key=lambda p: zlib.crc32("/".join(p).encode("utf-8")))
        rows = []
        for place in places:
            rows.extend([self.world.row(sent.product, level, place, header)] * self.world.copies(sent.product, place))
        return header, tuple(rows)

    def _echo(self, sent: Sent) -> Rows:
        """A well-formed reply to ``sent`` whose first text cell repeats the
        key: the true table for a data request (a bare echo when it has no
        row), a one-code list for a lookup."""
        if sent.kind == "lookup":
            header = tuple(sent.columns) + tuple(n for n, _ in sent.path) + (sent.level,)
            row = tuple(f"Echo {TEST_KEY}" if h == "NAME" else "001" for h in sent.columns)
            row += tuple("01" if c is ALL else c for _, c in sent.path) + ("001",)
            return Rows(header, (row,))
        header, rows = self._table(sent, ())
        if not rows:  # nothing to put it in: a bare echo
            return Rows(("NAME",), ((f"Echo {TEST_KEY}",),))
        k = header.index("NAME") if "NAME" in header else 0
        first = list(rows[0])
        first[k] = f"Echo {TEST_KEY}"
        return Rows(header, (tuple(first),) + tuple(rows[1:]))

    def _applies(self, fault: Fault, sent: Sent) -> bool:
        """A withholding fault never leaves a data reply empty: the API drops
        codes from a list, never every code (an empty reply is a confirmed
        answer for all of them). When nothing else would remain, the send is
        answered truthfully and the fault does not count it."""
        if fault.behavior != "withhold" or sent.kind != "data" or sent.level not in LEVELS:
            return True
        hierarchy = LEVELS[sent.level].hierarchy
        k = len(hierarchy) - 1
        for place in self.world.places(sent.product, sent.level):
            values = dict(zip(hierarchy, place))
            if any(c is not ALL and values.get(n) != c for n, c in sent.path):
                continue
            if sent.codes is not ALL and place[k] not in sent.codes:
                continue
            if place[k] not in fault.withhold:
                return True
        return False

    def _outcome(self, handle: _FaultHandle, sent: Sent) -> Any:
        fault = handle.fault
        behavior = fault.behavior
        if behavior == "stall":
            return Stall(handle.gate)
        if behavior == "fail":
            return Retryable()
        if sent.kind == "metadata":
            return Fatal()
        if behavior == "fail_final":
            return Fatal()
        if behavior == "refuse_key":
            return Fatal(kind="invalid_key", status=302)
        if behavior == "too_long":
            return TooLong()
        if behavior == "empty":
            return Empty()
        if behavior == "withhold":
            return MissingFeatures(fault.withhold) if sent.kind == "geometry" else Drop(fault.withhold)
        if behavior == "echo_key":
            # A reply that is right in every way but one: a text in it
            # repeats the key. Only the check for a key refuses it.
            if sent.kind == "geometry":
                return Features(((TEST_KEY, '{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]]}'),))
            return self._echo(sent)
        if sent.kind == "geometry":
            # Malformed or wrong: nothing usable comes back.
            return Features((("0000000US00", "not a geometry"),))
        if behavior == "malformed":
            return Rows(("NAME",), (("a", "b"),))
        if behavior == "bare_header":
            # A header without rows that lacks what was asked for.
            if sent.kind == "lookup":
                return Rows((sent.level,), ())
            return Rows(tuple(sent.columns[1:]) + tuple(n for n, _ in sent.path) + (sent.level,), ())
        # wrong_columns: a well-formed table with a column not asked for.
        header = tuple(sent.columns) + ("BOGUS_COLUMN",) + tuple(n for n, _ in sent.path) + (sent.level,)
        return Rows(header, (tuple("1" for _ in header),))

    # -- the end ---------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            faults = list(self._faults)
            holds = list(self._holds)
            engines = list(self._engines)
        for handle in faults:
            handle.lift()
        for hold in holds:
            hold.lift()
        for engine in engines:
            engine.close()
        self.wire.reap()
