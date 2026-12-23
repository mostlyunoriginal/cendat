"""What one run does from start to its terminal state. Internal to
engines.

:class:`_Driver` is the whole body of a run's thread: a fresh run
(resolve, plan, execute), a retry (the plan re-made from the query and the
parent's evidence, the parent's claims reused only where they match), a run
cancelled before its plan was fixed, and an internal error at any point.
Whatever happens, the run reaches exactly one terminal state.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, Optional, Sequence

from cendat.contracts import (
    ALL,
    CendatError,
    leaf_partitions,
    OperationCancelled,
    Partition,
    PlanLimitError,
    Plan,
    QueryError,
    RetrySelector,
    RunSettings,
    RunState,
    RunStateError,
    failure_code,
    partition_id,
)
from cendat.contracts.errors import clipped, shown_text
from cendat.contracts.obligations import RESOLVER_VERSION, Resolution, obligations
from cendat.contracts.coverage import UNRESOLVED_WORK_STATES
from cendat.contracts import is_name

from . import budget as B
from . import credential as K
from . import ledger as L
from . import planner as P
from .credential import Credential
from .run import RunControl
from .store import (
    ResultLease,
    held_bytes,
)
from .execute import _Execution, _Provenance
from .metadata import QueryFacts
from .resolve import _Context, _evidence, _intents, _Resolution
from .work import _Cancelled, _CancelledBeforePlan, _failure, _internal_error, _issue

if TYPE_CHECKING:
    from .core import CoreEngine


# A fallback result cannot stand in for evidence we could not check or keep.
_PROOF_ERRORS = (PlanLimitError, L.ComparisonStorageError)


def admission_problems(facts: QueryFacts, parent: Any, lease: ResultLease, metadata: Any, policy: Any) -> list:
    """The facts an earlier result was made from that are not the present
    ones, one message each naming the fact: for each target its level's
    hierarchy and the parents it may leave a wildcard, the kind of its
    product (one row per place or not), its ordered columns with their
    types, and whether boundaries are available for it; the planner's
    policy version and the boundary capability map's version; and the
    resolver version. The catalog generation is recorded, not compared (it
    counts refreshes within one process)."""
    out: list = []
    resolution = getattr(parent, "resolution", None)
    if not isinstance(resolution, Resolution) or not resolution.finished:
        return out
    if resolution.resolver != RESOLVER_VERSION:
        out.append(f"the resolver version changed (the result was made by {resolution.resolver}, this engine is {RESOLVER_VERSION})")
    if getattr(parent, "policy_version", policy.version) != policy.version:
        out.append(f"the planner policy version changed ({parent.policy_version} then, {policy.version} now)")
    if getattr(parent, "capability_version", metadata.capability_version) != metadata.capability_version:
        out.append(f"the boundary capability map changed (version {parent.capability_version} then, "
                   f"{metadata.capability_version} now)")
    now = _evidence(facts, products=metadata)
    for t, target in enumerate(facts.query.targets):
        record = facts.targets[t].level
        if tuple(record.level.requires) != tuple(target.level.requires):
            out.append(f"the hierarchy of {shown_text(target.level.name)} changed")
        if t < len(resolution.wildcards) and tuple(resolution.wildcards[t]) != tuple(record.wildcard):
            out.append(f"the parents {shown_text(target.level.name)} may leave a wildcard changed "
                       f"({list(resolution.wildcards[t])} then, {list(record.wildcard)} now)")
        if resolution.unique(t) != now.unique(t):
            out.append(f"the kind of product of set {t} changed (rows one per place: {resolution.unique(t)} then, "
                       f"{now.unique(t)} now)")
        if resolution.boundaries(t) != now.boundaries(t):
            out.append(f"whether boundaries are available for set {t} changed")
        held = lease.columns(t)
        live = facts.targets[t].columns
        if held is not None and live is not None:
            key = lambda c: (c.name, c.occurrence, c.role, c.declared_type, c.attribute_of, c.added_for)  # noqa: E731
            if [key(c) for c in held] != [key(c) for c in live]:
                out.append(f"the columns of set {t} or their types changed")
    return out


class _Driver:
    """Runs one run on its own thread, start to finish.

    :meth:`run` is the whole body of the thread. Whatever happens in it, the
    run reaches exactly one terminal state before the thread ends (see the
    module docstring); the lease on a retried parent is released, and the
    run's credential dropped from the engine's redactor, on every path.
    ``activity`` is the run's entry on the engine's register (set by the
    engine before the thread starts): the thread marks it running when it
    begins, and ends it as its very last act."""

    def __init__(self, engine: CoreEngine, control: RunControl, query: Any, settings: RunSettings,
                 credential: Optional[Credential], *, plan: Optional[Plan], resolution: Optional[_Resolution],
                 parent: Any, needs: Any, lease: Optional[ResultLease] = None, which: RetrySelector = RetrySelector(),
                 key_replaced: bool = True) -> None:
        self.which = which
        self.key_replaced = key_replaced
        self.engine = engine
        self.control = control
        self.query = query
        self.settings = settings
        self.credential = credential
        self.plan = plan
        self.resolution = resolution
        self.parent = parent
        self.needs = needs
        self.lease = lease
        self.release_credential: Any = lambda: None
        self.activity: Any = None
        #: The run on the clock's register of who may let time pass
        #: (:class:`~cendat.engine.clock.Participant`), joined by the engine
        #: before the thread is started.
        self.me: Any = None
        self.started_at = engine.clock.now()
        self.ctx: Optional[_Context] = None

    def run(self) -> None:
        if self.activity is not None:
            self.activity.running()
        try:
            if self.me is not None:
                self.me.bind()
            try:
                self._body()
            except BaseException as exc:  # noqa: BLE001 - a run never dies without a terminal state
                self._last_resort(exc)
        finally:
            self._release_lease()
            try:
                self.release_credential()
            except BaseException:  # noqa: BLE001
                pass
            try:
                if self.ctx is not None:
                    self.ctx.close()
            except BaseException:  # noqa: BLE001
                pass
            if self.me is not None:
                self.me.leave()
            if self.activity is not None:
                self.activity.end()  # the thread's last act

    def _body(self) -> None:
        control = self.control
        try:
            control.begin(self.query.digest())
            self.ctx = _Context(self.engine, control.run_id, None, self.settings, self.credential, control.cancel_token, control,
                                observe=self.engine._send_observer(self.query))
            if self.parent is not None and self.needs is not None:
                self._run_retry()
            else:
                if self.parent is not None and self.which != RetrySelector():
                    raise RunStateError(_issue("retry.incompatible",
                                               "Resolution was interrupted. Please retry everything without a selector."))
                if self.plan is None:
                    # Reading the metadata is resolving: a front end sees the
                    # phase while a catalog fetches its documents.
                    self._enter_resolving()
                self._run_fresh(self._read_facts())
        except _CancelledBeforePlan as stop:
            try:
                self._finish_cancelled_before_plan(stop)
            except _PROOF_ERRORS as error:
                control.abort(error)
        except CendatError as error:
            if control.state == RunState.EXECUTING or control.state.terminal:
                raise
            control.finish(RunState.FAILED, error=error)
        except Exception as exc:  # noqa: BLE001 - refused before any data request
            if control.state == RunState.EXECUTING or control.state.terminal:
                raise
            self.engine._log_internal(f"cendat: run {control.run_id} stopped by an internal error", exc)
            control.finish(RunState.FAILED, error=_internal_error(exc))

    def _enter_resolving(self) -> None:
        """The run is resolving from here, its metadata read included: its
        state and its ``PhaseChanged`` say so before the source is asked."""
        self.control.advance(RunState.RESOLVING)
        self.control.phase("resolving")

    def _read_facts(self) -> QueryFacts:
        """The run's facts, read once, with the run's cancel token: a cancel
        while the metadata source reads (a catalog fetching a document) ends
        the run as a cancel before its plan does. A run started from a plan
        keeps the facts that plan was made from."""
        if self.resolution is not None:
            facts = self.resolution.facts
        else:
            token = self.control.cancel_token
            try:
                facts = self.engine._facts(self.query, cancel=token)
            except OperationCancelled:
                if token.cancelled:
                    raise _CancelledBeforePlan(False, []) from None
                raise
        self.ctx.use_facts(facts)
        return facts

    def _last_resort(self, exc: BaseException) -> None:
        """End the run, whatever state it is in and whatever else fails."""
        control = self.control
        try:
            if not control.state.terminal:
                self.engine._log_internal(f"cendat: run {control.run_id} stopped by an internal error", exc)
        except BaseException:  # noqa: BLE001
            pass
        control.abort(_internal_error(exc))

    def _release_lease(self) -> None:
        if self.lease is not None:
            try:
                self.lease.release()
            except BaseException:  # noqa: BLE001
                pass

    def _publish(self, state: RunState, result: Any, execution: Optional["_Execution"] = None) -> None:
        """Reach the terminal state with ``result``. The lease on a parent ends
        first (the result holds its own claim on the rows it shares), so a
        caller who sees the run ended may close the parent at once.

        The keys held can change while a run is under way. So the query is
        checked again here, against every key held at this moment (the
        engine's, this run's and those of every other live run and preview:
        :meth:`_Context.keys`), as ``plan``, ``start`` and ``retry`` checked it:
        a hit ends the run ``FAILED`` with ``query.contains_key``, the result
        is closed (nothing published, no rows kept), and nothing says the
        value.

        The check comes before the last ``Progress`` of ``execution``, so
        that event describes what is published: the result's rows, or none
        when the run ends ``FAILED`` here or because its terminal event
        cannot be made. A key set after the check (while that last
        ``Progress`` is queued and the state changes) counts as set after
        publication."""
        self._release_lease()
        try:
            holds_key = self._query_holds_key()
        except BaseException:
            # The check itself failed: an internal error, nothing published.
            _close_quietly(result)
            _nothing_published(execution)
            raise
        if holds_key:
            _close_quietly(result)
            _nothing_published(execution)
            self.control.abort(_query_contains_key())
            return
        if execution is not None:
            try:
                execution.final_progress(result)
            except BaseException:  # noqa: BLE001 - an event that cannot be emitted does not stop publication
                pass
        try:
            self.control.finish(state, result=result)
        except BaseException:
            if not self.control.state.terminal:
                _close_quietly(result)
                _nothing_published(execution)
            raise

    def _query_holds_key(self) -> bool:
        """Whether a key held now occurs in the run's query, in any form
        :func:`~cendat.engine.credential.reply_echoes` finds."""
        ctx = self.ctx
        to_json = getattr(self.query, "to_json", None)
        if ctx is None or to_json is None:
            return False
        keys = ctx.keys()
        return bool(keys) and K.reply_echoes(keys, parsed=to_json())

    # -- fresh runs ----------------------------------------------------------

    def _run_fresh(self, facts: QueryFacts) -> None:
        control = self.control
        previous = self._early_lookups()
        if self.plan is None:
            resolution = self.ctx.resolve(first_work=1 + max((int(r.work.id[1:]) for r in previous), default=0))
            control.phase("planning")
            plan = self.ctx.initial_plan(resolution)
            # start(run.plan()) runs it again, as start(engine.plan(...)) would.
            self.engine._remember(plan, resolution)
        else:
            plan, resolution = self.plan, self.resolution
        control.planned(plan)
        self._admit(plan, resolution.discoveries)
        execution = _Execution(
            self,
            plan=plan,
            intents=resolution.intents,
            columns=resolution.columns,
            partitions=list(plan.partitions),
            prior=previous + [ws.record() for ws in resolution.lookups],
            segments={},
            fragments={},
            features={},
            notices=list(resolution.notices),
            resolution=resolution.evidence,
            discoveries=resolution.discoveries,
        )
        self._execute(execution)

    def _early_lookups(self) -> list:
        """Keep successful listings even when the original plan was interrupted."""
        if self.parent is None or self.parent.resolution.finished:
            return []
        return [r for r in self.parent.coverage.work if r.work.kind == "lookup" and r.state == "answered"]

    # -- retries -------------------------------------------------------------

    def _run_retry(self) -> None:
        control = self.control
        parent, lease = self.parent, self.lease
        query = self.query
        # A saved result is evidence, not authority. What is owed comes from
        # the query and the parent's evidence, and the plan is re-made from
        # the query with the retry's own facts: the intents are the query's,
        # the columns the facts', each target requiring a send is listed and
        # walked afresh, and the parent's claims are reused only for roots
        # identical to fresh ones. A parent whose ledger is not that
        # computation, or whose claims the facts no longer match, is
        # not narrowed into a different retrieval: the retry ends
        # ``retry.incompatible``, nothing sent.
        problems = L.ledger_problems(parent)
        intents = self._retry_intents(parent)
        n = len(query.targets)
        # Admission includes the entire parent. A cancellation during the
        # very first send may have to publish it intact. Its walk already
        # contains every mandatory listing and named place, including for
        # targets the selector leaves alone.
        coverage = parent.coverage
        earlier = tuple(pc.partition for pc in coverage.partitions)
        pieces = {pc.id: list(lease.segments_of(pc.id)) for pc in coverage.partitions if pc.is_leaf}
        chunks: dict = {}
        for chunk in lease.fragments():
            chunks.setdefault(chunk.partition, []).append(chunk)
        features = {i: lease.features(i) for i in range(n) if intents[i].geometry and lease.features(i) is not None}
        cost = len(coverage.discoveries) + sum(1 + len(p.expect) for p in earlier if p.split_from is None)
        refused = self.ctx.account.fits({"partitions": max(len(earlier), cost)})
        if refused is not None:
            raise B.plan_refusal(refused, what="The retry")
        self._check_carried(pieces, chunks, features, check=True)
        self._enter_resolving()
        try:
            facts: Optional[QueryFacts] = None if self.needs.empty else self._read_facts()
        except _CancelledBeforePlan:
            # Cancelled while the metadata was read: the parent's ledger,
            # rows and columns are kept as they are (below), nothing more
            # is read.
            facts = None
        if facts is None:
            columns = tuple(lease.columns(i) for i in range(n))
        else:
            columns = tuple(facts.targets[i].columns for i in range(n))
        if not problems and facts is not None:
            unaccepted = L.unaccepted_claims(parent.coverage, query, tuple(lease.columns(i) for i in range(n)), columns)
            problems = tuple(f"partition {pid}: {why}" for pid, why in sorted(unaccepted.items()))
        if problems:
            raise RunStateError(_issue("retry.incompatible", "This result cannot be retried: what its query owes, or the "
                                       f"catalog, is not what made it ({clipped(problems[0][:200])}). It can still be read; "
                                       "run its query again instead."))
        needs = L.retry_needs(parent.coverage, self.which, key_replaced=self.key_replaced)
        self.needs = needs
        carried = L.carry_settled(parent.coverage)
        earlier = carried.partitions
        # The parent's notices that still apply are kept; those a retry works
        # out again (what it leaves, and columns read as text) are not.
        notices = []
        for x in parent.notices:
            if x.code not in ("retry.not_retryable", "retry.rows_omitted", "type.fallback_text", "type.widened") and not _names_a_limit(x) and x not in notices:
                notices.append(x)
        for pid, reason in needs.left:
            if reason == "invalid_key":
                text = f"Partition {pid} is left as it is: the API refused the key ('invalid_key'), and it has not been replaced."
            else:
                text = f"Partition {pid} is left as it is: trying again cannot change '{shown_text(reason)}'."
            notices.append(_issue("retry.not_retryable", text))
        for d, reason in needs.left_discoveries:
            where = "/".join(d.prefix) or "the top"
            notices.append(_issue("retry.not_retryable", f"The listing of {shown_text(d.listed)} under {shown_text(where)} is left "
                                                         f"as it is: trying again cannot change '{shown_text(reason)}'."))

        def stopped(lookups: Sequence = ()) -> _CancelledBeforePlan:
            # Nothing is lost: the parent's ledger, listings, history, rows
            # and plan provenance, with the lookups sent so far.
            features = {}
            for i in range(n):
                held = lease.features(i)
                if held is not None and intents[i].geometry:
                    features[i] = held
            self._charge_carried(pieces, chunks, features)
            prior = list(carried.work) + [ws.record() for ws in lookups]
            stop = _CancelledBeforePlan(True, [])
            stop.retry_state = (carried, prior, pieces, chunks, features, notices, intents, columns, list(earlier),  # type: ignore[attr-defined]
                                tuple(parent.coverage.discoveries))
            return stop

        if self.needs.empty:
            self._charge_carried(pieces, chunks, features)
            self.ctx.check_metadata(columns)
            control.phase("planning")
            plan = P.make_plan(query=query, intents=intents, columns=tuple(tuple(c.name for c in cols) for cols in columns),
                               partitions=tuple(earlier), policy=self.settings.plan, capability_version=parent.capability_version,
                               catalog_generation=parent.catalog_generation, first_work=carried.next_work, data=())
            control.planned(plan)
            self._admit(plan, coverage.discoveries)
            self._execute(_Execution(self, plan=plan, intents=intents, columns=columns, partitions=list(earlier),
                                     prior=list(carried.work), segments=pieces, fragments=chunks, features=features,
                                     notices=notices, holders=lease.holders, resolution=parent.resolution,
                                     discoveries=coverage.discoveries))
            return
        if facts is None:
            raise stopped()
        # Everything that reads the catalog or the result's columns in bulk
        # happens here, on the run's own thread: retry() has returned.
        try:
            self.ctx.checkpoint()
            self.engine._check_retry_scope(parent, needs, lease, facts)
        except (_Cancelled, OperationCancelled):
            raise stopped() from None
        # The columns it plans with are checked like a metadata reply: a key
        # the engine now holds is never carried into the new result.
        self.ctx.check_metadata(columns)
        self._admit_retry(facts, parent, lease)
        walks: tuple = ()
        lookups: list = []
        next_work = carried.next_work
        if needs.walk:
            try:
                walks, lookups, next_work = self.ctx.walk_targets(intents, next_work, needs.walk)
            except _CancelledBeforePlan as stop:
                raise stopped(stop.lookups) from None
        walked = set(needs.walk)
        discoveries = tuple(d for w in walks for d in w.discoveries) + tuple(
            d for d in coverage.discoveries if d.target not in walked)
        # Replay with the previous answers under failed listings solely to
        # justify retention. Only the actual fresh walk authorizes sends.
        live_roots = {(p.target, p.path, p.codes, p.expect) for p in leaf_partitions(walks)}
        discoveries = L.retain_listings(discoveries, coverage.discoveries)
        replay = obligations(query, parent.resolution, discoveries)
        live = {i: None if columns[i] is None else tuple(c.name for c in columns[i]) for i in range(n)}
        held_names = {}
        for i in range(n):
            cols = lease.columns(i)
            held_names[i] = None if cols is None else tuple(c.name for c in cols)
        roots = [p for p in earlier if p.split_from is None]
        index: dict = {}
        for r in roots:
            index.setdefault(L.root_identity(r, held_names[r.target]), r)
        # A root may differ from a fresh one only in its expected places (a
        # listing that failed before answers now): the same leaf, asked a
        # new question.
        moved_index: dict = {}
        for r in roots:
            moved_index.setdefault(L.root_identity(replace(r, expect=()), held_names[r.target]), r)
        by_id = {p.id: p for p in earlier}
        root_of = {}
        for p in earlier:
            node = p
            while node.split_from is not None and node.split_from in by_id:
                node = by_id[node.split_from]
            root_of[p.id] = node.id
        divided = {p.split_from for p in earlier if p.split_from is not None}
        # A leaf whose earlier work checked places of its own is decided,
        # when a new request does not answer, by that work and those checks,
        # which settle none of the places a new listing adds: it is not
        # carried for other expected places.
        checked = {pid for pid, d in L.decide_leaves(earlier, coverage.work).items() if d.checks}
        selected = {root_of[pid] for pid in needs.data} if needs.named else None
        chosen = L._selector_leaves(coverage, self.which)
        left_ids = {pid for pid, _ in needs.left}
        held_data = {pc.id: pc.data for pc in coverage.partitions}
        owed_data = set(needs.data)
        number = 1 + max((int(p.id.split(".")[0][1:]) for p in earlier), default=0)
        kept: list = []
        data: set = set()
        allowed = set()
        claimed = {old.id for fresh in replay.roots if fresh.target in walked
                   for old in [index.get(L.root_identity(fresh, live[fresh.target]))] if old is not None}
        # Earlier roots whose branch the new listing gave other expected
        # places, but which could not be carried: the partition that
        # stands for the branch now, by the earlier root's id.
        changed: dict = {}
        for fresh in replay.roots:
            if fresh.target not in walked:
                continue
            live_root = (fresh.target, fresh.path, fresh.codes, fresh.expect) in live_roots
            old = index.get(L.root_identity(fresh, live[fresh.target]))
            if old is not None:
                # The same leaf: its tree is carried, settled leaves with their
                # rows and work, and its unsettled leaves planned again.
                tree = [replace(p, clauses=fresh.clauses) for p in L.tree_of(earlier, old.id)]
                kept.extend(tree)
                if live_root:
                    allowed.update(p.id for p in tree)
                if live_root and (selected is None or old.id in selected):
                    data.update(p.id for p in L.leaves(tree) if p.id in owed_data)
                continue
            moved = moved_index.get(L.root_identity(replace(fresh, expect=()), live[fresh.target]))
            if moved is not None and moved.id in claimed:
                moved = None
            if moved is not None and moved.id not in divided and moved.id not in checked:
                # Its data is owed again where a new root's would be; its
                # earlier pieces stay until a validated reply covers them.
                owe = (live_root and self.which.what != "geometry" and (chosen is None or moved.id in chosen)
                       and moved.id not in left_ids)
                # Not asked again, it is decided by its earlier work, which
                # made no checks (it expected nothing): it claims nothing, or
                # its rows show every place now expected.
                if owe or (not moved.expect and (held_data.get(moved.id) == "unresolved" or self._shows_places(
                        facts, moved, fresh.expect, lease))):
                    same = replace(moved, clauses=fresh.clauses, expect=fresh.expect)
                    claimed.add(moved.id)
                    kept.append(same)
                    if live_root:
                        allowed.add(same.id)
                    if owe:
                        data.add(same.id)
                    continue
            new = replace(fresh, id=partition_id(number))
            number += 1
            kept.append(new)
            if moved is not None:
                claimed.add(moved.id)
                changed[moved.id] = new.id
            if live_root and selected is None and self.which.what != "geometry":
                data.add(new.id)
            # With partitions named, a newly listed place is recorded, not
            # attempted: visible, and a further retry fetches it.
        for r in roots:
            if r.target not in walked:
                kept.extend(L.tree_of(earlier, r.id))
        kept_roots = sorted((p for p in kept if p.split_from is None), key=lambda p: (p.sort_key(), L._codes_key(p.codes)))
        partitions = list(L.ledger_order(kept_roots + [p for p in kept if p.split_from is not None]))
        by_kept = {p.id: p for p in partitions}
        prior = [r for r in carried.work if r.work.kind == "lookup" or (r.work.partitions and set(r.work.partitions) <= set(by_kept))]
        prior += [ws.record() for ws in lookups]
        for pc in coverage.partitions:
            if not pc.is_leaf or pc.id in by_kept or not (pc.rows or chunks.get(pc.id)):
                continue
            p = pc.partition
            path = ", ".join(f"{shown_text(n)}={shown_text(c)}" for n, c in p.path if c is not ALL)
            stands = changed.get(root_of.get(p.id))
            if stands is not None:
                # The branch is still there, with other expected places, but
                # its earlier tree could not be carried for them.
                asked = ("asked for again whole in this retry" if stands in data else
                         "not asked for in this retry; a retry of all data asks for it")
                notices.append(_issue("retry.rows_omitted",
                                      f"The new listing changed the places expected in a branch of set {p.target:d} at "
                                      f"{shown_text(path or 'the top')}. The branch is partition {clipped(stands)} in this "
                                      f"result, {clipped(asked)}. Partition {p.id}, which held rows of this branch before, "
                                      "is not carried: "
                                      f"parent result {parent.run_id} still holds its {pc.rows:,} row(s) and "
                                      f"{len(chunks.get(p.id, ())):,} fragment(s)."))
                continue
            notices.append(_issue("retry.rows_omitted",
                                  f"The new listing omitted or changed a branch of set {p.target:d} at {shown_text(path or 'the top')}. "
                                  f"This result omits partition {p.id}. Parent result {parent.run_id} still holds "
                                  f"its {pc.rows:,} row(s) and {len(chunks.get(p.id, ())):,} fragment(s). "
                                  "Retry all data to check this branch again."))
        segments = {pid: group for pid, group in pieces.items() if pid in by_kept and pid not in data}
        fragments = {pid: group for pid, group in chunks.items() if pid in by_kept and pid not in data}
        features = self._carried_features(intents, lease, segments, by_kept)
        # Rows and boundaries are charged for what is carried, after
        # matching.
        self._charge_carried(segments, fragments, features)
        refused = self.ctx.account.fits({"partitions": len(partitions)})
        if refused is not None:
            raise B.plan_refusal(refused, what="The retry")
        control.phase("planning")
        owed = {i.target for i in intents if i.geometry}
        wanted = {pid for pid in needs.geometry if pid in allowed} | {pid for pid in data if by_kept[pid].target in owed}
        geometry = [p.id for p in L.leaves(partitions) if p.id in wanted]
        # Boundaries still owed to rows already held are asked for, for an
        # explicit leaf, only for those of its own codes whose rows lack one.
        narrowed = {}
        for pid in needs.geometry:
            if pid in allowed:
                codes = self._missing_boundaries(facts, by_kept[pid], lease, features)
                if codes is not None:
                    narrowed[pid] = codes
        names = tuple(tuple(c.name for c in cols) for cols in columns)
        plan = P.make_plan(
            query=self.query,
            intents=intents,
            columns=names,
            partitions=tuple(partitions),
            inputs=self.ctx.planning_inputs(names, self.settings.plan),
            catalog_generation=self.ctx.generation,
            first_work=next_work,
            data=[p.id for p in partitions if p.id in data],
            geometry=geometry,
            lookups_sent=sum(len(ws.attempts) for ws in lookups),
            resolve_sends=self.ctx.account.used("attempts"),
            geometry_codes=narrowed,
        )
        plan = self.ctx._redacted_plan(plan)
        control.planned(plan)
        self._admit(plan, discoveries)
        execution = _Execution(
            self,
            plan=plan,
            intents=intents,
            columns=columns,
            partitions=list(plan.partitions),
            prior=prior,
            segments=segments,
            fragments=fragments,
            features=features,
            notices=notices,
            holders=lease.holders,
            resolution=_evidence(facts, products=self.engine._metadata),
            discoveries=discoveries,
        )
        self._execute(execution)

    @staticmethod
    def _carried_features(intents: tuple, lease: ResultLease, segments: dict, by_id: dict) -> dict:
        """The parent's boundaries a retry carries: for each target that
        owes them, those of the rows it carries."""
        out: dict = {}
        for i, intent in enumerate(intents):
            if not intent.geometry:
                continue
            held = lease.features(i)
            if held is None:
                continue
            cols = lease.columns(i) or ()
            gcol = next((c.index for c in cols if c.role == "geoid"), None)
            ids: set = set()
            if gcol is not None:
                for pid, pieces in segments.items():
                    if by_id[pid].target != i:
                        continue
                    for piece in pieces:
                        ids.update(g for g in piece.cells(gcol) if g is not None)
            out[i] = {g: f for g, f in held.items() if g in ids}
        return out

    @staticmethod
    def _shows_places(facts: QueryFacts, p: Partition, expect: tuple, lease: ResultLease) -> bool:
        """Whether the rows a settled leaf holds show every place a fresh
        listing now expects of it: only then is the leaf carried, with the
        new expectations, by a retry that does not ask for its data."""
        target = facts.query.targets[p.target]
        return L._shows_every_place(expect, lease.segments_of(p.id), lease.columns(p.target) or (),
                                    target.level.hierarchy)

    def _admit_retry(self, facts: QueryFacts, parent: Any, lease: ResultLease) -> None:
        """Retry admission, before any lookup: the facts the earlier result
        was made from must be the present ones (:func:`admission_problems`);
        a fact that changed ends the retry ``retry.incompatible`` naming it,
        nothing sent."""
        problems = admission_problems(facts, parent, lease, self.engine._metadata, self.settings.plan)
        if problems:
            raise RunStateError(_issue("retry.incompatible", f"This result cannot be retried: {clipped(problems[0][:300])}. "
                                       "It can still be read; run its query again instead."))

    def _charge_carried(self, segments: dict, fragments: dict, features: dict) -> None:
        self._check_carried(segments, fragments, features, check=False)

    def _check_carried(self, segments: dict, fragments: dict, features: dict, *, check: bool) -> None:
        """Charge the rows, boundaries and retained bytes a retry carries,
        together, or tell the caller every limit to raise and the smallest
        value that fits."""
        carried = held_bytes(segments, fragments, features) + sum(w.nbytes for w in self.parent.coverage.witnesses)
        rows = sum(piece.n_rows for pieces in segments.values() for piece in pieces)
        counts = {("features", i): len(held) for i, held in features.items() if held}
        account = self.ctx.account
        amounts = {"rows": rows, **counts, "retained_bytes": carried}
        if (account.fits(amounts) if check else account.charge(amounts)) is None:
            return
        # The account starts empty. One feature limit applies separately
        # to each set, so the largest count is the minimum that fits all.
        issues = []
        largest = max(counts.values(), default=0)
        for name, needed, unit in (
            ("rows", rows, "rows across all sets"),
            ("features", largest, "boundary features in one set"),
            ("retained_bytes", carried, "bytes of rows, boundaries and retained place evidence"),
        ):
            limit = account.limit(name)
            if limit is not None and needed > limit:
                issues.append(
                    _issue(
                        "plan.too_large",
                        f"The retry carries {needed:,} {clipped(unit)} from its parent. "
                        f"Raise budgets.{clipped(name)} from {limit:,} to at least {needed:,}.",
                        field="settings",
                        path=("budgets", name),
                        value=name,
                    )
                )
        raise PlanLimitError(issues)

    def _retry_intents(self, parent: Any) -> tuple:
        """The intents a retry plans with: the query's, never the parent's
        own account of them."""
        return _intents(self.query)

    @staticmethod
    def _missing_boundaries(facts: QueryFacts, p: Partition, lease: ResultLease, features: dict) -> Optional[tuple]:
        """The codes a boundary request for an explicit leaf whose rows lack
        boundaries asks for: those of the leaf's own codes (the plan's, never
        a value read from a row) whose held rows lack one. The rows only say
        which are missing. None for a wildcard leaf (its boundaries are asked
        for whole), when a level a filter cannot name is involved or a row
        cannot be read, or when nothing is missing."""
        target = facts.query.targets[p.target]
        if p.codes is ALL or any(c is ALL for _, c in p.path):
            return None
        if not is_name(target.level.name.upper()):
            return None
        columns = lease.columns(p.target) or ()
        gcol = next((c.index for c in columns if c.role == "geoid"), None)
        lcol = next((c.index for c in columns if c.role == "geography" and c.name == target.level.name), None)
        if gcol is None or lcol is None:
            return None
        held = features.get(p.target) or {}
        lacking = set()
        for piece in lease.segments_of(p.id):
            for geoid, code in zip(piece.cells(gcol), piece.cells(lcol)):
                if geoid is None or code is None:
                    return None
                if geoid not in held:
                    lacking.add(code)
        return tuple(c for c in p.codes if c in lacking) or None

    def _admit(self, plan: Plan, discoveries: Sequence) -> None:
        """Charge the plan to the run's account before any of it is sent
        (:func:`cendat.engine.budget.admit_plan`): a plan the run's limits
        cannot afford is refused with ``PlanLimitError`` naming the limit,
        and the run ends ``FAILED``. From here each send also counts against
        the plan's ceiling on sends."""
        B.admit_plan(self.ctx.account, plan, self.settings.retries, listings=len(discoveries))
        self.ctx.executing = True

    # -- endings -------------------------------------------------------------

    def _execute(self, execution: "_Execution") -> None:
        """Execute, then assemble and publish. Once ``EXECUTING``, nothing
        that goes wrong is raised out of here before a result is published,
        unless not even an empty result can be built."""
        control = self.control
        control.advance(RunState.EXECUTING)
        try:
            control.phase("executing")
            execution.run()
            control.phase("finishing")
        except BaseException as exc:  # noqa: BLE001 - keep what arrived
            execution.interrupt(exc)
        try:
            result, state = self._assemble(execution)
        except _PROOF_ERRORS as exc:
            # Never substitute a placeholder for proof we could not store.
            _nothing_published(execution)
            control.abort(exc)
            return
        if result is None:
            # A retry whose result cannot be assembled publishes nothing:
            # the result it retried stays as it was.
            _nothing_published(execution)
            control.abort(_retry_not_assembled())
            return
        self._publish(state, result, execution)

    def _assemble(self, execution: "_Execution") -> tuple:
        """The result and its state: assembled normally; else again with
        every measure read as text, then from before the last step. Only
        if all fail are the targets left unresolved with ``exception``, in a
        first run; a retry then publishes nothing (``(None, None)``): an
        empty result would stand in for the rows and evidence of the result
        it retried."""
        now = self.engine.clock.now
        try:
            return execution.assemble(self.started_at, now())
        except _PROOF_ERRORS:
            raise
        except BaseException as exc:  # noqa: BLE001
            self.engine._log_internal(f"cendat: run {self.control.run_id} could not assemble its result; "
                                      "assembling it again with every measure as text", exc)
        try:
            return execution.assemble(self.started_at, now(), safe=True)
        except _PROOF_ERRORS:
            raise
        except BaseException as exc:  # noqa: BLE001
            self.engine._log_internal(f"cendat: run {self.control.run_id} could not assemble its result as text", exc)
        if execution.previous is not None:
            try:
                execution.previous.restore(execution)
                return execution.assemble(self.started_at, now(), safe=True)
            except _PROOF_ERRORS:
                raise
            except BaseException as exc:  # noqa: BLE001
                self.engine._log_internal(f"cendat: run {self.control.run_id} could not restore earlier work", exc)
        if self.parent is not None:
            return None, None
        return execution.placeholder(self.started_at, now()), RunState.INCOMPLETE

    def _finish_cancelled_before_plan(self, stop: _CancelledBeforePlan) -> None:
        """Before planning finishes a retry keeps the parent's pieces and
        the listings received so far. A fresh run has no rows and every
        intent is unresolved with ``cancelled``."""
        control = self.control
        facts = self.ctx.facts if self.ctx is not None else None
        query = self.query
        retry_state = getattr(stop, "retry_state", None)
        if retry_state is not None:
            carried, prior, segments, fragments, features, notices, intents, columns, partitions, discoveries = retry_state
            partitions = list(partitions)
            plan_free = _Execution(self, plan=None, intents=intents, columns=columns, partitions=partitions,
                                   prior=prior, segments=segments, fragments=fragments, features=features,
                                   notices=notices, holders=self.lease.holders, provenance=_Provenance.of_result(self.parent),
                                   resolution=self.parent.resolution, discoveries=discoveries)
            result, _ = plan_free.assemble(self.started_at, self.engine.clock.now(), digest=None)
            self._publish(RunState.CANCELLED, result)
            return
        intents = _intents(query)
        partitions = []
        for i, intent in enumerate(intents):
            partitions.append(
                Partition(id=partition_id(i + 1), target=i, clauses=intent.clauses, path=(), codes=ALL, state="unresolved",
                          reason=_issue(failure_code("cancelled"), "The run was cancelled before its plan was fixed."))
            )
        prior = self._early_lookups()
        for ws in stop.lookups:
            if ws.state is None:
                ws.state = "cancelled"
            if ws.state in UNRESOLVED_WORK_STATES and ws.failure is None:
                ws.failure = _failure(ws, ws.state, "The run was cancelled.", redact=self.ctx.redact)
            prior.append(ws.record())
        if facts is None:
            # Cancelled while the metadata was read: nothing of it is known,
            # and nothing more is read for the evidence.
            columns: tuple = tuple(None for _ in query.targets)
            evidence = Resolution()
        else:
            columns = tuple(facts.targets[i].columns if stop.columns_known else None for i in range(len(query.targets)))
            evidence = _evidence(facts, finished=False, products=self.engine._metadata)
        execution = _Execution(self, plan=None, intents=intents, columns=columns, partitions=partitions, prior=prior,
                               segments={}, fragments={}, features={}, notices=[], resolution=evidence)
        result, _ = execution.assemble(self.started_at, self.engine.clock.now(), digest=None, cancelled_lookups=True)
        self._publish(RunState.CANCELLED, result)


