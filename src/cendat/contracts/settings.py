"""Execution settings: not part of a query.

Values out of range raise :class:`~.errors.QueryError` with
``settings.out_of_range``, every problem at once.

The :class:`Budgets` defaults are provisional, to be replaced by measured
values.

**Given, or left at its default.** A default of :class:`Budgets`, and of
``RunSettings.deadline``, is an ordinary number that knows it is one:
:meth:`Budgets.given` and :meth:`RunSettings.given` say whether the caller set a
limit. A limit a caller gives always binds; a default may be read more loosely
where its text says so. The rule:

* a default taken from another settings value stays a default in its own field
  (``Budgets(reply_bytes=Budgets().reply_bytes)``, ``dataclasses.replace``,
  a copy, a pickle; ``min(Budgets().reply_bytes, 10**9)`` too, which is that very
  number passed on). In another field, where it is not the default, it is
  given;
* any other number is given, one equal to the default included
  (``int(Budgets().reply_bytes)``, ``64 * 1024 * 1024``).

Two settings that hold the same numbers and differ in which were given are
not equal, and hash differently. Written as JSON a default is a plain number:
whoever saves settings saves the given ones only.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

from . import errors as E
from .ids import PARTITION_ID_RE
from .plan import DEFAULT_RETRIES, PlanPolicy

RETRY_WHAT = ("all", "data", "geometry")


def _int_in(problems: E.Problems, owner: Any, name: str, low: int, high: int) -> None:
    value = getattr(owner, name)
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        problems.add(
            E.SETTINGS_OUT_OF_RANGE,
            f"{name} is a whole number from {low:,} to {high:,}.",
            path=(name,),
            value=value,
        )


def _seconds_in(problems: E.Problems, owner: Any, name: str, high: float) -> None:
    value = getattr(owner, name)
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not math.isfinite(value)
        or not 0 < value <= high
    ):
        problems.add(
            E.SETTINGS_OUT_OF_RANGE,
            f"{name} is a number of seconds above 0 and at most {high:g}.",
            path=(name,),
            value=value,
        )


class _DefaultInt(int):
    """A default: a whole number like any other, but nobody gave it."""

    __slots__ = ()


class _DefaultFloat(float):
    """A default: a number like any other, but nobody gave it."""

    __slots__ = ()


def _is_given(owner: Any, name: str, names: tuple) -> bool:
    if name not in names:
        raise ValueError(f"{type(owner).__name__} has no limit {name!r} that may be given")
    value = getattr(owner, name)
    return not isinstance(value, (_DefaultInt, _DefaultFloat)) or value != owner.__dataclass_fields__[name].default


def _identity(owner: Any, limits: tuple) -> tuple:
    """What tells two settings values apart: every value, and which of the
    ``limits`` were given."""
    return (tuple(getattr(owner, name) for name in owner.__dataclass_fields__),
            tuple(name for name in limits if _is_given(owner, name, limits)))


_BUDGET_HIGH = 10**15
#: The default of :attr:`EngineSettings.bytes_in_flight`.
DEFAULT_BYTES_IN_FLIGHT = 1024 * 1024 * 1024


@dataclass(frozen=True, slots=True, kw_only=True)
class EngineSettings:
    """Settings shared by every run of one engine.

    * ``max_in_flight``: the most requests on the wire at once;
    * ``connect_timeout``: the seconds a connection may take;
    * ``bytes_in_flight``: the memory for replies of every run, preview and
      metadata read together: for each request that is out, the most its
      reply may be, or the window of a reply read as it arrives; then its
      body, until its rows are stored. A request waits
      while there is no room. A run whose own limits
      (``Budgets.bytes_in_flight`` and one ``Budgets.reply_bytes`` more) do
      not fit goes narrower: the ones it was not given are lowered to what
      fits. When those the caller gave could never fit, it is refused as it is
      started, naming this setting. The
      default (1 GiB) is provisional, to be replaced by a measured one."""

    max_in_flight: int = 32
    connect_timeout: float = 10.0
    bytes_in_flight: int = DEFAULT_BYTES_IN_FLIGHT

    def __post_init__(self) -> None:
        problems = E.Problems("settings")
        _int_in(problems, self, "max_in_flight", 1, 256)
        _seconds_in(problems, self, "connect_timeout", 300.0)
        _int_in(problems, self, "bytes_in_flight", 1024 * 1024, _BUDGET_HIGH)
        problems.raise_if_any()


#: The default limit on one reply as decompressed: the run's budget
#: (:attr:`Budgets.reply_bytes`) and a send's ceiling
#: (:attr:`cendat.contracts.transport.SendContext.max_reply_bytes`).
DEFAULT_REPLY_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True, slots=True, kw_only=True)
class Budgets:
    """Limits of one run, each with one meaning.

    The counted limits:

    * ``partitions``: what the walk of the query's geography counts, every
      target together: each leaf (and each code of an explicit leaf), each
      listing and each named place a wildcard leaf expects, counted before
      it is built (past it the query is refused while it is resolved,
      naming this setting); and every partition of the run's ledger,
      parents that were split and their children alike (a retry's ledger
      includes what it carries from its parent);
    * ``work``: logical work created for this execution: the planned items
      (joins included) and whatever expansion adds at run time (a batch
      split for codes it left out, with a confirmation for each; a request
      divided because it was too long). Lookups, sends and a record of
      work refused for a limit do not count against this limit.
    * ``attempts`` counts each send accepted by the transport once, including
      metadata, lookups, data, confirmations, boundary pages and resends.
      Cancellation or expiry at the claim costs no send. A transport
      refusing entry as cancelled returns the provisional charge.
    * ``rows``: data rows held for publication across every set of the run,
      the rows a retry carries from its parent included;
    * ``features``: for each set, the distinct boundary identifiers held
      with a boundary, those a retry carries included.

    And the limits in bytes, each counting exactly one thing:

    * ``reply_bytes``: one HTTP reply as decompressed, a failed one
      included. The transport enforces it while reading and the engine
      checks planned replies before processing or retrying them. **When it is
      given** it binds every reply. **Its default** bounds a reply that is read
      whole (metadata, a listing of codes) and never says whether a data
      request may finish: a data reply longer than that is read as it arrives,
      whatever its length. (One of which nothing can come any more, for it
      is no table, an error page say, or repeats the key, is read at most this
      much further.)
    * ``bytes_in_flight``: for each send that is out, the most its reply may
      be (or what is left, when nothing else of the run is out), or, for a
      reply read as it arrives, the bytes not turned into rows yet (such a
      reply is refused by this limit only when one of its rows is longer than
      it, never for how its bytes came. Beside a small limit there may be up
      to 128 KiB more than it says: the piece just read and what rows are
      read from at once, 64 KiB each; and of a body that is no table, an
      error page say, its first MiB); the bodies
      of table replies that have arrived
      and are not yet settled (a reply's until its rows are committed or
      let go, a chunk's until its join is settled), the rows of a chunk that was
      read as it arrived, as its body would be; and the workspace of
      comparing evidence, sealing stored rows and joining chunks, each
      reserved before use. A large comparison may use a private temporary
      file containing only geography codes, removed when the comparison ends.
    * ``retained_bytes`` counts stored rows and their piece index, rows
      awaiting commitment, fragments kept for inspection, data witnesses, boundary features
      and what a retry carries from its parent in full. Rows are reserved
      before writing. The work and attempts limits bound the ledger
      separately. The ledger, notices and the boundary and partition indexes
      built on demand count towards ``Result.held_bytes`` but are outside
      this storage limit.

    A plan whose planned work, partitions or first sends do not fit is
    refused before any of it is sent (``plan.too_large``, the issue's
    ``path`` naming the limit). A retry also checks its carried rows across
    all sets, features per set and retained bytes before admission. If any
    exceed the new limits, ``PlanLimitError`` gives the minimum for each.
    Work stopped by a limit at run time ends ``limit_exceeded``.
    The failure's reason names the limit, and the result
    carries one ``plan.too_large`` notice for each limit that stopped
    something, its ``path`` ``("budgets", name)`` and its ``value`` the
    name. The byte defaults hold a reply of 64 MiB, 256 MiB in flight and
    1 GiB retained: what a laptop can keep beside the application, with
    headroom for what no budget counts (the interpreter, threads, other
    libraries)."""

    partitions: int = _DefaultInt(100_000)
    work: int = _DefaultInt(200_000)
    attempts: int = _DefaultInt(500_000)
    rows: int = _DefaultInt(50_000_000)
    reply_bytes: int = _DefaultInt(DEFAULT_REPLY_BYTES)
    bytes_in_flight: int = _DefaultInt(256 * 1024 * 1024)
    retained_bytes: int = _DefaultInt(1024 * 1024 * 1024)
    features: int = _DefaultInt(1_000_000)

    def __post_init__(self) -> None:
        problems = E.Problems("settings")
        for name in _BUDGETS:
            _int_in(problems, self, name, 1, _BUDGET_HIGH)
        problems.raise_if_any()

    def given(self, name: str) -> bool:
        """Whether the caller set the limit ``name``, rather than leaving it
        at its default (see the module docstring)."""
        return _is_given(self, name, _BUDGETS)

    def __eq__(self, other: Any) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return _identity(self, _BUDGETS) == _identity(other, _BUDGETS)

    def __hash__(self) -> int:
        return hash(_identity(self, _BUDGETS))


_BUDGETS = ("partitions", "work", "attempts", "rows", "reply_bytes", "bytes_in_flight", "retained_bytes", "features")


#: The planner policy a run uses when its settings name none.
DEFAULT_PLAN_POLICY = PlanPolicy()


@dataclass(frozen=True, slots=True, kw_only=True)
class RunSettings:
    """Settings of one run.

    ``max_workers``, ``retries``, ``timeout``, ``deadline`` and ``budgets``
    are run settings: a retry uses the ones it is given. ``plan`` shapes the
    requests (how codes are batched, how columns are chunked): a fresh run
    uses it, and a retry keeps the policy its parent was planned by unless
    ``plan`` was given explicitly (:attr:`plan_given`), even as a value equal
    to the default.

    ``retries`` is how often one request may be sent again. With ``retries=0``,
    and no ``budgets.reply_bytes`` given, a run sends one request at a time,
    whatever ``max_workers`` says: one that goes out beside another has to be sent
    again when its reply is longer than is read of such a one.
    ``timeout`` is how long a send may go without receiving anything.
    ``deadline`` limits one send. **When it is given** it covers the whole
    transfer on the wire, to its last byte. **Its default** covers a data
    request until its reply's body begins; from then on it is renewed by
    every piece of the body that arrives, so a data reply that keeps coming is
    never cut by it, and ``timeout`` alone bounds silence. A body that turns out
    to be no table renews it no more, nor does one that goes on for more than a
    MiB without a row. Any other reply has
    a limit on its size, and the default covers it whole. Time the
    engine itself takes between two reads (to read rows, or waiting for its
    turn to) never counts. A default deadline shorter than ``timeout`` is as
    long as that; one that was given may not be shorter.
    """

    max_workers: int = 25
    retries: int = DEFAULT_RETRIES
    timeout: float = 30.0
    deadline: float = _DefaultFloat(300.0)
    budgets: Budgets = Budgets()
    plan: PlanPolicy = DEFAULT_PLAN_POLICY

    @property
    def plan_given(self) -> bool:
        """Whether ``plan`` was passed explicitly rather than left to its
        default."""
        return self.plan is not DEFAULT_PLAN_POLICY

    def given(self, name: str) -> bool:
        """Whether the caller set the limit ``name`` (``deadline``), rather
        than leaving it at its default (see the module docstring)."""
        return _is_given(self, name, _RUN_LIMITS)

    def __eq__(self, other: Any) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return _identity(self, _RUN_LIMITS) == _identity(other, _RUN_LIMITS)

    def __hash__(self) -> int:
        return hash(_identity(self, _RUN_LIMITS))

    def __post_init__(self) -> None:
        problems = E.Problems("settings")
        _int_in(problems, self, "max_workers", 1, 256)
        _int_in(problems, self, "retries", 0, 10)
        _seconds_in(problems, self, "timeout", 600.0)
        _seconds_in(problems, self, "deadline", 3600.0)
        if not problems and self.given("deadline") and self.deadline < self.timeout:
            problems.add(
                E.SETTINGS_OUT_OF_RANGE,
                "deadline, the hard limit on one send, cannot be shorter than timeout.",
                path=("deadline",),
                value=self.deadline,
            )
        if not isinstance(self.budgets, Budgets):
            problems.add(E.SETTINGS_OUT_OF_RANGE, "budgets is a Budgets value.", path=("budgets",), value=self.budgets)
        if not isinstance(self.plan, PlanPolicy):
            problems.add(E.SETTINGS_OUT_OF_RANGE, "plan is a PlanPolicy value.", path=("plan",), value=self.plan)
        problems.raise_if_any()


_RUN_LIMITS = ("deadline",)


@dataclass(frozen=True, slots=True, kw_only=True)
class RetrySelector:
    """What a retry asks for again: ``"all"``, ``"data"`` or ``"geometry"``,
    and which partitions (``None``: every unresolved one). When resolution
    was interrupted only the unrestricted default can be used."""

    what: str = "all"
    partitions: Optional[tuple] = None

    def __post_init__(self) -> None:
        problems = E.Problems("settings")
        if self.what not in RETRY_WHAT:
            problems.add(E.SETTINGS_OUT_OF_RANGE, f"what is one of {', '.join(RETRY_WHAT)}.", path=("what",), value=self.what)
        partitions = self.partitions
        if partitions is not None:
            if isinstance(partitions, str) or not isinstance(partitions, (tuple, list)):
                problems.add(E.SETTINGS_OUT_OF_RANGE, "partitions is None or a sequence of partition ids.", path=("partitions",), value=partitions)
                partitions = None
            else:
                partitions = tuple(dict.fromkeys(partitions))
                for i, pid in enumerate(partitions):
                    if not isinstance(pid, str) or not PARTITION_ID_RE.fullmatch(pid):
                        problems.add(E.SETTINGS_OUT_OF_RANGE, "A partition id looks like 'p000001'.", path=("partitions", i), value=pid)
        problems.raise_if_any()
        object.__setattr__(self, "partitions", partitions)
