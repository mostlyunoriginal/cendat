"""The engine: sequential, and correct before it is fast. Internal to
engines.

:class:`CoreEngine` implements :class:`cendat.engine.Engine`. It is
constructed with a metadata source
(:class:`~cendat.engine.metadata.MetadataSource`), a catalog
(:class:`~cendat.contracts.catalog.Catalog`), a
:class:`~cendat.contracts.transport.Transport` through which it sends every
request, a credential, a clock and its settings, and drives the run handle,
event dispatcher, ledger operations and result storage. What it learns of
the data comes only from the replies its transport returns. Each run has
one thread of its own that resolves (lookups are a cancellable phase;
:mod:`cendat.engine.resolve`), plans (:mod:`cendat.engine.planner`), then
executes the work in plan order, one request at a time, with one retry
budget per work item; boundaries are fetched and reconciled after the data
(:mod:`cendat.engine.execute`; one run start to finish:
:mod:`cendat.engine.driver`). Waits go through the injected clock (a
:class:`~cendat.engine.clock.VirtualClock` by default, so retries never
sleep), never on a timer.

**Still simulated.** What the metadata says about a query (its columns,
wildcard parents, identifier layout, boundary capability, identifiers and
the listings that cannot be made) comes from whoever constructs the engine,
through the metadata source; nothing validates those facts against a
catalog, and no metadata is read beyond one request per product that
stands for reading it. Group members, attributes and identifier
availability are therefore what the source says, not what a catalog
confirmed. The resolver that reads the real catalog replaces this.

Resolution reads the metadata (a ``geography.json`` request through the
transport stands for that read: a service that cannot answer it stops the
run), then merges each target's clauses with the shared scope merge
(:func:`cendat.contracts.merge_scope`), its lookups sent through the
transport; the evidence of what was resolved is kept on the result. The
coverage it publishes is built only by
:func:`cendat.engine.ledger.derive_coverage`, from what the query owes
(:func:`cendat.contracts.obligations`); before a result is published its
ledger is checked against that computation and its stored rows against its
ledger (:func:`cendat.engine.ledger.ledger_problems`,
:func:`cendat.engine.ledger.rows_problems`). A listing the metadata says
cannot be made (:attr:`~cendat.engine.metadata.TargetFacts.unlistable`) is
answered so from the metadata, nothing sent.

What it covers: missing codes in a batch (the partition is split; each
missing code is confirmed on its own), an asserted code or pattern missing
from a wildcard reply (carved out), subdividing an over-long batch, codes
batched one leaf per request under the URL budget, column chunks and their
join (including a join that fails), boundaries with some rows unmatched,
budgets (``limit_exceeded``), an invalid key, an internal error mid-run,
cancellation at every checkpoint, and retry of an incomplete result into a
new result that shares the rows its parent had settled.

Every request it sends is passed to :meth:`CoreEngine._log` before it is
sent. Each send carries a :class:`~cendat.contracts.transport.SendContext` naming every key
the engine holds when the reply arrives (``held``) and who the send belongs
to (``trace``: run, work, attempt, what the work is).

**Planning inputs.** The plan is made from a
:class:`~cendat.contracts.planning.PlanningInputs` value filled from the
metadata facts: the key's length (never the key), batching of codes,
chunking (``TargetFacts.chunking``; the join key is the geography and
``GEO_ID`` where fetched) and each target's boundary capability
(``TargetFacts.capability``). A
target whose boundaries are not available gets a plan warning and no
boundary work; its data is returned and only its geometry is unresolved
(``geometry_unsupported``). Reply bytes are those the transport reports
for each reply: every body a run receives is counted once in ``Progress``
when it arrives, whatever its kind (metadata, listing, data, confirmation,
boundary) and outcome (used, failed, refused by a check or a budget), and
each attempt's record (and ``AttemptFinished``) carries its reply's bytes,
a failed attempt's too. Rows the engine makes itself (a join of chunks) are
not a reply and are not counted; they are measured as their JSON table
(:func:`cendat.engine.replies.reply_bytes`) only for the budgets.

**In flight.** Each attempt takes a place under the engine's shared limit
(``EngineSettings.max_in_flight``) and is counted on the transport's
:class:`~cendat.engine.inflight.Wire` while it is inside ``send``. A send a
transport holds when its run is cancelled may be handed to the send's
cancel token (``linger``): the run ends, but the send keeps its place, and
stays on the wire, until its gate is released (its reply comes, and is
discarded) or its run's ``RunSettings.deadline`` passes on the engine's
clock, so the shared limit is never exceeded.

**Replies** come from the transport as :class:`~cendat.contracts.Reply`
values (a reply repeating a held key is already refused there), and go
through the checks every engine makes
(:mod:`cendat.engine.checks`): data and confirmation tables (a header with
no rows included, before it settles as empty), lookups, against everything
their request asked for (a missing or extra column, a null or a repeated
code fails the lookup, a header without rows included) and boundaries (a
geometry that is not a closed polygon, or a second shape for an identifier
in this reply or an earlier one of the run, gives its row none). A
boundary reply is a collection of features; each one's identifier is the
target's capability prefix and its identifier field, and its geometry text
is written with ``type`` and ``coordinates`` first. Only HTTP 204 is empty
without a header to check; every attempt records the status its reply
had.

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
capability versions). On the run's own thread, while it resolves, the
plan is re-made from the query: what the query owes is computed from the
query and the parent's resolution evidence
(:func:`cendat.contracts.obligations`), the intents are the query's (never
the parent's own account), and the columns are the live catalog's. The
parent's claims are reused only where they match exactly; a parent whose
ledger is not that computation, or whose claims the live catalog no longer
matches, is not narrowed into a different retrieval: the run ends
``FAILED`` with ``retry.incompatible`` ("run its query again"), nothing
sent. Every partition it would request must also lie inside a clause of
the query and every column be one the query asks for, in order. A parent
with no plan (cancelled before its plan was fixed, or a saved result
without a plan digest) is run afresh: the whole query, nothing else.
Chunks kept from the parent as fragments are for inspection only, never
joined again: a partition whose join did not stand is fetched again whole. A refused key in the parent's latest run stops the whole retry until
the key is replaced. Whether it was replaced is known only for a run this
engine remembers: for a result read from disk in a new process, or one
whose run the engine has forgotten, it cannot be known, so the retry is
allowed and sends once more (with the same key, if it is the same); a
second refusal ends it as before, and nothing keyed is sent after it. Boundaries still owed to rows
already held are asked for only for those rows' codes when every parent
of the partition is explicit (else for the whole partition). Budgets apply
as to a first run. A cancel keeps the chunks that arrived as fragments, and a
cancel while listing again keeps the parent's ledger, history and
provenance.

**Lifecycle.** One engine lock orders launches, previews and ``close()``. A
run is registered and its threads (run and event delivery) are started while
the lock is held, so ``close()`` sees either no trace of a launch or a launch
whose threads have started; a launch that finds the engine closed starts
nothing. A preview (:meth:`CoreEngine.plan`) registers itself the same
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
through :meth:`cendat.engine.run.RunControl.abort`. A transport that raises
:class:`~cendat.engine.work.SendDefect` stands for a defect in the send
path: the work in hand fails with that exception's message as its reason.
In ``plan()``, an internal failure (a ``SendDefect`` while resolving
included) raises the library's error, ``engine.internal``, as a run would
end with it; no message names a private class of the engine.

**The key.** ``plan()``, ``start()`` and ``retry()`` refuse a query in
which a key the engine holds occurs (``query.contains_key``), before
anything is planned or sent. The keys held can change while a run is
under way, so a run checks its query again when its result is to be
published, against every key held then (the engine's, its own, and those
of every other live run and preview): a hit ends it ``FAILED`` with
``query.contains_key``, its result closed and nothing published, whether
it was a fresh run, a retry or a run cancelled before its plan; redaction
still applies to everything else. Each run holds its credential in the engine's
:class:`~cendat.engine.credential.Redactor` until its thread ends. Every
reply of every kind (metadata, lookups, data, confirmations, boundaries) is
checked by :func:`~cendat.engine.credential.reply_echoes` against every key
the engine holds then (its current key, and the key of every run and
preview still alive), not only the run's own; one that repeats a key is
refused as the production transport refuses it: the work fails with
``credential_echo`` (metadata: the run fails with
``metadata.unavailable``), is not retried, and nothing of the reply is
kept. Everything the engine logs, and every failure (those in the coverage
included), partition reason, notice and event it stores or publishes, is
redacted against the keys held, every text field at any depth, by
:func:`~cendat.engine.credential.redact_record`. Whether a retry's key was
replaced is decided by comparing keyed fingerprints, so the engine keeps no
old credential once the runs that used it have ended, nor after
``close()``.
"""


