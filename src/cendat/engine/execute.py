"""The work of a run after its plan is fixed, and its result. Internal to
engines.

:class:`_Execution` does the work in plan order, one request at a time:
data and confirmation tables settle into stored rows (a batch missing some
codes is split and each missing code confirmed on its own; an asserted
code or pattern missing from a wildcard reply is carved out; a leaf whose
request is too long is divided), column chunks are joined
(:func:`_join_tables`), and boundaries are fetched and reconciled after the
data.

A table reply is read a batch of rows at a time (:class:`_Intake`): each
batch is checked (:class:`cendat.engine.checks.TableCheck`) and, for a
reply that settles a leaf, written to private storage
(:class:`cendat.engine.store.StagedRows`) that no ledger, result, fragment
or export can see; only when the last check has passed are the rows
committed, in one step, as the leaf's pieces. A check that fails, a cancel,
a limit or an exception discards them. Chunks of columns wait for their
join as their replies' bodies (:class:`_Chunk`), and are joined a batch at
a time (:func:`_join_tables`). What is held is reserved in the run's
account before it is held and given back when it goes: a reply's body
(``bytes_in_flight``) until its rows are committed or discarded, a chunk's
until its join is settled, the workspace of sealing and joining
(``bytes_in_flight``) while it is used, and the private storage
(``retained_bytes`` and ``rows``) before each batch is written, in the
form the rows keep, so committing and publishing them never needs more.
Fragments and boundary features are retained too; at publication the
account holds exactly what the result holds
(:func:`cendat.engine.store.held_bytes`).

Every counted limit is decided by the run's account
(:class:`cendat.engine.budget.Account`). Expansion is made whole or not at
all: what a leaf's split or division adds (its partitions and every item of
work, joins included) is planned completely, then reserved in one step
(partitions, work, and the allowance of the planned item it descends from);
if anything does not fit, nothing is created, the item ends
``limit_exceeded`` naming the limit, and chunks that arrived for the leaf
are kept for inspection only. It then assembles
the result (:meth:`_Execution.assemble`): the coverage is built only by
:func:`cendat.engine.ledger.derive_coverage` and checked against what the
query owes and against the rows held before it is published. Assembly
reads the execution's whole state (its work, partitions, rows, fragments,
boundaries and notices), so it stays a part of :class:`_Execution`.
"""

from __future__ import annotations

import dataclasses
import itertools
import json
from array import array
import logging
import operator
from collections import deque
from dataclasses import dataclass, replace
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Optional, Sequence

from cendat.contracts import (
    ALL,
    Attempt,
    Column,
    FAILURE_KINDS,
    FailureRecord,
    Issue,
    Notice,
    Partition,
    Plan,
    PlanPolicy,
    Progress,
    ReplyTable,
    Resolution,
    RunState,
    Work,
    WorkAdded,
    WorkFinished,
    column_problems,
    failure_code,
    obligations,
    partition_id,
    work_id,
)
from contextlib import nullcontext

from cendat.contracts.errors import quoted, shown_text
from cendat.contracts.plan import REPLY_BATCH_ROWS
from cendat.contracts.coverage import UNRESOLVED_WORK_STATES, failure_records
from cendat.contracts.patterns import PatternIndex, is_prefix_pattern
from cendat.contracts.ledger_rules import outermost

from . import budget as B
from . import checks as C
from . import ledger as L
from . import planner as P
from .store import (
    SegmentBuilder,
    StagedRows,
    StoredFragment,
    StoredResult,
    StoredSet,
    effective_columns,
    feature_bytes,
    geography_problems,
    held_bytes,
    open_segment_problems,
)
from .resolve import _evidence
from .work import _Cancelled, _Internal, _WorkState, _failure, _issue, _redacted

if TYPE_CHECKING:
    from .driver import _Driver

logger = logging.getLogger("cendat.engine")

MAX_SUBDIVIDE_DEPTH = 3


@dataclass(frozen=True)
class _Provenance:
    """What a result records of the plan it was made under: the plan's
    digest (None when no plan was fixed), its policy, the capability-map
    version and the catalog generation. Taken from the plan itself, so a
    plan started later (after a catalog refresh, or under other default
    settings) keeps them."""

    plan_digest: Optional[str]
    policy: PlanPolicy
    capability_version: int
    catalog_generation: int

    @classmethod
    def of_plan(cls, plan: Plan) -> "_Provenance":
        return cls(plan.digest(), plan.policy, plan.capability_version, plan.catalog_generation)

    @classmethod
    def of_result(cls, result: Any) -> "_Provenance":
        policy = getattr(result, "policy", None)
        if not isinstance(policy, PlanPolicy):
            policy = PlanPolicy(version=result.policy_version)
        return cls(result.plan_digest, policy, result.capability_version, result.catalog_generation)


