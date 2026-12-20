"""What the acceptance exercise needs from an engine under test.

The exercise is written against :class:`cendat.engine.Engine` and the
contract types only. Everything engine-specific it needs (which queries to
run, how to hold a request at a chosen point, how to see what was sent) is
asked of an :class:`AcceptanceHarness`. :class:`ReferenceHarness` provides
one for the reference engine; the production engine provides its own, with
faults injected at its transport, and the same exercise runs unchanged.

Queries a harness provides, by name:

* ``"small"``: completes on its first run;
* ``"lookups"``: sends lookups while resolving;
* ``"flaky"``: ends incomplete on its first run (a branch fails after every
  retry, and a code it asks for does not exist), and completes when retried;
* ``"large"``: two targets (two vintages) of many rows, for paging and the
  combined view;
* ``"geometry"``: with boundaries, some rows lacking a feature;
* ``"relisted"``: its first run cannot list a parent level (the lookup fails
  after every retry), so the branch is unresolved; a retry lists it,
  refines the branch into one partition per code found, and completes.
"""

from __future__ import annotations

from typing import Any, Protocol, Sequence, runtime_checkable

from cendat.contracts import Query
from cendat.engine import Credential, Engine

from .builders import county_case, large_case, tract_case
from .engine import ReferenceEngine
from .scenario import Gate, Retryable, Scenario, Stall

QUERY_NAMES = ("small", "lookups", "flaky", "large", "geometry", "relisted")


@runtime_checkable
class AcceptanceHarness(Protocol):
    """An engine under test, and the controls the exercise uses."""

    engine: Engine

    def query(self, name: str) -> Query:
        """The query called ``name`` (see the module docstring)."""
        ...

    def hold(self, name: str, kind: str) -> Any:
        """Make the next ``kind`` request (``"lookup"`` or ``"data"``) of the
        query ``name`` wait until the returned gate is released or its run is
        cancelled. The gate has ``wait_entered(timeout)`` and ``release()``."""
        ...

    def sent(self, run_id: str) -> Sequence:
        """The sends a run made: each has ``work_id`` and ``partitions``."""
        ...

    def close(self) -> None:
        ...


#: The synthetic API key of the testing package: valid in form, never a real
#: key, and used only by tests and by the reference harness.
TEST_KEY = "0123456789abcdef0123456789abcdef"


class ReferenceHarness:
    """The acceptance harness for :class:`ReferenceEngine`."""

    def __init__(self, *, large_rows: int = 30_000, dispatcher_options: Any = None) -> None:
        self.cases = {
            "small": county_case({"10": ["001", "003", "005"]}, name="small"),
            "lookups": tract_case("44", {"001": 3, "003": 4, "005": 2, "007": 5}, name="lookups"),
            "flaky": county_case(
                {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"]},
                codes={"10": ["001", "003", "999"], "44": ["001", "003", "005"]},
                name="flaky",
            ),
            "large": large_case(large_rows, n_measures=10, vintages=(2022, 2023), counties=8, name="large"),
            "geometry": county_case(
                {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"]},
                geometry=True,
                without_features=("0500000US44009",),
                name="geometry",
            ),
            "relisted": tract_case("44", {"001": 2, "003": 3, "005": 1, "007": 2}, variables=("B01001_002E",), name="relisted"),
        }
        self.cases["relisted"].on("lookup", *[Retryable()] * 4)
        # The flaky query's Rhode Island branch fails on every attempt of its
        # first run (one send and three retries), then answers.
        self.cases["flaky"].on("data", *[Retryable()] * 4, where={"state": "44"})
        self.scenario = Scenario(*self.cases.values())
        self.engine = ReferenceEngine(self.scenario, Credential(TEST_KEY), dispatcher_options=dispatcher_options)

    def query(self, name: str) -> Query:
        return self.cases[name].query

    def hold(self, name: str, kind: str) -> Gate:
        gate = Gate(f"{name}:{kind}")
        self.cases[name].rules.insert(0, _rule(kind, gate))
        return gate

    def sent(self, run_id: str) -> Sequence:
        return tuple(s for s in self.engine.sent if s.run_id == run_id)

    def close(self) -> None:
        self.engine.close()


def _rule(kind: str, gate: Gate) -> Any:
    from .scenario import Rule

    return Rule(kind, None, (), None, None, [Stall(gate)])