from __future__ import annotations

import dataclasses
import hmac
import logging
import secrets
import threading
import traceback
from collections import OrderedDict
from typing import Any, Optional

from cendat.contracts import (
    CendatError,
    CredentialError,
    EngineSettings,
    OperationCancelled,
    Group,
    Plan,
    PlanPolicy,
    QueryError,
    RetrySelector,
    RunSettings,
    RunStateError,
    new_run_id,
    retry_scope_problems,
)
from cendat.contracts.errors import clipped, quoted
from cendat.contracts.query import planned_columns

from . import credential as K
from . import ledger as L
from .base import Engine, check_settings, check_what
from .clock import Clock, VirtualClock
from .credential import CancelToken, Credential, Redactor
from .dispatch import EventDispatcher
from .run import Run, RunControl
from .store import (
    Leasable,
    ResultLease,
    lease_result,
)
from .driver import _Driver
from .inflight import Wire
from .metadata import MetadataSource, QueryFacts
from .resolve import _Context, _Resolution
from .work import SentRequest, _CancelledBeforePlan, _internal_error, _issue

logger = logging.getLogger("cendat.engine")

#: How many finished runs' key fingerprints are remembered for retries.
FINGERPRINTS_KEPT = 1024
#: How many plans (from plan() and from runs of a query) start() can run.
PLANS_KEPT = 64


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


