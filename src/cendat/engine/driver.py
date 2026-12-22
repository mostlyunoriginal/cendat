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
from .resolve import _Context, _evidence, _intents, _listings_so_far, _Resolution
from .work import _Cancelled, _CancelledBeforePlan, _failure, _internal_error, _issue

if TYPE_CHECKING:
    from .core import CoreEngine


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
        self.started_at = engine.clock.now()
        self.ctx: Optional[_Context] = None

    def run(self) -> None:
        if self.activity is not None:
            self.activity.running()
        try:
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
            if self.activity is not None:
                self.activity.end()  # the thread's last act

    def _body(self) -> None:
        control = self.control
        try:
            control.begin(self.query.digest())
            facts = self.engine._facts(self.query)
            self.ctx = _Context(self.engine, control.run_id, facts, self.settings, self.credential, control.cancel_token, control,
                                observe=self.engine._send_observer(self.query))
            if self.parent is not None and self.needs is not None:
                self._run_retry(facts)
            else:
                self._run_fresh(facts)
        except _CancelledBeforePlan as stop:
            self._finish_cancelled_before_plan(stop)
        except CendatError as error:
            if control.state == RunState.EXECUTING or control.state.terminal:
                raise
            control.finish(RunState.FAILED, error=error)
        except Exception as exc:  # noqa: BLE001 - refused before any data request
            if control.state == RunState.EXECUTING or control.state.terminal:
                raise
            self.engine._log_internal(f"cendat: run {control.run_id} stopped by an internal error", exc)
            control.finish(RunState.FAILED, error=_internal_error(exc))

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
        if self.plan is None:
            control.advance(RunState.RESOLVING)
            control.phase("resolving")
            resolution = self.ctx.resolve()
            control.phase("planning")
            plan = self.ctx.initial_plan(resolution)
            # start(run.plan()) runs it again, as start(engine.plan(...)) would.
            self.engine._remember(plan, resolution)
        else:
            plan, resolution = self.plan, self.resolution
        control.planned(plan)
        self._admit(plan)
        execution = _Execution(
            self,
            plan=plan,
            intents=resolution.intents,
            columns=resolution.columns,
            partitions=list(plan.partitions),
            prior=[ws.record() for ws in resolution.lookups],
            segments={},
            fragments={},
            features={},
            notices=list(resolution.notices),
            resolution=resolution.evidence,
        )
        self._execute(execution)

    # -- retries -------------------------------------------------------------

    def _run_retry(self, facts: QueryFacts) -> None:
        control = self.control
        parent, lease = self.parent, self.lease
        query = self.query
        # A saved result is evidence, not authority. What is owed comes from
        # the query and the parent's resolution evidence, and the plan is
        # re-made from the query with the live catalog: the intents are the
        # query's, the columns the catalog's, and the parent's claims are
        # reused only where they match exactly. A parent whose ledger is not
        # that computation, or whose claims the live catalog no longer
        # matches, is not narrowed into a different retrieval: the retry
        # ends ``retry.incompatible``, nothing sent.
        problems = L.ledger_problems(parent)
        intents = self._retry_intents(parent)
        n = len(query.targets)
        columns = tuple(facts.targets[i].columns for i in range(n))
        if not problems:
            unaccepted = L.unaccepted_claims(parent.coverage, query, tuple(lease.columns(i) for i in range(n)), columns)
            problems = tuple(f"partition {pid}: {why}" for pid, why in sorted(unaccepted.items()))
        if problems:
            raise RunStateError(_issue("retry.incompatible", "This result cannot be retried: what its query owes, or the "
                                       f"catalog, is not what made it ({clipped(problems[0][:200])}). It can still be read; "
                                       "run its query again instead."))
        needs = L.retry_needs(parent.coverage, self.which, key_replaced=self.key_replaced)
        carried = L.carry_settled(parent.coverage)
        segments = {pid: list(lease.segments_of(pid)) for pid in needs.carried}
        # Chunks kept from the parent are for inspection only: never joined
        # again. A leaf whose join did not stand is fetched again whole.
        fragments: dict = {}
        features: dict = {}
        for i in range(n):
            held = lease.features(i)
            if held is not None and intents[i].geometry:
                features[i] = held
        # The retry carries all the parent's rows and boundaries. Charge
        # them before even a lookup can be sent. Fragments stay behind.
        self._charge_carried(held_bytes(segments, features))
        # The parent's notices that still apply are kept; those a retry works
        # out again (what it leaves, and columns read as text) are not.
        notices = []
        for n in parent.notices:
            if n.code not in ("retry.not_retryable", "type.fallback_text") and not _names_a_limit(n) and n not in notices:
                notices.append(n)
        for pid, reason in needs.left:
            if reason == "invalid_key":
                text = f"Partition {pid} is left as it is: the API refused the key ('invalid_key'), and it has not been replaced."
            else:
                text = f"Partition {pid} is left as it is: trying again cannot change '{shown_text(reason)}'."
            notices.append(_issue("retry.not_retryable", text))
        prior = list(carried.work)
        next_work = carried.next_work
        by_id = {p.id: p for p in carried.partitions}
        self.needs = needs
        data = list(needs.data)
        partitions = list(carried.partitions)

        def stopped() -> _CancelledBeforePlan:
            # Nothing is lost: the parent's ledger, history, rows and plan
            # provenance, with the lookups sent so far.
            stop = _CancelledBeforePlan(True, [])
            stop.retry_state = (carried, prior, segments, fragments, features, notices, intents, columns, partitions)  # type: ignore[attr-defined]
            return stop

        # Everything that reads the catalog or the result's columns in bulk
        # happens here, on the run's own thread: retry() has returned.
        control.advance(RunState.RESOLVING)
        control.phase("resolving")
        try:
            self.ctx.checkpoint()
            self.engine._check_retry_scope(parent, needs, lease, cancel=control.cancel_token)
        except (_Cancelled, OperationCancelled):
            raise stopped() from None
        # The columns it plans with are checked like a metadata reply: a key
        # the engine now holds is never carried into the new result.
        self.ctx.check_metadata(columns)

        def within_budget() -> None:
            # The same budget as a first run's: the ledger the run plans over,
            # partitions made by refinement included.
            refused = self.ctx.account.fits({"partitions": len(partitions)})
            if refused is not None:
                raise B.plan_refusal(refused, what="The retry")

        within_budget()
        relist = [pid for pid in data if pid in set(needs.relookup) or not self._requestable(facts, by_id[pid])]
        if relist:
            queue = list(relist)
            while queue:
                pid = queue.pop(0)
                p = by_id[pid]
                position = _first_wildcard(p, facts.query.targets[p.target].level.requires)
                if position is None:
                    data.remove(pid)
                    notices.append(_issue("retry.not_retryable", f"Partition {pid} cannot be listed again by this engine."))
                    continue
                k, level = position
                if facts.targets[p.target].cannot_list(level, tuple(p.path[:k])):
                    data.remove(pid)
                    notices.append(_issue("retry.not_retryable", f"Partition {pid} is left as it is: its parent level cannot be listed."))
                    continue
                ws = self.ctx.lookup_at(next_work, p.target, tuple(p.path[:k]), level, (pid,))
                next_work += 1
                record = ws.record()
                prior.append(record)
                if ws.state == "cancelled":
                    raise stopped()
                at = data.index(pid)
                kids = L.split_refined(p, record) if ws.state in ("answered", "empty") else ()
                if not kids:
                    # Failed, or the listing left nothing of the branch (it is
                    # then empty on the listing's authority).
                    del data[at]
                    continue
                partitions.extend(kids)
                within_budget()
                by_id.update((kid.id, kid) for kid in kids)
                data[at:at + 1] = [kid.id for kid in kids]
                queue.extend(kid.id for kid in kids if not self._requestable(facts, kid))
        control.phase("planning")
        owed = {i.target for i in intents if i.geometry}
        wanted = set(needs.geometry) | {pid for pid in data if by_id[pid].target in owed}
        geometry = [p.id for p in L.leaves(partitions) if p.id in wanted]
        # Boundaries still owed to rows already held are asked for only for
        # those rows, where the request can name their codes.
        narrowed = {}
        for pid in needs.geometry:
            codes = self._missing_boundaries(facts, by_id[pid], lease, features)
            if codes is not None:
                narrowed[pid] = codes
        names = tuple(tuple(c.name for c in cols) for cols in columns)
        plan = P.make_plan(
            query=self.query,
            intents=intents,
            columns=names,
            partitions=tuple(partitions),
            inputs=self.ctx.planning_inputs(names, self.settings.plan),
            catalog_generation=self.engine.catalog.generation,
            first_work=next_work,
            data=data,
            geometry=geometry,
            lookups_sent=sum(1 for _ in needs.relookup),
            resolve_sends=self.ctx.account.used("attempts"),
            geometry_codes=narrowed,
        )
        plan = self.ctx._redacted_plan(plan)
        control.planned(plan)
        self._admit(plan)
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
            resolution=parent.resolution,
        )
        self._execute(execution)

    def _charge_carried(self, carried: int) -> None:
        """Charge rows, boundaries and retained bytes together, or tell the
        caller every limit to raise and the smallest value that fits."""
        sets = self.parent.sets
        rows = sum(s.n_rows for s in sets)
        features = {
            ("features", i): s.geometry.n_features
            for i, s in enumerate(sets)
            if s.geometry is not None
        }
        account = self.ctx.account
        amounts = {"rows": rows, **features, "retained_bytes": carried}
        if account.charge(amounts) is None:
            return
        # The account starts empty. One feature limit applies separately
        # to each set, so the largest count is the minimum that fits all.
        issues = []
        largest = max(features.values(), default=0)
        for name, needed, unit in (
            ("rows", rows, "rows across all sets"),
            ("features", largest, "boundary features in one set"),
            ("retained_bytes", carried, "bytes of rows and boundaries"),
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
        """The codes, at the target level, of the partition's held rows that
        lack a boundary: the smallest boundary request that covers them. None
        when no such request can be made (a parent left a wildcard, a level
        a filter cannot name, a row without an identifier) or nothing is
        missing; the whole partition is then asked for."""
        target = facts.query.targets[p.target]
        if len(p.path) != len(target.level.requires) or any(c is ALL for _, c in p.path):
            return None
        if not is_name(target.level.name.upper()):
            return None
        columns = lease.columns(p.target) or ()
        gcol = next((c.index for c in columns if c.role == "geoid"), None)
        lcol = next((c.index for c in columns if c.role == "geography" and c.name == target.level.name), None)
        if gcol is None or lcol is None:
            return None
        held = features.get(p.target) or {}
        codes = set()
        for piece in lease.segments_of(p.id):
            ids = piece.cells(gcol)
            own = piece.cells(lcol)
            for geoid, code in zip(ids, own):
                if geoid is None or code is None:
                    return None
                if geoid not in held:
                    codes.add(code)
        return tuple(sorted(codes)) or None

    @staticmethod
    def _requestable(facts: QueryFacts, p: Partition) -> bool:
        """Whether the API answers the partition's pattern as it is: its
        shape is a prefix, and every wildcard parent is one the level lets
        stay a wildcard (with every code at the target)."""
        if not p.requestable:
            return False
        wild = frozenset(facts.targets[p.target].level.wildcard)
        names = facts.query.targets[p.target].level.requires
        values = dict(p.path)
        loose = [n for n in names if values.get(n, ALL) is ALL]
        return not loose or (p.codes is ALL and all(n in wild for n in loose))

    def _admit(self, plan: Plan) -> None:
        """Charge the plan to the run's account before any of it is sent
        (:func:`cendat.engine.budget.admit_plan`): a plan the run's limits
        cannot afford is refused with ``PlanLimitError`` naming the limit,
        and the run ends ``FAILED``. From here each send also counts against
        the plan's ceiling on sends."""
        B.admit_plan(self.ctx.account, plan, self.settings.retries)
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
        result, state = self._assemble(execution)
        self._publish(state, result, execution)

    def _assemble(self, execution: "_Execution") -> tuple:
        """The result and its state: assembled normally; else again with
        every measure read as text, then from before the last step. Only
        if all fail are the targets left unresolved with ``exception``."""
        now = self.engine.clock.now
        try:
            return execution.assemble(self.started_at, now())
        except BaseException as exc:  # noqa: BLE001
            self.engine._log_internal(f"cendat: run {self.control.run_id} could not assemble its result; "
                                      "assembling it again with every measure as text", exc)
        try:
            return execution.assemble(self.started_at, now(), safe=True)
        except BaseException as exc:  # noqa: BLE001
            self.engine._log_internal(f"cendat: run {self.control.run_id} could not assemble its result as text", exc)
        if execution.previous is not None:
            try:
                execution.previous.restore(execution)
                return execution.assemble(self.started_at, now(), safe=True)
            except BaseException as exc:  # noqa: BLE001
                self.engine._log_internal(f"cendat: run {self.control.run_id} could not restore earlier work", exc)
        return execution.placeholder(self.started_at, now()), RunState.INCOMPLETE

    def _finish_cancelled_before_plan(self, stop: _CancelledBeforePlan) -> None:
        """A result for a run cancelled before its plan was fixed: a set per
        target (columns unknown until metadata was read), no rows, and every
        intent unresolved with ``cancelled``."""
        control = self.control
        facts = self.ctx.facts
        query = self.query
        retry_state = getattr(stop, "retry_state", None)
        if retry_state is not None:
            carried, prior, segments, fragments, features, notices, intents, columns, partitions = retry_state
            partitions = list(partitions)
            plan_free = _Execution(self, plan=None, intents=intents, columns=columns, partitions=partitions,
                                   prior=prior, segments=segments, fragments=fragments, features=features,
                                   notices=notices, holders=self.lease.holders, provenance=_Provenance.of_result(self.parent),
                                   resolution=self.parent.resolution)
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
        prior = []
        for ws in stop.lookups:
            own = tuple(p.id for p in partitions if p.target == ws.target) or (partitions[0].id,)
            ws.work = replace(ws.work, partitions=own)
            if ws.state is None:
                ws.state = "cancelled"
            if ws.state in UNRESOLVED_WORK_STATES and ws.failure is None:
                ws.failure = _failure(ws, ws.state, "The run was cancelled.", redact=self.ctx.redact)
            prior.append(ws.record())
        columns = tuple(facts.targets[i].columns if stop.columns_known else None for i in range(len(query.targets)))
        execution = _Execution(self, plan=None, intents=intents, columns=columns, partitions=partitions, prior=prior,
                               segments={}, fragments={}, features={}, notices=[],
                               resolution=_evidence(facts, _listings_so_far(stop.lookups), finished=False,
                                                   products=self.engine._metadata.products))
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


def _first_wildcard(p: Partition, names: Sequence[str]) -> Optional[tuple]:
    """``(position, level name)`` of the partition's first parent position
    that is a wildcard (written or left out), or ``None``."""
    values = dict(p.path)
    for k, name in enumerate(names):
        if values.get(name, ALL) is ALL:
            if tuple(n for n, _ in p.path[:k]) != tuple(names[:k]):
                return None
            return k, name
    return None


def _coverage_of(result: Any, pid: str) -> Any:
    return next(pc for pc in result.coverage.partitions if pc.id == pid)
