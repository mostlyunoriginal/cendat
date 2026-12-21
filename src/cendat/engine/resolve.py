"""Resolving a query, and what one run sends. Internal to engines.

:class:`_Context` is what one run (or planning call) has while it works:
its metadata facts (:class:`~cendat.engine.metadata.QueryFacts`), its key,
its cancel token and its events. It sends every request through the
engine's transport with one retry budget per work item
(:meth:`_Context.send`), checking each reply for a key the engine holds,
and records each attempt. It resolves a query (:meth:`_Context.resolve`):
one metadata request per product the query names, then each target's
clauses merged by :func:`cendat.contracts.merge_scope`, its lookups sent
through the transport; a listing the facts say cannot be made is answered
so, nothing sent. The evidence of what was resolved
(:func:`_evidence`) is kept on the result, and the initial plan is made
from the resolution by :mod:`cendat.engine.planner`.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Optional, Sequence

from cendat.contracts import (
    Attempt,
    AttemptFinished,
    FAILURE_KINDS,
    FailureInfo,
    Issue,
    MetadataUnavailableError,
    Group,
    Plan,
    PlanLimitError,
    PlanPolicy,
    Reply,
    Request,
    Resolution,
    ResolutionListing,
    ResolvedQuery,
    RetryScheduled,
    RunSettings,
)
from cendat.contracts.errors import clipped
from cendat.contracts.transport import SendContext, SendTrace
from cendat.contracts.scope_merge import merge_scope

from . import checks as C
from . import credential as K
from . import planner as P
from .credential import CancelToken, Credential
from .run import redacted_plan
from .metadata import IDENTIFIERS, QueryFacts
from .work import (
    SendDefect,
    SentRequest,
    _Cancelled,
    _CancelledBeforePlan,
    _Failure,
    _Internal,
    _WorkState,
    _failure,
    _issue,
    _plain,
)

MAX_RETRY_WAIT = 120.0

#: What an attempt comes to when its send passed the run's deadline
#: (``RunSettings.deadline``, on the engine's clock) before it returned: a
#: timeout, retried by the work's ordinary rules. The send lingers until it
#: returns, and what it returns then is discarded.
_PAST_DEADLINE = Reply(outcome="retryable", failure=FailureInfo(
    kind="connection_error", retryable=True,
    reason="No reply came within the send's deadline; the engine stopped waiting for it."))


class _Resolution:
    """A resolution as the engine keeps it while it runs: the contract's
    :class:`~cendat.contracts.ResolvedQuery` (with the evidence of what was
    resolved, which the result keeps), the columns as the facts give them,
    the lookups' work states and the next work number."""

    def __init__(self, facts: QueryFacts, resolved: ResolvedQuery, columns: tuple, lookups: tuple, next_work: int) -> None:
        self.facts = facts
        self.resolved = resolved
        self.intents = resolved.intents
        self.columns = columns
        self.partitions = resolved.partitions
        self.lookups = lookups
        self.notices = resolved.notices
        self.next_work = next_work

    @property
    def evidence(self) -> Resolution:
        """What the resolver resolved (:func:`cendat.contracts.obligations`
        computes what the query owes from it)."""
        return self.resolved.resolution


def _listings_so_far(lookups: Sequence) -> tuple:
    """The listings a resolution made before it stopped, as evidence of
    what was established (never replayed)."""
    out = []
    for ws in lookups:
        outcome = {"answered": "found", "empty": "empty"}.get(ws.state, "failed")
        request = ws.work.request
        key = (ws.target, request.for_[0], tuple(ws.work.expects.path))
        if key in {(x.target, x.level, x.path) for x in out}:
            continue
        out.append(ResolutionListing(target=ws.target, level=request.for_[0], path=tuple(ws.work.expects.path), outcome=outcome,
                                     found=ws.found if outcome == "found" else (), work=ws.work.id))
    return tuple(out)


def _not_listable() -> Issue:
    return _issue("scope.parent_not_listable", "A parent of this branch cannot be listed; supply its codes in the scope.",
                  field="within")


def _unique_rows(products: Sequence, query: Any) -> tuple:
    """Per target, whether its product's rows are one per place: what the
    product's record says it is (aggregate data is; microdata is not). A
    product the catalog holds no record of is taken as aggregate."""
    kinds = {p.ref: p.kind for p in products}
    return tuple(kinds.get(t.product, "aggregate") != "microdata" for t in query.targets)