class CoreEngine(Engine):
    """The engine (see the module docstring), over a metadata source, a
    catalog and a transport.

    ``metadata`` says what the metadata holds for each query
    (:class:`~cendat.engine.metadata.MetadataSource`; provisional);
    ``catalog`` is the :class:`~cendat.contracts.catalog.Catalog` the engine
    offers and reads group members, attributes and the catalog generation
    from; ``transport`` is the :class:`~cendat.contracts.transport.Transport`
    every request goes through. ``clock`` defaults to a
    :class:`~cendat.engine.clock.VirtualClock`; ``dispatcher_options`` are
    passed to every run's :class:`~cendat.engine.dispatch.EventDispatcher`
    (capacity, pacing); ``wire`` counts the sends in flight
    (:class:`~cendat.engine.inflight.Wire`), shared with other engines when
    given (by default the wire of the transport, when it has one);
    ``run_ids`` makes each new run identifier (random by default; a fixed
    sequence makes a result byte-stable, for golden archives).
    """

    def __init__(self, metadata: MetadataSource, catalog: Any, transport: Any, credential: Optional[Credential] = None, *,
                 settings: EngineSettings = EngineSettings(), clock: Optional[Clock] = None,
                 dispatcher_options: Optional[dict] = None, wire: Optional[Wire] = None,
                 run_ids: Optional[Any] = None) -> None:
        if credential is not None and not isinstance(credential, Credential):
            raise TypeError("credential is a Credential or None")
        if not isinstance(settings, EngineSettings):
            raise TypeError("settings is an EngineSettings")
        if transport is None:
            raise TypeError("transport is a Transport")
        self._metadata = metadata
        self._credential = credential
        self._settings = settings
        self._clock = clock or VirtualClock()
        self._catalog = catalog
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
        #: The sends on the wire (see :class:`~cendat.engine.inflight.Wire`);
        #: shared with other engines when given.
        if wire is None:
            wire = getattr(transport, "wire", None)
        self.wire = wire if isinstance(wire, Wire) else Wire()
        #: Every request goes through this transport's ``send``.
        self._transport = transport
        self._dispatcher_options = dict(dispatcher_options or {})
        self._new_run_id = run_ids if run_ids is not None else new_run_id

    # -- interface -----------------------------------------------------------

    @property
    def catalog(self) -> Any:
        return self._catalog

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def transport(self) -> Any:
        """The transport every request goes through."""
        return self._transport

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

    def _refuse_keyed_query(self, query: Any) -> None:
        """Refuse a query in which any credential the engine holds occurs,
        anywhere (a name, a code, a filter's text), in any form
        :func:`~cendat.engine.credential.reply_echoes` finds: nothing is
        planned or sent, and the issue never repeats the value."""
        to_json = getattr(query, "to_json", None)
        if to_json is None:
            return
        with self._lock:
            current = self._credential
        keys = self._redactor.credentials() + ((current,) if current is not None else ())
        if keys and K.reply_echoes(keys, parsed=to_json()):
            raise QueryError(
                _issue(
                    "query.contains_key",
                    "The query contains the API key. A query must not contain the key's value: remove it from every "
                    "name, code and filter, and keep the key only where the engine asks for it.",
                )
            )

    def _snapshot_credential(self) -> Optional[Credential]:
        with self._lock:
            credential = self._credential
        if credential is None and self._metadata.requires_key:
            raise CredentialError(_issue("credential.missing", "Data requests need an API key and none is loaded.", field="key"))
        return credential

    def _facts(self, query: Any) -> QueryFacts:
        """What the metadata says about ``query``; ``SelectionError`` when
        the metadata source has nothing for it."""
        return self._metadata.facts(query)

    def _send_observer(self, query: Any) -> Any:
        """A callable told, just before each send of a run or planning call
        of ``query``, what the send is for in the engine's terms
        (``kind, target, path, codes, chunk``), or None. None here: a
        subclass may observe its sends."""
        return None

    def plan(self, query: Any, *, settings: RunSettings = RunSettings(), cancel: Optional[CancelToken] = None,
             on_event: Any = None) -> Plan:
        self._check_open()
        if not hasattr(query, "targets") or isinstance(query, Plan):
            raise QueryError(_issue("query.bad_value", "plan() takes a Query.", field="targets"))
        check_settings(settings)
        self._refuse_keyed_query(query)
        credential = self._snapshot_credential()
        facts = self._facts(query)
        run_id = self._new_run_id()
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
            ctx = _Context(self, run_id, facts, settings, credential, preview.token, emitter,
                           observe=self._send_observer(query))
            try:
                resolution = ctx.resolve()
                emitter.emit(PhaseChanged, phase="planning")
                plan = ctx.initial_plan(resolution)
            except _CancelledBeforePlan:
                if self._closed:  # cancelled by close()
                    raise _closed_engine() from None
                raise OperationCancelled(_issue("operation.cancelled", "Planning was cancelled.")) from None
            except CendatError:
                raise
            except Exception as exc:  # noqa: BLE001 - an internal failure is the library's error
                # As a run ends with it: ``engine.internal``, the class only
                # (never a private one), the traceback in the log.
                self._log_internal(f"cendat: planning {run_id} stopped by an internal error", exc)
                raise _internal_error(exc, "planning") from None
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
        self._refuse_keyed_query(query)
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
        if version != policy.version or capability != self._metadata.capability_version:
            raise RunStateError(
                _issue(
                    "retry.incompatible",
                    f"This result was made by planner policy {quoted(version)} and capability map {quoted(capability)}; "
                    f"this retry would plan by {quoted(policy.version)} and {quoted(self._metadata.capability_version)}. Run its query again instead.",
                )
            )
        settings = dataclasses.replace(settings, plan=policy)
        self._refuse_keyed_query(result.query)
        credential = self._snapshot_credential()
        key_replaced = self._key_replaced(result.run_id, credential)
        # The lease keeps the parent's rows valid from here until the retry
        # ends, whatever the caller does with the parent meanwhile.
        lease = lease_result(result)
        try:
            needs = None
            if result.plan_digest is not None:
                # Worked out here so that a selector naming partitions the
                # result does not hold is refused at once; the run works it
                # out again, fetching too what the re-made plan does not
                # accept of the result.
                needs = L.retry_needs(result.coverage, which, key_replaced=key_replaced)
            return self._launch(result.query, settings, on_event, credential, parent=result, needs=needs, lease=lease,
                                which=which, key_replaced=key_replaced)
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
            # The columns the retry plans with are the live catalog's.
            columns[t] = [c.name for c in self._facts(query).targets[t].columns]
            target = query.targets[t]
            try:
                members = None
                if isinstance(target.measures, Group):
                    members = self._catalog.group_schema(target.product, target.measures.name, cancel=cancel).names
                attributes = ()
                if query.options.attributes and not isinstance(target.measures, Group):
                    records = {r.name: r for r in self._catalog.variables(target.product, cancel=cancel)}
                    attributes = [a for n in target.measures.names if n in records for a in records[n].attributes]
                allowed[t] = tuple(name for name, _ in planned_columns(query, t, members=members, attributes=tuple(attributes)))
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
                    f"({clipped(problems[0])}). It can still be read; run its query again instead.",
                )
            )

    def _launch(self, query: Any, settings: RunSettings, on_event: Any, credential: Optional[Credential], *,
                plan: Optional[Plan] = None, resolution: Optional[_Resolution] = None, parent: Any = None,
                needs: Any = None, lease: Optional[ResultLease] = None, which: RetrySelector = RetrySelector(),
                key_replaced: bool = True) -> Run:
        control = RunControl(
            self._new_run_id(),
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
                         needs=needs, lease=lease, which=which, key_replaced=key_replaced)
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
        """Called with every send the engine makes, before it is sent.
        Nothing here: a subclass may record its sends."""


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
