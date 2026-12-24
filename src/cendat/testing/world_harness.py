"""The acceptance harness over any engine.

:class:`WorldHarness` implements
:class:`~cendat.testing.harness.AcceptanceHarness` for an engine given as
one constructor: ``factory(transport, clock, settings, credential)``
returns an :class:`~cendat.engine.Engine` that sends every request through
``transport``. **By default the engine is the production assembly**
(:func:`production_engine`): :func:`cendat.engine.create_engine` over the
harness's transport, so the catalog (:class:`~cendat.engine.MetadataCatalog`)
reads the fake services' metadata documents through the transport, and the
engine's facts come from it (:class:`~cendat.engine.CatalogMetadata`).
The harness owns the rest: the
:class:`~cendat.testing.world.World`, the fake services over it
(:class:`~cendat.testing.fake_api.FakeCensusAPI`), the transport every
engine it makes shares (:class:`~cendat.testing.transport.FakeTransport`:
faults, barriers and the trace; or another transport of that kind, given
as ``transport``), the wire that counts sends, a
:class:`~cendat.engine.clock.VirtualClock`, and the expected answers
(:func:`~cendat.testing.world.expected_answer`).

There is one engine, :class:`cendat.engine.core.CoreEngine`; the reference
engine of :mod:`cendat.testing` is it, over a scenario's scripted metadata
(:class:`~cendat.testing.ReferenceHarness`). A generic factory does not
exist to qualify a second engine: it keeps the exercise honest, by running
it with nothing of the engine but its constructor.

**What keeps the scripted metadata, and why** (:data:`SCRIPTED`, the one
place that says so). A catalog says what a metadata document says, and
nothing more. Two facts the exercise relies on are not in any metadata
document: where a level's boundaries are (a boundary service, wired by
another part of the engine, not by ``create_engine``), and how a level's
``GEO_ID`` is laid out (the reference engine checks each reply's
identifiers against its codes by it). The scenarios that need either run
on :class:`~cendat.testing.ReferenceHarness`, whose scripted source states
both (none of the present scenarios needs the identifier layout: every
one that keeps the scripted source does so for boundaries); every other
scenario, and every generated case without boundaries, runs on the
production assembly.

Holding a send and moving the clock need nothing of the engine. A barrier
holds a send inside the transport's ``send`` until it is lifted, or until
the send's own deadline passes on the harness's clock, as a real transport's
hard deadline would end it; a cancel does not interrupt it. An engine whose
run is cancelled while one of its sends is held must stop waiting for it
and keep it in its own account until it returns, as it must on a real wire;
:meth:`in_flight` is the transport's count of sends inside ``send``, so it
counts such a send whatever engine made it. :meth:`advance_clock` moves the
:class:`~cendat.engine.clock.VirtualClock` every engine is given.
:meth:`hold_catalog` holds every metadata request at the transport: the
production assembly's catalog reads through it, so its calls wait there.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from cendat.contracts import EngineSettings, Query, RunSettings
from cendat.engine import Credential, create_engine
from cendat.engine.clock import VirtualClock
from cendat.engine.inflight import Wire

from .fake_api import FakeCensusAPI
from .harness import MOMENTS, TEST_KEY, Fault
from .transport import FakeTransport, FaultControl
from .world import CASE_NAMES, World, case_query, expected_answer

__all__ = ["SCRIPTED", "WorldHarness", "production_engine"]

EngineFactory = Callable[[Any, Any, EngineSettings, Credential], Any]

#: The scenarios of the acceptance exercise that keep the scripted metadata
#: source (they run on :class:`~cendat.testing.ReferenceHarness`), by the
#: name of their function without ``exercise_``, each with the reason: the
#: fact it needs that no metadata document states.
SCRIPTED = {
    "boundaries": "boundaries: their layers come from a boundary service, not the catalog",
    "cancel_before_geometry": "boundaries: it cancels before a boundary request",
    "cancel_after_first_geometry_reply": "boundaries: it cancels after a boundary reply",
    "retry_data_then_geometry": "boundaries: it retries boundaries owed",
    "geometry_retry_asks_only_for_missing": "boundaries: it retries boundaries owed",
    "app_shaped": "boundaries: the app's case asks for them",
    "group_with_boundaries": "boundaries: the group's case asks for them",
    "saved_intents_are_not_authority": "boundaries: an engine misled into owing them is caught by the boundary request "
                                       "it sends, which only an engine with a boundary service can send",
}


def production_engine(transport: Any, clock: Any, settings: EngineSettings, credential: Credential) -> Any:
    """The production assembly over the harness's transport and clock:
    :func:`cendat.engine.create_engine`."""
    return create_engine(credential, settings=settings, transport=transport, clock=clock)


class WorldHarness:
    """The acceptance harness of the engine ``factory`` makes (the
    production assembly when None; see the module docstring). ``settings``
    are the settings of :attr:`engine`, and ``run_settings`` those a scenario
    starts its runs with when it asks for none of its own (its ``max_workers``
    also otherwise);
    ``row_order`` the fake services' order of rows (``"server"`` or
    ``"reverse"``); ``transport`` makes the transport every engine shares,
    called as ``transport(api, wire=..., clock=..., echo_text=...)``
    (:class:`~cendat.testing.transport.FakeTransport` by default; it is a
    ``FakeTransport`` or a subclass, whose faults, barriers and trace the
    harness uses); ``service`` the fake services' other arguments
    (``max_url_bytes``, ``max_records``)."""

    def __init__(self, factory: Optional[EngineFactory] = None, *, world: Optional[World] = None,
                 settings: EngineSettings = EngineSettings(), run_settings: RunSettings = RunSettings(),
                 row_order: str = "server", transport: Callable[..., FakeTransport] = FakeTransport, **service: Any) -> None:
        self.world = world or World()
        self.run_settings = run_settings
        self.clock = VirtualClock()
        self.wire = Wire()
        self.api = FakeCensusAPI(self.world, row_order=row_order, **service)
        self.transport = transport(self.api, wire=self.wire, clock=self.clock, echo_text=TEST_KEY)
        if not isinstance(self.transport, FakeTransport):
            raise TypeError("transport makes a FakeTransport (or a subclass of it)")
        self._factory = factory if factory is not None else production_engine
        self._engines: list = []
        self._queries: dict = {}
        self._expected: dict = {}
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

    # -- engines -------------------------------------------------------------

    def make_engine(self, settings: EngineSettings = EngineSettings()) -> Any:
        engine = self._factory(self.transport, self.clock, settings, Credential(TEST_KEY))
        self._engines.append(engine)
        return engine

    def advance_clock(self, seconds: float) -> None:
        self.clock.advance(seconds)

    def key_text(self) -> str:
        return TEST_KEY

    def places(self, product: Any, level: str) -> tuple:
        return self.world.places(product, level)

    def variables(self, product: Any) -> tuple:
        return self.world.variables(product)

    # -- faults, barriers and the trace ------------------------------------------

    def inject(self, fault: Fault) -> FaultControl:
        return self.transport.inject(fault)

    def barrier(self, moment: str, kind: str, **match: Any) -> FaultControl:
        """Hold matching sends at ``moment``: ``"submitted"`` (before the
        service answers) or ``"delivered"`` (answered, before the engine has
        the reply), until the handle is lifted. The other two moments are
        read from the run's events."""
        if moment not in MOMENTS:
            raise ValueError(f"moment is one of {MOMENTS}")
        if moment not in ("submitted", "delivered"):
            raise ValueError(f"the moment {moment!r} is read from the run's events, not held by the transport")
        return self.inject(Fault(kind, "stall" if moment == "submitted" else "hold_reply", **match))

    def hold_catalog(self) -> FaultControl:
        """Hold every metadata request at the transport until lifted: the
        calls of a catalog that reads through the transport wait there."""
        return self.inject(Fault("metadata", "stall"))

    def sends(self) -> tuple:
        return self.transport.sends()

    def in_flight(self) -> int:
        return self.wire.in_flight()

    def peak_in_flight(self, *, reset: bool = False) -> int:
        return self.wire.peak(reset=reset)

    # -- the end ---------------------------------------------------------------

    def _lift(self) -> None:
        self.transport.lift_all()

    def close(self) -> None:
        self._lift()
        try:
            for engine in list(self._engines):
                engine.close()
        finally:
            self.transport.close()
