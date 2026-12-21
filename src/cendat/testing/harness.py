"""The acceptance harness: what an engine under test must offer the
acceptance exercise, and what the testing package gives it.

The exercise (``tests/unit/engine/acceptance.py`` and the tests that run
it) is written against :class:`cendat.engine.Engine`, the contract types and
this interface only, and runs unchanged against any engine.

**What an engine must provide.** Two things:

1. A way to construct it with an injected
   :class:`~cendat.contracts.transport.Transport`, a clock (a
   :class:`~cendat.engine.clock.Clock`; deadlines and waits are measured on
   it), :class:`~cendat.contracts.EngineSettings` and a
   :class:`~cendat.engine.Credential`, and to send every request through
   that transport's ``send``, with a
   :class:`~cendat.contracts.transport.SendContext` naming every key it
   holds (``held``) and who the send belongs to (``trace``: run, work,
   attempt and what the work is).
2. Its public surface: :class:`~cendat.engine.Engine` (``start``, ``plan``,
   ``retry``, ``set_credential``, ``close``, ``catalog``) and what its runs
   and results offer.

Everything else comes from :mod:`cendat.testing`, engine-neutral:

* :class:`~cendat.testing.world.World` and
  :func:`~cendat.testing.world.expected_answer`: the facts and, computed
  apart from any service, what each query must return;
* :class:`~cendat.testing.fake_api.FakeCensusAPI`: the services, answering
  from the world and the request alone;
* :class:`~cendat.testing.transport.FakeTransport`: the transport to
  inject. It builds each URL with
  :func:`~cendat.contracts.transport.request_url`, asks the fake services,
  turns the response into a :class:`~cendat.contracts.Reply` with the
  production decoder (:func:`cendat.engine.replies.decode_reply`), answers
  matching requests with the :class:`Fault` scripted for them, counts the
  sends on the wire, and records every send in a trace of :class:`Sent`;
* :class:`~cendat.testing.world_harness.WorldHarness`: this interface,
  over any engine given as a factory of that one constructor.

A harness for another engine is therefore
``WorldHarness(lambda transport, clock, settings, credential: MyEngine(...))``.
:class:`~cendat.testing.ReferenceHarness` is that for the reference engine,
plus :meth:`AcceptanceHarness.hold_catalog`, which needs the engine's own
catalog (the reference engine's catalog is not fetched through its
transport yet). The tests carry a second, deliberately minimal harness
built from these pieces and nothing of the reference engine but its
constructor.

**Request kinds** (:data:`REQUEST_KINDS`), told apart by the send's trace
where the URL cannot tell them (a lookup and a data request for ``NAME``
look the same):

* ``"metadata"``: a metadata request (no key);
* ``"lookup"``: a data request that lists the codes of a parent level,
  made while resolving (``get=NAME&for=county:*&in=state:44``);
* ``"data"``: any other data request, a confirmation of one code included;
* ``"geometry"``: a boundary request (no key).

A request's **level** is the level it asks for (a lookup: the level it
lists; geometry: the level of its layer), its **path** the parent codes it
names, outermost first (``ALL`` where a parent is a wildcard, left out, or
a list of codes), its **codes** those at its level (``ALL`` for a
wildcard), sorted.

**Fault behaviors** (:data:`FAULT_BEHAVIORS`): what the fake transport
answers instead of the truth, each something a misbehaving service sends:

================  ==========================================================
``fail``          HTTP 503: a failure trying again may cure
``fail_final``    HTTP 400 with the API's error text (TIGERweb: its error
                  object)
``withhold``      the true answer without the rows of ``Fault.withhold``
                  codes at the request's level, or for geometry without the
                  features of those ``GEO_ID`` values. A data reply is never
                  left empty by it (the API drops codes from a list, never
                  all of them): when nothing else would remain, the send is
                  answered truthfully and not counted
``truncate``      the true table without its last row (rows omitted
                  silently; applied only where two or more rows came back)
``malformed``     HTTP 200 whose body is not a well-formed table (geometry:
                  not a collection of features)
``html``          HTTP 200 with an HTML page
``wrong_columns`` a well-formed table with a column that was not asked for
                  (geometry: features without their identifier field)
``short_header``  the true table without its first requested column
``bare_header``   HTTP 200: a table with no rows whose header lacks a column
                  the request asked for (a lookup's: only the level's
                  column; a data request's: without its first column)
``repeat_row``    the true table with its first row twice
``echo_key``      a reply containing :meth:`AcceptanceHarness.key_text`:
                  the true answer with one text replaced by one holding it
``refuse_key``    the API's invalid-key answer (HTTP 302 with its header,
                  and the cookie that repeats the request's URL, key
                  included, as the live service sends it)
``too_long``      what an over-long URL produces (HTTP 414)
``empty``         HTTP 204
``oversized``     a well-formed body of ``Fault.size`` bytes (to pass a small
                  ceiling on reply bytes)
``short_page``    a boundary page with half its features, saying more remain
``conflicting``   a boundary reply with its first feature again, in another
                  shape
``stall``         held when the send is submitted, until the fault is lifted;
                  then the true answer (a send on the wire, which a cancel
                  cannot interrupt)
``hold_reply``    answered truthfully, and the answer held before it is
                  delivered, until the fault is lifted
================  ==========================================================

**Moments** (:data:`MOMENTS`): a test can wait for, or hold at, four
moments. *A send submitted* and *a response delivered* are holds in the
transport (:meth:`AcceptanceHarness.barrier`, the behaviors ``stall`` and
``hold_reply``). *A work item settled* and *a result published* are read
from the run's own events (``WorkFinished``, ``RunFinished``), which are
part of every engine's public surface. The clock is moved with
:meth:`AcceptanceHarness.advance_clock`.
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
    "MOMENTS",
    "REQUEST_KINDS",
    "Sent",
    "TEST_KEY",
    "TargetExpected",
]

#: The synthetic API key of the testing package: valid in form, never a real
#: key, and used only by tests and by the harnesses.
TEST_KEY = "0123456789abcdef0123456789abcdef"

REQUEST_KINDS = ("metadata", "lookup", "data", "geometry")
FAULT_BEHAVIORS = ("fail", "fail_final", "withhold", "truncate", "malformed", "html", "wrong_columns", "short_header",
                   "bare_header", "repeat_row", "echo_key", "refuse_key", "too_long", "empty", "oversized", "short_page",
                   "conflicting", "stall", "hold_reply")
#: The behaviors after which the request has no usable answer.
FAILING_BEHAVIORS = ("fail", "fail_final", "malformed", "html", "wrong_columns", "short_header", "echo_key", "refuse_key",
                     "too_long", "stall", "bare_header", "oversized", "repeat_row")
#: The moments a test can wait for or hold at (see the module docstring).
MOMENTS = ("submitted", "delivered", "settled", "published")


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
    when given (a boundary request names no dataset: there ``product``
    matches by its vintage); names each ``(level, code)`` of ``path`` or
    leaves that parent a wildcard (a wildcard request covers the code, so
    it matches); asks for exactly ``codes`` when given; asks for at least
    one code of ``touching`` when given (a wildcard request touches every
    code); and asks for every column of ``columns``. The first ``skip``
    matching sends pass untouched (which occurrence of such a request is
    answered); then the fault answers the next ``times`` matching sends, or
    every one until it is lifted when ``times`` is None. When several
    faults match one send, the one injected first answers it. ``size`` is
    the body size of ``oversized``."""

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
    skip: int = 0
    size: int = 4096

    def __post_init__(self) -> None:
        if self.kind not in REQUEST_KINDS:
            raise ValueError(f"Fault.kind is one of {REQUEST_KINDS}")
        if self.behavior not in FAULT_BEHAVIORS:
            raise ValueError(f"Fault.behavior is one of {FAULT_BEHAVIORS}")
        if self.times is not None and (not isinstance(self.times, int) or self.times < 1):
            raise ValueError("Fault.times is None or 1 or more")
        if not isinstance(self.skip, int) or isinstance(self.skip, bool) or self.skip < 0:
            raise ValueError("Fault.skip is 0 or more")
        if not isinstance(self.size, int) or isinstance(self.size, bool) or not 16 <= self.size <= 1024 * 1024:
            raise ValueError("Fault.size is from 16 bytes to 1 MiB")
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
        if self.product is not None:
            if sent.product is not None:
                if sent.product != self.product:
                    return False
            elif sent.vintage != self.product.vintage:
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
    """One send, as the transport saw it: what the request asks for (its
    kind, product, level, parent path, codes and columns; for a boundary
    request the ``vintage`` of its service and no product), whether it
    carried the key, the behavior of the fault that answered it (None:
    answered truthfully); and the trace: the ``run``, ``work`` and
    ``attempt`` the engine said it belongs to, the ``url`` as sent without
    the key, the ``status`` and size (``nbytes``) of the response delivered
    (None until it is delivered, and for a send that never was), and the
    times it was submitted and delivered on the harness's clock. ``reply``
    is a table's header and rows in the order the response gave them, and
    ``document`` a document's parsed JSON (None otherwise). ``endpoint`` is
    what the service read the request as: ``data``, ``metadata``,
    ``tiger_query`` (a boundary page), ``tiger_count`` (a count of
    boundaries, which fetches none), ``tiger_meta`` or ``unknown``.
    ``for_`` and ``in_`` are a data request's predicate exactly as the
    service read it (``(level, codes)``, ``((parent, codes), ...)``, codes
    in the request's order, ``ALL`` for ``*``); ``columns`` its ``get``, in
    order. ``kind`` and the trace are the engine's account of the send;
    ``endpoint`` and everything else the request's own."""

    kind: str
    product: Optional[ProductRef]
    level: Optional[str]
    path: tuple
    codes: Any
    columns: tuple = ()
    keyed: bool = False
    fault: Optional[str] = None
    reply: Optional[tuple] = None
    vintage: Optional[int] = None
    run: Optional[str] = None
    work: Optional[str] = None
    attempt: Optional[int] = None
    url: str = ""
    status: Optional[int] = None
    nbytes: Optional[int] = None
    sent_at: Optional[float] = None
    answered_at: Optional[float] = None
    document: Any = None
    endpoint: str = "unknown"
    for_: Any = None
    in_: tuple = ()

    @property
    def counts_only(self) -> bool:
        """Whether the request only counts boundaries (it fetches none)."""
        return self.endpoint == "tiger_count"


