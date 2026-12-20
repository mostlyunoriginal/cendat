"""The reference engine: simple, sequential and correct.

It implements :class:`cendat.engine.Engine` over a
:class:`~cendat.testing.Scenario` instead of the network, and drives the real
run handle, event dispatcher, ledger operations and result storage. Each run
has one thread of its own that resolves (lookups are a cancellable phase),
plans, then executes the work in plan order, one request at a time, with
one retry budget per work item; boundaries are fetched and reconciled
after the data. Waits go through the injected clock (a
:class:`~cendat.engine.clock.VirtualClock` by default, so retries never sleep) and
a stall waits on a :class:`~cendat.testing.Gate`, never on a timer.

Resolution merges each target's clauses with the shared scope merge
(:func:`cendat.contracts.merge_scope`), its lookups answered from the
scenario. Before a result is published its stored rows are checked against
its ledger (:func:`cendat.engine.ledger.rows_problems`).

What it covers: missing codes in a batch (the partition is split; each
missing code is confirmed on its own), an asserted code or pattern missing
from a wildcard reply (carved out), subdividing an over-long batch, codes
batched one leaf per request under the URL budget, column chunks and their
join (including a join that fails), boundaries with some rows unmatched,
budgets (``limit_exceeded``), an invalid key, an internal error mid-run,
cancellation at every checkpoint, and retry of an incomplete result into a
new result that shares the rows its parent had settled.

Every request it would have sent is logged in :attr:`ReferenceEngine.sent`.

**The wire.** Each attempt takes a place under the engine's shared limit
(``EngineSettings.max_in_flight``) and is counted on the engine's
:class:`Wire` until it returns. A send held by a stall whose run is
cancelled does not return at once: the run ends, but the send keeps its
place, and stays on the wire, until its gate is released (its reply comes,
and is discarded) or its run's ``RunSettings.deadline`` passes on the
engine's clock, so the shared limit is never exceeded.

**Replies** go through the checks every engine makes
(:mod:`cendat.engine.checks`): data and confirmation tables (a header with
no rows included, before it settles as empty), lookups (a wrong column, a
null or a repeated code fails the lookup) and boundaries (a null or
conflicting geometry gives its row none).

**Plans and provenance.** A result records the policy, capability-map
version and catalog generation of the plan it ran, as the plan has them, so
a plan started later keeps its provenance. ``start()`` runs a plan made by
this engine's ``plan()`` or by one of its runs of a query (``run.plan()``),
the last :data:`PLANS_KEPT` of them, until ``close()``.

**Retry.** A retry keeps its parent's planner policy unless
``settings.plan`` is given explicitly; the other run settings are the
caller's. It acts on the result's retry answer
(:func:`cendat.contracts.retry_eligibility`): what cannot be helped, or
needs a new key that was not given, is left and reported in ``notices``.
``retry()`` returns at once, deciding in the caller's thread only what
needs nothing but the result (a lease, the engine open, the policy and
capability versions). On the run's own thread, while it resolves, every
partition it would request must lie inside a clause of the query and every
column be one the query asks for (the catalog gives a group's members);
otherwise the run ends ``FAILED`` with ``retry.incompatible``, nothing
sent. A refused key in the parent's latest run stops the whole retry until
the key is replaced. Boundaries still owed to rows
already held are asked for only for those rows' codes when every parent
of the partition is explicit (else for the whole partition). Budgets apply
as to a first run. A cancel keeps the chunks that arrived as fragments, and a
cancel while listing again keeps the parent's ledger, history and
provenance.

**Lifecycle.** One engine lock orders launches, previews and ``close()``. A
run is registered and its threads (run and event delivery) are started while
the lock is held, so ``close()`` sees either no trace of a launch or a launch
whose threads have started; a launch that finds the engine closed starts
nothing. A preview (:meth:`ReferenceEngine.plan`) registers itself the same
way, with a cancel token of its own that ``close()`` cancels; a plan
finished after ``close()`` is refused. ``close()`` fixes its deadline first,
sets every cancel flag at once, runs their callbacks on a helper thread so a
blocking callback cannot consume the timeout, then waits for every run
thread, preview and delivery thread except the calling one.

**Run threads.** A run thread always reaches exactly one terminal state.
Before execution, any error ends the run ``FAILED``. Once execution has
begun, an error interrupting the work marks the work in hand as failed with
kind ``exception`` and the rest ``not_attempted``, and the result is built
from what arrived; a result that cannot be assembled is assembled again with
every measure read as text, and, failing that, as an empty result whose
targets are unresolved with ``exception``. Whatever still fails ends the run
through :meth:`cendat.engine.run.RunControl.abort`.

**The key.** Each run holds its credential in the engine's
:class:`~cendat.engine.credential.Redactor` until its thread ends; every text
the engine logs, or stores in a failure or a notice, is redacted against the
credentials in use. A reply that contains the run's key is refused as the
production transport refuses it: the work fails with ``credential_echo``,
is not retried, and nothing of the reply is kept. Whether a retry's key was
replaced is decided by comparing keyed fingerprints, so the engine keeps no
old credential once the runs that used it have ended, nor after ``close()``.
"""

from __future__ import annotations

import dataclasses
import hmac
import logging
import secrets
import threading
import traceback
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
from typing import Any, Optional, Sequence

from cendat.contracts import (
    ALL,
    Attempt,
    AttemptFinished,
    CendatError,
    Column,
    CredentialError,
    FAILURE_KINDS,
    EngineSettings,
    FailureRecord,
    Issue,
    MetadataUnavailableError,
    Notice,
    OperationCancelled,
    Group,
    Partition,
    Plan,
    PlanLimitError,
    PlanPolicy,
    Progress,
    QueryError,
    RetryScheduled,
    RetrySelector,
    RunSettings,
    RunState,
    RunStateError,
    SelectionError,
    Work,
    WorkAdded,
    WorkFinished,
    WorkRecord,
    failure_code,
    new_run_id,
    partition_id,
    query_columns,
    retry_scope_problems,
    work_id,
)
from cendat.contracts.coverage import UNRESOLVED_WORK_STATES
from cendat.contracts import is_name
from cendat.contracts.patterns import PatternIndex, is_prefix_pattern
from cendat.contracts.ledger_rules import outermost, run_order
from cendat.contracts.scope_merge import merge_scope
from cendat.engine import checks as C
from cendat.engine import ledger as L
from cendat.engine.base import Engine, check_settings, check_what
from cendat.engine.clock import Clock, VirtualClock
from cendat.engine.credential import CancelToken, Credential, Redactor
from cendat.engine.dispatch import EventDispatcher
from cendat.engine.run import Run, RunControl
from cendat.engine.store import (
    Leasable,
    ResultLease,
    Segment,
    StoredFragment,
    StoredResult,
    StoredSet,
    effective_columns,
    lease_result,
)

from . import planner as P
from .catalog import ScenarioCatalog
from .scenario import (
    Auto,
    Case,
    Drop,
    Empty,
    Fatal,
    Features,
    InternalError,
    LookupBranch,
    MissingFeatures,
    Region,
    Retryable,
    Rows,
    Scenario,
    Stall,
    TooLong,
    Unlistable,
)

logger = logging.getLogger("cendat.testing")

MAX_SUBDIVIDE_DEPTH = 3
MAX_RETRY_WAIT = 120.0
#: How many finished runs' key fingerprints are remembered for retries.
FINGERPRINTS_KEPT = 1024
#: How many plans (from plan() and from runs of a query) start() can run.
PLANS_KEPT = 64
API_ORIGIN = "https://api.census.gov"
TIGER_URL = "https://tigerweb.geo.census.gov/arcgis/rest/services"


class _Cancelled(Exception):
    """The run's cancel token was seen at a checkpoint."""


class _CancelledBeforePlan(Exception):
    def __init__(self, columns_known: bool, lookups: list) -> None:
        super().__init__("cancelled before the plan was fixed")
        self.columns_known = columns_known
        self.lookups = lookups


class _Internal(Exception):
    """An error inside the engine while handling a reply."""


@dataclass(frozen=True)
class SentRequest:
    """One send the reference engine made (an attempt of a work item)."""

    run_id: str
    work_id: str
    kind: str
    target: int
    path: tuple
    codes: Any
    get: tuple
    partitions: tuple