def _nothing_published(execution: Optional["_Execution"]) -> None:
    """The last ``Progress`` of a run that ends with no result: no rows."""
    if execution is None:
        return
    try:
        execution.final_progress(None)
    except BaseException:  # noqa: BLE001 - the run ends regardless
        pass


def _close_quietly(result: Any) -> None:
    try:
        result.close()
    except BaseException:  # noqa: BLE001 - the run ends regardless
        pass


def _retry_not_assembled() -> CendatError:
    """The error of a retry whose result could not be assembled at all. Its
    cause is in the engine's log, never here."""
    return CendatError(_issue("engine.internal", "An internal error stopped this retry before its result could be put "
                              "together, so nothing was published. The result it retried is unchanged: retry it again, "
                              "or run its query again."))


def _query_contains_key() -> QueryError:
    """The error of a run whose query holds a key the engine held when its
    result was to be published. It never repeats the value."""
    return QueryError(
        _issue(
            "query.contains_key",
            "The query contains an API key the engine now holds (a key set while the run was under way), so its "
            "result was not published. Remove the key's value from every name, code and filter, and run the query again.",
        )
    )


def _names_a_limit(issue: Any) -> bool:
    """Whether a notice says a limit of its run stopped work: a retry works
    that out again for itself."""
    return issue.code == "plan.too_large" and (tuple(issue.path[:1]) == ("budgets",) or issue.value in (B.EXPANSION, B.PLANNED_SENDS))


def _coverage_of(result: Any, pid: str) -> Any:
    return next(pc for pc in result.coverage.partitions if pc.id == pid)
