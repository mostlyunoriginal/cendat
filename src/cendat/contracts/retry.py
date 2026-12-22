"""Retry: whether trying again can help, and what a retry may ask for.

* :func:`retry_eligibility` answers, for each unresolved partition of a
  result and for the result as a whole, whether a retry can help: ``yes``;
  ``after_new_key`` (the API refused the key, and only a different key can
  change that); or ``no``, with the reason (the boundaries are not
  available for the level, or a parent level cannot be listed). The app's
  "retry" button and an engine's retry use this one answer.

  **How the answers are derived.** A partition whose reason trying again
  cannot change is ``no``. Otherwise, a refused key stops the whole retry:
  when any record of the result's latest run on record was refused for the
  key (failure kind or ``cause`` ``invalid_key``), every other unresolved
  partition is ``after_new_key`` with reason ``invalid_key``, whatever it
  failed of, since every data request carries the key; a retry made while
  the engine's key is still that same key sends nothing at all. Else it is
  ``yes``. The result's answer is the best answer among its partitions:
  ``yes`` if any partition can be helped now, else ``after_new_key`` if any
  can be once the key is replaced, else ``no`` (also for a complete
  result, which has nothing outstanding).

  A listing of a walk of the geography that is still owed (a
  :class:`~.scope_walk.Discovery` whose outcome is pending, failed,
  unlistable or conflict) counts like an unresolved partition: one that
  the product cannot list is ``no``; under a refused key the others are
  ``after_new_key``; else ``yes`` (a retry walks again with fresh
  listings). They are answered in :attr:`RetryEligibility.discoveries`
  and take part in the result's answer and in ``outstanding``.
* :func:`query_columns` and :func:`retry_scope_problems` bound what a retry
  may request: every partition it would request must lie inside a clause of
  the result's own query that applies to its target, and every column must
  be one the query asks of that target. A ledger or a column list read from
  a saved result is never trusted to say so.

Pure functions over contract values.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from . import errors as E
from .ids import ALL
from .ledger_rules import run_order
from .plan import Partition, intents_for
from .query import Group, Query

__all__ = [
    "DiscoveryRetry",
    "PartitionRetry",
    "RETRY_ANSWERS",
    "RetryEligibility",
    "query_columns",
    "retry_eligibility",
    "retry_scope_problems",
]

#: The answers, best first.
RETRY_ANSWERS = ("yes", "after_new_key", "no")
#: Reasons trying again cannot change, whatever the key.
NOT_RETRYABLE = ("parent_not_listable", "scope.parent_not_listable", "geometry_unsupported", "geometry.unsupported")
#: The failure kind of a refused key.
KEY_REFUSED = "invalid_key"


@dataclass(frozen=True, slots=True, kw_only=True)
class PartitionRetry:
    """Whether retrying one unresolved partition can help: ``answer`` is one
    of :data:`RETRY_ANSWERS`; ``reason`` is the partition's reason, or
    ``invalid_key`` when the key was refused; ``data`` says whether its data
    (rather than only its boundaries) is unresolved."""

    partition: str
    answer: str
    reason: Optional[str]
    data: bool

    def __post_init__(self) -> None:
        if self.answer not in RETRY_ANSWERS:
            raise ValueError(f"PartitionRetry.answer is one of {RETRY_ANSWERS}")


@dataclass(frozen=True, slots=True, kw_only=True)
class DiscoveryRetry:
    """Whether retrying one listing still owed can help: ``answer`` is one
    of :data:`RETRY_ANSWERS`; ``reason`` is the discovery's reason (its
    outcome when it has none), or ``invalid_key`` when the key was
    refused."""

    discovery: Any
    answer: str
    reason: Optional[str]

    def __post_init__(self) -> None:
        if self.answer not in RETRY_ANSWERS:
            raise ValueError(f"DiscoveryRetry.answer is one of {RETRY_ANSWERS}")


@dataclass(frozen=True, slots=True, kw_only=True)
class RetryEligibility:
    """The answer for a whole result: ``yes`` when some partition can be
    helped by trying again now, else ``after_new_key`` when some partition
    can be helped once the key is replaced, else ``no``. ``outstanding`` is
    false for a complete result (a retry of it ends at once, sending
    nothing). ``partitions`` holds one entry per unresolved leaf, in ledger
    order; ``discoveries`` one per listing still owed, in the coverage's
    order."""

    answer: str
    outstanding: bool
    partitions: tuple = ()
    discoveries: tuple = ()

    def __post_init__(self) -> None:
        if self.answer not in RETRY_ANSWERS:
            raise ValueError(f"RetryEligibility.answer is one of {RETRY_ANSWERS}")

    def for_partition(self, pid: str) -> Optional[PartitionRetry]:
        return next((p for p in self.partitions if p.partition == pid), None)

    def ids(self, answer: str) -> tuple:
        """The ids of the partitions with this answer."""
        return tuple(p.partition for p in self.partitions if p.answer == answer)


def _key_refused(work: tuple) -> bool:
    """Whether a record of the latest run on record was refused for the key
    (failure kind or cause ``invalid_key``)."""
    if not work:
        return False
    order = run_order(work)
    latest = max(order.values())
    return any(
        order[r.run] == latest and r.failure is not None and KEY_REFUSED in (r.failure.kind, r.failure.cause)
        for r in work
    )


def retry_eligibility(coverage: Any) -> RetryEligibility:
    """Whether a retry of a result with this coverage can help (see the
    module docstring)."""
    refused = _key_refused(tuple(coverage.work))
    out = []
    for pc in coverage.partitions:
        if not pc.is_leaf or not pc.unresolved:
            continue
        data = pc.data == "unresolved"
        if pc.reason in NOT_RETRYABLE:
            out.append(PartitionRetry(partition=pc.id, answer="no", reason=pc.reason, data=data))
        elif refused:
            out.append(PartitionRetry(partition=pc.id, answer="after_new_key", reason=KEY_REFUSED, data=data))
        else:
            out.append(PartitionRetry(partition=pc.id, answer="yes", reason=pc.reason, data=data))
    owed = []
    for d in getattr(coverage, "discoveries", ()):
        if not d.owed:
            continue
        reason = d.reason if d.reason is not None else d.outcome
        if d.outcome == "unlistable":
            owed.append(DiscoveryRetry(discovery=d, answer="no", reason=reason))
        elif refused:
            owed.append(DiscoveryRetry(discovery=d, answer="after_new_key", reason=KEY_REFUSED))
        else:
            owed.append(DiscoveryRetry(discovery=d, answer="yes", reason=reason))
    answers = {p.answer for p in out} | {d.answer for d in owed}
    answer = next((a for a in RETRY_ANSWERS if a in answers), "no")
    return RetryEligibility(answer=answer, outstanding=bool(out or owed), partitions=tuple(out), discoveries=tuple(owed))


# --------------------------------------------------------------------------
# What a retry may request
# --------------------------------------------------------------------------


def query_columns(query: Query, target: int, *, members: Optional[Sequence[str]] = None,
                  attributes: Iterable[str] = ()) -> frozenset:
    """The names of the columns ``query`` asks of target ``target``, as
    :func:`~.query.planned_columns` lists them: its variables (for a group,
    ``members``, the group's columns as the catalog gives them; required),
    the attribute columns given in ``attributes`` when the options ask for
    attributes, ``NAME`` and ``GEO_ID`` when the options ask for them,
    ``GEO_ID`` when boundaries are asked for, and the level's geography."""
    from .query import planned_columns

    return frozenset(name for name, _ in planned_columns(query, target, members=members, attributes=tuple(attributes)))


def _inside(values: Sequence, codes: Any, clause: Any, names: Sequence[str]) -> bool:
    """Whether the pattern ``values`` (one entry per parent) with target
    ``codes`` lies inside ``clause`` for a level whose positions are
    ``names`` (parents, then the level)."""
    where = clause.where_map
    for name, value in zip(names[:-1], values):
        wanted = where.get(name, ALL)
        if wanted is ALL:
            continue
        if value is ALL or value not in wanted:
            return False
    wanted = where.get(names[-1], ALL)
    if wanted is ALL:
        return True
    return codes is not ALL and all(c in wanted for c in codes)


def _partition_problem(query: Query, p: Partition, applies: tuple) -> Optional[str]:
    if not isinstance(p, Partition):
        return "a partition is not a Partition"
    if not 0 <= p.target < len(query.targets):
        return f"partition {p.id} names target {p.target}, which the query does not have"
    level = query.targets[p.target].level
    names = tuple(level.requires) + (level.name,)
    path_names = tuple(n for n, _ in p.path)
    if path_names != tuple(level.requires[: len(path_names)]):
        return f"partition {p.id}'s path does not follow the parents of {level.name}"
    values = tuple(c for _, c in p.path) + (ALL,) * (len(level.requires) - len(path_names))
    clauses = [query.scope[i] for i in applies[p.target]]
    if p.codes is ALL:
        if any(_inside(values, ALL, c, names) for c in clauses):
            return None
        return f"partition {p.id} asks for every {level.name} under a path no clause of the query asks for in full"
    for code in p.codes:
        if not any(_inside(values, (code,), c, names) for c in clauses):
            return f"partition {p.id} asks for {level.name} {code}, which no clause of the query asks for there"
    return None


def retry_scope_problems(query: Query, partitions: Iterable[Partition], columns: Optional[dict] = None, *,
                         allowed: Optional[dict] = None) -> tuple:
    """Why a retry of a result of ``query`` may not request these
    partitions and columns: one message per problem, empty when every
    partition lies inside a clause of the query that applies to its target
    (computed from the query and the level alone) and, for each target in
    ``columns`` (target -> the column names the retry would request), the
    names are exactly the names in ``allowed`` (target -> the names
    :func:`query_columns` gives; given as a sequence, such as the names of
    :func:`~.query.planned_columns`, the order must match too)."""
    try:
        applies = tuple(i.clauses for i in intents_for(query))
    except E.CendatError:
        return ("the query's scope does not fit its targets",)
    out = []
    for p in partitions:
        problem = _partition_problem(query, p, applies)
        if problem is not None:
            out.append(problem)
    for t, names in sorted((columns or {}).items()):
        wanted = (allowed or {}).get(t)
        if wanted is None:
            out.append(f"the columns of target {t} cannot be checked against the query")
            continue
        if isinstance(wanted, (tuple, list)) and list(names) != list(wanted) and set(names) == set(wanted):
            out.append(f"target {t}: the result's columns are the query's, but not in the query's order")
            continue
        got = set(names)
        if got != set(wanted):
            extra = sorted(got - set(wanted))
            lacking = sorted(set(wanted) - got)
            parts = []
            if extra:
                parts.append("asks for " + ", ".join(extra[:5]) + ", which the query does not")
            if lacking:
                parts.append("lacks " + ", ".join(lacking[:5]) + ", which the query asks for")
            out.append(f"target {t}: the result's columns " + " and ".join(parts))
    return tuple(out)
