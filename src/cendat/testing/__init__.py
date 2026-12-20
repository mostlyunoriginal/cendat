"""A reference engine and scenario builders, for tests and for front-end
development. **Not a stable API**: anything here may change without notice,
and nothing here is importable from :mod:`cendat.engine` or :mod:`cendat`;
the production API never depends on it. Its synthetic credential,
:data:`TEST_KEY`, is a constant of this package for tests only.

:class:`ReferenceEngine` implements :class:`cendat.engine.Engine` over a
:class:`Scenario` instead of the network: catalog records, and for each
query a :class:`Case` saying how it resolves, which rows exist, and how
chosen requests should fail, stall or misbehave. It drives the real run
handle, event dispatcher, ledger operations and result storage, so what a
front end sees is what it will see from the production engine.

Write a scenario in a few lines with the builders::

    from cendat.engine import Credential
    from cendat.testing import ReferenceEngine, Retryable, Scenario, county_case

    case = county_case({"10": ["001", "003"], "44": ["001", "003"]})
    case.on("data", Retryable(), where={"state": "44"})   # one failed attempt
    engine = ReferenceEngine(Scenario(case), Credential("0123456789abcdef"))
    run = engine.start(case.query)
    result = run.result()

Waits never sleep: the engine's clock is a
:class:`~cendat.engine.clock.VirtualClock` unless another is given, and a
:class:`Stall` waits at a :class:`Gate` that the test releases.
"""

from __future__ import annotations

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
from .harness import TEST_KEY, AcceptanceHarness, ReferenceHarness
from .scenario import (
    Auto,
    Case,
    Drop,
    Empty,
    Fatal,
    Features,
    Gate,
    InternalError,
    LookupBranch,
    MissingFeatures,
    Region,
    Retryable,
    Rows,
    Scenario,
    Stall,
    SyntheticUniverse,
    TableUniverse,
    TooLong,
    Unlistable,
)

__all__ = [
    "ACS5_2022",
    "ACS5_2023",
    "AcceptanceHarness",
    "Auto",
    "COUNTY",
    "Case",
    "Drop",
    "Empty",
    "Fatal",
    "Features",
    "Gate",
    "InternalError",
    "LookupBranch",
    "MissingFeatures",
    "ReferenceEngine",
    "ReferenceHarness",
    "Region",
    "Retryable",
    "Rows",
    "STATE",
    "Scenario",
    "ScenarioCatalog",
    "SentRequest",
    "Stall",
    "SyntheticUniverse",
    "TEST_KEY",
    "TRACT",
    "TableUniverse",
    "TooLong",
    "Unlistable",
    "county_case",
    "large_case",
    "recorded_cases",
    "set_columns",
    "square",
    "tract_case",
    "wide_case",
]