def _evidence(facts: QueryFacts, listings: Sequence = (), *, finished: bool = True, products: Sequence = ()) -> Resolution:
    """The resolution evidence of a query's facts: each target's wildcard parents
    (None when the resolution did not finish), whether its rows are one per
    place (from the product records in ``products``, :func:`_unique_rows`),
    whether boundaries are available, the members, attributes and
    identifiers resolved, and the listings made."""
    query = facts.query
    n = len(query.targets)
    members, attributes, identifiers = [], [], []
    for t, target in enumerate(query.targets):
        cols = facts.targets[t].columns
        geography = set(target.level.hierarchy)
        if isinstance(target.measures, Group):
            members.append(tuple(c.name for c in cols if c.name not in geography
                                 and not (c.name == "GEO_ID" and c.added_for is not None)))
        else:
            members.append(None)
        attributes.append(tuple(c.name for c in cols if c.attribute_of is not None))
        offered = facts.targets[t].identifiers
        identifiers.append(tuple(x for x in IDENTIFIERS if x in offered))
    return Resolution(
        wildcards=tuple(tuple(facts.targets[t].level.wildcard) for t in range(n)) if finished else None,
        unique_rows=_unique_rows(products, query),
        geometry=tuple(facts.targets[t].capability is not None for t in range(n)),
        listings=tuple(listings),
        members=tuple(members),
        attributes=tuple(attributes),
        identifiers=tuple(identifiers),
    )


def _intents(query: Any) -> tuple:
    from cendat.contracts import intents_for

    return intents_for(query)


class _Call:
    """One ``Transport.send``, made on the send's own thread: the engine's
    observer (when there is one) is told what the send is for on that same
    thread, just before it."""

    __slots__ = ("transport", "request", "context", "observe", "what")

    def __init__(self, transport: Any, request: Any, context: Any, observe: Any, what: tuple) -> None:
        self.transport, self.request, self.context, self.observe, self.what = transport, request, context, observe, what

    def __call__(self) -> Any:
        if self.observe is not None:
            self.observe(*self.what)
        return self.transport.send(self.request, self.context)


