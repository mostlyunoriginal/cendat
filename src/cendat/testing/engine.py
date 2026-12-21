"""The reference engine: the engine over a scenario.

:class:`ReferenceEngine` is :class:`cendat.engine.core.CoreEngine`, the
engine, constructed from a :class:`~cendat.testing.Scenario` instead of a
real catalog: its metadata source is the scenario's cases
(:class:`~cendat.testing.metadata.ScenarioMetadata`), its catalog the
scenario's records (:class:`~cendat.testing.catalog.ScenarioCatalog`), and
its transport, unless another is given, the scenario's scripted
:class:`~cendat.testing.scenario_transport.ScenarioTransport` (in the
acceptance exercise, the fake services behind
:class:`~cendat.testing.transport.FakeTransport`). It holds no engine
logic. What it adds is for tests: every request the engine sends is logged
in :attr:`ReferenceEngine.sent`; before each send it tells a scripted
transport what the send is for, as the case's scripts name it; and
:meth:`ReferenceEngine.for_world` makes one over a test world. A stall
waits on a :class:`~cendat.testing.Gate`, never on a timer.
"""

from __future__ import annotations

import functools
from typing import Any, Optional

from cendat.contracts import EngineSettings
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.core import CoreEngine
from cendat.engine.credential import Credential
from cendat.engine.inflight import Wire
from cendat.engine.work import SentRequest

from .catalog import ScenarioCatalog
from .metadata import ScenarioMetadata
from .scenario import Scenario
from .scenario_transport import ScenarioTransport

__all__ = ["ReferenceEngine", "SentRequest"]


class ReferenceEngine(CoreEngine):
    """The engine over a :class:`~cendat.testing.Scenario`: its metadata
    and catalog are the scenario's, and every request goes through its
    transport.

    ``clock`` defaults to a :class:`~cendat.engine.clock.VirtualClock`;
    ``dispatcher_options`` are passed to every run's
    :class:`~cendat.engine.dispatch.EventDispatcher` (capacity, pacing);
    ``wire`` is the count its scripted transport keeps of the sends inside
    ``send`` (:class:`~cendat.engine.inflight.Wire`; the engine's own
    account is its register, :attr:`CoreEngine.supervisor`), shared when
    given; it is used only when no ``transport`` is given;
    ``run_ids`` makes each new run identifier (random by default; a fixed
    sequence makes a result byte-stable, for golden archives);
    ``transport`` is the :class:`~cendat.contracts.transport.Transport`
    every request goes through (by default the scenario's scripted
    :class:`~cendat.testing.scenario_transport.ScenarioTransport`).
    """

    def __init__(self, scenario: Scenario, credential: Optional[Credential] = None, *,
                 settings: EngineSettings = EngineSettings(), clock: Optional[Clock] = None,
                 dispatcher_options: Optional[dict] = None, wire: Optional[Wire] = None,
                 run_ids: Optional[Any] = None, transport: Any = None) -> None:
        clock = clock or VirtualClock()
        #: Whether the transport is the scenario's own scripted one.
        self._own_transport = transport is None
        if transport is None:
            wire = wire if isinstance(wire, Wire) else Wire()
            transport = ScenarioTransport(wire=wire, clock=clock)
        self._scenario = scenario
        #: Every request the engine sent, in order (a
        #: :class:`~cendat.engine.work.SentRequest` per attempt).
        self.sent: list = []
        super().__init__(ScenarioMetadata(scenario), ScenarioCatalog(scenario), transport, credential, settings=settings,
                         clock=clock, dispatcher_options=dispatcher_options, run_ids=run_ids)

    @property
    def catalog(self) -> ScenarioCatalog:
        return self._catalog

    @property
    def scenario(self) -> Scenario:
        return self._scenario

    @classmethod
    def for_world(cls, world: Any, credential: Optional[Credential] = None, *, transport: Any, clock: Optional[Clock] = None,
                  settings: EngineSettings = EngineSettings(), **kwargs: Any) -> "ReferenceEngine":
        """A reference engine whose catalog is ``world``'s metadata (a case
        is made for each query from it, when the query is first run) and
        whose every request goes through ``transport``."""
        from .world_case import world_scenario

        return cls(world_scenario(world), credential, transport=transport, clock=clock, settings=settings, **kwargs)

    def _log(self, entry: SentRequest) -> None:
        with self._lock:
            self.sent.append(entry)

    def _send_observer(self, query: Any) -> Any:
        """A scripted transport is told, before each send, which case and
        target the send is for and the work's view of it, which the case's
        scripts match (:meth:`ScenarioTransport.note`); another transport is
        told nothing."""
        transport = self._transport
        if not isinstance(transport, ScenarioTransport):
            return None
        return functools.partial(transport.note, self._scenario.case_for(query))
