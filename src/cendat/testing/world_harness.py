"""The acceptance harness over any engine.

:class:`WorldHarness` implements
:class:`~cendat.testing.harness.AcceptanceHarness` for an engine given as
one constructor: ``factory(transport, clock, settings, credential)``
returns an :class:`~cendat.engine.Engine` that sends every request through
``transport``. The harness owns the rest: the
:class:`~cendat.testing.world.World`, the fake services over it
(:class:`~cendat.testing.fake_api.FakeCensusAPI`), the transport every
engine it makes shares (:class:`~cendat.testing.transport.FakeTransport`:
faults, barriers and the trace; or another transport of that kind, given
as ``transport``), the wire that counts sends, a
:class:`~cendat.engine.clock.VirtualClock`, and the expected answers
(:func:`~cendat.testing.world.expected_answer`).

There is one engine, :class:`cendat.engine.core.CoreEngine` (the reference
engine of :mod:`cendat.testing` is it, over a scenario's catalog). This
generic factory does not exist to qualify a second engine: it keeps the
exercise honest, by running it with nothing of the engine but its
constructor, so the exercise cannot lean on the engine's internals.

Holding a send and moving the clock need nothing of the engine. A barrier
holds a send inside the transport's ``send`` until it is lifted, or until
the send's own deadline passes on the harness's clock, as a real transport's
hard deadline would end it; a cancel does not interrupt it. An engine whose
run is cancelled while one of its sends is held must stop waiting for it
and keep it in its own account until it returns, as it must on a real wire;
:meth:`in_flight` is the transport's count of sends inside ``send``, so it
counts such a send whatever engine made it. :meth:`advance_clock` moves the
:class:`~cendat.engine.clock.VirtualClock` every engine is given.

One scenario needs a hook only the test kit's own engine has: the catalog
hold (``exercise_slow_catalog``). :meth:`hold_catalog` needs the engine's
own catalog, which is not fetched through the transport; it raises
``NotImplementedError`` here (:class:`~cendat.testing.ReferenceHarness`
offers it).
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from cendat.contracts import EngineSettings, Query
from cendat.engine import Credential
from cendat.engine.clock import VirtualClock
from cendat.engine.inflight import Wire

from .fake_api import FakeCensusAPI
from .harness import MOMENTS, TEST_KEY, Fault
from .transport import FakeTransport, FaultControl
from .world import CASE_NAMES, World, case_query, expected_answer

__all__ = ["WorldHarness"]

EngineFactory = Callable[[Any, Any, EngineSettings, Credential], Any]


class WorldHarness:
    """The acceptance harness of the engine ``factory`` makes (see the
    module docstring). ``settings`` are the settings of :attr:`engine`;
    ``row_order`` the fake services' order of rows (``"server"`` or
    ``"reverse"``); ``transport`` makes the transport every engine shares,
    called as ``transport(api, wire=..., clock=..., echo_text=...)``
    (:class:`~cendat.testing.transport.FakeTransport` by default; it is a
    ``FakeTransport`` or a subclass, whose faults, barriers and trace the
    harness uses); ``service`` the fake services' other arguments
    (``max_url_bytes``, ``max_records``)."""

    def __init__(self, factory: EngineFactory, *, world: Optional[World] = None, settings: EngineSettings = EngineSettings(),
                 row_order: str = "server", transport: Callable[..., FakeTransport] = FakeTransport, **service: Any) -> None:
        self.world = world or World()
        self.clock = VirtualClock()
        self.wire = Wire()
        self.api = FakeCensusAPI(self.world, row_order=row_order, **service)
        self.transport = transport(self.api, wire=self.wire, clock=self.clock, echo_text=TEST_KEY)
        if not isinstance(self.transport, FakeTransport):
            raise TypeError("transport makes a FakeTransport (or a subclass of it)")
        self._factory = factory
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

    def hold_catalog(self) -> Any:
        raise NotImplementedError("holding the catalog needs the engine's own catalog")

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
