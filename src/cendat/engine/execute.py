"""The work of a run after its plan is fixed, and its result. Internal to
engines.

:class:`_Execution` does the work in plan order, one request at a time:
data and confirmation tables settle into stored rows (a batch missing some
codes is split and each missing code confirmed on its own; an asserted
code or pattern missing from a wildcard reply is carved out; an over-long
batch is subdivided), column chunks are joined (:func:`_join_rows`), and
boundaries are fetched and reconciled after the data. It then assembles
the result (:meth:`_Execution.assemble`): the coverage is built only by
:func:`cendat.engine.ledger.derive_coverage` and checked against what the
query owes and against the rows held before it is published. Assembly
reads the execution's whole state (its work, partitions, rows, fragments,
boundaries and notices), so it stays a part of :class:`_Execution`.
"""

from __future__ import annotations

import dataclasses
import json
import logging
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
from cendat.contracts.errors import quoted, shown_text
from cendat.contracts.coverage import UNRESOLVED_WORK_STATES, failure_records
from cendat.contracts.patterns import PatternIndex, is_prefix_pattern
from cendat.contracts.ledger_rules import outermost

from . import checks as C
from . import ledger as L
from . import planner as P
from .store import (
    Segment,
    SegmentBuilder,
    StoredFragment,
    StoredResult,
    StoredSet,
    effective_columns,
    geography_problems,
    open_segment_problems,
    retained_of,
)
from .replies import reply_bytes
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
        #: Bytes of the rows held, kept as a running total.
        self.retained = retained_of(s for v in self.segments.values() for s in v)
        self.failures = 0
        self.done = 0
        self.expanded_from: dict = {}
        self.join_of: dict = {}
        self.sends = 0
        #: Unfinished work that may add work: whether the progress is an
        #: estimate, kept as a running count.
        self.expandable = 0
        self.next_work = 1 + max([int(r.work.id[1:]) for r in self.prior] + [int(w.id[1:]) for w in (plan.work if plan else ())] + [0])
        if plan is not None:
            for w in plan.work:
                ws = self._add(w)
                (self.geometry_queue if w.kind.startswith("geometry") else self.queue).append(ws)

    # -- bookkeeping ---------------------------------------------------------

    @property
    def bytes_total(self) -> int:
        """Bytes of every reply body this run received, of every kind
        (metadata and lookups while resolving included) and outcome, counted
        once as each arrived (:meth:`_Context.send`). Rows the engine makes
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
             retryable: bool = False, cause: Optional[str] = None) -> None:
        if ws.state is None and ws.work.may_expand:
            self.expandable -= 1
        ws.state = state
        if rows is not None:
            ws.rows = rows
        if state in UNRESOLVED_WORK_STATES:
            ws.failure = _failure(ws, kind or state, reason or f"The work ended {state}.", retryable=retryable,
                                  redact=self.ctx.redact, cause=cause if cause in FAILURE_KINDS else None)
            self.failures += 1
        self.done += 1
        self._emit(WorkFinished, work_id=ws.work.id, state=state, rows=ws.rows)
        self._progress()

    def _notice(self, issue: Issue) -> None:
        issue = _redacted(issue, self.ctx.redact)
        self.notices.append(issue)
        self._emit(Notice, issue=issue)

    def _expansion_room(self, ws: _WorkState, kind: str, wanted: int) -> int:
        root = ws.work.id
        while self.states[root].work.parent is not None and self.states[root].work.parent in self.states:
            root = self.states[root].work.parent
        limit = next((x.limit for x in self.states[root].work.may_expand if x.kind == kind), 0)
        used = self.expanded_from.get(root, 0)
        allowed = max(0, min(wanted, limit - used))
        self.expanded_from[root] = used + wanted
        return allowed

    # -- the loop ------------------------------------------------------------

    def run(self) -> None:
        """Do the work in plan order. A cancel ends what is unfinished as
        cancelled; any other exception at all is an internal error
        (:meth:`interrupt`)."""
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
        self._note_conflicts()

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

    def _budget_work(self, ws: _WorkState) -> bool:
        if self.sends >= self.settings.budgets.work:
            self._end(ws, "limit_exceeded", reason="The run's budget of work items was reached.")
            return False
        self.sends += 1
        return True

    def _do(self, ws: _WorkState) -> None:
        w = ws.work
        if w.kind == "join":
            self._join(ws)
            return
        if self.ctx.key_refused and w.request is not None and w.request.keyed:
            self._end(ws, "not_attempted", reason="Not attempted: the API refused the key.", cause="invalid_key")
            return
        if not self._budget_work(ws):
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
                return self._request_header(w, p), [], reply
            if reply.outcome != "table":
                return C.ReplyProblem("malformed_reply", "The reply is not a table.")
            # Every table is checked, a header with no rows included, before
            # anything settles: only then is it an empty answer.
            checked = C.check_table(reply.table.header, reply.table.rows, expectation)
            if isinstance(checked, C.ReplyProblem):
                return checked
            return list(checked.header), list(checked.rows), reply

        status, outcome, started = self.ctx.send(ws, kind, p.target, p.path, w.expects.codes, chunk, request=w.request,
                                                 check=check)
        if status == "failed":
            fkind = outcome.kind
            if fkind == "invalid_key":
                self.ctx.key_refused = True
            if w.kind == "confirm" and fkind != "credential_echo":
                fkind = "code_unconfirmed"
            self._end(ws, "failed", kind=fkind, reason=outcome.reason, retryable=outcome.retryable, cause=outcome.kind)
            return
        if status == "toolong":
            self._subdivide(ws, p)
            return
        header, rows, reply = outcome
        if not rows:
            nbytes = reply.bytes
            self.ctx.attempt(ws, "empty", status=reply.status, rows=0, nbytes=nbytes, started=started)
            self._end(ws, "empty", rows=0)
            if siblings:
                self.chunks[w.id] = (header, [])
            elif p.codes is not ALL:
                for code in p.codes:
                    self._notice(_issue("scope.code_returned_nothing", f"Code {quoted(code)} returned nothing; a code typed without its leading zeros is the usual cause.",
                                        field="within", value=code))
            return
        nbytes = reply.bytes
        self.ctx.attempt(ws, "ok", status=reply.status, rows=len(rows), nbytes=nbytes, started=started)
        if siblings:
            self.chunks[w.id] = (header, rows)
            self._end(ws, "answered", rows=len(rows))
            return
        self._settle_rows(ws, p, header, rows, nbytes)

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

    def _store(self, pid: str, wid: str, target: int, header: Sequence[str], rows: list, nbytes: int) -> bool:
        budgets = self.settings.budgets
        if nbytes > budgets.reply_bytes or nbytes > budgets.bytes_in_flight:
            return False
        if self.rows_total + len(rows) > budgets.rows:
            return False
        builder = self.builders.get(target)
        if builder is None:
            builder = self.builders[target] = SegmentBuilder(len(self.columns[target]))
        before = builder.nbytes
        piece = builder.append(rows, self._positions(target, header), partition=pid, work=wid,
                               room=budgets.retained_bytes - self.retained + before)
        if piece is None:
            return False
        self.segments.setdefault(pid, []).append(piece)
        self.retained += builder.nbytes - before
        self.rows_total += len(rows)
        return True

    def _settle_rows(self, ws: _WorkState, p: Partition, header: Sequence[str], rows: list, nbytes: int) -> None:
        """Store rows for ``p`` (a reply or a join), splitting it first when
        some codes it asked for did not come back."""
        w = ws.work
        # The leaf's rows have arrived whole: chunks kept for inspection are
        # spent, whatever request brought them.
        self.fragments.pop(p.id, None)
        target = self.query.targets[p.target]
        level = target.level.name
        k = list(header).index(level)
        positions = [list(header).index(n) for n in p.names + (level,)]
        if p.excluding:
            # The request asked for the partition's pattern; what it carved
            # out belongs to other partitions, so those rows are not its own.
            excluded = PatternIndex((e, None) for e in p.excluding)
            rows = [r for r in rows if not excluded.any_superset(tuple(r[q] for q in positions))]
            nbytes = reply_bytes(header, rows)
            if not rows:
                self._end(ws, "empty", rows=0)
                return
        returned = {r[k] for r in rows}
        holder = p
        children: list = []
        if p.codes is not ALL:
            missing = [c for c in p.codes if c not in returned]
            if missing:
                kids = L.split_explicit(p, [sorted(returned & set(p.codes))] + [[c] for c in missing])
                holder, children = kids[0], [(kid, kid.codes) for kid in kids[1:]]
        elif p.asserted:
            asserted = PatternIndex((a, None) for a in p.asserted)
            hit = {a for r in rows for a, _ in asserted.supersets(tuple(r[q] for q in positions))}
            whole = p.bases()[0]
            excluded = PatternIndex((e, None) for e in p.excluding)
            lacking = [a for a in p.asserted
                       if a != whole and is_prefix_pattern(a) and not excluded.any_superset(a) and a not in hit]
            lacking = outermost(lacking)
            if lacking:
                kids = L.split_wildcard(p, lacking)
                holder, children = kids[0], [(kid, kid.codes) for kid in kids[1:]]
        if not self._store(holder.id, w.id, p.target, header, rows, nbytes):
            self._end(ws, "limit_exceeded", reason="A budget of the run (rows, reply bytes or retained memory) was reached.")
            return
        if not children:
            if w.kind == "confirm" and p.codes is not ALL:
                self._notice(_issue("scope.code_recovered", f"Code {', '.join(shown_text(c) for c in p.codes)} was missing from a batched reply but returned rows when asked alone.",
                                    field="within", value=",".join(p.codes)))
            self._end(ws, "answered", rows=len(rows))
            return
        self._add_partitions([holder] + [c for c, _ in children])
        room = self._expansion_room(ws, "confirm", len(children))
        names = [c.name for c in self.columns[p.target]]
        added = []
        for i, (child, _codes) in enumerate(children):
            if len(P.chunk_columns(target, names, self.policy.max_columns)) == 1:
                items = [Work(
                    id=self._new_id(),
                    kind="confirm",
                    partitions=(child.id,),
                    parent=w.id,
                    request=P.data_request(target, child.path, child.codes, P.get_names(target, names)),
                    expects=replace(w.expects, path=child.path, codes=child.codes, asserted=(), columns=tuple(names)),
                )]
            else:  # a code missing from joined chunks is asked for again, in chunks
                items = P.data_work(self.next_work, child, target, names, self.policy.max_columns, parent=w.id)
                self.next_work += len(items)
            for item in items:
                cws = self._add(item)
                added.append(cws)
                if i >= room:
                    self._end(cws, "limit_exceeded", reason="The planned limit on work added at run time was reached.")
        ws.children = [c.work.id for c in added]
        ws.rows = len(rows)
        self._emit(WorkAdded, parent=w.id, work=tuple(ws.children))
        self._end(ws, "expanded", rows=len(rows))
        for cws in reversed(added):
            if not cws.finished:
                self.queue.appendleft(cws)

    def _add_partitions(self, parts: Sequence[Partition]) -> None:
        for p in parts:
            if p.id not in self.by_id:
                self.partitions.append(p)
                self.by_id[p.id] = p

    def _subdivide(self, ws: _WorkState, p: Partition) -> None:
        w = ws.work
        depth = p.id.count(".")
        if p.codes is ALL or len(p.codes) < 2 or depth >= MAX_SUBDIVIDE_DEPTH:
            self._end(ws, "failed", kind="http_error", reason="The request was too long and cannot be divided further.")
            return
        half = len(p.codes) // 2
        kids = L.split_explicit(p, [p.codes[:half], p.codes[half:]])
        if self._expansion_room(ws, "subdivide", 2) < 2:
            self._end(ws, "limit_exceeded", reason="The planned limit on work added at run time was reached.")
            return
        self._add_partitions(kids)
        added = []
        for kid in kids:
            cw = Work(
                id=self._new_id(),
                kind="data",
                partitions=(kid.id,),
                parent=w.id,
                request=replace(w.request, for_=(w.request.for_[0], kid.codes)),
                expects=replace(w.expects, codes=kid.codes, asserted=kid.asserted),
            )
            added.append(self._add(cw))
        ws.children = [c.work.id for c in added]
        self._emit(WorkAdded, parent=w.id, work=tuple(ws.children))
        self._end(ws, "expanded")
        for cws in reversed(added):
            self.queue.appendleft(cws)

    # -- joins ---------------------------------------------------------------

    def _join(self, ws: _WorkState) -> None:
        w = ws.work
        p = self.by_id[w.partitions[0]]
        target = self.query.targets[p.target]
        deps = [self.states[d] for d in w.depends_on]
        replies = []
        for d in deps:
            if d.state in ("answered", "empty") and d.work.id in self.chunks:
                replies.append((d.work.id,) + self.chunks[d.work.id])
        failed = [d for d in deps if d.state not in ("answered", "empty")]
        if failed:
            self._keep_fragments(p, replies)
            self._end(ws, "cancelled" if any(d.state == "cancelled" for d in failed) else "not_attempted",
                      reason="Not joined: a chunk of columns did not arrive.")
            return
        if all(not rows for _, _, rows in replies):
            self.fragments.pop(p.id, None)
            self._end(ws, "empty", rows=0)
            return
        joined = _join_rows(replies, target)
        if isinstance(joined, str):
            self._keep_fragments(p, replies)
            self._end(ws, "failed", kind="chunk_join_failed", reason=joined)
            return
        header, rows = joined
        lacking = set(w.expects.columns) - set(header)
        if lacking:
            # A join stands for the whole reply only when every expected
            # column arrived in a validated chunk or a kept fragment.
            self._keep_fragments(p, replies)
            self._end(ws, "failed", kind="chunk_join_failed",
                      reason=f"The chunks do not hold every column asked for (without {', '.join(sorted(lacking)[:5])}).")
            return
        self.fragments.pop(p.id, None)
        nbytes = reply_bytes(header, rows)
        self._settle_rows(ws, p, header, rows, nbytes)

    def _keep_arrived_chunks(self) -> None:
        """When the run stops before a join: the chunks that arrived for it
        are kept as fragments, for inspection only (the partition names the
        columns still missing; a retry fetches the whole partition again)."""
        for ws in list(self.states.values()):
            w = ws.work
            if ws.finished or w.kind != "join":
                continue
            p = self.by_id[w.partitions[0]]
            replies = [(d,) + self.chunks[d] for d in w.depends_on
                       if d in self.chunks and self.states[d].state in ("answered", "empty")]
            if replies:
                self._keep_fragments(p, replies)

    def _keep_fragments(self, p: Partition, replies: list) -> None:
        frags = []
        names = {c.name: c for c in self.columns[p.target]}
        geo = set(self.query.targets[p.target].level.hierarchy)
        for wid, header, rows in replies:
            if not rows:
                # A chunk that came back without rows holds nothing to
                # inspect (and a saved result cannot hold an empty column).
                continue
            cols = tuple(
                Column(index=i, name=h, role="geography" if h in geo else names[h].role if h in names else "measure")
                for i, h in enumerate(header)
            )
            seg = Segment.from_rows(rows, list(range(len(header))), partition=p.id, work=wid)
            frags.append(StoredFragment(wid, p.id, cols, seg))
        if frags:
            self.fragments[p.id] = frags
        else:
            self.fragments.pop(p.id, None)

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
        if len(merged) > self.settings.budgets.features:
            # The reply arrived (and was counted); the budget refuses it.
            self.ctx.attempt(ws, "ok", status=http, rows=n, nbytes=reply.bytes, started=started)
            self._end(ws, "limit_exceeded", reason="The run's budget of boundary features was reached.")
            return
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
        # encoded now, over all its rows.
        for builder in self.builders.values():
            builder.seal()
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


def _join_rows(replies: list, target: Any) -> Any:
    """Join chunk replies on the geography (and GEO_ID where present): the
    joined ``(header, rows)``, or why the join is refused."""
    geo = list(target.level.hierarchy)
    ident = [n for n in ("GEO_ID", "NAME") if all(n in h for _, h, _ in replies)]
    keyed = []
    for wid, header, rows in replies:
        if any(g not in header for g in geo):
            return f"Chunk {wid} lacks the geography columns to join on."
        pos = [list(header).index(g) for g in geo]
        keys = [tuple(r[q] for q in pos) for r in rows]
        if any(None in k for k in keys):
            return f"Chunk {wid} has a null geography code."
        if len(set(keys)) != len(keys):
            return f"Chunk {wid} repeats a geography, so its rows cannot be joined."
        keyed.append((header, dict(zip(keys, rows)), keys))
    first_keys = keyed[0][2]
    if any(set(k[2]) != set(first_keys) for k in keyed[1:]):
        return "The chunks hold different geographies."
    for name in ident:
        values = None
        for header, by_key, _ in keyed:
            q = list(header).index(name)
            mine = {k: r[q] for k, r in by_key.items()}
            if values is not None and mine != values:
                return f"The chunks disagree on {name}."
            values = mine
    out_header: list = []
    sources = []
    for k, (header, _by_key, _) in enumerate(keyed):
        for i, h in enumerate(header):
            if h not in out_header:
                out_header.append(h)
                sources.append((k, i))
    rows = [tuple(keyed[k][1][key][i] for k, i in sources) for key in first_keys]
    return out_header, rows
