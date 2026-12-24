"""The test kit: scenarios and their builders, the fake Census services,
the acceptance harness, and the engine over a scenario, for tests and for
front-end development. **Not a stable API**: anything here may change
without notice, and nothing here is importable from :mod:`cendat.engine` or
:mod:`cendat`; the package's API never depends on it. Its synthetic
credential, :data:`TEST_KEY`, is a constant of this package for tests only.

:class:`ReferenceEngine` is the engine (:class:`cendat.engine.core.CoreEngine`)
constructed over a :class:`Scenario` instead of the network: catalog
records, and for each query a :class:`Case` saying how it resolves, which
rows exist, and how chosen requests should fail, stall or misbehave. The
scenario supplies the engine's metadata
(:class:`~cendat.testing.metadata.ScenarioMetadata`), its catalog and, unless
another is given, its transport; everything else is the engine's own, so
what a front end sees is what it will see from the engine over the real
services.

Write a scenario in a few lines with the builders::

    from cendat.engine import Credential
    from cendat.testing import TEST_KEY, ReferenceEngine, Retryable, Scenario, county_case

    case = county_case({"10": ["001", "003"], "44": ["001", "003"]})
    case.on("data", Retryable(), where={"state": "44"})   # one failed attempt
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    run = engine.start(case.query)
    result = run.result()

**Acceptance.** :mod:`cendat.testing.harness` is the interface the
acceptance exercise runs against (an :class:`AcceptanceHarness`) and says
what an engine must provide; :mod:`cendat.testing.world` the
engine-neutral world and expected answers;
:class:`~cendat.testing.fake_api.FakeCensusAPI` the fake services, which
answer from the world and the request alone;
:class:`~cendat.testing.transport.FakeTransport` the transport the exercise
injects (faults, barriers, the trace); :class:`WorldHarness` the harness
over any engine given as a constructor, and :class:`ReferenceHarness` that
for the reference engine. A scenario's scripts reach the reference engine
through :class:`~cendat.testing.scenario_transport.ScenarioTransport`, the
transport it uses when none is given; the engine tells it, before each
send, what the send is for.

Waits never sleep: the engine's clock is a
:class:`~cendat.engine.clock.VirtualClock` unless another is given, and a
:class:`Stall` waits at a :class:`Gate` that the test releases.
"""

from __future__ import annotations

from cendat.engine.inflight import Wire

from .builders import (
    ACS5_2022,
    ACS5_2023,
    COUNTY,
    STATE,
    TRACT,
    county_case,
    large_case,
    recorded_cases,
    set_columns,
    square,
    tract_case,
    wide_case,
)
from .catalog import ScenarioCatalog
from .engine import ReferenceEngine, SentRequest
from .fake_api import FakeCensusAPI, HttpRequest, HttpResponse
from .harness import TEST_KEY, AcceptanceHarness, Fault, FaultHandle, Sent
from .reference_harness import ReferenceHarness
from .scenario_transport import InjectedInternalError, ScenarioTransport
from .transport import FakeTransport
from .reversing import ReversingScenarioTransport, ReversingTransport
from .throttling import ThrottlingScenarioTransport, ThrottlingTransport
from .world_harness import WorldHarness
from .scenario import (
    Auto,
    Case,
    Drop,
    Empty,
    EmptyTable,
    Fatal,
    Features,
    Gate,
    InternalError,
    MissingFeatures,
    Retryable,
    Rows,
    Scenario,
    Stall,
    SyntheticUniverse,
    TableUniverse,
    TooLong,
    Unlistable,
)
from .world import World

__all__ = [
    "ACS5_2022",
    "FakeCensusAPI",
    "FakeTransport",
    "HttpRequest",
    "HttpResponse",
    "InjectedInternalError",
    "ScenarioTransport",
    "WorldHarness",
    "ACS5_2023",
    "AcceptanceHarness",
    "Auto",
    "COUNTY",
    "Case",
    "Drop",
    "Empty",
    "EmptyTable",
    "Fatal",
    "Fault",
    "FaultHandle",
    "Features",
    "Gate",
    "InternalError",
    "MissingFeatures",
    "ReferenceEngine",
    "ReferenceHarness",
    "Retryable",
    "Rows",
    "STATE",
    "Scenario",
    "ScenarioCatalog",
    "Sent",
    "SentRequest",
    "Stall",
    "SyntheticUniverse",
    "TEST_KEY",
    "TRACT",
    "TableUniverse",
    "ReversingScenarioTransport",
    "ReversingTransport",
    "ThrottlingScenarioTransport",
    "ThrottlingTransport",
    "TooLong",
    "Unlistable",
    "Wire",
    "World",
    "county_case",
    "large_case",
    "recorded_cases",
    "set_columns",
    "square",
    "tract_case",
    "wide_case",
]