def _boundary_pairs(document: Any, capability: Any) -> Optional[list]:
    """A boundary reply's features as ``(GEO_ID, geometry text)`` pairs: the
    identifier is the capability's prefix and the feature's identifier
    field, the geometry its GeoJSON text (``"null"`` when it has none); an
    identifier that is not text is passed on for the checks to refuse. None
    when the document is not a collection of features."""
    if not isinstance(document, Mapping):
        return None
    features = document.get("features")
    if not isinstance(features, (tuple, list)):
        return None
    prefix = capability.id_prefix if capability is not None else ""
    id_field = capability.id_field if capability is not None else "GEOID"
    pairs = []
    for feature in features:
        if not isinstance(feature, Mapping):
            continue
        props = feature.get("properties")
        own = props.get(id_field) if isinstance(props, Mapping) else None
        geoid = prefix + own if isinstance(own, str) else own
        try:
            text = json.dumps(_geojson_order(feature.get("geometry")), separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            text = "null"
        pairs.append((geoid, text))
    return pairs


def _geojson_order(value: Any) -> Any:
    """A parsed JSON value as plain lists and dicts, each object's members
    in GeoJSON's usual order: ``type``, then ``coordinates``, then the rest
    by name. A geometry's text is thereby the same however the reply's
    parser kept the members."""
    if isinstance(value, Mapping):
        keys = [k for k in ("type", "coordinates") if k in value] + sorted(k for k in value if k not in ("type", "coordinates"))
        return {k: _geojson_order(value[k]) for k in keys}
    if isinstance(value, (list, tuple)):
        return [_geojson_order(v) for v in value]
    return value


@dataclass(frozen=True)
class _Over:
    """What a reply's check gives in place of its rows when a limit refused
    to hold its body: the limit's name."""

    limit: str
    nbytes: int
    status: Optional[int]


class _Intake:
    """One table's rows on their way to the store, read a batch at a time
    (a reply's from its body, a join's from the rows it made).

    Each batch is given to the reply's checks
    (:class:`~cendat.engine.checks.TableCheck`, none for a join), and, for
    rows that settle a leaf, to the decisions of settling as they pass (the
    rows a partition carved out are dropped; the explicit codes and the
    asserted places that came back are noted, which are bounded by the
    partition's own lists), and written to private storage
    (:class:`~cendat.engine.store.StagedRows`) that nothing else can see:
    each batch's rows and storage are reserved in the run's account
    (``rows``, ``retained_bytes``) before it is written. When a limit
    refuses a batch, the storage is let go and given back, the refusal is
    kept for the verdict, and the batches that follow are still checked
    (a check's problem comes before a limit, as it always has).

    The body of a reply is reserved (``bytes_in_flight``) by :meth:`hold`
    when it arrives, and given back by :meth:`close`, which also lets go of
    whatever was not committed. :meth:`close` is safe to repeat; every path
    that takes an intake closes it, an exception's included."""

    __slots__ = ("account", "check", "staged", "storage", "body", "refused", "kept", "nbytes", "n_rows",
                 "_excluded", "_ex_key", "_wanted", "returned", "_asserted", "_as_key", "hit", "_level")

    def __init__(self, account: Any, *, header: Sequence, p: Partition, level: str, check: Optional[C.TableCheck],
                 positions: Optional[Sequence], width: int, nbytes: Optional[int]) -> None:
        self.account = account
        self.check = check
        self.nbytes = nbytes
        self.n_rows = 0
        self.kept = 0
        self.refused: Optional[str] = None
        self.body: Any = None
        self.storage: Any = None
        self.staged = StagedRows(width, positions, account) if positions is not None else None
        self.returned: set = set()
        self.hit: set = set()
        self._excluded = self._ex_key = self._wanted = self._asserted = self._as_key = self._level = None
        names = tuple(p.names) + (level,)
        if self.staged is None or not all(n in header for n in names):
            return  # no rows settle (a chunk), or the checks will refuse the header
        header = list(header)
        key = operator.itemgetter(*[header.index(n) for n in names])
        single = len(names) == 1
        as_tuple = (lambda r: (key(r),)) if single else key
        if p.excluding:
            self._excluded = PatternIndex((e, None) for e in p.excluding)
            self._ex_key = as_tuple
        self._level = header.index(level)
        if p.codes is not ALL:
            self._wanted = set(p.codes)
        elif p.asserted:
            self._asserted = PatternIndex((a, None) for a in p.asserted)
            self._as_key = as_tuple

    def hold(self, nbytes: int) -> Optional[str]:
        """Reserve a reply's body as it arrives: None, or the name of the
        limit that refused it."""
        held = self.account.reserve({"bytes_in_flight": nbytes})
        if not held:
            return held.limit
        self.body = held
        return None

    @property
    def decided(self) -> bool:
        """Whether the checks have already found a problem that no later row
        can change."""
        return self.check is not None and self.check.decided

    def feed(self, rows: Sequence) -> None:
        """One batch of the table's rows, in order."""
        self.n_rows += len(rows)
        if self.check is not None:
            self.check.feed(rows)
            if self.check.decided:
                self._let_go()
                return
        if self.staged is not None:
            self.stage(rows)

    def stage(self, rows: Sequence) -> None:
        """The settling half of :meth:`feed`: drop the rows carved out, note
        what came back, and write the rest to the private storage, reserved
        first."""
        if self._excluded is not None:
            excluded, key = self._excluded, self._ex_key
            rows = [r for r in rows if not excluded.any_superset(key(r))]
            if not rows:
                return
        self.kept += len(rows)
        if self._level is not None:
            k = self._level
            if self._wanted is not None:
                wanted = self._wanted
                self.returned.update(c for c in (r[k] for r in rows) if c in wanted)
            elif self._asserted is not None:
                asserted, key = self._asserted, self._as_key
                for r in rows:
                    self.hit.update(a for a, _ in asserted.supersets(key(r)))
        if self.refused is not None:
            return
        if self.storage is None:
            self.storage = self.account.reserve({})
        refused = self.storage.add({"rows": len(rows)})
        if refused is None:
            batch = self.staged.prepare(rows)
            refused = self.storage.add({"retained_bytes": batch.nbytes})
            if refused is None:
                # What sealing a full segment gave back is no longer held.
                freed = self.staged.write(batch)
                if freed:
                    self.storage.release({"retained_bytes": freed})
                return
        self.refused = refused.limit
        self._let_go()

    def verdict(self) -> Optional[C.ReplyProblem]:
        """The checks' verdict over every row fed (None for a join)."""
        return self.check.verdict() if self.check is not None else None

    def storage_refusal(self) -> Optional[str]:
        """The limit that refused the rows' storage, as the store decided it
        when it took all the rows at once: ``rows`` when every row kept
        does not fit, else ``retained_bytes``. None when they were all
        written."""
        if self.refused is None:
            return None
        if self.refused != "rows" and self.account.fits({"rows": self.kept}) is not None:
            return "rows"
        return self.refused

    def staged_bytes(self) -> int:
        """The private storage reserved for the rows written."""
        return self.storage.left.get("retained_bytes", 0) if self.storage is not None else 0

    def _let_go(self) -> None:
        """Let the private storage go and give back what it reserved."""
        if self.staged is not None:
            self.staged.discard()
        if self.storage is not None:
            self.storage.release()

    def close(self) -> None:
        """Give back everything still reserved (the body, the storage) and
        let go of the rows not committed."""
        self._let_go()
        if self.body is not None:
            self.body.release()


class _Chunk:
    """A chunk of columns waiting for its join: its header and the table
    its reply holds (backed by the reply's body; None for HTTP 204), and the
    reservation of that body (``bytes_in_flight``), given back by
    :meth:`release` when its join is settled or the chunk is dropped."""

    __slots__ = ("header", "table", "held")

    def __init__(self, header: Sequence, table: Any = None, held: Any = None) -> None:
        self.header = list(header)
        self.table = table
        self.held = held

    @classmethod
    def of_rows(cls, header: Sequence, rows: Sequence) -> "_Chunk":
        """A chunk holding ``rows`` themselves."""
        return cls(header, ReplyTable(header=tuple(header), rows=tuple(rows)) if rows else None)

    @property
    def n_rows(self) -> int:
        return self.table.n_rows if self.table is not None else 0

    def batches(self) -> Any:
        """The chunk's rows, a batch at a time (none for HTTP 204)."""
        return self.table.batches() if self.table is not None else iter(())

    def rows(self) -> list:
        """Every row of the chunk as one list (for tests; the engine reads
        a chunk by :meth:`batches`)."""
        return [row for batch in self.batches() for row in batch]

    def release(self) -> None:
        if self.held is not None:
            self.held.release()
            self.held = None


class _Execution:
    """The work of one run after its plan is fixed, and the assembly of its
    result."""

    def __init__(self, driver: _Driver, *, plan: Optional[Plan], intents: tuple, columns: tuple, partitions: list,
                 prior: list, segments: dict, fragments: dict, features: dict, notices: list,
                 holders: tuple = (), provenance: Optional[_Provenance] = None, resolution: Optional[Resolution] = None) -> None:
        self.driver = driver
        #: The resolution evidence the result keeps.
        self.resolution = resolution if resolution is not None else _evidence(driver.ctx.facts, finished=False,
                                                                                         products=driver.engine._metadata.products)
        self.ctx = driver.ctx
        self.control = driver.control
        self.lease = driver.lease
        self.current: Optional[_WorkState] = None  # the work in hand
        self.interrupted = False
        self.quiet = False  # set when an event cannot be emitted while interrupted
        self.settings = driver.settings
        self.plan = plan
        if provenance is None:
            if plan is not None:
                provenance = _Provenance.of_plan(plan)
            else:
                provenance = _Provenance(None, driver.settings.plan, driver.engine._metadata.capability_version,
                                         driver.engine.catalog.generation)
        self.provenance = provenance
        #: How requests are shaped: the plan's policy, not the run settings'.
        self.policy = provenance.policy
        self.query = driver.query
        self.intents = intents
        self.columns = columns
        self.partitions = partitions
        self.by_id = {p.id: p for p in partitions}
        self.prior = list(prior)
        self.states: dict = {}
        self.order: list = []
        #: Where each leaf's rows are: its pieces, in the order they arrived
        #: (a retry starts with the pieces of the leaves its parent settled,
        #: which share the parent's segments).
        self.segments = {k: list(v) for k, v in segments.items()}
        #: Where this run appends rows, one per target.
        self.builders: dict = {}
        self.fragments = {k: list(v) for k, v in fragments.items()}
        self.features = {k: dict(v) for k, v in features.items()}
        #: Identifiers given no boundary in this run, by target, and why: an
        #: identifier refused once stays refused (see the reply checks).
        self.refused_features: dict = {}
        self.notices = list(notices)
        self.holders = tuple(holders)
        self.chunks: dict = {}
        self.queue: deque = deque()
        self.geometry_queue: deque = deque()
        self.cancelled = False
        self.rows_total = sum(s.n_rows for v in self.segments.values() for s in v)
        self.failures = 0
        self.done = 0
        self.join_of: dict = {}
        #: The run's account of its counted limits (shared with resolving).
        self.account = driver.ctx.account
        #: The limits that stopped work in this run, each named once in a
        #: notice.
        self.limits_reached: set = set()
        #: The leaves whose chunks were not kept for want of room, each named
        #: once in a notice.
        self.fragments_left_out: set = set()
        #: Unfinished work that may add work: whether the progress is an
        #: estimate, kept as a running count.
        self.expandable = 0
        self.next_work = 1 + max([int(r.work.id[1:]) for r in self.prior] + [int(w.id[1:]) for w in (plan.work if plan else ())] + [0])
        if plan is not None:
            # What the run holds before it decides anything: the rows and
            # boundaries a retry carries from its parent.
            self.account.preload({"rows": self.rows_total})
            self.account.preload({("features", t): len(held) for t, held in self.features.items()})
            for w in plan.work:
                ws = self._add(w)
                (self.geometry_queue if w.kind.startswith("geometry") else self.queue).append(ws)

    # -- bookkeeping ---------------------------------------------------------

    @property
    def bytes_total(self) -> int:
        """Bytes of every reply body this run received, of every kind
        (metadata and lookups while resolving included) and outcome, counted
        once as each arrived (:func:`cendat.engine.attempts.attempt`). Rows the engine makes
        itself (a join) are not replies, and are not counted."""
        return self.ctx.received_bytes if self.ctx is not None else 0

    def _target(self, w: Work) -> int:
        return self.by_id[w.partitions[0]].target

    def _add(self, w: Work) -> _WorkState:
        ws = _WorkState(w, self._target(w), self.ctx.run_id)
        if w.may_expand:
            self.expandable += 1
        self.states[w.id] = ws
        self.order.append(w.id)
        if w.kind == "join":
            for d in w.depends_on:
                self.join_of[d] = ws
        return ws

    def _new_id(self) -> str:
        wid = work_id(self.next_work)
        self.next_work += 1
        return wid

    def _total(self) -> int:
        return len(self.states)

    def _emit(self, cls: type, **fields: Any) -> None:
        """Emit an event. While the run is being wound up after an internal
        error, an event that cannot be emitted is skipped, and so are the
        rest."""
        if self.quiet:
            return
        try:
            self.control.emit(cls, **fields)
        except BaseException:
            if not self.interrupted:
                raise
            self.quiet = True

    def _progress(self) -> None:
        estimated = self.expandable > 0
        self._emit(Progress, done=min(self.done, self._total()), total=self._total(), estimated=estimated,
                   rows=self.rows_total, bytes=self.bytes_total, failures=self.failures)

    def _end(self, ws: _WorkState, state: str, *, kind: Optional[str] = None, reason: str = "", rows: Optional[int] = None,
             retryable: bool = False, cause: Optional[str] = None, retired: bool = False) -> None:
        """End a work item. ``retired``: work made unnecessary by the
        division of its leaf (it is ``not_attempted``, not a failure)."""
        if ws.state is None and ws.work.may_expand:
            self.expandable -= 1
        ws.state = state
        if rows is not None:
            ws.rows = rows
        if state in UNRESOLVED_WORK_STATES:
            ws.failure = _failure(ws, kind or state, reason or f"The work ended {state}.", retryable=retryable,
                                  redact=self.ctx.redact, cause=cause if cause in FAILURE_KINDS else None,
                                  limit=ws.limit if state == "limit_exceeded" else None)
            if not retired:
                self.failures += 1
        self.done += 1
        self._emit(WorkFinished, work_id=ws.work.id, state=state, rows=ws.rows,
                   limit=ws.limit if state == "limit_exceeded" else None)
        self._progress()

    def _notice(self, issue: Issue) -> None:
        issue = _redacted(issue, self.ctx.redact)
        self.notices.append(issue)
        self._emit(Notice, issue=issue)

    def _limited(self, ws: _WorkState, refused: Any) -> None:
        """End ``ws`` ``limit_exceeded``, its failure's reason naming the
        limit (``refused``: a :class:`~cendat.engine.budget.Refused`, or a
        limit's name), and name the limit once in a ``plan.too_large``
        notice of the run (its ``path`` ``("budgets", name)`` for a setting,
        its ``value`` the name), so an app can say which setting to raise."""
        limit = refused if isinstance(refused, str) else refused.limit
        ws.limit = limit
        if B.is_setting(limit):
            reason = f"The run's limit on {B.describe(limit)} (budgets.{limit}) was reached."
        elif limit == B.EXPANSION:
            reason = "The allowance of work added at run time for this planned item was reached."
        else:
            reason = f"The limit on {B.describe(limit)} was reached."
        self._end(ws, "limit_exceeded", reason=reason)
        if limit not in self.limits_reached:
            self.limits_reached.add(limit)
            value = getattr(self.settings.budgets, limit, None) if B.is_setting(limit) else None
            self._notice(B.limit_issue(limit, value))

    def _root(self, ws: _WorkState) -> str:
        """The planned item whose allowance of expansion ``ws`` draws on:
        up its expansion parents, and from a chunk of columns to its join
        (the item that decides the leaf)."""
        wid = ws.work.id
        seen: set = set()
        while wid not in seen:
            seen.add(wid)
            w = self.states[wid].work
            if w.parent is not None and w.parent in self.states:
                wid = w.parent
                continue
            join = self.join_of.get(wid)
            if join is not None:
                wid = join.work.id
                continue
            break
        return wid

    def _reserve_expansion(self, ws: _WorkState, kind: str, partitions: Sequence[Partition], items: Sequence[Work]) -> Any:
        """Reserve a whole expansion in one step: its partitions, its work
        and the allowance of the planned item it descends from (one
        allowance, shared by everything descended from that item, counted
        in work admitted). A :class:`~cendat.engine.budget.Reservation`,
        or the :class:`~cendat.engine.budget.Refused` naming what did not
        fit (nothing is reserved then)."""
        root = self.states[self._root(ws)].work
        allowance = (B.EXPANSION, root.id)
        if self.account.limit(allowance) is None:
            self.account.set_limit(allowance, P.allowance(root))
        if not P.allowance(root, kind):
            return B.Refused(allowance, len(items), 0)
        return self.account.reserve({"partitions": len(partitions), "work": len(items), allowance: len(items)})

    def _admit_expansion(self, ws: _WorkState, partitions: Sequence[Partition], items: Sequence[Work], reservation: Any) -> list:
        """Create a reserved expansion: what was reserved is used, its
        partitions join the ledger and its work is added, as ``ws``'s
        children (``WorkAdded``). The caller ends ``ws`` and queues the new
        work."""
        reservation.commit()
        self._add_partitions(partitions)
        self.next_work = max(self.next_work, 1 + max(int(item.id[1:]) for item in items))
        added = [self._add(item) for item in items]
        ws.children = [c.work.id for c in added]
        self._emit(WorkAdded, parent=ws.work.id, work=tuple(ws.children))
        return added

    # -- the loop ------------------------------------------------------------

    def run(self) -> None:
        """Do the work in plan order. A cancel ends what is unfinished as
        cancelled; any other exception at all is an internal error
        (:meth:`interrupt`)."""
        try:
            self._run()
        finally:
            # Nothing the run held stays reserved after it.
            self._drop_chunks()
        self._note_conflicts()

    def _run(self) -> None:
        try:
            while self.queue:
                self.current = self.queue.popleft()
                if not self.current.finished:
                    self._do(self.current)
            self.current = None
            if self.geometry_queue:
                self.control.phase("reconciling")
            while self.geometry_queue:
                self.current = self.geometry_queue.popleft()
                if not self.current.finished:
                    self._geometry(self.current)
            self.current = None
        except _Cancelled:
            self.cancelled = True
            self.current = None
            self._keep_arrived_chunks()
            for ws in self.states.values():
                if not ws.finished:
                    self._end(ws, "cancelled", reason="The run was cancelled before this work finished.")
        except BaseException as exc:  # noqa: BLE001 - keep what arrived
            self.interrupt(exc)

    def _note_conflicts(self) -> None:
        """One ``geometry.conflicting_feature`` notice per target whose
        boundaries the conflict rule removed in this run, with the count."""
        for target in sorted(self.refused_features):
            n = sum(1 for reason in self.refused_features[target].values() if reason == C.CONFLICTING_SHAPES)
            if n:
                self._notice(_issue("geometry.conflicting_feature",
                                    f"{n:d} identifier(s) of set {target:d} arrived with two different shapes; "
                                    "their rows have no boundary.", value=str(n)))

    def interrupt(self, exc: BaseException) -> None:
        """Wind the work up after an internal error: the work in hand fails
        with kind ``exception``, what was not started is ``not_attempted``,
        and everything that arrived is kept."""
        self.interrupted = True
        if not isinstance(exc, _Internal):
            self.ctx.engine._log_internal(f"cendat: run {self.control.run_id} interrupted by an internal error", exc)
        current, self.current = self.current, None
        if current is not None and not current.finished:
            current.attempts.append(
                Attempt(n=len(current.attempts) + 1, at=self.control.elapsed(), seconds=0.0, outcome="fatal", kind="exception")
            )
            self._end(current, "failed", kind="exception", reason=f"An internal error interrupted this work: {_describe(exc)}.")
        try:
            self._keep_arrived_chunks()
        except BaseException:  # noqa: BLE001 - winding up never fails for want of a fragment
            pass
        for ws in self.states.values():
            if not ws.finished:
                self._end(ws, "not_attempted", reason="Not attempted: an internal error stopped the run.")
        self._drop_chunks()

    def _do(self, ws: _WorkState) -> None:
        w = ws.work
        if w.kind == "join":
            self._join(ws)
            return
        if self.ctx.key_refused and w.request is not None and w.request.keyed:
            self._end(ws, "not_attempted", reason="Not attempted: the API refused the key.", cause="invalid_key")
            return
        p = self.by_id[w.partitions[0]]
        join = self.join_of.get(w.id)
        siblings = [join] if join is not None else []
        chunk = join.work.depends_on.index(w.id) + 1 if join is not None else None
        kind = "confirm" if w.kind == "confirm" else "data"
        expectation = self._expectation(w, p)

        def check(reply: Any) -> Any:
            if reply.outcome == "empty":
                # No content: no header to check (the one written here is the
                # request's, for the bookkeeping of chunks).
                return self._request_header(w, p), None, reply
            if reply.outcome != "table":
                return C.ReplyProblem("malformed_reply", "The reply is not a table.")
            # Every table is checked, a header with no rows included, before
            # anything settles: only then is it an empty answer. Its rows are
            # read a batch at a time, checked, and (for a reply that settles
            # a leaf) written to private storage, committed only once every
            # check has passed (_settle_rows).
            header = reply.table.header
            intake = self._intake(p, header, C.TableCheck(header, expectation, reread=reply.table.batches),
                                  store=not siblings, nbytes=reply.bytes)
            try:
                over = intake.hold(reply.bytes)
                if over is not None:
                    intake.close()
                    return _Over(over, reply.bytes, reply.status)
                for batch in reply.table.batches():
                    self.ctx.checkpoint()
                    intake.feed(batch)
                    if intake.decided:
                        break
                problem = intake.verdict()
            except BaseException:
                intake.close()
                raise
            if problem is not None:
                intake.close()
                return problem
            return list(header), intake, reply

        status, outcome, started = self.ctx.send(ws, kind, p.target, p.path, w.expects.codes, chunk, request=w.request,
                                                 check=check, url_budget=self.policy.url_budget)
        if status == "limit":
            self._limited(ws, outcome)
            return
        if status == "failed":
            fkind = outcome.kind
            if fkind == "invalid_key":
                self.ctx.key_refused = True
            if w.kind == "confirm" and fkind != "credential_echo":
                fkind = "code_unconfirmed"
            self._end(ws, "failed", kind=fkind, reason=outcome.reason, retryable=outcome.retryable, cause=outcome.kind)
            return
        if status == "toolong":
            self._divide(ws, p)
            return
        if isinstance(outcome, _Over):
            # The reply arrived (and was counted); a limit refused to hold it.
            self.ctx.attempt(ws, "ok", status=outcome.status, nbytes=outcome.nbytes or None, started=started)
            self._limited(ws, outcome.limit)
            return
        header, intake, reply = outcome
        kept = False
        try:
            n = intake.n_rows if intake is not None else 0
            nbytes = reply.bytes
            if not n:
                self.ctx.attempt(ws, "empty", status=reply.status, rows=0, nbytes=nbytes, started=started)
                self._end(ws, "empty", rows=0)
                if siblings:
                    self.chunks[w.id] = _Chunk(header)
                elif p.codes is not ALL:
                    for code in p.codes:
                        self._notice(_issue("scope.code_returned_nothing", f"Code {quoted(code)} returned nothing; a code typed without its leading zeros is the usual cause.",
                                            field="within", value=code))
                return
            self.ctx.attempt(ws, "ok", status=reply.status, rows=n, nbytes=nbytes, started=started)
            if siblings:
                # The chunk waits for its join as its reply's body, still
                # reserved.
                self.chunks[w.id] = _Chunk(header, reply.table, intake.body)
                intake.body = None
                kept = True
                self._end(ws, "answered", rows=n)
                return
            self._settle_rows(ws, p, header, intake)
        finally:
            if intake is not None and not kept:
                intake.close()

    def _expectation(self, w: Work, p: Partition) -> C.ReplyExpectation:
        """What a reply to ``w`` must hold (see :mod:`cendat.engine.checks`)."""
        target = self.query.targets[p.target]
        req = w.request
        return C.ReplyExpectation(
            columns=tuple(w.expects.columns),
            level=target.level.name,
            parents=tuple(target.level.requires),
            asked=tuple(req.in_) + (req.for_,),
            sumlev=target.level.sumlev,
            layout=self.ctx.facts.targets[p.target].layout,
            one_per_place=self._one_per_place(p.target),
        )

    def _one_per_place(self, target: int) -> bool:
        """Whether the target's rows are one per place, by the resolution
        evidence (a product not described there is taken as aggregate)."""
        unique = self.resolution.unique_rows
        return bool(unique[target]) if unique and 0 <= target < len(unique) else True

    def _request_header(self, w: Work, p: Partition) -> list:
        """The columns a reply to ``w``'s request is written with: its
        ``get`` (a group's members), the parents it names, its level."""
        req = w.request
        target = self.query.targets[p.target]
        header = list(req.get if req.group is None else P.get_names(target, [c.name for c in self.columns[p.target]]))
        return header + [n for n, _ in req.in_] + [req.for_[0]]

    # -- settling rows -------------------------------------------------------

    def _positions(self, target: int, header: Sequence[str]) -> list:
        index: dict = {}
        seen: dict = {}
        for i, h in enumerate(header):
            seen[h] = seen.get(h, 0) + 1
            index[(h, seen[h])] = i
        return [index.get((c.name, c.occurrence)) for c in self.columns[target]]

    def _intake(self, p: Partition, header: Sequence[str], check: Optional[C.TableCheck], *, store: bool,
                nbytes: Optional[int]) -> _Intake:
        """An intake for a table's rows (:class:`_Intake`); ``store``: the
        rows settle ``p`` (else they are only checked: a chunk)."""
        level = self.query.targets[p.target].level.name
        positions = self._positions(p.target, header) if store else None
        width = len(self.columns[p.target]) if store else 0
        return _Intake(self.account, header=header, p=p, level=level, check=check, positions=positions, width=width,
                       nbytes=nbytes)

    def _store(self, pid: str, wid: str, target: int, intake: _Intake) -> Optional[str]:
        """Commit the rows an intake staged as ``pid``'s piece, in one step:
        None, or the name of the limit that refused them (nothing is stored
        then, and the caller closes the intake). The limits in the order
        they have always been decided: ``reply_bytes`` (the size of the
        reply the rows came in; a join's rows are no reply), ``rows`` and
        ``retained_bytes`` (decided as the rows were staged, and
        ``retained_bytes`` again for the store as it is after the commit,
        as the store counts it)."""
        budgets = self.settings.budgets
        if intake.nbytes is not None and intake.nbytes > budgets.reply_bytes:
            return "reply_bytes"
        refused = intake.storage_refusal()
        if refused is not None:
            return refused
        builder = self.builders.get(target)
        if builder is None:
            builder = self.builders[target] = SegmentBuilder(len(self.columns[target]), self.account)
        # The rows were reserved in the form they keep as they were staged
        # (with the pieces they will be): committing them never needs more
        # (:meth:`SegmentBuilder.growth`), and sealing a segment only ever
        # gives memory back.
        before = builder.nbytes
        reserved = intake.staged_bytes()
        pieces = builder.commit(intake.staged, partition=pid, work=wid)
        intake.storage.commit()
        self._held_changed(builder.nbytes - before - reserved)
        self.segments.setdefault(pid, []).extend(pieces)
        self.rows_total += intake.kept
        return None

    def _held_changed(self, delta: int) -> None:
        """Count ``delta`` more bytes (or fewer) as held, after the fact: only
        ever fewer (storage sealed smaller, or let go), as every growth is
        reserved before it is made."""
        if delta > 0:
            self.account.preload({"retained_bytes": delta})
        elif delta < 0:
            self.account.reduce({"retained_bytes": -delta})

    def held(self) -> int:
        """What the execution holds for its result now (:func:`held_bytes`):
        the pieces of every leaf (carried ones included) and their
        segments, the fragments and the boundary features."""
        return held_bytes(self.segments, self.fragments, self.features)

    def _settle_rows(self, ws: _WorkState, p: Partition, header: Sequence[str], intake: _Intake,
                     replies: Optional[list] = None) -> None:
        """Commit the rows ``intake`` staged for ``p`` (a reply's, checked
        whole, or a join of ``replies``, the chunks it joined), splitting
        ``p`` first when some codes it asked for did not come back. Every
        decision is made from what the intake noted as the rows passed (how
        many were kept once the rows ``p`` carved out were dropped, the
        explicit codes and the asserted places that came back), never from a
        list of rows. The split is made whole or not at all
        (:meth:`_reserve_expansion`); when it, or the rows, do not fit, the
        item ends ``limit_exceeded`` and the chunks are kept for inspection
        only. The caller closes the intake: what was not committed is let go
        and given back."""
        w = ws.work
        # The work that decides a leaf covers every column it owes: a
        # leaf decided by work without one is a failure of the leaf, never
        # rows with nulls in its place.
        lacking = [c.name for c in self.columns[p.target] if c.name not in header]
        if lacking:
            if replies:
                self._keep_fragments(p, replies)
            self._end(ws, "failed", kind="chunk_join_failed" if w.kind == "join" else "schema_mismatch",
                      reason=f"The work deciding this partition does not hold every column it owes (without "
                             f"{', '.join(shown_text(n) for n in sorted(lacking)[:5])}).")
            return
        # The leaf's rows have arrived whole: chunks kept for inspection are
        # spent, whatever request brought them.
        self._drop_fragments(p.id)
        target = self.query.targets[p.target]
        # What the request carved out belongs to other partitions: those rows
        # were dropped as they passed.
        if p.excluding and not intake.kept:
            self._end(ws, "empty", rows=0)
            return
        holder = p
        children: list = []
        if p.codes is not ALL:
            returned = intake.returned
            missing = [c for c in p.codes if c not in returned]
            if missing:
                kids = L.split_explicit(p, [sorted(returned)] + [[c] for c in missing])
                holder, children = kids[0], list(kids[1:])
        elif p.asserted:
            hit = intake.hit
            whole = p.bases()[0]
            excluded = PatternIndex((e, None) for e in p.excluding)
            lacking_asserted = [a for a in p.asserted
                                if a != whole and is_prefix_pattern(a) and not excluded.any_superset(a) and a not in hit]
            lacking_asserted = outermost(lacking_asserted)
            if lacking_asserted:
                kids = L.split_wildcard(p, lacking_asserted)
                holder, children = kids[0], list(kids[1:])
        reservation: Any = None
        items: list = []
        if children:
            # The whole expansion first: each code left out is asked for
            # again on its own (in chunks, with a join, when the leaf's
            # columns are chunked).
            items = self._confirmations(w, target, p.target, children)
            reservation = self._reserve_expansion(ws, "confirm", [holder] + children, items)
            if not reservation:
                if replies:
                    self._keep_fragments(p, replies)
                self._limited(ws, reservation)
                return
        n = intake.kept
        with reservation if reservation is not None else nullcontext():
            refused = self._store(holder.id, w.id, p.target, intake)
            if refused is not None:
                if replies:
                    self._keep_fragments(p, replies)
                self._limited(ws, refused)
                return
            if not children:
                if w.kind == "confirm" and p.codes is not ALL:
                    self._notice(_issue("scope.code_recovered", f"Code {', '.join(shown_text(c) for c in p.codes)} was missing from a batched reply but returned rows when asked alone.",
                                        field="within", value=",".join(p.codes)))
                self._end(ws, "answered", rows=n)
                return
            added = self._admit_expansion(ws, [holder] + children, items, reservation)
        ws.rows = n
        self._end(ws, "expanded", rows=n)
        for cws in reversed(added):
            self.queue.appendleft(cws)

    def _confirmations(self, w: Work, target: Any, t: int, children: Sequence[Partition]) -> list:
        """The work that asks for each child of a split again: one
        confirmation, or every chunk of columns and their join. Numbered
        from the next work id; nothing is added."""
        names = [c.name for c in self.columns[t]]
        n = self.next_work
        items: list = []
        for child in children:
            if len(P.chunk_columns(target, names, self.policy.max_columns)) == 1:
                items.append(Work(
                    id=work_id(n),
                    kind="confirm",
                    partitions=(child.id,),
                    parent=w.id,
                    request=P.data_request(target, child.path, child.codes, P.get_names(target, names)),
                    expects=replace(w.expects, path=child.path, codes=child.codes, asserted=(), columns=tuple(names)),
                ))
                n += 1
            else:  # a code missing from joined chunks is asked for again, in chunks
                more = P.data_work(n, child, target, names, self.policy.max_columns, parent=w.id)
                items.extend(more)
                n += len(more)
        return items

    def _add_partitions(self, parts: Sequence[Partition]) -> None:
        for p in parts:
            if p.id not in self.by_id:
                self.partitions.append(p)
                self.by_id[p.id] = p

    def _divide(self, ws: _WorkState, p: Partition) -> None:
        """A request too long for the service (or, with the key in use, for
        the URL budget): the leaf is divided. Its codes are halved into two
        child partitions, each planned again as a new leaf with its whole
        column set (one request, or every chunk and a join, by the planner's
        own :func:`~cendat.engine.planner.data_work`); the leaf's join and
        its other chunks, sent or not, are retired. The whole replacement is
        reserved first; if it does not fit, nothing is made and the item
        ends ``limit_exceeded``."""
        w = ws.work
        depth = p.id.count(".")
        if p.codes is ALL or len(p.codes) < 2 or depth >= MAX_SUBDIVIDE_DEPTH:
            self._end(ws, "failed", kind="http_error", reason="The request was too long and cannot be divided further.")
            return
        target = self.query.targets[p.target]
        names = [c.name for c in self.columns[p.target]]
        half = len(p.codes) // 2
        kids = L.split_explicit(p, [p.codes[:half], p.codes[half:]])
        items: list = []
        n = self.next_work
        for kid in kids:
            more = P.data_work(n, kid, target, names, self.policy.max_columns, parent=w.id)
            items.extend(more)
            n += len(more)
        reservation = self._reserve_expansion(ws, "subdivide", kids, items)
        if not reservation:
            # The leaf stays as it is: its join (if any) finds this chunk
            # unfinished and keeps what arrived for inspection.
            self._limited(ws, reservation)
            return
        join = self.join_of.get(w.id)
        added = self._admit_expansion(ws, kids, items, reservation)
        self._end(ws, "expanded")
        if join is not None:
            # The old join and the leaf's other chunks are retired: the new
            # leaves are asked for whole. What arrived for them is dropped.
            for d in join.work.depends_on:
                self._drop_chunk(d)
                sibling = self.states[d]
                if not sibling.finished:
                    self._end(sibling, "not_attempted", reason="Retired: its leaf was divided and asked for again whole.",
                              retired=True)
            if not join.finished:
                self._end(join, "not_attempted", reason="Retired: its leaf was divided and asked for again whole.",
                          retired=True)
        for cws in reversed(added):
            self.queue.appendleft(cws)

    # -- joins ---------------------------------------------------------------

    def _join(self, ws: _WorkState) -> None:
        """Join a leaf's chunks and settle the leaf. The chunks waited as
        their replies' bodies; their rows are read from them a batch at a
        time (:func:`_join_tables`), the joined rows are staged as a reply's
        are, and the chunks are dropped, and their bodies given back, once
        the join is settled, whatever it came to (when something stops the
        run in the middle, they stay for the run's ending, which keeps them
        as fragments or drops them)."""
        self._join_chunks(ws)
        for d in ws.work.depends_on:
            self._drop_chunk(d)

    def _join_chunks(self, ws: _WorkState) -> None:
        w = ws.work
        p = self.by_id[w.partitions[0]]
        target = self.query.targets[p.target]
        deps = [self.states[d] for d in w.depends_on]
        chunks = [(d.work.id, self.chunks[d.work.id]) for d in deps
                  if d.state in ("answered", "empty") and d.work.id in self.chunks]
        failed = [d for d in deps if d.state not in ("answered", "empty")]
        if failed:
            self._keep_fragments(p, chunks)
            self._end(ws, "cancelled" if any(d.state == "cancelled" for d in failed) else "not_attempted",
                      reason="Not joined: a chunk of columns did not arrive.")
            return
        if all(not chunk.n_rows for _, chunk in chunks):
            self._drop_fragments(p.id)
            self._end(ws, "empty", rows=0)
            return
        # The join's workspace (its index of places, and the window of rows
        # it reads out of order) is reserved before it is built.
        workspace = self.account.reserve({"bytes_in_flight": _join_workspace(chunks)})
        if not workspace:
            self._keep_fragments(p, chunks)
            self._limited(ws, workspace)
            return
        header = _joined_header(chunks)
        # Joined rows are no reply: no reply's size is compared with them.
        # They are staged and committed as a reply's are.
        intakes = [self._intake(p, header, None, store=True, nbytes=None)]

        def restart() -> None:
            # Two places with one hash: what was staged is let go, and the
            # join is made again by the exact rule, from the start.
            intakes[-1].close()
            intakes.append(self._intake(p, header, None, store=True, nbytes=None))

        def reserve(nbytes: int) -> Any:
            return self.account.reserve({"bytes_in_flight": nbytes})

        try:
            with workspace:
                problem = _join_tables(chunks, target, lambda rows: intakes[-1].feed(rows), restart=restart,
                                       reserve=reserve)
            intake = intakes[-1]
            if isinstance(problem, B.Refused):
                self._keep_fragments(p, chunks)
                self._limited(ws, problem)
                return
            if problem is not None:
                self._keep_fragments(p, chunks)
                self._end(ws, "failed", kind="chunk_join_failed", reason=problem)
                return
            lacking = set(w.expects.columns) - set(header)
            if lacking:
                # A join stands for the whole reply only when every expected
                # column arrived in a validated chunk or a kept fragment.
                self._keep_fragments(p, chunks)
                self._end(ws, "failed", kind="chunk_join_failed",
                          reason=f"The chunks do not hold every column asked for (without {', '.join(sorted(lacking)[:5])}).")
                return
            self._settle_rows(ws, p, header, intake, chunks)
        finally:
            for intake in intakes:
                intake.close()

    def _drop_chunk(self, wid: str) -> None:
        """Drop a chunk waiting for its join, and give back its body."""
        chunk = self.chunks.pop(wid, None)
        if chunk is not None:
            chunk.release()

    def _drop_chunks(self) -> None:
        """Drop every chunk still waiting (the run has ended)."""
        for wid in list(self.chunks):
            self._drop_chunk(wid)

    def _keep_arrived_chunks(self) -> None:
        """When the run stops before a join: the chunks that arrived for it
        are kept as fragments, for inspection only (the partition names the
        columns still missing; a retry fetches the whole partition again)."""
        for ws in list(self.states.values()):
            w = ws.work
            if ws.finished or w.kind != "join":
                continue
            p = self.by_id[w.partitions[0]]
            chunks = [(d, self.chunks[d]) for d in w.depends_on
                      if d in self.chunks and self.states[d].state in ("answered", "empty")]
            if chunks:
                self._keep_fragments(p, chunks)

    def _keep_fragments(self, p: Partition, chunks: list) -> None:
        """Keep the chunks that arrived for ``p`` as its fragments, for
        inspection: each written from its chunk's batches to storage in the
        plain form, reserved as retained before it is written. A fragment
        that does not fit is not kept (nor any after it), and the result
        says so: one ``plan.too_large`` notice for the leaf, naming
        ``retained_bytes`` and the chunks not kept."""
        self._drop_fragments(p.id)
        frags = []
        left_out: list = []
        names = {c.name: c for c in self.columns[p.target]}
        geo = set(self.query.targets[p.target].level.hierarchy)
        for wid, chunk in chunks:
            if not chunk.n_rows:
                # A chunk that came back without rows holds nothing to
                # inspect (and a saved result cannot hold an empty column).
                continue
            header = chunk.header
            cols = tuple(
                Column(index=i, name=h, role="geography" if h in geo else names[h].role if h in names else "measure")
                for i, h in enumerate(header)
            )
            fragment = self._fragment(p, wid, cols, chunk) if not left_out else None
            if fragment is None:
                left_out.append(wid)
                continue
            frags.append(fragment)
        if frags:
            self.fragments[p.id] = frags
        if left_out and p.id not in self.fragments_left_out:
            self.fragments_left_out.add(p.id)
            limit = self.settings.budgets.retained_bytes
            self._notice(_issue("plan.too_large",
                                f"Partition {p.id}: the chunks of columns that arrived for it ({', '.join(left_out)}) were "
                                f"not kept for inspection: the run's limit on bytes of retained rows of {limit:,} "
                                "(budgets.retained_bytes) has no room for them.",
                                field="settings", path=("budgets", "retained_bytes"), value="retained_bytes"))

    def _fragment(self, p: Partition, wid: str, cols: tuple, chunk: "_Chunk") -> Optional[StoredFragment]:
        """One chunk as a fragment, its storage charged as retained; None
        (and nothing held) when it does not fit."""
        width = len(cols)
        staged = StagedRows(width, range(width), bounded=False)
        held = self.account.reserve({})
        try:
            for batch in chunk.batches():
                ready = staged.prepare(batch)
                if held.add({"retained_bytes": ready.nbytes}) is not None:
                    staged.discard()
                    return None
                staged.write(ready)
            segment = staged.segment
            segment.seal_plain()
            segment.partition, segment.work = p.id, wid
            fragment = StoredFragment(wid, p.id, cols, segment)
            more = held_bytes(fragment) - staged.nbytes
            if more > 0 and held.add({"retained_bytes": more}) is not None:
                return None
            held.commit()
            self._held_changed(-max(0, -more))
            return fragment
        finally:
            held.release()

    def _drop_fragments(self, pid: str) -> None:
        """Let ``pid``'s fragments go, and what they held."""
        frags = self.fragments.pop(pid, None)
        if frags:
            self._held_changed(-held_bytes(frags))

    # -- geometry ------------------------------------------------------------

    def _geometry(self, ws: _WorkState) -> None:
        w = ws.work
        p = self.by_id[w.partitions[0]]
        # The codes the request names: the partition's, or fewer for a retry
        # asking only for the boundaries still missing.
        codes = w.expects.codes
        capability = self.ctx.facts.targets[p.target].capability

        def check(reply: Any) -> Any:
            if reply.outcome == "empty":
                return [], reply
            pairs = _boundary_pairs(reply.document, capability)
            if pairs is None:
                return C.ReplyProblem("malformed_reply", "The boundary reply is not a collection of features.")
            return pairs, reply

        status, outcome, started = self.ctx.send(ws, "geometry", p.target, p.path, codes, None, request=w.request, check=check)
        if status == "limit":
            self._limited(ws, outcome)
            return
        if status != "ok":
            if outcome.kind == "credential_echo":
                self._end(ws, "failed", kind="credential_echo", reason=outcome.reason)
                return
            self._end(ws, "failed", kind="geometry_unavailable", reason="The boundaries could not be fetched.",
                      retryable=outcome.retryable)
            return
        pairs, reply = outcome
        http = reply.status
        # The boundary checks: an unusable geometry gives its row no
        # boundary, and so does a second, different shape for an identifier,
        # in this reply or an earlier one (one rule, in the checks).
        held = self.features.get(p.target, {})
        merged, refused = C.reconcile_features(held, self.refused_features.get(p.target), pairs)
        n = len({g for g, _ in pairs if isinstance(g, str) and g in merged})
        quantity = ("features", p.target)
        grown = len(merged) - self.account.used(quantity)
        # The boundaries a result holds are retained, as its rows are.
        added = sum(feature_bytes(f) for g, f in merged.items() if held.get(g) is not f)
        removed = sum(feature_bytes(f) for g, f in held.items() if merged.get(g) is not f)
        charge = {}
        if grown > 0:
            charge[quantity] = grown
        if added > removed:
            charge["retained_bytes"] = added - removed
        over = self.account.charge(charge) if charge else None
        if over is not None:
            # The reply arrived (and was counted); the limit refuses it.
            self.ctx.attempt(ws, "ok", status=http, rows=n, nbytes=reply.bytes, started=started)
            self._limited(ws, over)
            return
        if grown < 0:
            self.account.reduce({quantity: -grown})
        if removed > added:
            self._held_changed(added - removed)
        self.features[p.target] = merged
        self.refused_features[p.target] = refused
        nbytes = reply.bytes
        self.ctx.attempt(ws, "ok" if n else "empty", status=http, rows=n, nbytes=nbytes, started=started)
        self._end(ws, "answered" if n else "empty", rows=n)

    # -- the result ----------------------------------------------------------

    def _records(self) -> list:
        return list(self.prior) + [self.states[wid].record() for wid in self.order]

    def _geometry_facts(self, records: list, rows: dict, segments: dict) -> dict:
        """Each leaf's boundary facts, by the shared rule
        (:func:`cendat.engine.ledger.geometry_facts`) the checks repeat."""
        geoid_columns = {i: next((c.index for c in cols or () if c.role == "geoid"), None) for i, cols in enumerate(self.columns)}
        return L.geometry_facts(self.intents, self.partitions, records, segments, self.features, geoid_columns,
                                self.resolution.boundaries)

    def assemble(self, started_at: Any, finished_at: Any, *, digest: Any = "plan", cancelled_lookups: bool = False,
                 safe: bool = False) -> tuple:
        """The result, checked before it is published, and its state.

        The ledger must be what the query owes
        (:func:`cendat.engine.ledger.ledger_problems`): a mismatch is an
        internal error of this run (``_Internal`` is raised), never a wrong
        "complete". The stored rows must agree with the ledger
        (:func:`cendat.engine.ledger.rows_problems`): a leaf whose rows
        disagree ends unresolved with an ``exception`` failure naming the
        check and its rows are not published; the result so rebuilt is
        checked again, whole, and a second disagreement is an internal
        error. Every segment the result's pieces and fragments use must be
        sealed (:func:`cendat.engine.store.open_segment_problems`): one that
        is not is an internal error, so the result follows the rule for a
        result that cannot be assembled. ``safe``: every measure is read as
        text, without checking its cells (for a second attempt after the
        first failed).

        A result with every obligation met is ``COMPLETED`` even if a cancel
        arrived: nothing was left to cancel."""
        result = self._build(started_at, finished_at, digest, {}, safe)
        try:
            # Published storage is sealed storage, on every path that comes
            # here (normal, measures as text, the empty placeholder, a
            # cancelled run, a retry that shares its parent's pieces).
            unsealed = open_segment_problems(result.sets)
            if unsealed:
                self._log_mismatch("rows in a segment that was never sealed", unsealed)
                raise _Internal("the run's result holds a segment that was never sealed")
            mismatch = L.ledger_problems(result)
            if mismatch:
                self._log_mismatch("a ledger that is not what its query owes", mismatch)
                raise _Internal("the run's ledger is not what its query owes")
            # A geography cell that is not a code (a blank one, say) is set
            # aside with its leaf, like rows that disagree with the ledger:
            # what is published can always be saved and loaded again.
            problems = L.rows_problems(result) + tuple(geography_problems(result.sets))
            if problems:
                leaves = [pc for pc in result.coverage.partitions if pc.is_leaf]
                broken: dict = {}
                for pid, message in problems:
                    for pc in leaves if pid is None else [pc for pc in leaves if pc.id == pid]:
                        if pc.data == "answered":
                            broken.setdefault(pc.id, message)
                self._log_mismatch("rows that disagree with its ledger", [m for _, m in problems])
                result.close()
                result = self._build(started_at, finished_at, digest, broken, safe)
                again = (L.result_problems(result) + tuple((None, m) for m in open_segment_problems(result.sets))
                         + tuple(geography_problems(result.sets)))
                if again:
                    self._log_mismatch("a rebuilt result that still disagrees with its ledger", [m for _, m in again])
                    raise _Internal("the run's rebuilt result still disagrees with its ledger")
        except BaseException:
            result.close()
            raise
        # The account holds what the published result holds, and is given
        # it back when the result's storage is released.
        try:
            result._charged(self.account)
        except BaseException:
            result.close()
            raise
        if cancelled_lookups or digest is None:
            state = RunState.CANCELLED
        elif result.coverage.complete:
            state = RunState.COMPLETED
        else:
            state = RunState.CANCELLED if self.cancelled else RunState.INCOMPLETE
        return result, state

    def _log_mismatch(self, what: str, problems: Sequence) -> None:
        logger.error("cendat: run %s stored %s: %s", self.control.run_id, what, self.ctx.redact("; ".join(list(problems)[:5])))

    def final_progress(self, result: Any) -> None:
        """The last ``Progress`` describes the result as published: when the
        rows check set rows aside (or the result was replaced), one more
        with the published count. ``result`` None: nothing is published
        (the run ends ``FAILED``), so the last one says no rows."""
        if self.plan is None:
            return
        rows = 0 if result is None else sum(s.n_rows for s in result.sets)
        if rows != self.rows_total:
            self.rows_total = rows
            self._emit(Progress, done=self._total(), total=self._total(), estimated=False, rows=rows,
                       bytes=self.bytes_total, failures=self.failures)

    def placeholder(self, started_at: Any, finished_at: Any) -> Any:
        """The last resort when no result can be assembled: one unresolved
        partition per target, with reason ``exception``, and nothing else."""
        partitions = [
            Partition(id=partition_id(i + 1), target=i, clauses=intent.clauses, path=(), codes=ALL, state="unresolved",
                      reason=_issue(failure_code("exception"), "An internal error stopped the run; what it fetched could not be kept."))
            for i, intent in enumerate(self.intents)
        ]
        # No rows: a set keeps its columns only where they are the query's.
        columns = tuple(cols if cols is not None and not column_problems(self.query, i, cols) else None
                        for i, cols in enumerate(self.columns))
        empty = _Execution(self.driver, plan=None, intents=self.intents, columns=columns, partitions=partitions,
                           prior=[], segments={}, fragments={}, features={}, notices=[],
                           provenance=dataclasses.replace(self.provenance, plan_digest=None),
                           resolution=dataclasses.replace(self.resolution, wildcards=None, listings=()))
        result, _ = empty.assemble(started_at, finished_at, digest=None, safe=True)
        return result

    def _build(self, started_at: Any, finished_at: Any, digest: Any, broken: dict, safe: bool = False) -> Any:
        # What is stored is redacted where it is stored, every text field of
        # it: each work item's failure and each partition's reason, as well
        # as the failures and notices below.
        redact = self.ctx.redact
        records = [r if r.failure is None else replace(r, failure=_redacted(r.failure, redact)) for r in self._records()]
        self.partitions[:] = [p if p.reason is None else replace(p, reason=_redacted(p.reason, redact)) for p in self.partitions]
        self.by_id = {p.id: p for p in self.partitions}
        # The result holds sealed segments only: what is still open is
        # sealed now (encoded when the workspace is free), which only ever
        # gives memory back.
        for builder in self.builders.values():
            before = builder.nbytes
            builder.seal()
            self._held_changed(builder.nbytes - before)
        segments = {pid: segs for pid, segs in self.segments.items() if pid not in broken}
        rows = {pid: sum(s.n_rows for s in segs) for pid, segs in segments.items()}
        facts = self._geometry_facts(records, rows, segments)
        # The one way a publishable coverage is built: from what the query
        # owes, the ledger, the work and the facts of the data held.
        coverage = L.derive_coverage(obligations(self.query, self.resolution), self.partitions, records, rows=rows,
                                     geometry=facts, broken={pid: "exception" for pid in broken})
        leaves = [pc for pc in coverage.partitions if pc.is_leaf]
        notices = list(self.notices)
        sets = []
        for i, target in enumerate(self.query.targets):
            own = [pc for pc in leaves if pc.partition.target == i]
            segs = [s for pc in own for s in segments.get(pc.id, ())]
            columns = self.columns[i]
            if columns is not None and safe:
                columns = tuple(dataclasses.replace(c, effective_type="string") for c in columns)
                if any(c.role == "measure" and c.declared_type in ("int", "float") for c in columns):
                    notices.append(_issue("type.fallback_text", f"Every measure of set {i} is read as text: an internal error stopped the check of their cells."))
            elif columns is not None:
                columns, fallbacks = effective_columns(tuple(columns), segs)
                for name, bad in fallbacks:
                    notices.append(_issue("type.fallback_text", f"Column {shown_text(name)} is read as text: {bad:d} cell(s) are not numbers.", value=name))
            frags = tuple(f for pc in own for f in self.fragments.get(pc.id, ()))
            owed = self.intents[i].geometry if i < len(self.intents) else False
            # The set's state is computed from the coverage by the result.
            sets.append(StoredSet(target=target, columns=columns, segments=segs, fragments=frags,
                                  features=dict(self.features.get(i, {})) if owed and columns is not None else None))
        extra = {}
        for pid, message in broken.items():
            p = self.by_id[pid]
            t = self.query.targets[p.target]
            extra[pid] = FailureRecord(stage="data", kind="exception", reason=f"The rows check against the ledger failed: {message}.",
                                       product=t.product, level=t.level)
        failures = tuple(_redacted(f, redact) for f in failure_records(coverage, self.query, extra))
        notices = [_redacted(n, redact) for n in notices]
        prov = self.provenance
        return StoredResult(
            run_id=self.control.run_id,
            parent_run_id=self.driver.parent.run_id if self.driver.parent is not None else None,
            query=self.query,
            plan_digest=prov.plan_digest,
            catalog_generation=prov.catalog_generation,
            started_at=started_at,
            finished_at=finished_at,
            sets=tuple(sets),
            coverage=coverage,
            failures=failures,
            notices=tuple(notices),
            policy_version=prov.policy.version,
            capability_version=prov.capability_version,
            policy=prov.policy,
            holders=self.holders,
            resolution=self.resolution,
        )


def _describe(exc: BaseException) -> str:
    """Short text for an exception: the message of an internal error
    (``_Internal``), else the class and message. Redacted where it is stored."""
    try:
        if isinstance(exc, _Internal):
            return str(exc)
        text = str(exc)
        return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    except BaseException:  # noqa: BLE001 - an exception that cannot be shown
        return type(exc).__name__


#: The workspace a join reserves for each row of its first chunk: the
#: place's hash (8 bytes), its row in the table of buckets (4) and the
#: buckets' bounds (at most 8, and 4 while they are built).
JOIN_ROW_BYTES = 24
#: ... and for each row of every other chunk: the first chunk's row it
#: joins (4 bytes) and whether that row was met (1).
JOIN_CHUNK_ROW_BYTES = 5
#: The workspace of the exact join, made only when two places have one
#: hash (or a place comes twice): an index of each place's codes as text.
EXACT_JOIN_ROW_BYTES = 256
#: The rows a join reads out of order are read a window at a time, at most
#: this many bytes of them as Python objects at once.
JOIN_WINDOW_BYTES = 8 * 1024 * 1024
#: Codes of the grammar never hold this character: it joins a place's codes
#: into one text.
_KEY_SEP = "\x1f"
#: The hash of a place (its codes as one text): Python's own, 64 bits on
#: every supported platform. Two places with one hash are told apart by
#: reading them again (the exact join).
_place_hash = hash


class _Collision(Exception):
    """Two places with one hash, or a place that may come twice: the join
    is made again by the exact rule."""


def _joined_header(chunks: Sequence) -> list:
    """The columns of a join: every chunk's, in order, each name once."""
    out: list = []
    for _wid, chunk in chunks:
        for name in chunk.header:
            if name not in out:
                out.append(name)
    return out


def _join_workspace(chunks: Sequence) -> int:
    """What a join of ``chunks`` reserves: :data:`JOIN_ROW_BYTES` a row of
    its first chunk, :data:`JOIN_CHUNK_ROW_BYTES` a row of each other, and
    its window."""
    first = chunks[0][1].n_rows if chunks else 0
    others = sum(chunk.n_rows for _wid, chunk in chunks[1:])
    return first * JOIN_ROW_BYTES + others * JOIN_CHUNK_ROW_BYTES + JOIN_WINDOW_BYTES


def _exact_workspace(chunks: Sequence) -> int:
    """What the exact join reserves beyond the hashed one's."""
    rows = max((chunk.n_rows for _wid, chunk in chunks), default=0)
    return rows * (EXACT_JOIN_ROW_BYTES + 4 * len(chunks))


def _row_bytes(chunk: Any) -> int:
    """About what one of a chunk's rows takes as Python objects."""
    n = max(1, chunk.n_rows)
    body = getattr(chunk.table, "body_bytes", 0) if chunk.table is not None else 0
    return 8 * (body // n) + 64 * len(chunk.header) + 64


def _rows_of(chunk: Any) -> Any:
    """A chunk's rows, one at a time, from its batches."""
    for batch in chunk.batches():
        yield from batch


def _key(codes: list) -> Any:
    """A place's codes as one text (a tuple for codes not of the grammar)."""
    key: Any = _KEY_SEP.join(codes)
    if key.count(_KEY_SEP) != len(codes) - 1:
        key = tuple(codes)
    return key


def _join_tables(chunks: Sequence, target: Any, feed: Any, *, window_bytes: Optional[int] = None,
                 restart: Any = None, reserve: Any = None) -> Any:
    """Join chunk replies (``(work id, chunk)`` pairs, each chunk with a
    ``header``, ``n_rows`` and ``batches()``) on the geography, giving the
    joined rows to ``feed`` a batch at a time in the first chunk's order:
    None, or why the join is refused (and the rows fed are not to be kept),
    or the :class:`~cendat.engine.budget.Refused` of ``reserve`` when the
    exact join's workspace does not fit.

    The rule is the one joins have always kept, and so is the order in
    which it is checked: each chunk in turn holds the geography columns,
    no null code, no place twice; then every chunk holds the same places;
    then the chunks agree on ``GEO_ID``, then on ``NAME``, where every
    chunk has it.

    The join is made first with an index of the first chunk's places by
    their hashes (:data:`JOIN_ROW_BYTES` a row, :data:`JOIN_CHUNK_ROW_BYTES`
    a row of each other chunk), checking as it goes that every row it joins
    holds the place of the first chunk's row. When two places have one hash,
    or a place may come twice, what was fed is let go (``restart``) and the
    join is made by the exact rule, with an index of each place's codes
    (its workspace reserved by ``reserve``, :func:`_exact_workspace`). A
    chunk whose rows come in the first chunk's order is read alongside it;
    one in another order is read again for each window of rows (at most
    ``window_bytes`` of its rows as Python objects)."""
    try:
        return _join_hashed(chunks, target, feed, window_bytes)
    except _Collision:
        pass
    if restart is not None:
        restart()
    if reserve is None:
        return _join_exact(chunks, target, feed, window_bytes)
    held = reserve(_exact_workspace(chunks))
    if not held:
        return held
    with held:
        return _join_exact(chunks, target, feed, window_bytes)


def _first_index(chunk: Any, pos: list) -> tuple:
    """The first chunk's places by hash: ``(null, hashes, rows, starts,
    mask)``: ``hashes[r]`` of row ``r``, and the rows of bucket ``b`` (the
    hash's low bits) at ``rows[starts[b]:starts[b + 1]]``. Raises
    :class:`_Collision` when two rows have one hash."""
    n = chunk.n_rows
    hashes = array("q", [0]) * n
    null = False
    r = 0
    for row in _rows_of(chunk):
        codes = [row[q] for q in pos]
        if None in codes:
            null = True
        else:
            hashes[r] = _place_hash(_key(codes))
        r += 1
    if r != n:  # pragma: no cover - a table gives the rows it counts
        raise _Collision()
    size = 1 << max(0, (n // 2).bit_length())
    mask = size - 1
    counts = array("I", [0]) * (size + 1)
    for h in hashes:
        counts[(h & mask) + 1] += 1
    starts = array("I", itertools.accumulate(counts))
    del counts
    fill = starts[:-1]
    rows = array("I", [0]) * n
    for r, h in enumerate(hashes):
        b = h & mask
        rows[fill[b]] = r
        fill[b] += 1
    del fill
    if not null:
        for b in range(size):
            a, z = starts[b], starts[b + 1]
            if z - a > 1 and len({hashes[rows[t]] for t in range(a, z)}) < z - a:
                raise _Collision()  # a place twice, or two places with one hash
    return null, hashes, rows, starts, mask


def _join_hashed(chunks: Sequence, target: Any, feed: Any, window_bytes: Optional[int]) -> Optional[str]:
    geo = list(target.level.hierarchy)
    headers = [list(chunk.header) for _wid, chunk in chunks]
    ident = [n for n in ("GEO_ID", "NAME") if all(n in h for h in headers)]
    positions: list = []
    orders: list = []  # per chunk after the first: its rows' rows of the first chunk, or None when the same
    different = False
    n_first = 0
    hashes = rows_by = starts = None
    mask = 0
    for k, (wid, chunk) in enumerate(chunks):
        header = headers[k]
        if any(g not in header for g in geo):
            return f"Chunk {wid} lacks the geography columns to join on."
        pos = [header.index(g) for g in geo]
        positions.append(pos)
        if not k:
            null, hashes, rows_by, starts, mask = _first_index(chunk, pos)
            if null:
                return f"Chunk {wid} has a null geography code."
            n_first = chunk.n_rows
            continue
        null = twice = False
        order = array("I")
        seen = bytearray(n_first)
        foreign: set = set()
        same = True
        r = 0
        for row in _rows_of(chunk):
            codes = [row[q] for q in pos]
            if None in codes:
                null = True
                r += 1
                continue
            h = _place_hash(_key(codes))
            b = h & mask
            i = next((rows_by[t] for t in range(starts[b], starts[b + 1]) if hashes[rows_by[t]] == h), None)
            if i is None:
                if h in foreign:
                    twice = True
                foreign.add(h)
                different = True
                same = False
            else:
                if seen[i]:
                    twice = True
                seen[i] = 1
                order.append(i)
                if i != r:
                    same = False
            r += 1
        if null:
            return f"Chunk {wid} has a null geography code."
        if twice:
            raise _Collision()  # a place twice, or two places with one hash: the exact rule decides
        if r != n_first:
            different = True
        orders.append(None if same and r == n_first else order)
    if different:
        return "The chunks hold different geographies."
    hashes = rows_by = starts = None
    return _produce(chunks, headers, ident, positions, orders, n_first, feed, window_bytes, verify=True)


def _produce(chunks: Sequence, headers: list, ident: list, positions: list, orders: list, n_first: int, feed: Any,
             window_bytes: Optional[int], *, verify: bool) -> Optional[str]:
    """Give the joined rows to ``feed``, in the first chunk's order; check
    that the chunks agree on the identifiers, and (``verify``) that every
    row joined holds the place of the first chunk's row (else
    :class:`_Collision`)."""
    out_header: list = []
    sources = []
    for k, header in enumerate(headers):
        for q, name in enumerate(header):
            if name not in out_header:
                out_header.append(name)
                sources.append((k, q))
    at = [[h.index(name) for name in ident] for h in headers]
    disagree = [False] * len(ident)
    later = list(range(1, len(chunks)))
    window_bytes = JOIN_WINDOW_BYTES if window_bytes is None else window_bytes
    unordered = [k for k in later if orders[k - 1] is not None]
    window = max(1, n_first)
    if unordered:
        per_row = max(_row_bytes(chunks[k][1]) for k in unordered)
        window = max(REPLY_BATCH_ROWS, window_bytes // per_row)
    streams = {k: _rows_of(chunks[k][1]) for k in [0] + [k for k in later if orders[k - 1] is None]}
    first_pos = positions[0]
    out: list = []
    for a in range(0, n_first, window):
        b = min(n_first, a + window)
        held: dict = {}
        for k in unordered:
            rows: list = [None] * (b - a)
            order = orders[k - 1]
            for r, row in enumerate(_rows_of(chunks[k][1])):
                i = order[r]
                if a <= i < b:
                    rows[i - a] = row
            held[k] = rows
        for i in range(a, b):
            parts = [next(streams[k]) if k in streams else held[k][i - a] for k in range(len(chunks))]
            first = parts[0]
            if verify:
                for k in later:
                    mine, pos = parts[k], positions[k]
                    if any(mine[pos[q]] != first[first_pos[q]] for q in range(len(pos))):
                        raise _Collision()
            for t, places in enumerate(zip(*at)) if ident else ():
                if not disagree[t]:
                    value = first[places[0]]
                    if any(parts[k][places[k]] != value for k in later):
                        disagree[t] = True
            out.append(tuple(parts[k][q] for k, q in sources))
            if len(out) == REPLY_BATCH_ROWS:
                feed(out)
                out = []
        held.clear()
    if out:
        feed(out)
    for t, name in enumerate(ident):
        if disagree[t]:
            return f"The chunks disagree on {name}."
    return None


def _join_exact(chunks: Sequence, target: Any, feed: Any, window_bytes: Optional[int] = None) -> Optional[str]:
    """The join by the exact rule: an index of each of the first chunk's
    places by its codes as text (:data:`EXACT_JOIN_ROW_BYTES` a row)."""
    geo = list(target.level.hierarchy)
    headers = [list(chunk.header) for _wid, chunk in chunks]
    ident = [n for n in ("GEO_ID", "NAME") if all(n in h for h in headers)]
    index: dict = {}
    positions: list = []
    orders: list = []
    different = False
    n_first = 0
    for k, (wid, chunk) in enumerate(chunks):
        header = headers[k]
        if any(g not in header for g in geo):
            return f"Chunk {wid} lacks the geography columns to join on."
        pos = [header.index(g) for g in geo]
        positions.append(pos)
        null = repeat = False
        order = array("I")
        seen = bytearray(n_first) if k else None
        foreign: set = set()
        same = True
        r = 0
        for row in _rows_of(chunk):
            codes = [row[q] for q in pos]
            if None in codes:
                null = True
                r += 1
                continue
            key = _key(codes)
            if not k:
                if key in index:
                    repeat = True
                else:
                    index[key] = r
            else:
                i = index.get(key)
                if i is None:
                    if key in foreign:
                        repeat = True
                    foreign.add(key)
                    different = True
                    same = False
                else:
                    if seen[i]:
                        repeat = True
                    seen[i] = 1
                    order.append(i)
                    if i != r:
                        same = False
            r += 1
        if null:
            return f"Chunk {wid} has a null geography code."
        if repeat:
            return f"Chunk {wid} repeats a geography, so its rows cannot be joined."
        if not k:
            n_first = r
        else:
            if r != n_first:
                different = True
            orders.append(None if same and r == n_first else order)
        foreign.clear()
    if different:
        return "The chunks hold different geographies."
    index.clear()
    return _produce(chunks, headers, ident, positions, orders, n_first, feed, window_bytes, verify=False)


class _Rows:
    """Rows as a chunk: a header, their number and their batches."""

    __slots__ = ("header", "rows", "table")

    def __init__(self, header: Sequence, rows: Sequence) -> None:
        self.header = list(header)
        self.rows = list(rows)
        self.table = None

    @property
    def n_rows(self) -> int:
        return len(self.rows)

    def batches(self) -> Any:
        rows = self.rows
        return (rows[i:i + REPLY_BATCH_ROWS] for i in range(0, len(rows), REPLY_BATCH_ROWS))


def _join_rows(replies: list, target: Any) -> Any:
    """Join chunk replies given as ``(work id, header, rows)`` on the
    geography (:func:`_join_tables`): the joined ``(header, rows)``, or why
    the join is refused."""
    chunks = [(wid, _Rows(header, rows)) for wid, header, rows in replies]
    out: list = []
    problem = _join_tables(chunks, target, out.extend, restart=out.clear)
    if problem is not None:
        return problem
    return _joined_header(chunks), out
