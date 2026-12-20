"""The acceptance harness can be implemented from outside the engine.

:class:`MinimalHarness` is a second implementation of
:class:`~cendat.testing.harness.AcceptanceHarness`, written here from the
engine-neutral pieces of :mod:`cendat.testing` (the world, the fake
services, the fake transport, the expected answers) and nothing of the
reference engine but its constructor: it is given a transport, a clock,
settings and a key, and is used through its public surface only. Every
scenario of the exercise runs against it unchanged, except those listed in
:data:`CANNOT` with the reason.
"""

from __future__ import annotations

import pytest

from cendat.contracts import EngineSettings
from cendat.engine import Credential
from cendat.engine.clock import VirtualClock
from cendat.testing import FakeCensusAPI, FakeTransport, ReferenceEngine, Wire, World
from cendat.testing.harness import MOMENTS, TEST_KEY, AcceptanceHarness, Fault
from cendat.testing.world import CASE_NAMES, case_query, expected_answer

from . import acceptance as A
from . import test_acceptance as exercise


def reference_engine(world, transport, clock, settings, credential):
    """The one hook an engine provides: build it with an injected transport,
    clock, settings and key. (The reference engine's catalog is the
    world's metadata until its catalog is fetched through the transport.)"""
    return ReferenceEngine.for_world(world, credential, transport=transport, clock=clock, settings=settings)


class MinimalHarness:
    def __init__(self, make=reference_engine):
        self.world = World()
        self.clock = VirtualClock()
        self.wire = Wire()
        self.transport = FakeTransport(FakeCensusAPI(self.world), wire=self.wire, clock=self.clock)
        self._make = make
        self._engines = []
        self._queries = {}
        self.engine = self.make_engine()

    def query(self, name):
        if name not in self._queries:
            if name not in CASE_NAMES:
                raise KeyError(name)
            self._queries[name] = case_query(name)
        return self._queries[name]

    def expected(self, name):
        return expected_answer(self.world, name, self.query(name))

    def add_case(self, name, query):
        self._queries[name] = query

    def make_engine(self, settings=EngineSettings()):
        engine = self._make(self.world, self.transport, self.clock, settings, Credential(TEST_KEY))
        self._engines.append(engine)
        return engine

    def inject(self, fault):
        return self.transport.inject(fault)

    def barrier(self, moment, kind, **match):
        assert moment in MOMENTS[:2]
        return self.inject(Fault(kind, "stall" if moment == "submitted" else "hold_reply", **match))

    def hold_catalog(self):
        raise NotImplementedError

    def sends(self):
        return self.transport.sends()

    def in_flight(self):
        return self.wire.in_flight()

    def peak_in_flight(self, *, reset=False):
        return self.wire.peak(reset=reset)

    def advance_clock(self, seconds):
        self.clock.advance(seconds)

    def key_text(self):
        return TEST_KEY

    def places(self, product, level):
        return self.world.places(product, level)

    def variables(self, product):
        return self.world.variables(product)

    def close(self):
        self.transport.lift_all()
        for engine in self._engines:
            engine.close()
        self.wire.reap()


#: The scenarios this harness cannot run, and why. Every other scenario of
#: the exercise runs through it.
CANNOT = {
    A.exercise_slow_catalog: "it holds the engine's own catalog (hold_catalog), which is not fetched through the "
                             "transport; a harness of an engine whose catalog is would hold metadata requests instead",
}
SCENARIOS = [s for s in exercise.SCENARIOS if s not in CANNOT]


@pytest.fixture
def minimal():
    h = MinimalHarness()
    yield h
    h.close()


def test_the_minimal_harness_is_an_acceptance_harness(minimal):
    assert isinstance(minimal, AcceptanceHarness)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda f: f.__name__.removeprefix("exercise_"))
def test_the_exercise_runs_through_the_minimal_harness(scenario, minimal, tmp_path):
    try:
        scenario(minimal, tmp_path)
    finally:
        A.close_sessions()


def test_every_scenario_it_cannot_run_is_listed_with_its_reason(minimal, tmp_path):
    assert set(CANNOT) <= set(exercise.SCENARIOS) and len(SCENARIOS) + len(CANNOT) == len(exercise.SCENARIOS)
    with pytest.raises(NotImplementedError):
        A.exercise_slow_catalog(minimal, tmp_path)
