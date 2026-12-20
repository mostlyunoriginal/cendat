"""The acceptance harness: what an engine under test must offer the
acceptance exercise.

The exercise (``tests/unit/engine/acceptance.py`` and the tests that run
it) is written against :class:`cendat.engine.Engine`, the contract types and
this interface only. :class:`~cendat.testing.ReferenceHarness` implements
it for the reference engine; **the production engine's team implements it
for theirs**, with a fake transport answering from the same
:class:`~cendat.testing.world.World`, and the same exercise runs unchanged.

Everything here speaks in terms a transport-level fake can honor: requests
as they would go on the wire (kind, product, level, parent path, codes,
columns), never an engine's work items, partitions or internal objects.

**Request kinds** (:data:`REQUEST_KINDS`):

* ``"metadata"``: a catalog request (no key);
* ``"lookup"``: a data request that lists the codes of a parent level under
  a path, made while resolving (``get=NAME&for=county:*&in=state:44``);
* ``"data"``: any other data request, a confirmation of one code included;
* ``"geometry"``: a boundary request (no key).

A request's **level** is the level it asks for (a lookup: the level it
lists; geometry: the level whose boundaries it fetches), its **path** the
parent codes it names, outermost first (``ALL`` where a parent is a
wildcard), its **codes** those at its level (``ALL`` for a wildcard).

**Fault behaviors** (:data:`FAULT_BEHAVIORS`), what the fake transport
answers instead of the truth:

================  ==========================================================
``fail``          a failure trying again may cure (HTTP 503)
``fail_final``    a final failure (the API's error object, HTTP 400)
``withhold``      the true answer without the rows of ``Fault.withhold``
                  codes at the request's level, or for geometry without the
                  features of those ``GEO_ID`` values; HTTP 200. A data
                  reply is never left empty by it (the API drops codes from
                  a list, never all of them): when nothing else would
                  remain, the send is answered truthfully and not counted
``malformed``     HTTP 200 whose body is not a well-formed table
``wrong_columns`` a well-formed table with a column that was not asked for
``bare_header``   HTTP 200: a table with no rows whose header lacks a column
                  the request asked for (a lookup's: only the level's
                  column; a data request's: without its first column)
``echo_key``      a reply containing the API key (:meth:`AcceptanceHarness.key_text`):
                  the true table, or a well-formed lookup or boundary
                  reply, with one text replaced by one holding the key
``refuse_key``    the API's invalid-key answer
``too_long``      what an over-long URL produces (HTTP 414)
``empty``         HTTP 204
``stall``         the send does not return until the fault is lifted: a send
                  on the wire, which a cancel cannot interrupt
================  ==========================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol, Sequence, runtime_checkable

from cendat.contracts import ALL, EngineSettings, ProductRef, Query
from cendat.engine import Engine

from .world import CASE_NAMES, Expected, TargetExpected

__all__ = [
    "AcceptanceHarness",
    "CASE_NAMES",
    "Expected",
    "FAILING_BEHAVIORS",
    "FAULT_BEHAVIORS",
    "Fault",
    "FaultHandle",
    "REQUEST_KINDS",
    "Sent",
    "TEST_KEY",
    "TargetExpected",
]

#: The synthetic API key of the testing package: valid in form, never a real
#: key, and used only by tests and by the reference harness.
TEST_KEY = "0123456789abcdef0123456789abcdef"

REQUEST_KINDS = ("metadata", "lookup", "data", "geometry")
FAULT_BEHAVIORS = ("fail", "fail_final", "withhold", "malformed", "wrong_columns", "echo_key", "refuse_key", "too_long",
                   "empty", "stall", "bare_header")
#: The behaviors after which the request has no usable answer.
FAILING_BEHAVIORS = ("fail", "fail_final", "malformed", "wrong_columns", "echo_key", "refuse_key", "too_long", "stall",
                     "bare_header")


def _pairs(value: Any) -> tuple:
    if isinstance(value, dict):
        value = tuple(value.items())
    return tuple((str(n), ALL if c in ("*", ALL) else str(c)) for n, c in value)


def _code_set(value: Any) -> Any:
    if value is None:
        return None
    if value is ALL or value == "*":
        return ALL
    if isinstance(value, str):
        return (value,)
    return tuple(sorted(set(value)))


@dataclass(frozen=True)
class Fault:
    """What to answer instead of the truth, for the requests that match.

    A request matches when it is of ``kind``; of ``product`` and ``level``
    when given; names each ``(level, code)`` of ``path`` or leaves that
    parent a wildcard (a wildcard request covers the code, so it matches);
    asks for exactly ``codes`` when given; asks for at least one code of
    ``touching`` when given (a wildcard request touches every code); and
    asks for every column of ``columns``. The fault answers the first
    ``times`` matching sends, or every one until it is lifted when ``times``
    is None. When several faults match one send, the one injected first
    answers it."""

    kind: str
    behavior: str
    product: Optional[ProductRef] = None
    level: Optional[str] = None
    path: Any = ()
    codes: Any = None
    touching: Any = ()
    columns: tuple = ()
    withhold: tuple = ()
    times: Optional[int] = None

    def __post_init__(self) -> None:
        if self.kind not in REQUEST_KINDS:
            raise ValueError(f"Fault.kind is one of {REQUEST_KINDS}")
        if self.behavior not in FAULT_BEHAVIORS:
            raise ValueError(f"Fault.behavior is one of {FAULT_BEHAVIORS}")
        if self.times is not None and (not isinstance(self.times, int) or self.times < 1):
            raise ValueError("Fault.times is None or 1 or more")
        if self.behavior == "withhold" and not self.withhold:
            raise ValueError("a withholding fault names what it withholds")
        object.__setattr__(self, "path", _pairs(self.path))
        object.__setattr__(self, "codes", _code_set(self.codes))
        object.__setattr__(self, "touching", _code_set(self.touching) or ())
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "withhold", tuple(self.withhold))

    def matches(self, sent: "Sent") -> bool:
        """Whether a request, described as :class:`Sent`, matches."""
        if sent.kind != self.kind:
            return False
        if self.product is not None and sent.product != self.product:
            return False
        if self.level is not None and sent.level != self.level:
            return False
        own = dict(sent.path)
        for name, code in self.path:
            value = own.get(name, ALL)
            if value is not ALL and value != code:
                return False
        if self.codes is not None and sent.codes != self.codes:
            return False
        if self.touching and sent.codes is not ALL and not set(self.touching) & set(sent.codes or ()):
            return False
        return all(c in sent.columns for c in self.columns)


@dataclass(frozen=True)
class Sent:
    """One send, as the transport saw it: its kind, product, level, parent
    path, codes and columns; whether it carried the key; the behavior of
    the fault that answered it (None: answered truthfully); and, for a data
    request answered with a table, ``reply``: its header and its rows in the
    order the reply gave them (None otherwise)."""

    kind: str
    product: Optional[ProductRef]
    level: Optional[str]
    path: tuple
    codes: Any
    columns: tuple = ()
    keyed: bool = False
    fault: Optional[str] = None
    reply: Optional[tuple] = None


@runtime_checkable
class FaultHandle(Protocol):
    """An injected fault (or a held catalog)."""

    @property
    def hits(self) -> int:
        """How many sends (or catalog calls) the fault has answered."""
        ...

    @property
    def entered(self) -> bool:
        """For a stall: whether a send has been held."""
        ...

    def wait_entered(self, timeout: float) -> bool:
        """For a stall: wait until a send is held; whether one is."""
        ...

    def lift(self) -> None:
        """End the fault: a held send returns with the true answer, and later
        sends are answered truthfully. Safe to repeat."""
        ...


@runtime_checkable
class AcceptanceHarness(Protocol):
    """An engine under test, its world and the controls the exercise uses.

    Method by method, what the production team implements:

    * :attr:`engine`: the engine under test, holding the key
      :meth:`key_text` names, with :class:`~cendat.contracts.EngineSettings`
      defaults; its clock is the one :meth:`advance_clock` moves.
    * :attr:`world`: the :class:`~cendat.testing.world.World` the fake
      transport answers from.
    * :meth:`query` and :meth:`expected`: a named case's query and its
      expected answer, :func:`~cendat.testing.world.expected_answer` over
      the world; the names are :data:`~cendat.testing.world.CASE_NAMES` and
      those given to :meth:`add_case`.
    * :meth:`add_case`: make a generated query answerable under a name.
    * :meth:`make_engine`: another engine over the same transport, key and
      clock, with these settings; closed by :meth:`close` if still open.
    * :meth:`inject`: start answering matching requests with a
      :class:`Fault`; returns its :class:`FaultHandle`.
    * :meth:`hold_catalog`: make every catalog call wait until the returned
      handle is lifted (a call whose ``cancel`` token is cancelled meanwhile
      raises ``OperationCancelled``).
    * :meth:`sends`: every send made so far by every engine of the harness,
      in the order they were sent, as :class:`Sent`, with the table each
      data reply held, its rows in the reply's order. The fake transport
      answers rows in an order of its own (not sorted), so that an engine
      that reorders them is seen.
    * :meth:`in_flight`: how many sends are on the wire now: sent and not
      yet returned, a cancelled send that has not returned included.
    * :meth:`peak_in_flight`: the most sends on the wire at once since the
      harness began (or since the last reset).
    * :meth:`advance_clock`: move the engines' clock forward; deadlines of
      sends on the wire are measured on it.
    * :meth:`key_text`: the text of the synthetic key the engines hold, to
      look for echoes of it.
    * :meth:`close`: lift every fault, close every engine made, release
      everything; leave no thread running.
    """

    engine: Engine
    world: Any

    def query(self, name: str) -> Query:
        ...

    def expected(self, name: str) -> Any:
        ...

    def add_case(self, name: str, query: Query) -> None:
        ...

    def make_engine(self, settings: EngineSettings = EngineSettings()) -> Engine:
        ...

    def inject(self, fault: Fault) -> FaultHandle:
        ...

    def hold_catalog(self) -> FaultHandle:
        ...

    def sends(self) -> Sequence[Sent]:
        ...

    def in_flight(self) -> int:
        ...

    def peak_in_flight(self, *, reset: bool = False) -> int:
        ...

    def advance_clock(self, seconds: float) -> None:
        ...

    def key_text(self) -> str:
        ...

    def close(self) -> None:
        ...
