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
take no time). No thread of the engine sleeps: a run's thread
parks on one mailbox (:mod:`cendat.engine.inflight`), woken by the outcomes
of its attempts, by the engine's one timer (:mod:`cendat.engine.clock`) and
by its cancel.

**The metadata.** What the metadata says about a query (its columns,
wildcard parents, identifier layout, boundary capability, identifiers, the
listings that cannot be made and the column each listing asks for) comes
from the metadata source, read once by each run, retry and preview, with
its own cancel token: a cancel while the source reads ends it as a cancel
before its plan does. The engine
:func:`~cendat.engine.factory.create_engine` makes reads it from the real
catalog (:class:`~cendat.engine.catalog_source.CatalogMetadata`, which
checks every name of the query against one generation of the catalog);
the test kit's scripted source says what a scenario says. The catalog
generation the facts were read from (or, for a source that reads none, the
catalog's generation when they were read) is the generation the resolved
query, the plan, the result and a retry record, whatever refresh comes
while the run goes on.

Resolution has the metadata (for a source that reads the service's
metadata itself, nothing more is sent; for a scripted one, a
``geography.json`` request per product through the transport stands for
that read: a service that cannot answer it stops the run), then walks each
target's geography (:func:`cendat.contracts.scope_walk.walk`),
its listings sent through the transport; the evidence of what was resolved is kept on the result. The
coverage it publishes is built only by
:func:`cendat.engine.ledger.derive_coverage`, from what the query owes
(:func:`cendat.contracts.obligations`); before a result is published its
ledger is checked against that computation and its stored rows against its
ledger (:func:`cendat.engine.ledger.ledger_problems`,
:func:`cendat.engine.ledger.rows_problems`). A listing the metadata says
cannot be made (:attr:`~cendat.engine.metadata.TargetFacts.unlistable`) is
answered so from the metadata, nothing sent.

What it covers: missing codes in a batch (the partition is split; each
missing code is confirmed on its own), a named place a wildcard leaf
expects that its reply did not show (checked by a request of its own for
the same leaf), subdividing an over-long batch, codes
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

**In flight.** Each attempt is a send on the engine's register
(:mod:`cendat.engine.supervisor`) from before ``Transport.send`` is entered
until it returns or raises, and that register's count of sends is what the
engine's shared limit (``EngineSettings.max_in_flight``) is checked
against. Every place is given by one queue
(:mod:`cendat.engine.scheduler`), in turn among the runs, previews, key
checks and the catalog's fetches, together with room for the reply; an
attempt waits there while there is none, or while its host asked for a
pause. The send
runs on a thread of its own, and its outcome is posted to the run's
mailbox (:class:`cendat.engine.inflight.Mailbox`). A run that is cancelled stops waiting at once (the
attempt is ``cancelled``); a send that has been on the wire for the run's
``RunSettings.deadline`` on the engine's clock is given up on as a timeout
(``connection_error``, retried by the work's ordinary rules). Either way
the send *lingers*: it keeps its place, and is reported by ``close()``,
until it really returns; what it returns then is discarded. One timer per
engine (:class:`cendat.engine.clock.Timers`) wakes the run at a deadline.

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
the parent's own account), and the columns are the retry's own facts' (read
once, from the catalog's present generation). The
parent's claims are reused only where they match exactly; a parent whose
ledger is not that computation, or whose claims those facts no longer
match, is not narrowed into a different retrieval: the run ends
``FAILED`` with ``retry.incompatible`` ("run its query again"), nothing
sent. Every partition it would request must also lie inside a clause of
the query and every column be one the query asks for, in order. A parent
whose resolution was cancelled before it reached a plan runs afresh.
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

**Lifecycle.** One supervisor per engine
(:class:`~cendat.engine.supervisor.Supervisor`; open, closing, closed)
holds the register of everything the engine owns while it works: run
threads, event delivery, previews, sends (lingering ones included), its
timer and the cancel-callback helper. Admission is one decision:
``start``, ``retry`` and ``plan`` register what they need and are admitted
in one step while the engine is open, and are refused (``run.bad_state``)
once ``close()`` has begun, as is ``set_credential``. Threads are made and
started after registration, outside every lock: a start that is slow leaves
its entry for ``close()`` to report; until a thread has taken its activity
over, a failure (making the thread, subscribing to a cancel token, arming
the timer, starting it) or an interruption ends the activity and gives back
what it held (a run ends ``FAILED``, ``engine.internal``; a send its place
and its hold on the key), and once it has, only the thread ends it
(:class:`~cendat.engine.supervisor.Handoff`). A preview is registered
before its first act (reading the metadata), and its plan is returned only
through one decision taken while the engine is still open (a close that
began first wins: ``run.bad_state``). Each activity ends itself when it
truly ends: the last act of its thread, the return of its send or of its
``plan()`` call. ``close()`` fixes its deadline first, stops admission and,
in the same step, reserves the helper that runs cancel callbacks (so the
engine cannot be closed before that helper has ended), releases the
engine's own key (nothing more can be sent with it), sets every cancel flag
at once (waking at once what only waits on one), runs any other callback on
the helper so a blocking callback cannot consume the timeout, then waits,
without holding any lock, for the register to empty, never for the
caller's own activity, and joins the threads that are returning. It returns the names of everything still registered at its
deadline, and of any of those threads still alive; the register survives,
so a later ``close()`` reports what is outstanding then, and the engine is
closed only once the register is empty and every thread it started has
returned (one whose start was taken back included). Closed is final.
Whoever registers an activity owns it, from the registration on, until its
thread has taken it over: every step between (preparing a send, holding
its key, subscribing to a cancel, arming the timer, setting delivery's
hooks, making the hand-over) is inside one cleanup, so a failure at any of
them leaves nothing registered. A retry's lease on its parent travels the
same way: the launch releases it until the run's thread has taken the run
over, and only the thread after that. ``Run.cancel()`` sets the flag and
wakes what waits; anything more is run on a helper. A run's key is
held for redaction until its thread and its delivery have ended, and a
send's until it returns.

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
    ProductRef,
    QueryError,
    Request,
    RetrySelector,
    RunSettings,
    RunStateError,
    new_run_id,
    retry_scope_problems,
)
from cendat.contracts.errors import clipped, quoted
from cendat.contracts.query import planned_columns
from cendat.contracts.transport import SendContext, SendTrace

from . import credential as K
from . import ledger as L
from .base import Engine, KeyCheck, check_settings, check_what
from .budget import allowance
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
from .inflight import AttemptCancel, Mailbox, SendNotHandedOver, bare, send_one
from .metadata import MetadataSource, QueryFacts
from .permit import Turn, permit_of, put_down
from .resolve import _Context, _evidence, _Resolution, key_error
from .scheduler import Want
from .supervisor import Activity, Handoff, Supervisor, SupervisorClosing
from .work import SentRequest, _Cancelled, _CancelledBeforePlan, _internal_error, _issue

logger = logging.getLogger("cendat.engine")

#: How many finished runs' key fingerprints are remembered for retries.
FINGERPRINTS_KEPT = 1024
#: How many plans (from plan() and from runs of a query) start() can run.
PLANS_KEPT = 64
#: How long, in seconds, plan() waits for its event delivery to finish
#: before it returns.
PREVIEW_DELIVERY_WAIT = 5.0
#: The name of the activity (and thread) that runs cancel callbacks for
#: close().
HELPER_NAME = "cendat-cancel-callbacks"
#: The one request a key check sends (:meth:`CoreEngine.check_credential`):
#: the name of one state in a product the service keeps.
KEY_CHECK_REQUEST = Request(endpoint="data", product=ProductRef(dataset="acs/acs5", vintage=2022), get=("NAME",),
                            for_=("state", ("44",)))
#: Its name on the engine's register, and the run its trace names.
KEY_CHECK_NAME = "cendat-send-key-check-1"
KEY_CHECK_RUN = "key-check"
#: How long, in seconds, a key check waits for its answer by default.
KEY_CHECK_TIMEOUT = 15.0
#: Why a key check whose time was over before its send was made is unchecked.
_TIMED_OUT = "The check timed out before it was sent."
#: The most bytes its reply may hold (the answer is one row).
KEY_CHECK_BYTES = 64 * 1024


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
    (:class:`~cendat.engine.metadata.MetadataSource`); ``catalog`` is the
    :class:`~cendat.contracts.catalog.Catalog` the engine offers (its
    generation is read only for a source that gives none with its facts);
    ``transport`` is the :class:`~cendat.contracts.transport.Transport`
    every request goes through. ``clock`` defaults to a
    :class:`~cendat.engine.clock.VirtualClock`; ``dispatcher_options`` are
    passed to every run's :class:`~cendat.engine.dispatch.EventDispatcher`
    (capacity, pacing); ``run_ids`` makes each new run identifier (random by default; a fixed
    sequence makes a result byte-stable, for golden archives).
    ``supervisor``: the register to use, shared with the catalog (its own
    when None, with the limit ``settings.max_in_flight``); ``closes``:
    functions the engine calls once, when a ``close()`` finds nothing of it
    outstanding (what it was given to own). An engine over the real
    services is made by :func:`~cendat.engine.factory.create_engine`.
    """

    def __init__(self, metadata: MetadataSource, catalog: Any, transport: Any, credential: Optional[Credential] = None, *,
                 settings: EngineSettings = EngineSettings(), clock: Optional[Clock] = None,
                 dispatcher_options: Optional[dict] = None, run_ids: Optional[Any] = None,
                 supervisor: Optional[Supervisor] = None, closes: tuple = ()) -> None:
        if credential is not None and not isinstance(credential, Credential):
            raise TypeError("credential is a Credential or None")
        if not isinstance(settings, EngineSettings):
            raise TypeError("settings is an EngineSettings")
        if transport is None:
            raise TypeError("transport is a Transport")
        if supervisor is not None and not isinstance(supervisor, Supervisor):
            raise TypeError("supervisor is a Supervisor or None")
        if not all(callable(c) for c in closes):
            raise TypeError("closes holds functions of no arguments")
        self._metadata = metadata
        self._credential = credential
        self._settings = settings
        self._clock = clock or VirtualClock()
        clock = self._clock
        self._catalog = catalog
        self._lock = threading.Lock()  # credentials, plans, fingerprints, the runs listed
        self._limit_lock = threading.RLock()  # held across one whole change of the limit on sends
        self._limit_changes = 0
        #: Everything the engine owns while it works, and admission: its
        #: own, or one it shares (with its catalog, whose fetches and sends
        #: then count against the same limit on sends in flight).
        self._supervisor = (supervisor if supervisor is not None
                            else Supervisor(settings.max_in_flight, settings.bytes_in_flight))
        #: Who every key check is in the queue for places to send.
        self._key_checks = self._supervisor.grants.requester("a key check", clock=clock)
        #: What the engine was given to own and closes once nothing of it is
        #: outstanding (the transport ``create_engine`` made), each once.
        self._closes = list(closes)
        #: The one queue of timed waits (deadlines and backoffs) on the
        #: engine's clock, shared with a catalog on the same register.
        self._timers = self._supervisor.timers(clock)
        self._runs: dict = {}  # run id -> (control, its run activity)
        self._plans: list = []
        self._redactor = Redactor()
        self._release_current = self._redactor.hold(credential)
        self._salt = secrets.token_bytes(32)
        self._fingerprints: OrderedDict = OrderedDict()  # run id -> key fingerprint (or None)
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

    @property
    def supervisor(self) -> Supervisor:
        """The register of everything the engine owns while it works
        (:class:`~cendat.engine.supervisor.Supervisor`): for tests and
        diagnostics."""
        return self._supervisor

    def in_flight(self) -> int:
        """How many sends are on the engine's register now, lingering ones
        included: the count its limit is checked against."""
        return self._supervisor.count("send")

    @property
    def sends_in_flight(self) -> int:
        """How many requests are in flight now, across every run, preview,
        key check and catalog fetch sharing the engine's register (lingering
        sends included). A cheap read, safe from any thread."""
        return self._supervisor.count("send")

    @property
    def sends_limit(self) -> int:
        """The most requests that may be in flight at once, shared by
        everything :attr:`sends_in_flight` counts."""
        return self._supervisor.send_limit

    @put_down
    def set_sends_limit(self, limit: int) -> None:
        """Change :attr:`sends_limit`: see
        :meth:`cendat.engine.Engine.set_sends_limit`. A turn of the caller's
        is put aside meanwhile: the transport's code, and the callbacks it
        calls, run here."""
        limit = EngineSettings(max_in_flight=limit).max_in_flight  # refuses what the setting refuses
        self._check_open()
        # A transport that keeps a limit of its own for each host, started at
        # the engine's, moves it along, and first: the look that follows
        # reads it. Both are one change: another begins once it is made. A
        # callback of the transport's may make one of its own from inside this
        # one, which is later, and stands.
        with self._limit_lock, self._supervisor.grants.counted():
            self._limit_changes += 1
            change = self._limit_changes
            move = getattr(self._transport, "set_max_in_flight", None)
            if move is not None:
                self._supervisor.grants.refit(self._transport, move, limit)
            if change == self._limit_changes:
                self._supervisor.set_send_limit(limit)

    def _check_room(self, settings: RunSettings) -> None:
        """Refuse a run that was given limits the engine's own on bytes in
        flight could never hold (:func:`cendat.engine.budget.allowance`): all the
        bodies they let it keep, and one more being read. Limits nobody gave are
        lowered to what the engine has. So no run ever waits for room there will
        never be."""
        allowance(settings.budgets, self._supervisor.grants.bytes.limit)

    def _credential_now(self) -> Optional[Credential]:
        """The engine's key now (None when none is set, and after
        ``close()``): what a catalog made by
        :func:`~cendat.engine.factory.create_engine` sends when it lists
        codes."""
        with self._lock:
            return self._credential

    def set_credential(self, credential: Optional[Credential]) -> None:
        if credential is not None and not isinstance(credential, Credential):
            raise TypeError("credential is a Credential or None")
        with self._lock:
            # Read under the lock close() releases the key under: a key set
            # here is either refused or released by close().
            if not self._supervisor.is_open:
                raise _closed_engine()
            self._release_current()
            self._credential = credential
            self._release_current = self._redactor.hold(credential)

    @property
    def redactor(self) -> Redactor:
        """The credentials in use, for redacting text."""
        return self._redactor

    @property
    def has_credential(self) -> bool:
        """Whether the engine holds a key of its own now: see
        :attr:`cendat.engine.Engine.has_credential`."""
        return self._credential_now() is not None

    def holds_key(self, text: Any) -> bool:
        """Whether ``text`` holds a key this engine holds: see
        :meth:`cendat.engine.Engine.holds_key`. The keys are those its
        redactor holds now (the engine's own key, and every key a run,
        preview or key check still in progress holds), found as
        :meth:`~cendat.engine.credential.Redactor.occurs_in` finds them."""
        try:
            return bool(self._redactor.occurs_in(text))
        except Exception:  # noqa: BLE001 - never raises: a text that cannot be searched counts as holding a key
            return True

    def owns_thread(self, thread: Optional[threading.Thread] = None) -> bool:
        """Whether ``thread`` (the calling thread when None) is one this
        engine started and that has not ended: see
        :meth:`cendat.engine.Engine.owns_thread`. The engine's threads are
        those on its register's list of thread lives
        (:meth:`~cendat.engine.supervisor.Supervisor.lives`): every thread
        it starts, and every thread its catalog starts when the catalog
        shares its register (as :func:`~cendat.engine.factory.create_engine`
        makes it), is put there by the call that starts it, and leaves once
        it has returned."""
        if thread is None:
            thread = threading.current_thread()
        elif not isinstance(thread, threading.Thread):
            raise TypeError("thread is a threading.Thread or None")
        return any(life.thread is thread for life in self._supervisor.lives())

    def turn(self, *, cancel: Optional[CancelToken] = None) -> Turn:
        """See :meth:`cendat.engine.Engine.turn`."""
        return permit_of(self._timers).turn(cancel, lent=True)

    def catalog_scan(self, *, cancel: Optional[CancelToken] = None) -> Any:
        """A short-lived reader of the catalog's metadata for bulk consumers
        (:class:`~cendat.engine.catalog_scan.CatalogScan`): see
        :meth:`cendat.engine.Engine.catalog_scan`. The engine's catalog must
        be a :class:`~cendat.engine.catalog.MetadataCatalog` on the engine's
        own register (as :func:`~cendat.engine.factory.create_engine` makes
        it); any other is ``MetadataUnavailableError``."""
        from cendat.contracts import MetadataUnavailableError

        from .catalog import MetadataCatalog
        from .catalog_scan import CatalogScan

        self._check_open()
        if not isinstance(self._catalog, MetadataCatalog):
            raise MetadataUnavailableError(_issue("metadata.unavailable", "This engine's catalog cannot be scanned: it "
                                                  "does not read the service's metadata."))
        return CatalogScan(self._catalog, cancel=cancel, supervisor=self._supervisor)

    @put_down
    def check_credential(self, credential: Optional[Credential] = None, *, cancel: Optional[CancelToken] = None,
                         timeout: float = KEY_CHECK_TIMEOUT) -> KeyCheck:
        """Whether the service accepts ``credential`` (the engine's own key
        when None): see :meth:`cendat.engine.Engine.check_credential`.

        The request is :data:`KEY_CHECK_REQUEST`: the name of one state in
        the American Community Survey 5-year estimates of 2022, a product
        the service keeps, answered in one row of about fifty bytes. The
        service checks the key before it answers a data request, so a
        reply with data (or a table without rows) means the key was
        accepted, a key refusal that it was refused, and anything else (no
        reply, a timeout, an error page) that it could not be checked. The
        send is ``cendat-send-key-check-1`` on the engine's register, under
        its limit on sends in flight. ``timeout`` (seconds,
        :data:`KEY_CHECK_TIMEOUT` by default) is its deadline on the
        engine's clock, one instant fixed as the call begins: the wait for a
        place, and for the end of a pause its host asked for, is part of it,
        and the transport is given what is left of it. When it passes before
        the send is dispatched, nothing is sent; when it passes afterwards, the
        check is given up as a cancelled one is, and the send leaves the
        register when the transport, held to the same deadline, returns
        (``unchecked``, "timed out", in both). A cancel (the
        caller's, or ``close()``'s) stops the wait at once, and the send
        lingers on the register until it returns."""
        self._check_open()
        if credential is not None and not isinstance(credential, Credential):
            raise TypeError("credential is a Credential or None")
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout != timeout or timeout <= 0
                or timeout == float("inf")):
            raise TypeError("timeout is a positive, finite number of seconds")
        ends_at = self._clock.monotonic() + float(timeout)  # one instant, whatever the time goes to
        key = credential if credential is not None else self._credential_now()
        if key is None:
            raise CredentialError(_issue("credential.missing", "There is no API key to check.", field="key"))
        token = CancelToken()
        unlink: Any = lambda: None  # noqa: E731
        release: Any = lambda: None  # noqa: E731
        try:
            if cancel is not None:
                unlink = cancel.on_cancel(token.cancel)
            # Held while the request is out: a reply or a log line that
            # repeats it is refused or redacted, as for a run's key.
            release = self._redactor.hold(key)
            with self._timers.joined("a key check"):
                verdict, value = self._checked(key, token, ends_at)
        finally:
            _quietly(release)
            _quietly(unlink)
        return _key_check(verdict, value)

    def _checked(self, key: Credential, token: CancelToken, ends_at: float) -> tuple:
        """The one send of a key check, over by ``ends_at`` on the clock:
        its verdict and value, as :func:`_key_check` reads them. ``unsent``:
        why it was never made."""
        grants = self._supervisor.grants
        attempt = AttemptCancel(token)
        want = Want(KEY_CHECK_NAME, cancel=attempt, ceiling=KEY_CHECK_BYTES,
                    host=grants.host(self._transport, KEY_CHECK_REQUEST, self._clock))
        while True:
            try:
                grant = grants.wait(self._key_checks, want, self._timers, ends_at=ends_at)
            except (_Cancelled, SupervisorClosing):
                return "unsent", "The check was cancelled before it was sent."
            if grant is None:
                return "unsent", _TIMED_OUT
            carried = False
            try:
                left = ends_at - self._clock.monotonic()
                if left <= 0:
                    return "unsent", _TIMED_OUT
                context = SendContext(credential=key, timeout=min(RunSettings().timeout, left), deadline=left,
                                      max_reply_bytes=KEY_CHECK_BYTES, cancel=attempt, held=self._redactor.credentials,
                                      trace=SendTrace(run=KEY_CHECK_RUN, attempt=1, kind="data"))
                call = _KeyCheckCall(self._transport, context)
                carried = True  # from its entry _carry owns the send
                try:
                    verdict, value = self._carry(grant.activity, call, token, ends_at, key, token=attempt, grant=grant)
                except RuntimeError:
                    return "unsent", "The check could not be sent."
            finally:
                if carried:
                    grant.let_go()
                else:
                    grant.abandon()
            if verdict == "deadline" and not call.sent:
                return "unsent", _TIMED_OUT
            if verdict != "paused":
                return verdict, value
            want.place = grant.place  # its host asked for a pause meanwhile: it waits again, where it stood

    def _check_open(self) -> None:
        """A first, early refusal; admission itself is the supervisor's one
        decision (:meth:`Supervisor.admit`)."""
        if not self._supervisor.is_open:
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

    def _facts(self, query: Any, *, cancel: Optional[CancelToken] = None) -> QueryFacts:
        """What the metadata says about ``query``, read once by each run,
        retry or preview with its own cancel token; ``SelectionError`` when
        the metadata source has nothing for it, the source's own error when
        it cannot read the metadata, ``OperationCancelled`` when ``cancel``
        is cancelled meanwhile."""
        return self._metadata.facts(query, cancel=cancel)

    def _send_observer(self, query: Any) -> Any:
        """A callable told, just before each send of a run or planning call
        of ``query``, what the send is for in the engine's terms
        (``kind, target, path, codes, chunk``), or None. None here: a
        subclass may observe its sends."""
        return None

    @put_down
    def plan(self, query: Any, *, settings: RunSettings = RunSettings(), cancel: Optional[CancelToken] = None,
             on_event: Any = None) -> Plan:
        """Resolve ``query`` and return its plan (see
        :meth:`cendat.engine.Engine.plan`). The call is a ``preview`` on the
        engine's register from before its first act (reading the metadata)
        until it returns or raises, whatever happens. Before it returns or
        raises, it waits up to :data:`PREVIEW_DELIVERY_WAIT` seconds for its
        event delivery to finish (a callback that blocks longer is left to
        finish on its own, and ``close()`` reports it).

        A listing of places that resolving needed and could not read is a
        ``plan.lookup_failed`` warning of the plan, and the requests under it
        are not counted (``summary().lookups_failed``). A key the service
        refused while listing, or demanded when the engine holds none, raises
        ``CredentialError`` (``credential.invalid``, ``credential.missing``)."""
        self._check_open()
        if not hasattr(query, "targets") or isinstance(query, Plan):
            raise QueryError(_issue("query.bad_value", "plan() takes a Query.", field="targets"))
        check_settings(settings)
        self._check_room(settings)
        run_id = self._new_run_id()
        token = CancelToken()
        preview: Optional[Activity] = None
        dispatcher: Optional[EventDispatcher] = None
        unlink = release_credential = lambda: None  # noqa: E731
        me: Any = None
        ctx: Optional[_Context] = None
        try:
            from cendat.contracts import PhaseChanged, PlanReady, RunStarted

            # Admitted before any work, inside the call's one cleanup: a
            # close() that begins from here on reports the preview until it
            # has returned or raised, and the preview ends whatever happens.
            (preview,) = self._supervisor.admit(
                ("preview", f"cendat-plan-{run_id}", token, threading.current_thread()), run_id=run_id
            )
            preview.running()
            me = self._timers.join(preview.name)
            me.bind()
            unlink = cancel.on_cancel(token.cancel) if cancel is not None else unlink
            self._refuse_keyed_query(query)
            credential = self._snapshot_credential()
            try:
                facts = self._facts(query, cancel=token)
            except OperationCancelled:
                if not token.cancelled:
                    raise
                if not self._supervisor.is_open:  # cancelled by close()
                    raise _closed_engine() from None
                raise OperationCancelled(_issue("operation.cancelled", "Planning was cancelled.")) from None
            options = dict(self._dispatcher_options)
            options.setdefault("redact", self._redactor.redact)
            try:
                dispatcher = EventDispatcher(run_id, on_event, start=False, **options)
            except (RuntimeError, MemoryError) as exc:  # its thread cannot be made: the library's error
                self._log_internal(f"cendat: planning {run_id} could not make its event delivery", exc)
                raise _internal_error(exc, "planning") from None
            if dispatcher.thread is not None:
                # A close() that began since the preview was admitted wins.
                (events,) = self._supervisor.admit(("events", dispatcher.thread.name, None, dispatcher.thread),
                                                   run_id=run_id)
                try:
                    dispatcher.on_enter(events.running)
                    dispatcher.on_exit(events.end)
                    dispatcher.track(self._supervisor.life())
                except BaseException:
                    events.end()  # its hooks could not be set: nothing will end it
                    raise
            emitter = _Emitter(run_id, dispatcher, self._clock)
            release_credential = self._redactor.hold(credential)
            # Delivery may outlive the call: what it logs stays redacted.
            dispatcher.when_stopped(self._redactor.hold(credential))
            try:
                dispatcher.start()  # outside every lock
            except Exception as exc:  # noqa: BLE001 - the library's error, never a thread error
                self._log_internal(f"cendat: planning {run_id} could not start its event delivery", exc)
                raise _internal_error(exc, "planning") from None
            emitter.emit(RunStarted, query_digest=query.digest())
            emitter.emit(PhaseChanged, phase="resolving")
            ctx = _Context(self, run_id, facts, settings, credential, token, emitter,
                           observe=self._send_observer(query))
            try:
                resolution = ctx.resolve()
                emitter.emit(PhaseChanged, phase="planning")
                # A key refused (or demanded) while listing is the user's to
                # fix: nothing planned under it can be believed.
                refused = key_error(resolution.lookups, ctx.credential)
                if refused is not None:
                    raise refused
                plan = ctx.initial_plan(resolution)
            except _CancelledBeforePlan:
                if not self._supervisor.is_open:  # cancelled by close()
                    raise _closed_engine() from None
                raise OperationCancelled(_issue("operation.cancelled", "Planning was cancelled.")) from None
            except CendatError:
                raise
            except Exception as exc:  # noqa: BLE001 - an internal failure is the library's error
                # As a run ends with it: ``engine.internal``, the class only
                # (never a private one), the traceback in the log.
                self._log_internal(f"cendat: planning {run_id} stopped by an internal error", exc)
                raise _internal_error(exc, "planning") from None
            self._remember(plan, resolution)
            # The one decision that publishes the plan: a close() that began
            # before it wins, and the plan is never returned.
            if not self._supervisor.commit(preview):
                raise _closed_engine()
            emitter.emit(
                PlanReady,
                intents=len(plan.intents),
                work=len(plan.work),
                requests_exact=plan.estimates.requests_exact,
                requests_estimated=plan.estimates.requests_estimated,
                warnings=plan.warnings,
            )
        finally:
            # Each step runs whatever the one before did; the preview's end
            # is the call's last act, whatever happens (an interruption, an
            # unsubscribe that raises).
            try:
                try:
                    try:
                        unlink()
                    finally:
                        # Before the wait for its events: nothing it does from
                        # here holds a virtual clock back.
                        try:
                            if ctx is not None:
                                ctx.close()
                        finally:
                            if me is not None:
                                me.leave()
                finally:
                    try:
                        release_credential()
                    finally:
                        if dispatcher is not None:
                            try:
                                dispatcher.close()
                            finally:
                                dispatcher.join(PREVIEW_DELIVERY_WAIT)
            finally:
                if preview is not None:
                    preview.end()
        return plan

    @put_down
    def check(self, query: Any, *, cancel: Optional[CancelToken] = None) -> tuple:
        """Every problem of ``query`` found without the key (see
        :meth:`cendat.engine.Engine.check`): the metadata's facts read as
        :meth:`plan` reads them, every ``SelectionError`` issue kept, and the
        scope's misfits beside them. A ``preview`` on the engine's register
        from its first act until it returns or raises; nothing keyed is
        sent, and no key is needed."""
        from cendat.contracts import ScopeError, SelectionError, intents_for

        self._check_open()
        if not hasattr(query, "targets") or isinstance(query, Plan):
            raise QueryError(_issue("query.bad_value", "check() takes a Query.", field="targets"))
        token = CancelToken()
        activity: Optional[Activity] = None
        unlink = lambda: None  # noqa: E731
        try:
            (activity,) = self._supervisor.admit(
                ("preview", f"cendat-check-{secrets.token_hex(4)}", token, threading.current_thread()))
            activity.running()
            unlink = cancel.on_cancel(token.cancel) if cancel is not None else unlink
            try:
                self._refuse_keyed_query(query)
            except QueryError as exc:
                return tuple(exc.issues)  # nothing is read for a query that holds the key
            issues: list = []
            facts = None
            try:
                facts = self._facts(query, cancel=token)
            except SelectionError as exc:
                issues.extend(exc.issues)
            except OperationCancelled:
                if token.cancelled and not self._supervisor.is_open:  # cancelled by close()
                    raise _closed_engine() from None
                raise OperationCancelled(_issue("operation.cancelled", "The check was cancelled.")) from None
            if token.cancelled:
                if not self._supervisor.is_open:
                    raise _closed_engine()
                raise OperationCancelled(_issue("operation.cancelled", "The check was cancelled."))
            if facts is not None:
                # As planning refuses metadata that repeats a key.
                with self._lock:
                    credential = self._credential
                _Context(self, "check", facts, RunSettings(), credential, token, None).check_metadata(facts.columns)
            try:
                intents_for(query)
            except ScopeError as exc:
                issues.extend(exc.issues)
            # As a preview publishes its plan: a close() that began before
            # the answer is returned wins, whether or not it has set this
            # check's token yet.
            if not self._supervisor.commit(activity):
                raise _closed_engine()
            return tuple(issues)
        finally:
            try:
                unlink()
            finally:
                if activity is not None:
                    activity.end()

    @put_down
    def start(self, what: Any, *, settings: RunSettings = RunSettings(), on_event: Any = None) -> Run:
        """Start a run (see :meth:`cendat.engine.Engine.start`); returns its
        handle at once.

        A run whose thread cannot be made or started ends ``FAILED``
        (``engine.internal``): with ``on_event``, its events are
        ``RunStarted`` then ``RunFinished`` when the delivery thread could
        start. When the delivery thread itself cannot be started, nothing
        can be delivered: the callback is never called, and the caller
        learns of it from the run, which is ``FAILED`` at once
        (:meth:`Run.result` raises ``engine.internal``). A handle that
        cannot be made at all (its delivery thread cannot be made) is
        ``engine.internal`` raised here. A start interrupted
        (``KeyboardInterrupt`` and the like) raises the interruption: the
        run is then either ``FAILED`` and off the register, or, if its
        thread had already taken it over, goes on and ``close()`` cancels
        it."""
        self._check_open()
        check_what(what)
        check_settings(settings)
        self._check_room(settings)
        if settings.plan.version != PlanPolicy().version or (isinstance(what, Plan) and what.policy.version != PlanPolicy().version):
            raise RunStateError(_issue("retry.incompatible", "This planner policy version is unsupported. Use the current policy."))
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

    @put_down
    def retry(self, result: Any, *, which: RetrySelector = RetrySelector(), settings: Optional[RunSettings] = None,
              on_event: Any = None) -> Run:
        """Retry selected work. Request values come from the validated
        query, the engine's present facts and fresh discovery, never from
        saved execution evidence. Even a boundary-only retry walks the
        affected targets again, without fetching data.
        """
        self._check_open()
        if not isinstance(which, RetrySelector):
            raise QueryError(_issue("settings.out_of_range", "which is a RetrySelector.", field="settings"))
        settings = check_settings(settings if settings is not None else RunSettings())
        self._check_room(settings)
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
        current = PlanPolicy().version
        if version != current or version != policy.version or capability != self._metadata.capability_version:
            raise RunStateError(
                _issue(
                    "retry.incompatible",
                    f"This result was made by planner policy {quoted(version)} and capability map {quoted(capability)}; "
                    f"this retry would plan by {quoted(policy.version if version == current else current)} and {quoted(self._metadata.capability_version)}. Run its query again instead.",
                )
            )
        settings = dataclasses.replace(settings, plan=policy)
        self._refuse_keyed_query(result.query)
        credential = self._snapshot_credential()
        key_replaced = self._key_replaced(result.run_id, credential)
        # The lease keeps the parent's rows valid from here until the retry
        # ends, whatever the caller does with the parent meanwhile.
        lease = lease_result(result)
        owner: list = []  # _launch says here that the lease is now its own
        try:
            needs = None
            if result.resolution.finished:
                # Worked out here so that a selector naming partitions the
                # result does not hold is refused at once; the run works it
                # out again, fetching too what the re-made plan does not
                # accept of the result.
                needs = L.retry_needs(result.coverage, which, key_replaced=key_replaced)
            # The lease travels with the run from here: _launch releases it
            # on every path before the run's thread has taken the run over,
            # and the thread from then on. A start interrupted after the
            # thread took over raises here, and the lease is not ours.
            return self._launch(result.query, settings, on_event, credential, parent=result, needs=needs, lease=lease,
                                which=which, key_replaced=key_replaced, lease_owner=owner)
        except BaseException:
            if not owner:
                lease.release()
            raise

    def _remember(self, plan: Plan, resolution: Any) -> None:
        """Remember a plan this engine made, so that start() can run it."""
        with self._lock:
            if not self._supervisor.is_open:
                return
            self._plans.append((plan, resolution))
            del self._plans[:-PLANS_KEPT]

    def _check_retry_scope(self, result: Any, needs: Any, lease: ResultLease, facts: QueryFacts) -> None:
        """Refuse a retry that would request something the result's own
        query does not ask for: a partition outside every clause that
        applies to its target, or columns other than the query's. Neither the
        ledger nor the stored columns are trusted to say so. The columns the
        retry plans with, and the group members and attribute columns the
        query's columns are computed from, are the retry's ``facts``: read
        once, from one generation of the catalog."""
        query = result.query
        by_id = {pc.id: pc.partition for pc in result.coverage.partitions}
        wanted = [by_id[pid] for pid in tuple(needs.data) + tuple(needs.geometry)]
        targets = sorted({by_id[pid].target for pid in needs.data})
        evidence = _evidence(facts)
        columns, allowed = {}, {}
        for t in targets:
            if not 0 <= t < len(query.targets):
                continue
            columns[t] = [c.name for c in facts.targets[t].columns]
            target = query.targets[t]
            members = evidence.members[t] if isinstance(target.measures, Group) else None
            attributes = () if isinstance(target.measures, Group) else evidence.attributes[t]
            allowed[t] = tuple(name for name, _ in planned_columns(query, t, members=members, attributes=attributes))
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
                key_replaced: bool = True, lease_owner: Optional[list] = None) -> Run:
        if lease_owner is not None:
            lease_owner.append(True)  # the lease is the launch's from here
        run_id = self._new_run_id()
        # From here the launch owns ``lease`` (a retry's lease on its
        # parent): every path that ends before the run's thread has taken
        # the run over releases it; once the thread has, only the thread
        # does.
        try:
            control = RunControl(
                run_id,
                query,
                clock=self._clock,
                on_event=on_event,
                retry=self.retry,
                parent_run_id=None if parent is None else parent.run_id,
                dispatcher_options=self._dispatcher_options,
                redact=self._redactor.redact,
                start_events=False,
                defer=self._defer_callbacks,
            )
        except (RuntimeError, MemoryError) as exc:  # its delivery thread cannot be made: the library's error
            _release(lease)
            self._log_internal(f"cendat: run {run_id} could not be made", exc)
            raise _internal_error(exc, "the run") from None
        except BaseException:
            _release(lease)
            raise
        dispatcher = control.dispatcher
        try:
            driver = _Driver(self, control, query, settings, credential, plan=plan, resolution=resolution, parent=parent,
                             needs=needs, lease=lease, which=which, key_replaced=key_replaced)
            # The run and its delivery are admitted in one decision, before
            # either thread is started (or the run's is made); a closing
            # engine admits neither, and starts nothing.
            specs = [("run", f"cendat-run-{control.run_id}", control.cancel_token, None)]
            if dispatcher.thread is not None:
                specs.append(("events", dispatcher.thread.name, None, dispatcher.thread))
        except BaseException:
            _quietly(dispatcher.close)
            _release(lease)
            raise
        admitted: tuple = ()
        handoff: Optional[Handoff] = None
        try:
            admitted = self._supervisor.admit(*specs, run_id=control.run_id)
            # Everything from the admission to the hand-over is inside this
            # one cleanup: until the thread has taken the run over, the
            # launch ends what it registered and gives back what it held.
            activity = admitted[0]
            driver.activity = activity
            driver.me = self._timers.join(activity.name)
            handoff = Handoff()
            if len(admitted) > 1:
                dispatcher.on_enter(admitted[1].running)
                dispatcher.on_exit(admitted[1].end)
                dispatcher.track(self._supervisor.life())
            with self._lock:
                for done_id in [k for k, (c, a) in self._runs.items() if c.state.terminal and a.ended]:
                    del self._runs[done_id]
                driver.release_credential = self._redactor.hold(credential)
                # Delivery may outlive the run thread: what it logs stays redacted.
                dispatcher.when_stopped(self._redactor.hold(credential))
                self._fingerprints[control.run_id] = self._fingerprint(credential)
                while len(self._fingerprints) > FINGERPRINTS_KEPT:
                    self._fingerprints.popitem(last=False)
                self._runs[control.run_id] = (control, activity)
        except BaseException:
            # Nothing was started: nothing of the launch stays registered.
            try:
                _quietly(dispatcher.close)
                _quietly(driver.release_credential)
                _release(lease)
                if driver.me is not None:
                    driver.me.leave()
            finally:
                for entry in admitted:
                    entry.end()
                with self._lock:
                    if admitted and self._runs.get(control.run_id, (None, None))[1] is admitted[0]:
                        del self._runs[control.run_id]
            raise
        # Made and started after registration, outside every lock: a start
        # that is slow leaves the run registered for close() to report. Until
        # the thread has taken the run over, a failure (making the thread,
        # starting delivery, starting the thread) or an interruption ends
        # the run FAILED and its entries with it; once it has, the thread
        # carries the run to its end.

        def body() -> None:
            if handoff.take():
                driver.run()

        try:
            control.start_events()
            life = self._supervisor.life()
            thread = threading.Thread(target=life.wrap(body), name=activity.name, daemon=True)
            activity.thread = thread
            life.start(thread)
        except BaseException as exc:  # noqa: BLE001 - the run ends FAILED; never registered for ever
            if handoff.take_back():
                self._failed_start(driver, exc)  # delivery ends through its exit hook, set above
            if not isinstance(exc, Exception):
                raise
        return control.run

    def _failed_start(self, driver: _Driver, exc: BaseException) -> None:
        """A run whose thread (or delivery) could not be made or started: it
        ends ``FAILED`` with the engine's internal error, its events (when
        they can be delivered) ``RunStarted`` then ``RunFinished`` as for
        any run, and everything it held is released, as its thread would
        have done."""
        control = driver.control
        self._log_internal(f"cendat: run {control.run_id} could not be started", exc)
        try:
            try:
                control.begin(driver.query.digest())
            except BaseException:  # noqa: BLE001 - the run still ends, with RunFinished
                pass
            control.abort(_internal_error(exc, "the run"))
        finally:
            # A delivery never started ends here (its entry with it); a
            # started one delivers RunFinished and ends.
            _quietly(control.dispatcher.close)
            driver._release_lease()
            _quietly(driver.me.leave)
            try:
                driver.release_credential()
            finally:
                driver.activity.end()

    def _carry(self, activity: Activity, call: Any, cancel: Any, deadline: float, credential: Optional[Credential], *,
               token: Any = None, grant: Any = None) -> tuple:
        """Make one attempt and wait for it
        (:func:`cendat.engine.inflight.send_one`), its credential held as
        :meth:`_put` holds it: for a caller with a single request. Owns
        ``activity`` from its entry."""
        release, late = self._send_hooks(activity, credential)
        return send_one(activity, call, cancel=cancel, timers=self._timers, deadline=deadline, release=release, late=late,
                        token=token, grant=grant)

    def _put(self, box: Mailbox, item: Any, activity: Activity, call: Any, deadline: float,
             credential: Optional[Credential], *, token: Any, grant: Any = None) -> None:
        """Put one send on the wire for ``item``
        (:meth:`cendat.engine.inflight.Mailbox.launch`): its credential stays
        held for redaction until the send truly ends. Owns ``activity`` from
        its entry: a failure before the mailbox has it (holding the
        credential) ends it and raises
        :class:`~cendat.engine.inflight.SendNotHandedOver` (nothing was
        sent)."""
        release, late = self._send_hooks(activity, credential)
        box.launch(item, activity, call, deadline, token=token, release=release, late=late, grant=grant)

    def _send_hooks(self, activity: Activity, credential: Optional[Credential]) -> tuple:
        """The release of a send's hold on ``credential``, taken here, and
        what tells how it ended when its owner had given it up. A failure
        ends ``activity``."""
        try:
            release = self._redactor.hold(credential)
        except BaseException:  # noqa: BLE001 - the send is accounted for; the library's error
            activity.end()
            raise SendNotHandedOver(False) from None
        try:
            name = activity.name

            def late(failure: Optional[BaseException]) -> None:
                # A send its run stopped waiting for has ended: said once, with
                # its name and, if it raised, the exception's class; never its
                # reply or the exception's text.
                shown = self._redactor.redact(name)
                if failure is None:
                    logger.debug("cendat: %s returned after its run stopped waiting for it; what it returned was discarded",
                                 shown)
                else:
                    logger.warning("cendat: %s raised %s after its run stopped waiting for it; it was discarded", shown,
                                   self._redactor.redact(type(failure).__name__))
        except BaseException:  # noqa: BLE001 - as above
            try:
                _quietly(release)
            finally:
                activity.end()
            raise SendNotHandedOver(False) from None
        return release, late

    @put_down
    def close(self, timeout: float = 5.0) -> tuple:
        """Cancel every run and preview and wait, up to ``timeout`` seconds (a
        deadline fixed before anything else), for everything the engine owns
        to end (see :meth:`cendat.engine.Engine.close`). Returns the names of
        what is still registered at the deadline (``cendat-run-<id>``,
        ``cendat-events-<id>``, ``cendat-plan-<id>``,
        ``cendat-send-<id>-<work>-<attempt>``, ``cendat-cancel-callbacks``,
        ``cendat-timer``), and of any thread of the engine whose activity has
        ended (or was taken back by its starter) but that has not returned by
        then (joined within the time left); empty only when nothing is: then
        nothing of the engine is running. The engine is ``closed`` only once
        its register is empty and every thread it started has returned; until
        then it is ``closing``. Safe to repeat: the register survives the
        call.

        The calling thread's own activity is never waited for or reported,
        so a callback may close the engine: called from an event callback,
        it does not wait for the delivery it runs on, nor for a ``plan()``
        call that waits on that delivery, but it reports that call. Two
        threads closing the engine at once (two callbacks, say) do not wait
        for each other's activity: each names the other's.

        Not promised: the time the cancel-callback helper's thread takes to
        start is spent inside this call and cannot be cut short; what the
        engine was given to own (the connections of the transport
        ``create_engine`` made) is closed after the wait, once nothing is
        outstanding, on the calling thread, and takes the time it takes; a
        second ``close()`` finds it taken care of, or being taken care of, and
        returns at once; and when
        something is still outstanding, a warning is logged after the report
        is made: the logging handlers run on the calling thread, are the
        caller's, and the time they take is outside the timeout (one that
        raises does not replace the report). The deadline is kept by
        everything else.
        A send admitted before its run was cancelled may still go out,
        and its run may finish as it would have without the call to close."""
        clock = Clock()
        deadline = clock.monotonic() + max(0.0, float(timeout))
        me = threading.current_thread()
        with self._supervisor.closer(me):
            left = self._close(deadline, clock, me)
        if not left:
            self._close_owned()
        if left:
            try:
                logger.warning("cendat: close() gave up waiting for %d of the engine's activities: %s", len(left),
                               ", ".join(left))
            except BaseException:  # noqa: BLE001 - logging never replaces the report
                pass
        return left

    def _close_owned(self) -> None:
        """Close what the engine was given to own (``closes``), once each,
        when nothing of the engine is outstanding: a send still on the wire
        keeps its transport open until a later ``close()`` finds it ended."""
        with self._lock:
            closes, self._closes = self._closes, []
        for close in closes:
            try:
                close()
            except Exception as exc:  # noqa: BLE001 - closing never replaces the report
                self._log_internal("cendat: closing what the engine owned failed", exc)

    def _close(self, deadline: float, clock: Clock, me: threading.Thread) -> tuple:
        # Admission stops first: from here no run, preview or send is
        # admitted, so the engine can no longer send with its own key. The
        # helper for the cancel callbacks is reserved in the same step, so
        # the engine cannot be closed before it has ended.
        tokens, helper = self._supervisor.begin_close_with_helper(HELPER_NAME)
        handed = False
        try:
            with self._lock:
                self._release_current()
                self._release_current = lambda: None
                self._credential = None
                self._fingerprints.clear()
                self._plans.clear()
            # Every flag is set at once, and what only wakes a waiter is
            # woken here; any other callback runs on the helper, so one that
            # blocks cannot consume the timeout.
            pending = []
            for t in tokens:
                if t.cancelled:
                    continue
                quick = getattr(t, "cancel_and_wake", None)
                rest = quick() if quick is not None else t.cancel_deferred()
                if rest is not None:
                    pending.append(rest)
            handed = True  # _start_helper owns the helper from its entry
            if helper is not None:
                self._start_helper(helper, pending)
        except BaseException:
            if helper is not None and not handed:
                helper.end()
            raise

        def remaining() -> float:
            return max(0.0, deadline - clock.monotonic())

        left = self._supervisor.wait_empty(remaining, me)
        # Each thread ended its activity as its last act (or its starter
        # took it back); it is returning. Joined within the time left; one
        # still alive is reported. Never joined: the calling thread; one whose
        # activity is still registered (at the deadline, or not waited for on
        # purpose), reported already; and one that is itself closing the
        # engine, which may be joining this one: each names the other's.
        alive = []
        closing = self._supervisor._closers
        # Every thread the engine started, from the call of its start()
        # until it has marked itself returned (one whose start was taken
        # back included).
        for life in self._supervisor.lives():
            if life.thread is me:
                continue
            if life.name not in left and life.thread not in closing:
                life.join(remaining())
            if life.alive() and life.name not in left and life.name not in alive:
                alive.append(life.name)
        for thread in self._supervisor.ended_threads():
            if thread is me:
                continue
            if thread.name not in left and thread not in closing:
                thread.join(remaining())
            if thread.is_alive() and thread.name not in left and thread.name not in alive:
                alive.append(thread.name)
        return tuple(left) + tuple(alive)

    def _defer_callbacks(self, pending: Any) -> None:
        """Run cancel callbacks that are more than a wake (``pending``, one
        function) on a helper of their own, registered while the engine is
        not closed: what :meth:`cendat.engine.Run.cancel` hands on so that
        the cancelling thread never runs them. Once the engine is closed
        nothing of it waits on them, and they are dropped."""
        try:
            activity = self._supervisor.register("helper", HELPER_NAME)
        except RunStateError:
            return
        self._start_helper(activity, [pending])

    def _start_helper(self, activity: Activity, pending: list) -> None:
        """Run the cancel callbacks ``pending`` on the helper ``activity``
        (reserved when closing began): its thread's last act ends it. With
        nothing to run, it ends at once. Owns ``activity`` from its entry
        until the helper's thread has taken it over: a helper whose thread
        cannot be made or started (or whose hand-over cannot be made) is
        ended here (the flags are set; only their callbacks are lost) and
        logged; an interruption is raised once the helper is accounted
        for. Once the thread has taken it over, only the thread ends it."""
        handoff: Optional[Handoff] = None
        life: Any = None
        try:
            if not pending:
                activity.end()
                return
            handoff = Handoff()

            def run() -> None:
                if not handoff.take():
                    return
                try:
                    activity.running()
                    _run_all(pending)
                finally:
                    activity.end()  # the thread's last act

            life = self._supervisor.life()
            helper = threading.Thread(target=life.wrap(run), name=activity.name, daemon=True)
            activity.thread = helper
            life.start(helper)
        except BaseException as exc:  # noqa: BLE001 - the flags are set; only their callbacks are lost
            if handoff is None or handoff.take_back():
                activity.end()
                if life is not None:
                    life.withdrawn()
                self._log_internal("cendat: the engine could not start a thread for cancel callbacks", exc)
            if not isinstance(exc, Exception):
                raise

    def runs(self) -> tuple:
        """The handles of the runs in progress, and of those that ended since
        the last run was started."""
        with self._lock:
            return tuple(c.run for c, _ in self._runs.values())

    def _log(self, entry: SentRequest) -> None:
        """Called with every send the engine makes, before it is sent.
        Nothing here: a subclass may record its sends."""


class _KeyCheckCall:
    """The key check's one ``Transport.send``: its reply is held to the
    deadline by its arrival, as any other's."""

    __slots__ = ("transport", "context", "sent")

    def __init__(self, transport: Any, context: SendContext) -> None:
        self.transport, self.context = transport, context
        self.sent = False  # it was dispatched: it may have been sent

    def lend(self, decoding: Any) -> None:
        self.context = dataclasses.replace(self.context, decoding=decoding)

    def prepare(self, cancel: Any, left: float) -> Any:
        """The send, given what is left of its deadline. Nobody counts its
        body once it has ended: only the reply's plain facts are kept."""
        context = dataclasses.replace(self.context, cancel=cancel, deadline=left, timeout=min(self.context.timeout, left))
        self.sent = True
        return lambda: bare(self.transport.send(KEY_CHECK_REQUEST, context))