@runtime_checkable
class FaultHandle(Protocol):
    """An injected fault, a barrier, or a held catalog."""

    @property
    def hits(self) -> int:
        """How many sends (or catalog calls) the fault has answered."""
        ...

    @property
    def entered(self) -> bool:
        """For a hold: whether a send has been held."""
        ...

    def wait_entered(self, timeout: float) -> bool:
        """For a hold: wait until a send is held; whether one is."""
        ...

    def lift(self) -> None:
        """End the fault: a held send goes on with the true answer, and later
        sends are answered truthfully. Safe to repeat."""
        ...


@runtime_checkable
class AcceptanceHarness(Protocol):
    """An engine under test, its world and the controls the exercise uses.

    * :attr:`engine`: the engine under test, holding the key
      :meth:`key_text` names, with :class:`~cendat.contracts.EngineSettings`
      defaults; its clock is the one :meth:`advance_clock` moves.
    * :attr:`world`: the :class:`~cendat.testing.world.World` the fake
      services answer from.
    * :meth:`query` and :meth:`expected`: a named case's query and its
      expected answer, :func:`~cendat.testing.world.expected_answer` over
      the world; the names are :data:`~cendat.testing.world.CASE_NAMES` and
      those given to :meth:`add_case`.
    * :meth:`add_case`: make a generated query answerable under a name.
    * :meth:`make_engine`: another engine over the same transport, key and
      clock, with these settings; closed by :meth:`close` if still open.
    * :meth:`inject`: start answering matching requests with a
      :class:`Fault`; returns its :class:`FaultHandle`.
    * :meth:`barrier`: hold matching sends at a moment, ``"submitted"`` or
      ``"delivered"`` (see the module docstring), with a :class:`Fault`'s
      matching arguments; returns its :class:`FaultHandle`.
    * :meth:`hold_catalog`: make every catalog call wait until the returned
      handle is lifted (a call whose ``cancel`` token is cancelled meanwhile
      raises ``OperationCancelled``). Optional: a harness whose engine
      fetches its catalog through the transport holds metadata requests
      instead, and one that cannot raises ``NotImplementedError``.
    * :meth:`sends`: the trace: every send made so far by every engine of
      the harness, in the order they were submitted, as :class:`Sent`. The
      fake services answer rows in an order of their own (not sorted), one
      for each request, so that an engine that reorders them, or pairs the
      rows of two replies by position, is seen.
    * :meth:`in_flight`: how many sends are on the wire now: submitted and
      not yet returned, a cancelled send that has not returned included.
    * :meth:`peak_in_flight`: the most sends on the wire at once since the
      harness began (or since the last reset).
    * :meth:`advance_clock`: move the engines' clock forward; deadlines of
      sends on the wire are measured on it.
    * :meth:`key_text`: the text of the synthetic key the engines hold, to
      look for echoes of it.
    * :meth:`places`: the places of a level that a product has in the world
      the fake services answer from (code tuples, outermost first), to
      tell whether a code a request names exists; :meth:`variables`: the
      variables a product offers, for writing generated queries.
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

    def barrier(self, moment: str, kind: str, **match: Any) -> FaultHandle:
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

    def places(self, product: ProductRef, level: str) -> tuple:
        ...

    def variables(self, product: ProductRef) -> tuple:
        ...

    def close(self) -> None:
        ...
