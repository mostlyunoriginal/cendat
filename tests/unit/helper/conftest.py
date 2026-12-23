"""Fixtures for the tests of the 1.0 helper: the test kit's fake Census
services behind its fake transport, and helpers whose engine is made on
them.

``fake`` is the service (a :class:`MetadataService` over the test world,
whose documents a test can replace by path), its transport and a virtual
clock. ``owned`` makes every engine a helper creates for itself an engine
over that transport (``cendat.helper.create_engine`` is replaced for the
test), and lists them in ``fake.engines``. Nothing here touches a network.
"""

import gc

import pytest

import cendat.helper as helper_module
from cendat.engine import Credential, create_engine
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService
from cendat.testing.transport import FakeTransport
from cendat.testing.world import World

WAIT = 30.0


class Fake:
    """The fake service, its transport and clock, and the engines made on
    them."""

    def __init__(self, world=None):
        self.clock = VirtualClock()
        self.api = MetadataService(world or World())
        self.transport = FakeTransport(self.api, clock=self.clock)
        self.engines = []

    def engine(self, credential=None):
        """A new engine over the fake transport (the caller's to close)."""
        engine = create_engine(credential, transport=self.transport, clock=self.clock)
        self.engines.append(engine)
        return engine

    def data_sends(self):
        return [s for s in self.transport.sends() if s.kind == "data"]


@pytest.fixture
def fake():
    made = Fake()
    yield made
    made.transport.lift_all()
    gc.collect()
    for engine in made.engines:
        engine.close(5)


@pytest.fixture
def owned(fake, monkeypatch):
    """Engines the helper makes for itself are made on the fake service."""

    def make(credential=None):
        return fake.engine(credential)

    monkeypatch.setattr(helper_module, "create_engine", make)
    return fake


@pytest.fixture
def helper(owned):
    """A silent helper for 2023 with the test key, on the fake service."""
    h = helper_module.CenDatHelper(years=2023, key=TEST_KEY, reporter=None)
    yield h
    h.close()


@pytest.fixture
def key():
    return Credential(TEST_KEY)
