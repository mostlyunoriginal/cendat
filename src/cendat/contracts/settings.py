"""Execution settings: not part of a query.

Values out of range raise :class:`~.errors.QueryError` with
``settings.out_of_range``, every problem at once.

The :class:`Budgets` defaults are provisional, to be replaced by measured
values.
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
      reply may be; then its body, until its rows are stored. A request waits
      while there is no room. A run whose own limits
      (``Budgets.bytes_in_flight`` and one ``Budgets.reply_bytes`` more)
      could never fit is refused when it is started, naming this setting. The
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
      checks planned replies before processing or retrying them.
    * ``bytes_in_flight``: for each send that is out, the most its reply may
      be (or what is left, when nothing else of the run is out); the bodies
      of table replies that have arrived
      and are not yet settled (a reply's until its rows are committed or
      let go, a chunk's until its join is settled), and the workspace of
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

    partitions: int = 100_000
    work: int = 200_000
    attempts: int = 500_000
    rows: int = 50_000_000
    reply_bytes: int = DEFAULT_REPLY_BYTES
    bytes_in_flight: int = 256 * 1024 * 1024
    retained_bytes: int = 1024 * 1024 * 1024
    features: int = 1_000_000

    def __post_init__(self) -> None:
        problems = E.Problems("settings")
        for name in ("partitions", "work", "attempts", "rows", "reply_bytes", "bytes_in_flight", "retained_bytes", "features"):
            _int_in(problems, self, name, 1, _BUDGET_HIGH)
        problems.raise_if_any()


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
    """

    max_workers: int = 25
    retries: int = DEFAULT_RETRIES
    timeout: float = 30.0
    deadline: float = 300.0
    budgets: Budgets = Budgets()
    plan: PlanPolicy = DEFAULT_PLAN_POLICY

    @property
    def plan_given(self) -> bool:
        """Whether ``plan`` was passed explicitly rather than left to its
        default."""
        return self.plan is not DEFAULT_PLAN_POLICY

    def __post_init__(self) -> None:
        problems = E.Problems("settings")
        _int_in(problems, self, "max_workers", 1, 256)
        _int_in(problems, self, "retries", 0, 10)
        _seconds_in(problems, self, "timeout", 600.0)
        _seconds_in(problems, self, "deadline", 3600.0)
        if not problems and self.deadline < self.timeout:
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
