"""The acceptance harness for the reference engine.

:class:`ReferenceHarness` is a :class:`~cendat.testing.world_harness.WorldHarness`
whose engines are :class:`~cendat.testing.ReferenceEngine` instances
constructed with the harness's transport, clock, settings and key, and the
world's metadata as their catalog
(:func:`~cendat.testing.world_case.world_scenario`). Every request they
make goes through the harness's
:class:`~cendat.testing.transport.FakeTransport` to the fake services. It
adds :meth:`ReferenceHarness.hold_catalog`, which holds the reference
engine's own catalog.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from cendat.contracts import EngineSettings

from .engine import ReferenceEngine
from .scenario import Gate
from .world import World
from .world_case import world_scenario
from .world_harness import WorldHarness

__all__ = ["ReferenceHarness"]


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


class ReferenceHarness(WorldHarness):
    """The acceptance harness for :class:`~cendat.testing.ReferenceEngine`
    (see :class:`~cendat.testing.harness.AcceptanceHarness`, method by
    method). ``settings`` are the settings of :attr:`engine`;
    ``dispatcher_options`` are given to every engine's event dispatchers;
    ``row_order`` is the fake services' order of rows, ``run_settings`` and
    ``transport`` are as for
    :class:`~cendat.testing.world_harness.WorldHarness`, and ``service`` the
    services' other arguments (``max_url_bytes``, ``max_records``)."""

    def __init__(self, *, world: Optional[World] = None, settings: EngineSettings = EngineSettings(),
                 dispatcher_options: Any = None, row_order: str = "server", **service: Any) -> None:
        self._dispatcher_options = dispatcher_options
        self._hold_lock = threading.Lock()
        self._holds: list = []
        world = world or World()
        #: The reference engines' catalog: the world's metadata.
        self.scenario = world_scenario(world)
        super().__init__(self._make, world=world, settings=settings, row_order=row_order, **service)

    def _make(self, transport: Any, clock: Any, settings: EngineSettings, credential: Any) -> ReferenceEngine:
        engine = ReferenceEngine(self.scenario, credential, settings=settings, clock=clock, transport=transport,
                                 dispatcher_options=self._dispatcher_options, wire=self.wire)
        with self._hold_lock:
            if self._holds:
                engine.catalog.gate = self._holds[-1].gate
        return engine

    def hold_catalog(self) -> _CatalogHold:
        hold = _CatalogHold(self)
        with self._hold_lock:
            self._holds.append(hold)
            for engine in self._engines:
                engine.catalog.gate = hold.gate
        return hold

    def _unhold(self, hold: _CatalogHold) -> None:
        with self._hold_lock:
            if hold in self._holds:
                self._holds.remove(hold)
            gate = self._holds[-1].gate if self._holds else None
            for engine in self._engines:
                engine.catalog.gate = gate

    def close(self) -> None:
        with self._hold_lock:
            holds = list(self._holds)
        for hold in holds:
            hold.lift()
        super().close()