def _key_check(verdict: str, value: Any) -> KeyCheck:
    """What one key check's send came to, as a :class:`KeyCheck`. Nothing
    in it comes from the reply's text: only its outcome, its failure's
    kind and its status."""
    if verdict == "unsent":
        return KeyCheck("unchecked", value)
    if verdict == "cancelled":
        return KeyCheck("unchecked", "The check was cancelled.")
    if verdict == "deadline":
        return KeyCheck("unchecked", "The check timed out: the Census API did not answer in time.")
    if verdict != "reply":
        return KeyCheck("unchecked", f"The check failed ({type(value).__name__}).")
    status = getattr(value, "status", None)
    outcome = getattr(value, "outcome", None)
    if outcome in ("table", "empty"):
        return KeyCheck("accepted", status=status)
    if outcome == "key_refused":
        return KeyCheck("refused", "The Census API refused the key.", status=status)
    failure = getattr(value, "failure", None)
    kind = getattr(failure, "kind", None) or outcome or "no reply"
    return KeyCheck("unchecked", f"The Census API gave no answer that says whether it accepts the key ({kind}).",
                    status=status)


def _closed_engine() -> RunStateError:
    return RunStateError(_issue("run.bad_state", "This engine has been closed."))


def _quietly(fn: Any) -> None:
    try:
        fn()
    except BaseException:  # noqa: BLE001 - cleanup never replaces what is being reported
        pass


def _release(lease: Optional[ResultLease]) -> None:
    if lease is not None:
        _quietly(lease.release)


def _run_all(functions: list) -> None:
    for function in functions:
        try:
            function()
        except BaseException:  # noqa: BLE001 - one cancel callback never stops the others
            pass