class _Context:
    """What one run (or planning call) sends, and how it records attempts."""

    def __init__(self, engine: Any, run_id: str, facts: QueryFacts, settings: RunSettings,
                 credential: Optional[Credential], cancel: CancelToken, emitter: Any, *, observe: Any = None) -> None:
        self.engine = engine
        self.run_id = run_id
        self.facts = facts
        #: Told, just before each send, what the send is for in the engine's
        #: terms (see ``CoreEngine._send_observer``), or None.
        self.observe = observe
        self.settings = settings
        self.credential = credential
        self.cancel = cancel
        self.emitter = emitter
        self.clock = engine.clock
        #: Set at the first reply refusing the key: no keyed request is sent
        #: after it, by this run or its planning.
        self.key_refused = False
        #: Bytes of every reply body this run (or planning call) received,
        #: counted once when it arrives, whatever its kind and outcome: the
        #: byte count of the run's progress.
        self.received_bytes = 0

    def planning_inputs(self, columns: tuple, policy: PlanPolicy) -> Any:
        """What the planner needs beyond the resolved query: the policy, the
        key's length, and each target's qualifications and boundary
        capability, from the facts."""
        facts = self.facts
        return P.default_inputs(
            facts.query,
            columns,
            policy,
            key_length=self.credential.length if self.credential is not None else 0,
            capability_version=self.engine._metadata.capability_version,
            chunking=tuple(t.chunking for t in facts.targets),
            capabilities=tuple(t.capability for t in facts.targets),
        )

    def emit(self, cls: type, **fields: Any) -> None:
        self.emitter.emit(cls, **fields)

    def redact(self, text: Any) -> Any:
        """``text`` redacted against the credentials in use."""
        return self.engine._redactor.redact(text)

    def keys(self) -> tuple:
        """The credentials every reply is checked against: every one the
        engine holds now (its current key, and the key of every run and
        preview still alive), this run's own included."""
        held = self.engine._redactor.credentials()
        if self.credential is not None and self.credential not in held:
            held += (self.credential,)
        return held

    def echoed(self, parsed: Any) -> bool:
        """Whether a reply repeats a key (:meth:`keys`), by
        :func:`~cendat.engine.credential.reply_echoes`: ``parsed`` is the
        reply as parsed, and its body is that value as the service would
        send it, JSON in UTF-8."""
        keys = self.keys()
        if not keys:
            return False
        return K.reply_echoes(keys, body=json.dumps(parsed, separators=(",", ":")).encode("utf-8"), parsed=parsed)

    def check_metadata(self, columns: Any) -> None:
        """Refuse metadata that repeats a key: the run cannot use it, and
        nothing of it is kept."""
        if self.echoed([_plain(c) for cols in columns if cols is not None for c in cols]):
            raise MetadataUnavailableError(
                _issue("metadata.unavailable", "The metadata reply contained the API key; it was refused.")
            )

    def checkpoint(self) -> None:
        if self.cancel.cancelled:
            raise _Cancelled()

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
        """Attempt a request through the engine's transport until it gives
        an answer, fails for good or runs out of retries:
        ``("ok", value, started)``, ``("failed", failure, started)`` or
        ``("toolong", failure, started)``, where a failure is a
        :class:`_Failure` or a :class:`~cendat.engine.checks.ReplyProblem`.
        Raises ``_Cancelled`` at a checkpoint, and ``_Internal`` when the
        transport raises :class:`~cendat.engine.work.SendDefect`.

        Every reply body that arrives is counted here, once
        (:attr:`received_bytes`), whatever its kind and outcome, and a failed
        attempt records its reply's bytes (None when no body arrived); an attempt that succeeds is
        recorded by the caller, with the same reply's bytes.

        ``check`` (when given) is applied to an answer (a ``table``,
        ``document`` or ``empty`` :class:`~cendat.contracts.Reply`): it
        returns what the caller gets in place of the reply, or a
        :class:`~cendat.engine.checks.ReplyProblem`. A retryable problem (a
        reply that is not a well-formed table) is sent again within the same
        budget, like a timeout; any other problem fails the work at once and
        is returned as the failure. Without ``check`` the caller gets the
        reply."""
        budget = 1 + self.settings.retries
        transport = self.engine._transport
        trace_kind = "metadata" if ws is None else ws.work.kind
        n = 0
        while True:
            n += 1
            self.checkpoint()
            attempt_no = len(ws.attempts) + 1 if ws is not None else n
            name = f"cendat-send-{self.run_id}-{'metadata' if ws is None else ws.work.id}-{attempt_no}"
            # A place under the engine's limit is a send on its register,
            # taken before Transport.send is entered and held until it returns.
            activity = self.engine._take_place(name, self.run_id, self.cancel)
            try:
                self.checkpoint()
                started = self.clock.monotonic()
                if ws is not None:
                    self.engine._log(
                        SentRequest(self.run_id, ws.work.id, ws.work.kind, target, path, codes,
                                    tuple(request.get) if request is not None else (), tuple(ws.work.partitions))
                    )
                context = SendContext(
                    credential=self.credential,
                    timeout=self.settings.timeout,
                    deadline=self.settings.deadline,
                    max_reply_bytes=self.settings.budgets.reply_bytes,
                    cancel=self.cancel,
                    held=self.keys,
                    trace=SendTrace(run=self.run_id, work=None if ws is None else ws.work.id, attempt=attempt_no,
                                    kind=trace_kind),
                )
            except BaseException:
                activity.end()  # never sent
                raise
            call = _Call(transport, request, context, self.observe, (kind, target, path, codes, chunk))
            try:
                verdict, value = self.engine._carry(activity, call, self.cancel, started + self.settings.deadline,
                                                    self.credential)
            except RuntimeError as exc:  # its thread could not be started: nothing was sent
                raise _Internal(str(exc)) from None
            if verdict == "raised":
                if isinstance(value, SendDefect):
                    raise _Internal(str(value)) from None
                raise value
            if verdict == "cancelled":
                # The run stops now; the send lingers on the register, holding
                # its place, until it returns. No reply reached the run: no
                # bytes.
                self.attempt(ws, "cancelled", started=started)
                raise _Cancelled()
            # Past its deadline the send is given up on as a timeout (it
            # lingers until it returns); otherwise the reply is the run's.
            reply = value if verdict == "reply" else _PAST_DEADLINE
            # Every reply body is counted once, here, as it arrives: used,
            # failed or refused (by a check here, or a budget later).
            self.received_bytes += reply.bytes
            # What a failed attempt records: its reply's bytes, None when no
            # body arrived.
            nbytes = reply.bytes or None
            if reply.outcome == "retryable":
                failure = _Failure.of(reply)
                last = n >= budget
                delay = None
                if not last:
                    delay = min(MAX_RETRY_WAIT, reply.retry_after if reply.retry_after is not None else float(2 ** (n - 1)))
                self.attempt(ws, "retryable", status=reply.status, kind=failure.kind, nbytes=nbytes, started=started,
                             wait=delay)
                if last:
                    return "failed", failure, started
                if ws is not None:
                    self.emit(RetryScheduled, work_id=ws.work.id, attempt=n, delay=delay, reason=failure.kind)
                if self.clock.sleep(delay, self.cancel):
                    raise _Cancelled()
                continue
            if reply.outcome in ("final", "key_refused"):
                failure = _Failure.of(reply)
                self.attempt(ws, "refused" if reply.outcome == "key_refused" else "fatal", status=reply.status,
                             kind=failure.kind, nbytes=nbytes, started=started)
                return "failed", failure, started
            if reply.outcome == "too_long":
                failure = _Failure.of(reply)
                self.attempt(ws, "fatal", status=reply.status, kind=failure.kind, nbytes=nbytes, started=started)
                return "toolong", failure, started
            if check is None:
                return "ok", reply, started
            value = check(reply)
            if not isinstance(value, C.ReplyProblem):
                return "ok", value, started
            if not value.retryable:
                self.attempt(ws, "fatal", status=reply.status, kind=value.kind, nbytes=nbytes, started=started)
                return "failed", value, started
            last = n >= budget
            delay = None if last else min(MAX_RETRY_WAIT, float(2 ** (n - 1)))
            self.attempt(ws, "retryable", status=reply.status, kind=value.kind, nbytes=nbytes, started=started, wait=delay)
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
        through the transport (a listing the facts say cannot be made is
        answered so from the metadata, nothing sent)."""
        facts = self.facts
        query = facts.query
        # The metadata is the facts'; one request for each product the query
        # names stands for reading it, so a service that cannot answer one
        # stops the run here.
        products = list(dict.fromkeys(t.product for t in query.targets))
        for product in products:
            target = next(i for i, t in enumerate(query.targets) if t.product == product)
            request = Request(endpoint="geography", product=product)
            try:
                status, outcome, _ = self.send(None, "metadata", target, (), None, request=request)
            except _Cancelled:
                raise _CancelledBeforePlan(False, []) from None
            if status != "ok":
                raise MetadataUnavailableError(
                    _issue("metadata.unavailable", f"Metadata of {clipped(product)} could not be read.", retryable=outcome.retryable,
                           status=getattr(outcome, "status", None), product=product)
                )
        self.check_metadata(facts.columns)
        intents = _intents(query)
        return self._resolve_clauses(intents, first_work)

    def _resolve_clauses(self, intents: tuple, first_work: int) -> _Resolution:
        facts = self.facts
        query = facts.query
        budget = self.settings.budgets.partitions
        lookups: list = []
        partitions: list = []
        listings: list = []
        n = first_work
        for intent in intents:
            made: list = []

            def answer(level: str, path: tuple, target_index: int = intent.target, made: list = made) -> Any:
                nonlocal n
                try:
                    self.checkpoint()
                except _Cancelled:
                    raise _CancelledBeforePlan(True, lookups) from None
                if facts.targets[target_index].cannot_list(level, path):
                    # Decided from the metadata: no level of that name has
                    # these parents. Nothing is sent.
                    made.append(None)
                    return _not_listable()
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

            merged = merge_scope(facts.targets[intent.target].level, [(ci, query.scope[ci]) for ci in intent.clauses], answer,
                                 budget=budget, target=intent.target, first_id=len(partitions) + 1)
            for call, ws in zip(merged.lookups, made):
                if ws is None:
                    listings.append(ResolutionListing(target=intent.target, level=call.level, path=call.path, outcome="unlistable",
                                                      reason=_not_listable().code))
                    continue
                if call.partitions:
                    ws.work = replace(ws.work, partitions=call.partitions)
                listings.append(ResolutionListing(target=intent.target, level=call.level, path=call.path, outcome=call.outcome,
                                                  found=call.found, work=ws.work.id))
            partitions.extend(merged.partitions)
        if len(partitions) > budget:
            raise PlanLimitError(_issue("plan.too_large", f"The query needs more than {budget:,} partitions."))
        resolved = ResolvedQuery(
            query=query, catalog_generation=self.engine.catalog.generation, capability_version=self.engine._metadata.capability_version,
            intents=intents, columns=tuple(tuple(c.name for c in cols) for cols in facts.columns), partitions=tuple(partitions),
            lookups=tuple(ws.record() for ws in lookups), resolution=_evidence(facts, listings, products=self.engine._metadata.products),
        )
        return _Resolution(facts, resolved, facts.columns, tuple(lookups), n)

    def lookup_at(self, n: int, target_index: int, path: tuple, level: str, partitions: Sequence[str] = ("p000000",)) -> _WorkState:
        """List the codes of ``level`` under ``path`` (explicit ``(name, code)``
        pairs). The work state carries ``found`` codes when answered."""
        target = self.facts.query.targets[target_index]
        ws = _WorkState(P.lookup_work(n, target, path, level, partitions), target_index, self.run_id)
        if self.key_refused and ws.work.request.keyed:
            ws.state = "not_attempted"
            ws.failure = _failure(ws, "lookup_failed", "Not attempted: the API refused the key.", cause="invalid_key",
                                  redact=self.redact)
            return ws
        request = ws.work.request

        def check(reply: Any) -> Any:
            # The lookup's reply checks, against everything its request asked
            # for: a missing or extra column, a null or a repeated code is a
            # malformed reply, sent again within the budget; it never makes a
            # shorter list. A header with no rows is checked the same way;
            # only HTTP 204 is empty without a header. ``(codes, reply)``.
            if reply.outcome == "empty":
                return (), reply
            if reply.outcome != "table":
                return C.ReplyProblem("malformed_reply", "The lookup's reply is not a table.")
            checked = C.check_lookup(reply.table.header, reply.table.rows, request)
            return checked if isinstance(checked, C.ReplyProblem) else (checked, reply)

        try:
            status, outcome, started = self.send(ws, "lookup", target_index, path, None, request=ws.work.request, check=check)
        except _Cancelled:
            ws.state = "cancelled"
            ws.failure = _failure(ws, "cancelled", "The run was cancelled during this lookup.", redact=self.redact)
            return ws
        if status != "ok":
            ws.state = "failed"
            if outcome.kind == "credential_echo":
                ws.failure = _failure(ws, "credential_echo", outcome.reason, redact=self.redact)
            elif isinstance(outcome, C.ReplyProblem) or outcome.kind == "malformed_reply":
                ws.failure = _failure(ws, "lookup_failed", f"The lookup's reply was refused: {outcome.reason}",
                                      retryable=outcome.retryable, redact=self.redact, cause=outcome.kind)
            else:
                kind = outcome.kind or "http_error"
                if kind == "invalid_key":
                    self.key_refused = True
                ws.failure = _failure(ws, "lookup_failed", f"The lookup failed: {kind}.", status=outcome.status,
                                      retryable=kind != "invalid_key", redact=self.redact,
                                      cause=kind if kind in FAILURE_KINDS else None)
            return ws
        found, reply = outcome
        nbytes = reply.bytes  # counted as it arrived (see send)
        self.attempt(ws, "ok" if found else "empty", status=reply.status, rows=len(found), nbytes=nbytes, started=started)
        ws.found = found
        ws.state = "answered" if found else "empty"
        ws.rows = len(found)
        return ws

    def initial_plan(self, resolution: _Resolution) -> Plan:
        query = self.facts.query
        geometry = [p.id for p in resolution.partitions if p.state == "resolved" and resolution.intents[p.target].geometry]
        columns = tuple(tuple(c.name for c in cols) for cols in resolution.columns)
        return self._redacted_plan(P.make_plan(
            query=query,
            intents=resolution.intents,
            columns=columns,
            partitions=resolution.partitions,
            inputs=self.planning_inputs(columns, self.settings.plan),
            catalog_generation=self.engine.catalog.generation,
            first_work=resolution.next_work,
            data=[p.id for p in resolution.partitions if p.state == "resolved"],
            geometry=geometry,
            lookups_sent=sum(len(w.attempts) for w in resolution.lookups),
        ))

    def _redacted_plan(self, plan: Plan) -> Plan:
        """The plan with its warnings redacted against the keys held, made
        once, where the plan is made: what ``plan()`` returns, what
        ``run.plan()`` returns and what the result's provenance names."""
        return redacted_plan(plan, self.redact)