class Wire:
    """The sends of one or more engines that are on the wire: sent and not
    yet returned. A send held by a :class:`~cendat.testing.Stall` whose run
    is cancelled stays on the wire, and keeps its place under its engine's
    shared limit (``EngineSettings.max_in_flight``), until its gate is
    released (the reply comes) or its deadline passes on its engine's
    clock; :meth:`reap` gives back the places of those that have. Engines
    that share a ``Wire`` are counted together."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 0
        self._peak = 0
        self._lingering: list = []  # (gate, clock, deadline, release)

    def enter(self) -> None:
        with self._lock:
            self._now += 1
            self._peak = max(self._peak, self._now)

    def exit(self) -> None:
        with self._lock:
            self._now -= 1

    def linger(self, gate: Any, clock: Clock, deadline: float, release: Any) -> None:
        """Keep a cancelled send on the wire until ``gate`` is released or
        ``clock`` reaches ``deadline``; then call ``release`` (which gives
        back its place under the limit)."""
        with self._lock:
            self._lingering.append((gate, clock, deadline, release))

    def reap(self) -> None:
        """End the lingering sends whose reply came or whose deadline
        passed."""
        with self._lock:
            done = [x for x in self._lingering if x[0].released or x[1].monotonic() >= x[2]]
            self._lingering = [x for x in self._lingering if x not in done]
            self._now -= len(done)
        for _, _, _, release in done:
            release()

    def in_flight(self) -> int:
        self.reap()
        with self._lock:
            return self._now

    def peak(self, *, reset: bool = False) -> int:
        with self._lock:
            peak = self._peak
            if reset:
                self._peak = self._now
            return peak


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


class _Resolution:
    def __init__(self, case: Case, intents: tuple, columns: tuple, partitions: tuple, lookups: tuple,
                 notices: tuple, next_work: int) -> None:
        self.case = case
        self.intents = intents
        self.columns = columns
        self.partitions = partitions
        self.lookups = lookups
        self.notices = notices
        self.next_work = next_work


class _WorkState:
    """A work item while its run goes on."""

    __slots__ = ("work", "state", "attempts", "rows", "children", "failure", "target", "found", "run")

    def __init__(self, work: Work, target: int, run: Optional[str] = None) -> None:
        self.work = work
        self.target = target
        self.run = run
        self.state: Optional[str] = None
        self.attempts: list = []
        self.rows: Optional[int] = None
        self.children: list = []
        self.failure: Optional[FailureRecord] = None
        self.found: tuple = ()

    @property
    def finished(self) -> bool:
        return self.state is not None

    def record(self) -> WorkRecord:
        return WorkRecord(
            work=self.work,
            state=self.state or "not_attempted",
            attempts=tuple(self.attempts),
            rows=self.rows,
            children=tuple(self.children),
            failure=self.failure,
            found=self.found if self.state == "answered" and self.work.kind == "lookup" else (),
            run=self.run,
        )


class _Emitter:
    """Events of a planning call, which is not a run."""

    def __init__(self, run_id: str, dispatcher: EventDispatcher, clock: Clock) -> None:
        self.run_id = run_id
        self.dispatcher = dispatcher
        self.clock = clock
        self.started = clock.monotonic()

    def elapsed(self) -> float:
        return max(0.0, self.clock.monotonic() - self.started)

    def emit(self, cls: type, **fields: Any) -> None:
        self.dispatcher.emit(cls(run_id=self.run_id, seq=1, at=self.elapsed(), **fields))


def _issue(code: str, message: str, **kw: Any) -> Issue:
    return Issue(code=code, message=message, **kw)


def _params(request: Any) -> tuple:
    if request is None or request.endpoint != "data":
        return ()
    out = [("get", ",".join(request.get) if request.get else f"group({request.group})")]
    name, codes = request.for_
    out.append(("for", f"{name}:{'*' if codes is ALL else ','.join(codes)}"))
    if request.in_:
        out.append(("in", " ".join(f"{n}:{'*' if c is ALL else ','.join(c)}" for n, c in request.in_)))
    return tuple(out)


def _stage(kind: str) -> str:
    if kind == "lookup":
        return "discovery"
    if kind.startswith("geometry"):
        return "geometry"
    return "data"


# --------------------------------------------------------------------------
# The engine
# --------------------------------------------------------------------------


class ReferenceEngine(Engine):
    """An engine that answers from a :class:`~cendat.testing.Scenario`.

    ``clock`` defaults to a :class:`~cendat.engine.clock.VirtualClock`;
    ``dispatcher_options`` are passed to every run's
    :class:`~cendat.engine.dispatch.EventDispatcher` (capacity, pacing);
    ``wire`` counts the sends on the wire (:class:`Wire`), shared with other
    engines when given.
    """

    def __init__(self, scenario: Scenario, credential: Optional[Credential] = None, *,
                 settings: EngineSettings = EngineSettings(), clock: Optional[Clock] = None,
                 dispatcher_options: Optional[dict] = None, wire: Optional[Wire] = None) -> None:
        if credential is not None and not isinstance(credential, Credential):
            raise TypeError("credential is a Credential or None")
        if not isinstance(settings, EngineSettings):
            raise TypeError("settings is an EngineSettings")
        self._scenario = scenario
        self._credential = credential
        self._settings = settings
        self._clock = clock or VirtualClock()
        self._catalog = ScenarioCatalog(scenario)
        self._lock = threading.Lock()
        self._closed = False
        self._runs: dict = {}
        self._previews: dict = {}  # planning calls in progress, by run id
        self._threads: list = []  # every thread started, until it has ended
        self._plans: list = []
        self._redactor = Redactor()
        self._release_current = self._redactor.hold(credential)
        self._salt = secrets.token_bytes(32)
        self._fingerprints: OrderedDict = OrderedDict()  # run id -> key fingerprint (or None)
        self._in_flight = threading.BoundedSemaphore(settings.max_in_flight)
        #: The sends on the wire (see :class:`Wire`); shared with other
        #: engines when given.
        self.wire = wire if wire is not None else Wire()
        self._dispatcher_options = dict(dispatcher_options or {})
        self.sent: list = []

    # -- interface -----------------------------------------------------------

    @property
    def catalog(self) -> ScenarioCatalog:
        return self._catalog

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def scenario(self) -> Scenario:
        return self._scenario

    def set_credential(self, credential: Optional[Credential]) -> None:
        if credential is not None and not isinstance(credential, Credential):
            raise TypeError("credential is a Credential or None")
        with self._lock:
            if self._closed:
                raise _closed_engine()
            self._release_current()
            self._credential = credential
            self._release_current = self._redactor.hold(credential)

    @property
    def redactor(self) -> Redactor:
        """The credentials in use, for redacting text."""
        return self._redactor

    def _check_open(self) -> None:
        if self._closed:
            raise _closed_engine()

    def _fingerprint(self, credential: Optional[Credential]) -> Optional[bytes]:
        return None if credential is None else credential.fingerprint(self._salt)

    def _key_replaced(self, run_id: str, credential: Optional[Credential]) -> bool:
        """Whether ``credential`` differs from the key the run ``run_id``
        used, by value; a run this engine does not remember counts as
        replaced."""
        with self._lock:
            if run_id not in self._fingerprints:
                return True
            earlier = self._fingerprints[run_id]
        now = self._fingerprint(credential)
        if earlier is None or now is None:
            return earlier is not now
        return not hmac.compare_digest(earlier, now)

    def _log_internal(self, message: str, exc: BaseException) -> None:
        """Log an internal error with its traceback, redacted."""
        try:
            text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        except BaseException:  # noqa: BLE001
            text = type(exc).__name__
        try:
            logger.error("%s\n%s", self._redactor.redact(message), self._redactor.redact(text))
        except BaseException:  # noqa: BLE001 - logging never breaks a run
            pass

    def _snapshot_credential(self) -> Optional[Credential]:
        with self._lock:
            credential = self._credential
        if credential is None and self._scenario.requires_key:
            raise CredentialError(_issue("credential.missing", "Data requests need an API key and none is loaded.", field="key"))
        return credential

    def _case(self, query: Any) -> Case:
        case = self._scenario.case_for(query)
        if case is None:
            raise SelectionError(
                tuple(
                    _issue("selection.unknown_product", f"{t.product} is not available to this engine.", field="products", product=t.product)
                    for t in query.targets
                )
            )
        return case

    def plan(self, query: Any, *, settings: RunSettings = RunSettings(), cancel: Optional[CancelToken] = None,
             on_event: Any = None) -> Plan:
        self._check_open()
        if not hasattr(query, "targets") or isinstance(query, Plan):
            raise QueryError(_issue("query.bad_value", "plan() takes a Query.", field="targets"))
        check_settings(settings)
        credential = self._snapshot_credential()
        case = self._case(query)
        run_id = new_run_id()
        options = dict(self._dispatcher_options)
        options.setdefault("redact", self._redactor.redact)
        dispatcher = EventDispatcher(run_id, on_event, start=False, **options)
        emitter = _Emitter(run_id, dispatcher, self._clock)
        preview = _Preview(run_id, CancelToken(), dispatcher)
        unlink = cancel.on_cancel(preview.token.cancel) if cancel is not None else (lambda: None)
        release_credential = lambda: None  # noqa: E731
        with self._lock:
            if self._closed:
                unlink()
                raise _closed_engine()
            self._previews[run_id] = preview
            release_credential = self._redactor.hold(credential)
            # Delivery may outlive the call: what it logs stays redacted.
            dispatcher.when_stopped(self._redactor.hold(credential))
            dispatcher.start()
            if dispatcher.thread is not None:
                self._threads.append(dispatcher.thread)
        try:
            from cendat.contracts import PhaseChanged, PlanReady, RunStarted

            emitter.emit(RunStarted, query_digest=query.digest())
            emitter.emit(PhaseChanged, phase="resolving")
            ctx = _Context(self, run_id, case, settings, credential, preview.token, emitter)
            try:
                resolution = ctx.resolve()
            except _CancelledBeforePlan:
                if self._closed:  # cancelled by close()
                    raise _closed_engine() from None
                raise OperationCancelled(_issue("operation.cancelled", "Planning was cancelled.")) from None
            emitter.emit(PhaseChanged, phase="planning")
            plan = ctx.initial_plan(resolution)
            with self._lock:
                if self._closed:  # a plan finished after close() is never returned
                    raise _closed_engine()
            self._remember(plan, resolution)
            emitter.emit(
                PlanReady,
                intents=len(plan.intents),
                work=len(plan.work),
                requests_exact=plan.estimates.requests_exact,
                requests_estimated=plan.estimates.requests_estimated,
                warnings=plan.warnings,
            )
        finally:
            unlink()
            release_credential()
            dispatcher.close()
            dispatcher.join(5.0)
            with self._lock:
                self._previews.pop(run_id, None)
            preview.done.set()
        return plan

    def start(self, what: Any, *, settings: RunSettings = RunSettings(), on_event: Any = None) -> Run:
        self._check_open()
        check_what(what)
        check_settings(settings)
        resolution = None
        plan = None
        if isinstance(what, Plan):
            with self._lock:
                found = [r for p, r in self._plans if p is what]
            if not found:
                raise QueryError(
                    _issue(
                        "query.bad_value",
                        f"This engine cannot start this plan: it starts the plans its plan() and its runs of a query made, "
                        f"the last {PLANS_KEPT} of them, until it is closed; not a retry's plan, a plan read from JSON or "
                        "another engine's. Start the plan's query instead: engine.start(plan.query).",
                        field="targets",
                    )
                )
            plan, resolution = what, found[0]
            query = what.query
        else:
            query = what
        credential = self._snapshot_credential()
        return self._launch(query, settings, on_event, credential, plan=plan, resolution=resolution)

    def retry(self, result: Any, *, which: RetrySelector = RetrySelector(), settings: Optional[RunSettings] = None,
              on_event: Any = None) -> Run:
        self._check_open()
        if not isinstance(which, RetrySelector):
            raise QueryError(_issue("settings.out_of_range", "which is a RetrySelector.", field="settings"))
        settings = check_settings(settings if settings is not None else RunSettings())
        # A nominal check, not the Result protocol: what a runtime protocol
        # check accepts differs between Python versions. Only a result that
        # can lease its rows to the engine can be retried.
        if not isinstance(result, Leasable):
            raise QueryError(_issue("query.bad_value", "retry() takes a result a run returned or load_result() read.",
                                    field="targets"))
        # Request shaping is the parent's unless the caller gives a policy;
        # run settings (workers, retries, timeouts, budgets) are the caller's.
        version = result.policy_version
        capability = result.capability_version
        inherited = getattr(result, "policy", None)
        if not isinstance(inherited, PlanPolicy):
            inherited = PlanPolicy(version=version) if isinstance(version, int) and version >= 1 else PlanPolicy()
        policy = settings.plan if settings.plan_given else inherited
        if version != policy.version or capability != self._scenario.capability_version:
            raise RunStateError(
                _issue(
                    "retry.incompatible",
                    f"This result was made by planner policy {version} and capability map {capability}; "
                    f"this retry would plan by {policy.version} and {self._scenario.capability_version}. Run its query again instead.",
                )
            )
        settings = dataclasses.replace(settings, plan=policy)
        credential = self._snapshot_credential()
        key_replaced = self._key_replaced(result.run_id, credential)
        # The lease keeps the parent's rows valid from here until the retry
        # ends, whatever the caller does with the parent meanwhile.
        lease = lease_result(result)
        try:
            needs = None
            if result.plan_digest is not None:
                needs = L.retry_needs(result.coverage, which, key_replaced=key_replaced)
            return self._launch(result.query, settings, on_event, credential, parent=result, needs=needs, lease=lease)
        except BaseException:
            lease.release()
            raise

    def _remember(self, plan: Plan, resolution: Any) -> None:
        """Remember a plan this engine made, so that start() can run it."""
        with self._lock:
            if self._closed:
                return
            self._plans.append((plan, resolution))
            del self._plans[:-PLANS_KEPT]

    def _check_retry_scope(self, result: Any, needs: Any, lease: ResultLease, cancel: Optional[CancelToken] = None) -> None:
        """Refuse a retry that would request something the result's own
        query does not ask for: a partition outside every clause that
        applies to its target, or columns other than the query's. Neither the
        ledger nor the stored columns are trusted to say so. Called on the
        run's own thread while it resolves (it reads the catalog); a cancel
        while the catalog answers raises ``OperationCancelled``."""
        query = result.query
        by_id = {pc.id: pc.partition for pc in result.coverage.partitions}
        wanted = [by_id[pid] for pid in tuple(needs.data) + tuple(needs.geometry)]
        targets = sorted({by_id[pid].target for pid in needs.data})
        columns, allowed = {}, {}
        for t in targets:
            if not 0 <= t < len(query.targets):
                continue
            stored = lease.columns(t)
            columns[t] = [c.name for c in stored] if stored is not None else [c.name for c in self._scenario.case_for(query).columns[t]]
            target = query.targets[t]
            try:
                members = None
                if isinstance(target.measures, Group):
                    members = self._catalog.group_schema(target.product, target.measures.name, cancel=cancel).names
                attributes = ()
                if query.options.attributes and not isinstance(target.measures, Group):
                    records = {r.name: r for r in self._catalog.variables(target.product, cancel=cancel)}
                    attributes = [a for n in target.measures.names if n in records for a in records[n].attributes]
                allowed[t] = query_columns(query, t, members=members, attributes=attributes)
            except OperationCancelled:
                raise
            except CendatError:
                pass
        problems = retry_scope_problems(query, wanted, columns, allowed=allowed)
        if problems:
            raise RunStateError(
                _issue(
                    "retry.incompatible",
                    "This result cannot be retried: its ledger or its columns ask for what its query does not "
                    f"({problems[0]}). It can still be read; run its query again instead.",
                )
            )

    def _launch(self, query: Any, settings: RunSettings, on_event: Any, credential: Optional[Credential], *,
                plan: Optional[Plan] = None, resolution: Optional[_Resolution] = None, parent: Any = None,
                needs: Any = None, lease: Optional[ResultLease] = None) -> Run:
        control = RunControl(
            new_run_id(),
            query,
            clock=self._clock,
            on_event=on_event,
            retry=self.retry,
            parent_run_id=None if parent is None else parent.run_id,
            dispatcher_options=self._dispatcher_options,
            redact=self._redactor.redact,
            start_events=False,
        )
        driver = _Driver(self, control, query, settings, credential, plan=plan, resolution=resolution, parent=parent,
                         needs=needs, lease=lease)
        thread = threading.Thread(target=driver.run, name=f"cendat-run-{control.run_id}", daemon=True)
        # Registration and the start of both threads are one step under the
        # engine lock: close() never sees a registered thread that has not
        # started, and a launch that finds the engine closed starts nothing.
        with self._lock:
            if self._closed:
                control.dispatcher.close()
                raise _closed_engine()
            for run_id in [k for k, (c, t) in self._runs.items() if c.state.terminal and not t.is_alive()]:
                del self._runs[run_id]
            self._threads = [t for t in self._threads if t.is_alive()]
            driver.release_credential = self._redactor.hold(credential)
            # Delivery may outlive the run thread: what it logs stays redacted.
            control.dispatcher.when_stopped(self._redactor.hold(credential))
            self._fingerprints[control.run_id] = self._fingerprint(credential)
            while len(self._fingerprints) > FINGERPRINTS_KEPT:
                self._fingerprints.popitem(last=False)
            self._runs[control.run_id] = (control, thread)
            try:
                control.start_events()
                thread.start()
            except BaseException:
                del self._runs[control.run_id]
                driver.release_credential()
                control.dispatcher.close()
                raise
            self._threads.append(thread)
            if control.dispatcher.thread is not None:
                self._threads.append(control.dispatcher.thread)
        return control.run

    def close(self, timeout: float = 5.0) -> tuple:
        """Cancel every run and preview, and wait up to ``timeout`` seconds
        (a deadline fixed before anything else) for every thread the engine
        started and every preview in progress. Returns the names of what it
        gave up on: threads still alive, and ``cendat-plan-<run id>`` for a
        preview still in progress. The calling thread is never waited for or
        reported, so a callback may close the engine. Safe to repeat; after
        it, ``start``, ``plan``, ``retry`` and ``set_credential`` raise
        ``RunStateError``."""
        clock = Clock()
        deadline = clock.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._closed = True
            runs = list(self._runs.values())
            previews = list(self._previews.values())
            threads = list(self._threads)
            self._release_current()
            self._release_current = lambda: None
            self._credential = None
            self._fingerprints.clear()
            self._plans.clear()
        # Every flag is set at once; the callbacks run on a helper thread, so
        # one that blocks cannot consume the timeout.
        pending = [control.cancel_token.cancel_deferred() for control, _ in runs]
        pending += [p.token.cancel_deferred() for p in previews]
        helper = threading.Thread(target=_run_all, args=(pending,), name="cendat-cancel-callbacks", daemon=True)
        helper.start()
        me = threading.current_thread()

        def remaining() -> float:
            return max(0.0, deadline - clock.monotonic())

        # Run threads first: a run that ends emits RunFinished, which ends
        # its delivery thread once the callback has had it.
        ordered = sorted(threads, key=lambda t: not t.name.startswith("cendat-run-"))
        for thread in ordered:
            if thread is not me and thread.name.startswith("cendat-run-"):
                thread.join(remaining())
        waited = [p for p in previews if p.dispatcher.thread is not me]
        for p in waited:
            p.done.wait(remaining())
        for thread in ordered + [helper]:
            if thread is not me:
                thread.join(remaining())
        left = tuple(t.name for t in ordered + [helper] if t is not me and t.is_alive())
        left += tuple(f"cendat-plan-{p.run_id}" for p in waited if not p.done.is_set())
        if left:
            logger.warning("cendat: the engine closed but gave up waiting for %d thread(s): %s", len(left), ", ".join(left))
        return left

    def runs(self) -> tuple:
        """The handles of the runs in progress, and of those that ended since
        the last run was started."""
        with self._lock:
            return tuple(c.run for c, _ in self._runs.values())

    def _log(self, entry: SentRequest) -> None:
        with self._lock:
            self.sent.append(entry)


class _Preview:
    """A planning call in progress: its cancel token (cancelled by close()),
    its event delivery, and whether it has returned."""

    __slots__ = ("run_id", "token", "dispatcher", "done")

    def __init__(self, run_id: str, token: CancelToken, dispatcher: EventDispatcher) -> None:
        self.run_id = run_id
        self.token = token
        self.dispatcher = dispatcher
        self.done = threading.Event()


def _closed_engine() -> RunStateError:
    return RunStateError(_issue("run.bad_state", "This engine has been closed."))


def _run_all(functions: list) -> None:
    for function in functions:
        try:
            function()
        except BaseException:  # noqa: BLE001 - one cancel callback never stops the others
            pass


# --------------------------------------------------------------------------
# Sending: one place for the retry budget
# --------------------------------------------------------------------------


class _Context:
    """What one run (or planning call) sends, and how it records attempts."""

    def __init__(self, engine: ReferenceEngine, run_id: str, case: Case, settings: RunSettings,
                 credential: Optional[Credential], cancel: CancelToken, emitter: Any) -> None:
        self.engine = engine
        self.run_id = run_id
        self.case = case
        self.settings = settings
        self.credential = credential
        self.cancel = cancel
        self.emitter = emitter
        self.clock = engine.clock
        #: Set at the first reply refusing the key: no keyed request is sent
        #: after it, by this run or its planning.
        self.key_refused = False

    def emit(self, cls: type, **fields: Any) -> None:
        self.emitter.emit(cls, **fields)

    def redact(self, text: Any) -> Any:
        """``text`` redacted against the credentials in use."""
        return self.engine._redactor.redact(text)

    def echoed(self, *texts: Any) -> bool:
        """Whether the run's key is in any of ``texts`` (strings, or
        sequences of rows of strings), in any form the transport looks for."""
        if self.credential is None:
            return False
        parts: list = []
        for t in texts:
            if isinstance(t, str):
                parts.append(t)
            elif t is not None:
                for item in t:
                    if isinstance(item, str):
                        parts.append(item)
                    elif item is not None:
                        parts.extend(c for c in item if isinstance(c, str))
        return self.credential.occurs_in("\x00".join(parts))

    def checkpoint(self) -> None:
        if self.cancel.cancelled:
            raise _Cancelled()

    def _acquire(self) -> None:
        sem = self.engine._in_flight
        wire = self.engine.wire
        while True:
            # A cancelled send whose reply came, or whose deadline passed,
            # gives its place back first.
            wire.reap()
            if sem.acquire(timeout=0.05):
                return
            self.checkpoint()

    def attempt(self, ws: Optional[_WorkState], outcome: str, *, status: Optional[int] = None, kind: Optional[str] = None,
                rows: Optional[int] = None, nbytes: Optional[int] = None, started: float = 0.0,
                wait: Optional[float] = None) -> None:
        if ws is None:
            return
        at = max(0.0, started - self.emitter_start())
        seconds = max(0.0, self.clock.monotonic() - started)
        ws.attempts.append(
            Attempt(n=len(ws.attempts) + 1, at=at, seconds=seconds, outcome=outcome, status=status, kind=kind,
                    rows=rows, bytes=nbytes, wait_before_next=wait)
        )
        self.emit(AttemptFinished, work_id=ws.work.id, attempt=len(ws.attempts), outcome=outcome, status=status,
                  rows=rows, bytes=nbytes, seconds=seconds)

    def emitter_start(self) -> float:
        return self.clock.monotonic() - self.emitter.elapsed()

    def send(self, ws: Optional[_WorkState], kind: str, target: int, path: tuple, codes: Any, chunk: Optional[int] = None,
             request: Any = None, check: Any = None) -> tuple:
        """Attempt a request until it gives an answer, fails for good or
        runs out of retries: ``("ok", outcome, started)``,
        ``("failed", outcome, started)`` or ``("toolong", outcome,
        started)``. Raises ``_Cancelled`` at a checkpoint, and ``_Internal``
        for an injected internal error.

        ``check`` (when given) is applied to an answer: it returns what the
        caller gets in place of the outcome, or a
        :class:`~cendat.engine.checks.ReplyProblem`. A retryable problem (a
        reply that is not a well-formed table) is sent again within the same
        budget, like a timeout; any other problem fails the work at once and
        is returned as the outcome."""
        budget = 1 + self.settings.retries
        n = 0
        while True:
            n += 1
            self.checkpoint()
            self._acquire()
            held = True  # the send's place under the shared limit
            try:
                self.checkpoint()
                wire = self.engine.wire
                wire.enter()
                on_wire = True
                try:
                    outcome = self.case.next_outcome(kind, target, path, codes, chunk, request=request)
                    started = self.clock.monotonic()
                    if ws is not None:
                        self.engine._log(
                            SentRequest(self.run_id, ws.work.id, ws.work.kind, target, path, codes,
                                        tuple(request.get) if request is not None else (), tuple(ws.work.partitions))
                        )
                    while isinstance(outcome, Stall):
                        if not outcome.gate.enter(self.cancel):
                            self.attempt(ws, "cancelled", started=started)
                            # The run stops now, but the send is on the wire:
                            # it keeps its place under the shared limit until
                            # its reply comes or its deadline passes, so the
                            # limit is never exceeded.
                            wire.linger(outcome.gate, self.clock, started + self.settings.deadline,
                                        self.engine._in_flight.release)
                            held = on_wire = False
                            raise _Cancelled()
                        outcome = outcome.then
                finally:
                    if on_wire:
                        wire.exit()
            finally:
                if held:
                    self.engine._in_flight.release()
            if isinstance(outcome, InternalError):
                raise _Internal(outcome.message)
            if isinstance(outcome, Retryable):
                last = n >= budget
                delay = None
                if not last:
                    delay = min(MAX_RETRY_WAIT, outcome.retry_after if outcome.retry_after is not None else float(2 ** (n - 1)))
                self.attempt(ws, "retryable", status=outcome.status, kind=outcome.kind, started=started, wait=delay)
                if last:
                    return "failed", outcome, started
                if ws is not None:
                    self.emit(RetryScheduled, work_id=ws.work.id, attempt=n, delay=delay, reason=outcome.kind)
                if self.clock.sleep(delay, self.cancel):
                    raise _Cancelled()
                continue
            if isinstance(outcome, Fatal):
                self.attempt(ws, "refused" if outcome.kind == "invalid_key" else "fatal", status=outcome.status,
                             kind=outcome.kind, started=started)
                return "failed", outcome, started
            if isinstance(outcome, TooLong):
                self.attempt(ws, "fatal", status=outcome.status, kind="http_error", started=started)
                return "toolong", outcome, started
            if check is None:
                return "ok", outcome, started
            value = check(outcome)
            if not isinstance(value, C.ReplyProblem):
                return "ok", value, started
            if not value.retryable:
                self.attempt(ws, "fatal", status=200, kind=value.kind, started=started)
                return "failed", value, started
            last = n >= budget
            delay = None if last else min(MAX_RETRY_WAIT, float(2 ** (n - 1)))
            self.attempt(ws, "retryable", status=200, kind=value.kind, started=started, wait=delay)
            if last:
                return "failed", value, started
            if ws is not None:
                self.emit(RetryScheduled, work_id=ws.work.id, attempt=n, delay=delay, reason=value.kind)
            if self.clock.sleep(delay, self.cancel):
                raise _Cancelled()

    # -- resolving -----------------------------------------------------------

    def resolve(self, *, first_work: int = 1) -> _Resolution:
        """Metadata, then each target's scope: merged from the query's
        clauses by :func:`cendat.contracts.merge_scope`, its lookups answered
        from the scenario; or, for a case that gives its branches already
        resolved, those branches in order."""
        case = self.case
        query = case.query
        try:
            status, outcome, _ = self.send(None, "metadata", 0, (), None)
        except _Cancelled:
            raise _CancelledBeforePlan(False, []) from None
        if status != "ok":
            raise MetadataUnavailableError(
                _issue("metadata.unavailable", "Metadata could not be read.", retryable=isinstance(outcome, Retryable),
                       status=getattr(outcome, "status", None))
            )
        intents = _intents(query)
        if not case.branches:
            return self._resolve_clauses(intents, first_work)
        return self._resolve_branches(intents, first_work)

    def _resolve_clauses(self, intents: tuple, first_work: int) -> _Resolution:
        case = self.case
        query = case.query
        budget = self.settings.budgets.partitions
        lookups: list = []
        partitions: list = []
        n = first_work
        for intent in intents:
            made: list = []

            def answer(level: str, path: tuple, target_index: int = intent.target, made: list = made) -> Any:
                nonlocal n
                try:
                    self.checkpoint()
                except _Cancelled:
                    raise _CancelledBeforePlan(True, lookups) from None
                ws = self.lookup_at(n, target_index, path, level)
                n += 1
                lookups.append(ws)
                made.append(ws)
                if ws.state == "cancelled":
                    raise _CancelledBeforePlan(True, lookups)
                if ws.state == "answered":
                    return ws.found
                if ws.state == "empty":
                    return ()
                return None

            merged = merge_scope(case.level_record(intent.target), [(ci, query.scope[ci]) for ci in intent.clauses], answer,
                                 budget=budget, target=intent.target, first_id=len(partitions) + 1)
            for call, ws in zip(merged.lookups, made):
                if call.partitions:
                    ws.work = replace(ws.work, partitions=call.partitions)
            partitions.extend(merged.partitions)
        if len(partitions) > budget:
            raise PlanLimitError(_issue("plan.too_large", f"The query needs more than {budget:,} partitions."))
        return _Resolution(case, intents, case.columns, tuple(partitions), tuple(lookups), (), n)

    def _resolve_branches(self, intents: tuple, first_work: int) -> _Resolution:
        """Branches given already resolved: each one as the resolver would
        have made it, lookups included. Paths are written out in full."""
        case = self.case
        budgets = self.settings.budgets
        if len(case.branches) > budgets.partitions:
            raise PlanLimitError(_issue("plan.too_large", f"The query would need more than {budgets.partitions:,} partitions."))
        drafts: list = []  # (partition, lookup index or None)
        lookups: list = []
        n = first_work
        for branch in case.branches:
            try:
                self.checkpoint()
            except _Cancelled:
                raise _CancelledBeforePlan(True, lookups) from None
            names = case.query.targets[branch.target].level.requires
            if isinstance(branch, Region):
                drafts.append((Partition(id=partition_id(len(drafts)), target=branch.target, clauses=branch.clauses,
                                         path=branch.path, codes=branch.codes, asserted=branch.asserted), None))
            elif isinstance(branch, Unlistable):
                reason = _issue("scope.parent_not_listable",
                                "A parent of this branch cannot be listed; supply its codes in the scope.", field="within")
                drafts.append((Partition(id=partition_id(len(drafts)), target=branch.target, clauses=branch.clauses,
                                         path=_full(branch.path, names), codes=ALL, state="unresolved", reason=reason), None))
            elif isinstance(branch, LookupBranch):
                ws = self.lookup(n, branch)
                n += 1
                lookups.append(ws)
                k = len(lookups) - 1
                if ws.state == "cancelled":
                    raise _CancelledBeforePlan(True, lookups)
                below = _full(branch.path + ((branch.parent, ALL),), names)
                if ws.state == "answered":
                    for code in ws.found:
                        drafts.append((Partition(id=partition_id(len(drafts)), target=branch.target, clauses=branch.clauses,
                                                 path=branch.path + ((branch.parent, code),), codes=branch.codes), k))
                elif ws.state == "empty":
                    drafts.append((Partition(id=partition_id(len(drafts)), target=branch.target, clauses=branch.clauses,
                                             path=below, codes=branch.codes, state="empty"), k))
                else:
                    reason = _issue(failure_code("lookup_failed"), "The codes of a parent level could not be listed.", retryable=True)
                    drafts.append((Partition(id=partition_id(len(drafts)), target=branch.target, clauses=branch.clauses,
                                             path=below, codes=branch.codes, state="unresolved", reason=reason), k))
            else:  # pragma: no cover - a scenario error
                raise TypeError(f"unknown branch {branch!r}")
        if len(drafts) > budgets.partitions:
            raise PlanLimitError(_issue("plan.too_large", f"The query needs more than {budgets.partitions:,} partitions."))
        drafts.sort(key=lambda d: (d[0].sort_key(), L._codes_key(d[0].codes)))
        partitions = []
        served: dict = {}
        for i, (draft, k) in enumerate(drafts):
            p = replace(draft, id=partition_id(i + 1))
            partitions.append(p)
            if k is not None:
                served.setdefault(k, []).append(p.id)
        records = []
        for k, ws in enumerate(lookups):
            ws.work = replace(ws.work, partitions=tuple(served.get(k, ())) or ws.work.partitions)
            records.append(ws)
        return _Resolution(case, intents, case.columns, tuple(partitions), tuple(records), (), n)

    def lookup(self, n: int, branch: LookupBranch, partitions: Sequence[str] = ("p000000",)) -> _WorkState:
        """List the codes of ``branch.parent`` under ``branch.path``."""
        return self.lookup_at(n, branch.target, branch.path, branch.parent, partitions)

    def lookup_at(self, n: int, target_index: int, path: tuple, level: str, partitions: Sequence[str] = ("p000000",)) -> _WorkState:
        """List the codes of ``level`` under ``path`` (explicit ``(name, code)``
        pairs). The work state carries ``found`` codes when answered."""
        target = self.case.query.targets[target_index]
        ws = _WorkState(P.lookup_work(n, target, path, level, partitions), target_index, self.run_id)
        if self.key_refused and ws.work.request.keyed:
            ws.state = "not_attempted"
            ws.failure = _failure(ws, "lookup_failed", "Not attempted: the API refused the key.", cause="invalid_key",
                                  redact=self.redact)
            return ws
        universe = self.case.universes[target_index]

        def check(outcome: Any) -> Any:
            # The lookup's reply checks: a wrong column, a null or a repeated
            # code is a malformed reply, sent again within the budget; it
            # never makes a shorter list.
            if isinstance(outcome, Rows) and self.echoed(outcome.header, outcome.rows):
                return C.ReplyProblem("credential_echo", "The reply contained the API key; it was refused.")
            if isinstance(outcome, Empty):
                return ()
            if isinstance(outcome, Rows):
                return C.check_lookup(outcome.header, outcome.rows, level, path)
            pos = universe.position(level)
            codes = [row[pos] for row in universe.select(P._predicates(path))]
            if isinstance(outcome, Drop):
                codes = [c for c in codes if c not in outcome.codes]
            return tuple(sorted(set(c for c in codes if c is not None)))

        try:
            status, outcome, started = self.send(ws, "lookup", target_index, path, None, request=ws.work.request, check=check)
        except _Cancelled:
            ws.state = "cancelled"
            ws.failure = _failure(ws, "cancelled", "The run was cancelled during this lookup.", redact=self.redact)
            return ws
        if status != "ok":
            ws.state = "failed"
            if isinstance(outcome, C.ReplyProblem):
                if outcome.kind == "credential_echo":
                    ws.failure = _failure(ws, "credential_echo", outcome.reason, redact=self.redact)
                else:
                    ws.failure = _failure(ws, "lookup_failed", f"The lookup's reply was refused: {outcome.reason}",
                                          retryable=outcome.retryable, redact=self.redact, cause=outcome.kind)
                return ws
            kind = getattr(outcome, "kind", None) or "http_error"
            if kind == "invalid_key":
                self.key_refused = True
            ws.failure = _failure(ws, "lookup_failed", f"The lookup failed: {kind}.", status=getattr(outcome, "status", None),
                                  retryable=kind != "invalid_key", redact=self.redact, cause=kind if kind in FAILURE_KINDS else None)
            return ws
        found = outcome
        self.attempt(ws, "ok" if found else "empty", status=200 if found else 204, rows=len(found), nbytes=sum(map(len, found)),
                     started=started)
        ws.found = found
        ws.state = "answered" if found else "empty"
        ws.rows = len(found)
        return ws

    def initial_plan(self, resolution: _Resolution) -> Plan:
        query = self.case.query
        geometry = [p.id for p in resolution.partitions if p.state == "resolved" and resolution.intents[p.target].geometry]
        return P.make_plan(
            query=query,
            intents=resolution.intents,
            columns=tuple(tuple(c.name for c in cols) for cols in resolution.columns),
            partitions=resolution.partitions,
            policy=self.settings.plan,
            capability_version=self.engine._scenario.capability_version,
            catalog_generation=self.engine.catalog.generation,
            first_work=resolution.next_work,
            data=[p.id for p in resolution.partitions if p.state == "resolved"],
            geometry=geometry,
            lookups_sent=sum(len(w.attempts) for w in resolution.lookups),
        )


def _full(path: tuple, names: Sequence[str]) -> tuple:
    """A path with every parent position written out (``ALL`` where the
    path stops short)."""
    if tuple(n for n, _ in path) != tuple(names[: len(path)]):
        return tuple(path)
    return tuple(path) + tuple((n, ALL) for n in names[len(path):])


def _intents(query: Any) -> tuple:
    from cendat.contracts import intents_for

    return intents_for(query)


def _failure(ws: _WorkState, kind: str, reason: str, *, status: Optional[int] = None, retryable: bool = False,
             redact: Any = None, cause: Optional[str] = None) -> FailureRecord:
    """The failure of a work item; its text redacted with ``redact``."""
    if redact is not None:
        reason = redact(reason)
    w = ws.work
    request = w.request
    url = None
    product = None
    if request is not None and request.product is not None:
        url = f"{API_ORIGIN}/data/{request.product.api_path}"
        product = request.product
    elif request is not None and request.tiger is not None:
        url = TIGER_URL
    if status is None:
        status = next((a.status for a in reversed(ws.attempts) if a.status is not None), None)
    return FailureRecord(
        stage=_stage(w.kind),
        kind=kind,
        reason=reason,
        url=url,
        params=_params(request),
        status=status,
        product=product,
        level=w.expects.level,
        work_id=w.id,
        attempts=len(ws.attempts),
        retryable=retryable,
        cause=cause if cause != kind else None,
    )


# --------------------------------------------------------------------------
# A run
# --------------------------------------------------------------------------


class _Driver:
    """Runs one run on its own thread, start to finish.

    :meth:`run` is the whole body of the thread. Whatever happens in it, the
    run reaches exactly one terminal state before the thread ends (see the
    module docstring); the lease on a retried parent is released, and the
    run's credential dropped from the engine's redactor, on every path."""

    def __init__(self, engine: ReferenceEngine, control: RunControl, query: Any, settings: RunSettings,
                 credential: Optional[Credential], *, plan: Optional[Plan], resolution: Optional[_Resolution],
                 parent: Any, needs: Any, lease: Optional[ResultLease] = None) -> None:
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
        self.started_at = engine.clock.now()
        self.ctx: Optional[_Context] = None

    def run(self) -> None:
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

    def _body(self) -> None:
        control = self.control
        try:
            control.begin(self.query.digest())
            case = self.engine._case(self.query)
            self.ctx = _Context(self.engine, control.run_id, case, self.settings, self.credential, control.cancel_token, control)
            if self.parent is not None and self.needs is not None:
                self._run_retry(case)
            else:
                self._run_fresh(case)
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

    def _publish(self, state: RunState, result: Any) -> None:
        """Reach the terminal state with ``result``. The lease on a parent ends
        first (the result holds its own claim on the rows it shares), so a
        caller who sees the run ended may close the parent at once."""
        self._release_lease()
        try:
            self.control.finish(state, result=result)
        except BaseException:
            if not self.control.state.terminal:
                try:
                    result.close()
                except BaseException:  # noqa: BLE001
                    pass
            raise

    # -- fresh runs ----------------------------------------------------------

    def _run_fresh(self, case: Case) -> None:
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
        )
        self._execute(execution)

    # -- retries -------------------------------------------------------------

    def _run_retry(self, case: Case) -> None:
        control = self.control
        parent, needs, lease = self.parent, self.needs, self.lease
        carried = L.carry_settled(parent.coverage)
        intents = tuple(parent.coverage.intents)
        columns = tuple(lease.columns(i) if lease.columns(i) is not None else case.columns[i] for i in range(len(parent.sets)))
        segments = {pid: list(lease.segments_of(pid)) for pid in carried.settled}
        fragments: dict = {}
        for f in lease.fragments():
            fragments.setdefault(f.partition, []).append(f)
        features: dict = {}
        for i in range(len(parent.sets)):
            held = lease.features(i)
            if held is not None:
                features[i] = held
        # The parent's notices that still apply are kept; those a retry works
        # out again (what it leaves, and columns read as text) are not.
        notices = []
        for n in parent.notices:
            if n.code not in ("retry.not_retryable", "type.fallback_text") and n not in notices:
                notices.append(n)
        for pid, reason in needs.left:
            if reason == "invalid_key":
                text = f"Partition {pid} is left as it is: the API refused the key ('invalid_key'), and it has not been replaced."
            else:
                text = f"Partition {pid} is left as it is: trying again cannot change '{reason}'."
            notices.append(_issue("retry.not_retryable", text))
        prior = list(carried.work)
        next_work = carried.next_work
        by_id = {p.id: p for p in carried.partitions}
        data = list(needs.data)
        partitions = list(carried.partitions)
        budget = self.settings.budgets.partitions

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

        def within_budget() -> None:
            # The same budget as a first run's: the ledger the run plans over,
            # partitions made by refinement included.
            if len(partitions) > budget:
                raise PlanLimitError(_issue("plan.too_large", f"The retry needs more than {budget:,} partitions."))

        within_budget()
        relist = [pid for pid in data if pid in set(needs.relookup) or not self._requestable(case, by_id[pid])]
        if relist:
            queue = list(relist)
            while queue:
                pid = queue.pop(0)
                p = by_id[pid]
                position = _first_wildcard(p, case.query.targets[p.target].level.requires)
                if position is None:
                    data.remove(pid)
                    notices.append(_issue("retry.not_retryable", f"Partition {pid} cannot be listed again by this engine."))
                    continue
                k, level = position
                ws = self.ctx.lookup_at(next_work, p.target, tuple(p.path[:k]), level, (pid,))
                next_work += 1
                record = ws.record()
                prior.append(record)
                if ws.state == "cancelled":
                    raise stopped()
                at = data.index(pid)
                if ws.state != "answered":
                    del data[at]
                    continue
                kids = L.split_refined(p, record)
                partitions.extend(kids)
                within_budget()
                by_id.update((kid.id, kid) for kid in kids)
                data[at:at + 1] = [kid.id for kid in kids]
                queue.extend(kid.id for kid in kids if not self._requestable(case, kid))
        # A partition is re-joined only when its kept chunks and the columns
        # still missing make up every column; else it is fetched again in
        # full, and starts afresh.
        rejoin = []
        for pid in needs.rejoin:
            if pid not in data:
                continue
            pc = _coverage_of(parent, pid)
            have = {c.name for f in fragments.get(pid, ()) for c in f.columns} | set(pc.columns_unresolved)
            if {c.name for c in columns[by_id[pid].target]} <= have:
                rejoin.append(pid)
        for pid in set(data) - set(rejoin):
            fragments.pop(pid, None)
        control.phase("planning")
        owed = {i.target for i in intents if i.geometry}
        wanted = set(needs.geometry) | {pid for pid in data if by_id[pid].target in owed}
        geometry = [p.id for p in L.leaves(partitions) if p.id in wanted]
        held = {pid: [f.id for f in frags] for pid, frags in fragments.items()}
        # Boundaries still owed to rows already held are asked for only for
        # those rows, where the request can name their codes.
        narrowed = {}
        for pid in needs.geometry:
            codes = self._missing_boundaries(case, by_id[pid], lease, features)
            if codes is not None:
                narrowed[pid] = codes
        plan = P.make_plan(
            query=self.query,
            intents=intents,
            columns=tuple(tuple(c.name for c in cols) for cols in columns),
            partitions=tuple(partitions),
            policy=self.settings.plan,
            capability_version=self.engine._scenario.capability_version,
            catalog_generation=self.engine.catalog.generation,
            first_work=next_work,
            data=data,
            geometry=geometry,
            rejoin={pid: (_coverage_of(parent, pid).columns_unresolved, tuple(held.get(pid, ()))) for pid in rejoin},
            held_fragments={f for ids in held.values() for f in ids},
            lookups_sent=sum(1 for _ in needs.relookup),
            geometry_codes=narrowed,
        )
        control.planned(plan)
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
        )
        self._execute(execution)

    @staticmethod
    def _missing_boundaries(case: Case, p: Partition, lease: ResultLease, features: dict) -> Optional[tuple]:
        """The codes, at the target level, of the partition's held rows that
        lack a boundary: the smallest boundary request that covers them. None
        when no such request can be made (a parent left a wildcard, a level
        a filter cannot name, a row without an identifier) or nothing is
        missing; the whole partition is then asked for."""
        target = case.query.targets[p.target]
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
        for seg in lease.segments_of(p.id):
            ids = seg.columns[gcol].cells(0, seg.n_rows)
            own = seg.columns[lcol].cells(0, seg.n_rows)
            for geoid, code in zip(ids, own):
                if geoid is None or code is None:
                    return None
                if geoid not in held:
                    codes.add(code)
        return tuple(sorted(codes)) or None

    @staticmethod
    def _requestable(case: Case, p: Partition) -> bool:
        """Whether the API answers the partition's pattern as it is: its
        shape is a prefix, and every wildcard parent is one the level lets
        stay a wildcard (with every code at the target)."""
        if not p.requestable:
            return False
        wild = case.wildcards(p.target)
        names = case.query.targets[p.target].level.requires
        values = dict(p.path)
        loose = [n for n in names if values.get(n, ALL) is ALL]
        return not loose or (p.codes is ALL and all(n in wild for n in loose))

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
        self._publish(state, result)

    def _assemble(self, execution: "_Execution") -> tuple:
        """The result and its state: assembled normally; else again with
        every measure read as text; else as an empty result whose targets
        are unresolved with ``exception``."""
        now = self.engine.clock.now
        try:
            return execution.assemble(self.started_at, now())
        except BaseException as exc:  # noqa: BLE001
            self.engine._log_internal(f"cendat: run {self.control.run_id} could not assemble its result; "
                                      "assembling it again with every measure as text", exc)
        try:
            return execution.assemble(self.started_at, now(), safe=True)
        except BaseException as exc:  # noqa: BLE001
            self.engine._log_internal(f"cendat: run {self.control.run_id} could not assemble its result; "
                                      "publishing an empty result", exc)
        return execution.placeholder(self.started_at, now()), RunState.INCOMPLETE

    def _finish_cancelled_before_plan(self, stop: _CancelledBeforePlan) -> None:
        """A result for a run cancelled before its plan was fixed: a set per
        target (columns unknown until metadata was read), no rows, and every
        intent unresolved with ``cancelled``."""
        control = self.control
        case = self.ctx.case
        query = self.query
        retry_state = getattr(stop, "retry_state", None)
        if retry_state is not None:
            carried, prior, segments, fragments, features, notices, intents, columns, partitions = retry_state
            partitions = list(partitions)
            plan_free = _Execution(self, plan=None, intents=intents, columns=columns, partitions=partitions,
                                   prior=prior, segments=segments, fragments=fragments, features=features,
                                   notices=notices, holders=self.lease.holders, provenance=_Provenance.of_result(self.parent))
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
        columns = tuple(case.columns[i] if stop.columns_known else None for i in range(len(query.targets)))
        execution = _Execution(self, plan=None, intents=intents, columns=columns, partitions=partitions, prior=prior,
                               segments={}, fragments={}, features={}, notices=[])
        result, _ = execution.assemble(self.started_at, self.engine.clock.now(), digest=None, cancelled_lookups=True)
        self._publish(RunState.CANCELLED, result)


def _internal_error(exc: BaseException) -> CendatError:
    """The error of a run stopped by an internal error: the class of the
    exception only, never its text."""
    return CendatError(_issue("engine.internal", f"An internal error stopped the run: {type(exc).__name__}."))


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


# --------------------------------------------------------------------------
# Execution
# --------------------------------------------------------------------------


class _Execution:
    """The work of one run after its plan is fixed, and the assembly of its
    result."""

    def __init__(self, driver: _Driver, *, plan: Optional[Plan], intents: tuple, columns: tuple, partitions: list,
                 prior: list, segments: dict, fragments: dict, features: dict, notices: list,
                 holders: tuple = (), provenance: Optional[_Provenance] = None) -> None:
        self.driver = driver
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
                provenance = _Provenance(None, driver.settings.plan, driver.engine._scenario.capability_version,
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
        self.segments = {k: list(v) for k, v in segments.items()}
        self.fragments = {k: list(v) for k, v in fragments.items()}
        self.features = {k: dict(v) for k, v in features.items()}
        self.notices = list(notices)
        self.holders = tuple(holders)
        self.chunks: dict = {}
        self.queue: deque = deque()
        self.geometry_queue: deque = deque()
        self.cancelled = False
        self.rows_total = sum(s.n_rows for v in self.segments.values() for s in v)
        self.bytes_total = 0
        self.failures = 0
        self.done = 0
        self.expanded_from: dict = {}
        self.join_of: dict = {}
        self.sends = 0
        self.next_work = 1 + max([int(r.work.id[1:]) for r in self.prior] + [int(w.id[1:]) for w in (plan.work if plan else ())] + [0])
        if plan is not None:
            for w in plan.work:
                ws = self._add(w)
                (self.geometry_queue if w.kind.startswith("geometry") else self.queue).append(ws)

    # -- bookkeeping ---------------------------------------------------------

    def _target(self, w: Work) -> int:
        return self.by_id[w.partitions[0]].target

    def _add(self, w: Work) -> _WorkState:
        ws = _WorkState(w, self._target(w), self.ctx.run_id)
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
        estimated = any(ws.work.may_expand for ws in self.states.values() if not ws.finished)
        self._emit(Progress, done=min(self.done, self._total()), total=self._total(), estimated=estimated,
                   rows=self.rows_total, bytes=self.bytes_total, failures=self.failures)

    def _end(self, ws: _WorkState, state: str, *, kind: Optional[str] = None, reason: str = "", rows: Optional[int] = None,
             retryable: bool = False, cause: Optional[str] = None) -> None:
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
        issue = self.ctx.engine._redactor.redact_issue(issue)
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

        def check(outcome: Any) -> Any:
            header, rows, http = self._answer(ws, p, outcome)
            if self.ctx.echoed(header, rows):
                return C.ReplyProblem("credential_echo", "The reply contained the API key; it was refused.")
            if isinstance(outcome, Empty):
                return header, rows, http
            # Every table is checked, a header with no rows included, before
            # anything settles: only then is it an empty answer.
            checked = C.check_table(header, rows, expectation)
            if isinstance(checked, C.ReplyProblem):
                return checked
            return list(checked.header), list(checked.rows), http

        status, outcome, started = self.ctx.send(ws, kind, p.target, p.path, w.expects.codes, chunk, request=w.request,
                                                 check=check)
        if status == "failed":
            fkind = outcome.kind
            if fkind == "invalid_key":
                self.ctx.key_refused = True
            if w.kind == "confirm" and fkind != "credential_echo":
                fkind = "code_unconfirmed"
            retryable = outcome.retryable if isinstance(outcome, C.ReplyProblem) else isinstance(outcome, Retryable)
            reason = outcome.reason if isinstance(outcome, C.ReplyProblem) else f"The request failed: {outcome.kind}."
            self._end(ws, "failed", kind=fkind, reason=reason, retryable=retryable, cause=outcome.kind)
            return
        if status == "toolong":
            self._subdivide(ws, p)
            return
        header, rows, http = outcome
        if not rows:
            self.ctx.attempt(ws, "empty", status=http, rows=0, nbytes=0, started=started)
            self._end(ws, "empty", rows=0)
            if siblings:
                self.chunks[w.id] = (header, [])
            elif p.codes is not ALL:
                for code in p.codes:
                    self._notice(_issue("scope.code_returned_nothing", f"Code {code!r} returned nothing; a code typed without its leading zeros is the usual cause.",
                                        field="within", value=code))
            return
        nbytes = sum(len(c) for r in rows for c in r if c is not None)
        self.ctx.attempt(ws, "ok", status=200, rows=len(rows), nbytes=nbytes, started=started)
        if siblings:
            self.chunks[w.id] = (header, rows)
            self.bytes_total += nbytes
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
            layout=self.ctx.case.layouts[p.target],
        )

    def _answer(self, ws: _WorkState, p: Partition, outcome: Any) -> tuple:
        """The reply as ``(header, rows, status)``."""
        w = ws.work
        req = w.request
        target = self.query.targets[p.target]
        header = list(req.get if req.group is None else P.get_names(target, [c.name for c in self.columns[p.target]]))
        header += [n for n, _ in req.in_] + [req.for_[0]]
        if isinstance(outcome, Empty):
            return header, [], outcome.status
        if isinstance(outcome, Rows):
            return list(outcome.header), [tuple(r) for r in outcome.rows], 200
        universe = self.ctx.case.universes[p.target]
        where = list(req.in_) + [req.for_]
        positions = [universe.position(h) for h in header]
        rows = [tuple(None if q is None else row[q] for q in positions) for row in universe.select(where)]
        if isinstance(outcome, Drop):
            k = header.index(req.for_[0])
            rows = [r for r in rows if r[k] not in outcome.codes]
        return header, rows, 200 if rows else 204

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
        seg = Segment.from_rows(rows, self._positions(target, header), partition=pid, work=wid)
        retained = sum(s.nbytes for v in self.segments.values() for s in v)
        if retained + seg.nbytes > budgets.retained_bytes:
            return False
        self.segments.setdefault(pid, []).append(seg)
        self.rows_total += len(rows)
        self.bytes_total += nbytes
        return True

    def _settle_rows(self, ws: _WorkState, p: Partition, header: Sequence[str], rows: list, nbytes: int) -> None:
        """Store rows for ``p`` (a reply or a join), splitting it first when
        some codes it asked for did not come back."""
        w = ws.work
        # The leaf's rows have arrived whole: chunks kept for a re-join are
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
            nbytes = sum(len(c) for r in rows for c in r if c is not None)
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
                self._notice(_issue("scope.code_recovered", f"Code {', '.join(p.codes)} was missing from a batched reply but returned rows when asked alone.",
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
        kept = [f for f in self.fragments.get(p.id, []) if f.id in w.fragments]
        for f in kept:
            # Fragments a re-join names are the parent's: read under the lease.
            names, rows = self.lease.fragment_rows(f) if self.lease is not None else f._contents()
            replies.append((f.work_id, names, rows))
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
        nbytes = sum(len(c) for r in rows for c in r if c is not None)
        self._settle_rows(ws, p, header, rows, nbytes)

    def _keep_arrived_chunks(self) -> None:
        """When the run stops before a join: the chunks that arrived for it
        (and the parent's fragments it names) are kept as fragments, so the
        partition names the columns still missing and a retry fetches only
        those."""
        for ws in list(self.states.values()):
            w = ws.work
            if ws.finished or w.kind != "join":
                continue
            p = self.by_id[w.partitions[0]]
            replies = [(d,) + self.chunks[d] for d in w.depends_on
                       if d in self.chunks and self.states[d].state in ("answered", "empty")]
            for f in self.fragments.get(p.id, []):
                if f.id in w.fragments:
                    names, rows = self.lease.fragment_rows(f) if self.lease is not None else f._contents()
                    replies.append((f.work_id, names, rows))
            if replies:
                self._keep_fragments(p, replies)

    def _keep_fragments(self, p: Partition, replies: list) -> None:
        frags = []
        names = {c.name: c for c in self.columns[p.target]}
        geo = set(self.query.targets[p.target].level.hierarchy)
        for wid, header, rows in replies:
            cols = tuple(
                Column(index=i, name=h, role="geography" if h in geo else names[h].role if h in names else "measure")
                for i, h in enumerate(header)
            )
            seg = Segment.from_rows(rows, list(range(len(header))), partition=p.id, work=wid)
            frags.append(StoredFragment(wid, p.id, cols, seg))
        self.fragments[p.id] = frags

    # -- geometry ------------------------------------------------------------

    def _geometry(self, ws: _WorkState) -> None:
        w = ws.work
        p = self.by_id[w.partitions[0]]
        # The codes the request names: the partition's, or fewer for a retry
        # asking only for the boundaries still missing.
        codes = w.expects.codes
        status, outcome, started = self.ctx.send(ws, "geometry", p.target, p.path, codes, None, request=w.request)
        if status != "ok":
            self._end(ws, "failed", kind="geometry_unavailable", reason="The boundaries could not be fetched.",
                      retryable=isinstance(outcome, Retryable))
            return
        if isinstance(outcome, Features):
            pairs = list(outcome.items)
        else:
            universe = self.ctx.case.universes[p.target]
            pos = universe.position("GEO_ID")
            level = self.query.targets[p.target].level.name
            where = list(P._predicates(p.path)) + [(level, codes)]
            geoids = [] if pos is None or isinstance(outcome, Empty) else [row[pos] for row in universe.select(where)]
            if isinstance(outcome, MissingFeatures):
                geoids = [g for g in geoids if g not in outcome.geoids]
            pairs = []
            for g in geoids:
                f = self.ctx.case.feature(p.target, g)
                if f is not None:
                    pairs.append((g, f.geojson))
                    if g in self.ctx.case.conflicting:  # the same identifier with another shape
                        pairs.append((g, '{"type":"Point","coordinates":[0,0]}'))
        if self.ctx.echoed([t for _, t in pairs if isinstance(t, str)], [g for g, _ in pairs if isinstance(g, str)]):
            self.ctx.attempt(ws, "fatal", status=200, kind="credential_echo", started=started)
            self._end(ws, "failed", kind="credential_echo", reason="The reply contained the API key; it was refused.")
            return
        # The boundary checks: an unusable or conflicting geometry gives its
        # row no boundary.
        found, _refused = C.check_features(pairs)
        held = self.features.setdefault(p.target, {})
        if len(set(held) | set(found)) > self.settings.budgets.features:
            self.ctx.attempt(ws, "ok", status=200, rows=len(found), started=started)
            self._end(ws, "limit_exceeded", reason="The run's budget of boundary features was reached.")
            return
        for g, f in found.items():
            held.setdefault(g, f)
        self.ctx.attempt(ws, "ok" if found else "empty", status=200, rows=len(found), nbytes=sum(len(f.geojson) for f in found.values()),
                         started=started)
        self._end(ws, "answered" if found else "empty", rows=len(found))

    # -- the result ----------------------------------------------------------

    def _records(self) -> list:
        return list(self.prior) + [self.states[wid].record() for wid in self.order]

    def _geometry_facts(self, records: list, rows: dict, segments: dict) -> dict:
        owed = {i.target for i in self.intents if i.geometry}
        latest: dict = {}
        for r in records:
            if r.work.kind.startswith("geometry"):
                for pid in r.work.partitions:
                    if pid not in latest or int(r.work.id[1:]) > int(latest[pid].work.id[1:]):
                        latest[pid] = r
        facts = {}
        for leaf in L.leaves(self.partitions):
            if leaf.target not in owed or not rows.get(leaf.id):
                continue
            g = None
            node: Optional[str] = leaf.id
            while node is not None:
                if node in latest:
                    g = latest[node]
                    break
                node = self.by_id[node].split_from
            # Decided by the rows and every feature held, whatever fetched
            # it (features carried from the parent count); the latest
            # boundary work gives the reason when rows still lack one.
            kind = None
            if g is None:
                kind = "not_attempted"
            elif g.state not in ("answered", "empty"):
                kind = g.failure.kind if g.failure else g.state
            held = self.features.get(leaf.target, {})
            missing = []
            gcol = next((c.index for c in self.columns[leaf.target] or () if c.role == "geoid"), None)
            for seg in segments.get(leaf.id, ()):
                ids = seg.columns[gcol].cells(0, seg.n_rows) if gcol is not None else [None] * seg.n_rows
                missing.extend(g2 for g2 in ids if g2 is None or g2 not in held)
            facts[leaf.id] = L.GeometryFacts(rows_without=len(missing), missing_geoids=tuple(x for x in missing if x is not None),
                                             kind=kind)
        return facts

    def assemble(self, started_at: Any, finished_at: Any, *, digest: Any = "plan", cancelled_lookups: bool = False,
                 safe: bool = False) -> tuple:
        """The result, checked against its ledger before it is published
        (:func:`cendat.engine.ledger.rows_problems`), and its state. A leaf
        whose stored rows disagree with the ledger ends unresolved with an
        ``exception`` failure naming the check, and its rows are not
        published. ``safe``: every measure is read as text, without checking
        its cells (for a second attempt after the first failed).

        A result with every obligation met is ``COMPLETED`` even if a cancel
        arrived: nothing was left to cancel."""
        result = self._build(started_at, finished_at, digest, {}, safe)
        try:
            problems = L.rows_problems(result)
            if problems:
                leaves = [pc for pc in result.coverage.partitions if pc.is_leaf]
                broken: dict = {}
                for pid, message in problems:
                    for pc in leaves if pid is None else [pc for pc in leaves if pc.id == pid]:
                        if pc.data == "answered":
                            broken.setdefault(pc.id, message)
                logger.error("cendat: run %s stored rows that disagree with its ledger: %s", self.control.run_id,
                             self.ctx.redact("; ".join(m for _, m in problems[:5])))
                result.close()
                result = self._build(started_at, finished_at, digest, broken, safe)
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

    def placeholder(self, started_at: Any, finished_at: Any) -> Any:
        """The last resort when no result can be assembled: one unresolved
        partition per target, with reason ``exception``, and nothing else."""
        partitions = [
            Partition(id=partition_id(i + 1), target=i, clauses=intent.clauses, path=(), codes=ALL, state="unresolved",
                      reason=_issue(failure_code("exception"), "An internal error stopped the run; what it fetched could not be kept."))
            for i, intent in enumerate(self.intents)
        ]
        empty = _Execution(self.driver, plan=None, intents=self.intents, columns=self.columns, partitions=partitions,
                           prior=[], segments={}, fragments={}, features={}, notices=[],
                           provenance=dataclasses.replace(self.provenance, plan_digest=None))
        result, _ = empty.assemble(started_at, finished_at, digest=None, safe=True)
        return result

    def _build(self, started_at: Any, finished_at: Any, digest: Any, broken: dict, safe: bool = False) -> Any:
        records = self._records()
        segments = {pid: segs for pid, segs in self.segments.items() if pid not in broken}
        rows = {pid: sum(s.n_rows for s in segs) for pid, segs in segments.items()}
        facts = self._geometry_facts(records, rows, segments)
        coverage = L.build_coverage(self.intents, self.partitions, records, rows=rows, geometry=facts,
                                    broken={pid: "exception" for pid in broken})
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
                    notices.append(_issue("type.fallback_text", f"Column {name} is read as text: {bad} cell(s) are not numbers.", value=name))
            n = sum(s.n_rows for s in segs)
            unresolved = any(pc.data == "unresolved" for pc in own)
            state = ("partial" if n else "unresolved") if unresolved else ("data" if n else "empty")
            frags = tuple(f for pc in own for f in self.fragments.get(pc.id, ()))
            owed = self.intents[i].geometry if i < len(self.intents) else False
            sets.append(StoredSet(target=target, columns=columns, segments=segs, fragments=frags, state=state,
                                  features=dict(self.features.get(i, {})) if owed and columns is not None else None))
        extra = {}
        for pid, message in broken.items():
            p = self.by_id[pid]
            t = self.query.targets[p.target]
            extra[pid] = FailureRecord(stage="data", kind="exception", reason=f"The rows check against the ledger failed: {message}.",
                                       product=t.product, level=t.level)
        redactor = self.ctx.engine._redactor
        failures = tuple(_redacted_failure(f, redactor) for f in _failures(coverage, records, self.query, extra))
        notices = [redactor.redact_issue(n) for n in notices]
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
        )


def _describe(exc: BaseException) -> str:
    """Short text for an exception: the injected message of an internal
    error, else the class and message. Redacted where it is stored."""
    try:
        if isinstance(exc, _Internal):
            return str(exc)
        text = str(exc)
        return f"{type(exc).__name__}: {text}" if text else type(exc).__name__
    except BaseException:  # noqa: BLE001 - an exception that cannot be shown
        return type(exc).__name__


def _redacted_failure(record: FailureRecord, redactor: Redactor) -> FailureRecord:
    reason = redactor.redact(record.reason)
    params = tuple((k, redactor.redact(v)) for k, v in record.params)
    if reason == record.reason and params == tuple(record.params):
        return record
    return replace(record, reason=reason, params=params)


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


def _failures(coverage: Any, records: list, query: Any, extra: Optional[dict] = None) -> tuple:
    """One record per unresolved work item that bears on a partition still
    unresolved, one per unresolved partition with no such work, and one
    summary per target whose rows lack boundaries; by stage, then plan
    order."""
    by_id = {pc.id: pc for pc in coverage.partitions}
    children: dict = {}
    for pc in coverage.partitions:
        if pc.partition.split_from is not None:
            children.setdefault(pc.partition.split_from, []).append(pc.id)

    def open_below(pid: str) -> bool:
        pc = by_id.get(pid)
        if pc is None:
            return False
        if pc.is_leaf:
            return pc.unresolved
        return any(open_below(c) for c in children.get(pid, ()))

    order = {r.work.id: k for k, r in enumerate(records)}
    runs = run_order(records)

    def stage(r: Any) -> str:
        return "lookup" if r.work.kind == "lookup" else "geometry" if r.work.kind.startswith("geometry") else "data"

    # A failure is history once a later run did the same kind of work for a
    # partition it bears on: only the latest attempt at it is listed.
    latest: dict = {}
    for r in records:
        for pid in r.work.partitions:
            key = (pid, stage(r))
            latest[key] = max(latest.get(key, -1), runs.get(r.run, -1))
    out = []
    covered: set = set()
    for r in records:
        if r.failure is None:
            continue
        mine = runs.get(r.run, -1)
        if all(latest[(pid, stage(r))] > mine for pid in r.work.partitions):
            continue
        if any(open_below(pid) for pid in r.work.partitions):
            out.append((r.failure.sort_key(order[r.work.id]), r.failure))
            covered.update(r.work.partitions)
    n = len(records)
    extra = extra or {}
    for k, pc in enumerate(coverage.partitions):
        if pc.id in extra and pc.is_leaf and pc.data == "unresolved":
            out.append((extra[pc.id].sort_key(n + k), extra[pc.id]))
            continue
        if pc.is_leaf and pc.data == "unresolved" and pc.id not in covered:
            p = pc.partition
            kind = pc.reason if pc.reason in _kinds() else "not_attempted" if pc.reason is None else (
                "parent_not_listable" if pc.reason == "scope.parent_not_listable" else "not_attempted")
            target = query.targets[p.target]
            rec = FailureRecord(stage="discovery" if kind in ("parent_not_listable", "lookup_failed") else "planning",
                                kind=kind, reason=f"Partition {p.id} is unresolved: {pc.reason}.",
                                product=target.product, level=target.level)
            out.append((rec.sort_key(n + k), rec))
    for i, target in enumerate(query.targets):
        tc = coverage.for_target(i)
        if tc.rows_without_geometry:
            rec = FailureRecord(stage="geometry", kind="incomplete_geometry",
                                reason=f"{tc.rows_without_geometry} row(s) of set {i} have no boundaries.",
                                product=target.product, level=target.level)
            out.append((rec.sort_key(2 * n + i), rec))
    out.sort(key=lambda kv: kv[0])
    return tuple(rec for _, rec in out)


def _kinds() -> frozenset:
    from cendat.contracts import FAILURE_KINDS

    return FAILURE_KINDS
