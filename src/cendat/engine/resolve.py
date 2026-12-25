"""Resolving a query, and what one run sends. Internal to engines.

:class:`_Context` is what one run (or planning call) has while it works:
its metadata facts (:class:`~cendat.engine.metadata.QueryFacts`), its key,
its cancel token, its events and the account of its counted limits
(:class:`~cendat.engine.budget.Account`). It sends every request through
:mod:`cendat.engine.attempts` (:meth:`_Context.send` describes one,
:meth:`_Context.ask` waits for it), checking each reply for a key the engine
holds, and records each attempt. It resolves a query (:meth:`_Context.resolve`):
one metadata request per product the query names (none for a source that
reads the metadata itself: :func:`~cendat.engine.metadata.reads_metadata`), then each target's
geography walked by :func:`cendat.contracts.scope_walk.walk`, its listings
sent through the transport (a listing the facts say cannot be made is
answered so, nothing sent). Each leaf of a walk is one root partition
(:func:`cendat.contracts.leaf_partitions`) and each listing a
:class:`~cendat.contracts.scope_walk.Discovery` naming its lookup. The
evidence of what was resolved (:func:`_evidence`) is kept on the result,
and the initial plan is made from the resolution by
:mod:`cendat.engine.planner`. A reply over the run's ceiling while
resolving (a metadata document or a listing) stops resolving with
``PlanLimitError`` naming ``budgets.reply_bytes``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Optional, Sequence

from cendat.contracts import (
    ALL,
    Attempt,
    AttemptFinished,
    CredentialError,
    FAILURE_KINDS,
    Issue,
    MetadataUnavailableError,
    Group,
    Plan,
    PlanPolicy,
    Request,
    PlanLimitError,
    Resolution,
    ResolvedQuery,
    RunSettings,
    leaf_partitions,
)
from cendat.contracts.errors import clipped, quoted
from cendat.contracts.plan import REPLY_BATCH_ROWS
from cendat.contracts.scope_walk import explicit_cost, walk

from . import attempts as A
from . import budget as B
from . import checks as C
from . import credential as K
from . import planner as P
from .credential import CancelToken, Credential
from .inflight import Mailbox
from .run import redacted_plan
from .metadata import IDENTIFIERS, QueryFacts, reads_metadata
from .work import (
    _Cancelled,
    _CancelledBeforePlan,
    _WorkState,
    _failure,
    _issue,
    _plain,
)


class _Resolution:
    """A resolution as the engine keeps it while it runs: the contract's
    :class:`~cendat.contracts.ResolvedQuery` (with the evidence of what was
    resolved, which the result keeps), the columns as the facts give them,
    the lookups' work states, the walks and their listings, and the next
    work number."""

    def __init__(self, facts: QueryFacts, resolved: ResolvedQuery, columns: tuple, lookups: tuple, next_work: int,
                 walks: tuple = ()) -> None:
        self.facts = facts
        self.resolved = resolved
        self.intents = resolved.intents
        self.columns = columns
        self.partitions = resolved.partitions
        self.discoveries = resolved.discoveries
        self.walks = walks
        self.lookups = lookups
        self.notices = resolved.notices
        self.next_work = next_work

    @property
    def evidence(self) -> Resolution:
        """What the resolver resolved (:func:`cendat.contracts.obligations`
        computes what the query owes from it)."""
        return self.resolved.resolution


def walk_count(w: Any) -> int:
    """What a walk counted against its budget: each leaf (and each code of
    an explicit leaf, or each named place of a wildcard leaf) and each
    listing."""
    return (sum(1 + (len(x.expect) if x.codes is ALL else len(x.codes)) for x in w.leaves) + len(w.discoveries))


def _not_listable() -> Issue:
    return _issue("scope.parent_not_listable", "A parent of this branch cannot be listed; supply its codes in the scope.",
                  field="within")


def _unique_rows(products: Any, query: Any, facts: Optional[QueryFacts] = None) -> tuple:
    """Per target, whether its product's rows are one per place (aggregate
    data is; microdata is not): what the facts say
    (:attr:`~cendat.engine.metadata.TargetFacts.microdata`), read with them
    from one generation of the catalog; for a target whose facts do not say,
    what the product's record among ``products`` says (a sequence of
    product records, or a metadata source whose ``products`` are read only
    then). A product the catalog holds no record of is taken as
    aggregate."""
    told = [None if facts is None else facts.targets[t].microdata for t in range(len(query.targets))]
    if all(m is not None for m in told):
        return tuple(not m for m in told)
    if not isinstance(products, (tuple, list)):
        products = getattr(products, "products", ())
    kinds = {p.ref: p.kind for p in products}
    return tuple(not m if m is not None else kinds.get(t.product, "aggregate") != "microdata"
                 for m, t in zip(told, query.targets))


def _evidence(facts: QueryFacts, *, finished: bool = True, products: Any = ()) -> Resolution:
    """The resolution evidence of a query's facts: each target's wildcard parents
    (None when the resolution did not finish), whether its rows are one per
    place (:func:`_unique_rows`: from the facts, else from ``products``,
    product records or the metadata source that has them), whether
    boundaries are available, and the members, attributes and identifiers
    resolved. The listings made are the coverage's discoveries."""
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
        unique_rows=_unique_rows(products, query, facts),
        geometry=tuple(facts.targets[t].capability is not None for t in range(n)),
        members=tuple(members),
        attributes=tuple(attributes),
        identifiers=tuple(identifiers),
    )


def _intents(query: Any) -> tuple:
    from cendat.contracts import intents_for

    return intents_for(query)


class _Context:
    """What one run (or planning call) sends, and how it records attempts."""

    def __init__(self, engine: Any, run_id: str, facts: Optional[QueryFacts], settings: RunSettings,
                 credential: Optional[Credential], cancel: CancelToken, emitter: Any, *, observe: Any = None,
                 account: Optional[B.Account] = None) -> None:
        self.engine = engine
        #: The catalog generation the run's facts were read from (see
        #: :meth:`use_facts`); None until they are read.
        self.generation: Optional[int] = None
        #: The account of the run's counted limits: every send is counted
        #: against ``attempts`` before it takes a place.
        self.account = account if account is not None else B.Account.for_budgets(settings.budgets)
        #: What it may take of the engine's memory for replies: its budgets'
        #: limits, or less where the engine has not that much.
        self.allowed = B.allowance(settings.budgets, engine._supervisor.grants.bytes.limit)
        if account is None and self.allowed.flight != settings.budgets.bytes_in_flight:
            self.account.set_limit("bytes_in_flight", self.allowed.flight, engines=True)
        #: Set when the run executes its plan: from then on each send also
        #: counts against the plan's ceiling (``planned_sends``).
        self.executing = False
        self.run_id = run_id
        #: What the metadata says about the query, read once per run (or
        #: planning call): None until it is read.
        self.facts: Optional[QueryFacts] = None
        if facts is not None:
            self.use_facts(facts)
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
        #: Set once a reply to a keyed request of this run (or planning call)
        #: was accepted, a table that passed its whole check or an HTTP 204:
        #: the key is good.
        self.key_accepted = False
        #: Bytes of every reply body this run (or planning call) received,
        #: counted once when it arrives, whatever its kind and outcome: the
        #: byte count of the run's progress.
        self.received_bytes = 0
        self._mailbox: Optional[Mailbox] = None

    @property
    def mailbox(self) -> Mailbox:
        """The one thing the run's thread (or the preview's caller) parks on:
        made, on that thread, for the first request."""
        if self._mailbox is None:
            self._mailbox = Mailbox(self.engine._timers, self.cancel, f"run {self.run_id}")
        return self._mailbox

    def close(self) -> None:
        """Nothing it sent or waits for is left behind."""
        if self._mailbox is not None:
            self._mailbox.close()

    def use_facts(self, facts: QueryFacts) -> None:
        """Take ``facts`` as the run's, once: their generation
        (:attr:`QueryFacts.generation`) is the catalog generation the
        resolved query, the plan and the result record; a source that gives
        none (it reads no catalog) is taken to describe the catalog's
        generation of this moment, read here, once."""
        self.facts = facts
        self.generation = facts.generation if facts.generation is not None else self.engine.catalog.generation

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
                ended: Optional[float] = None, wait: Optional[float] = None) -> None:
        """Record an attempt of ``ws``, and say so: begun at ``started``, its
        reply there at ``ended`` (None: now), on the engine's clock."""
        if ws is None:
            return
        at = max(0.0, started - self.emitter_start())
        seconds = max(0.0, (self.clock.monotonic() if ended is None else ended) - started)
        ws.attempts.append(
            Attempt(n=len(ws.attempts) + 1, at=at, seconds=seconds, outcome=outcome, status=status, kind=kind,
                    rows=rows, bytes=nbytes, wait_before_next=wait)
        )
        self.emit(AttemptFinished, work_id=ws.work.id, attempt=len(ws.attempts), outcome=outcome, status=status,
                  rows=rows, bytes=nbytes, seconds=seconds)

    def emitter_start(self) -> float:
        return self.clock.monotonic() - self.emitter.elapsed()

    def send_quantities(self) -> dict:
        """What one send is counted as in the run's account."""
        return {"attempts": 1, B.PLANNED_SENDS: 1} if self.executing else {"attempts": 1}

    def send(self, ws: Optional[_WorkState], kind: str, target: int, path: tuple, codes: Any, chunk: Optional[int] = None,
             request: Any = None, check: Any = None, url_budget: Optional[int] = None, drop: Any = None) -> A.Sending:
        """One request of the run (:class:`cendat.engine.attempts.Sending`):
        every one is described here, and nothing is sent yet. A run executing
        its work issues it among the others; :meth:`ask` waits for it."""
        return A.Sending(ws, kind, target, path, codes, chunk, request=request, check=check, url_budget=url_budget,
                         drop=drop)

    def ask(self, sending: A.Sending) -> tuple:
        """Attempt a request until it gives an answer, fails for good, runs
        out of retries or meets a limit (:func:`cendat.engine.attempts.send`):
        ``("ok", value, started)``, ``("failed", failure, started)``,
        ``("toolong", failure, started)`` or ``("limit", refused, started)``."""
        return A.send(self, sending)

    # -- resolving -----------------------------------------------------------

    def resolve(self, *, first_work: int = 1, targets: Optional[Sequence[int]] = None) -> _Resolution:
        """Metadata, then each target's geography walked
        (:func:`cendat.contracts.scope_walk.walk`), its listings sent through
        the transport (a listing the facts say cannot be made is answered
        so from the metadata, nothing sent). ``targets`` limits the walks
        to those targets (a retry walks only what it owes)."""
        facts = self.facts
        query = facts.query
        # The metadata is the facts'. A source that reads the service's
        # metadata itself (``reads_metadata``) has read it: its failures
        # reached the run from ``facts()``, and nothing is sent here. For any
        # other source, one request for each product the query names stands
        # for reading it, so a service that cannot answer one stops the run
        # here.
        products = [] if reads_metadata(self.engine._metadata) else list(dict.fromkeys(t.product for t in query.targets))
        for product in products:
            target = next(i for i, t in enumerate(query.targets) if t.product == product)
            request = Request(endpoint="geography", product=product)
            try:
                status, outcome, _ = self.ask(self.send(None, "metadata", target, (), None, request=request))
            except _Cancelled:
                raise _CancelledBeforePlan(False, []) from None
            if status == "limit":
                raise B.plan_refusal(outcome, what="Reading metadata")
            if status != "ok":
                raise MetadataUnavailableError(
                    _issue("metadata.unavailable", f"Metadata of {clipped(product)} could not be read.", retryable=outcome.retryable,
                           status=getattr(outcome, "status", None), product=product)
                )
        self.check_metadata(facts.columns)
        intents = _intents(query)
        return self._resolve_clauses(intents, first_work, targets)

    def walk_targets(self, intents: tuple, first_work: int, targets: Optional[Sequence[int]] = None) -> tuple:
        """Walk the geography of each intent's target (those in ``targets``
        only, when given): ``(walks, lookups, next work number)``. The walks'
        discoveries name the lookups that decided them. Every walk counts
        against ``budgets.partitions`` together; past it the query is
        refused (``PlanLimitError`` naming the setting)."""
        facts = self.facts
        query = facts.query
        budget = self.settings.budgets.partitions
        lookups: list = []
        walks: list = []
        # One physical lookup (including its retries or failure) for every
        # identical request. Each walk still records its own discovery.
        shared: dict = {}
        used = 0
        n = first_work
        active = [i for i in intents if targets is None or i.target in targets]
        if len(active) > 1:
            # The limit covers all targets together. The first target must
            # not send a listing if the named places alone cannot fit.
            left = budget
            for i in active:
                left -= explicit_cost(facts.targets[i.target].level, [(ci, query.scope[ci]) for ci in i.clauses], left)
                if left < 0:
                    raise B.plan_refusal(B.Refused("partitions", budget - left, budget), what="The query")
        for intent in active:
            made: dict = {}

            def answer(level: str, path: tuple, target_index: int = intent.target, made: dict = made) -> Any:
                nonlocal n
                try:
                    self.checkpoint()
                except _Cancelled:
                    raise _CancelledBeforePlan(True, lookups) from None
                if facts.targets[target_index].cannot_list(level, path):
                    # Decided from the metadata: no level of that name has
                    # these parents. Nothing is sent.
                    return _not_listable()
                key = (query.targets[target_index].product, level, path, facts.targets[target_index].listing_column(level))
                if key not in shared:
                    shared[key] = self.lookup_at(n, target_index, path, level)
                    n += 1
                    lookups.append(shared[key])
                ws = shared[key]
                made[tuple(c for _, c in path)] = ws.work.id
                if ws.state == "cancelled":
                    raise _CancelledBeforePlan(True, lookups)
                if ws.state == "answered":
                    return ws.found
                if ws.state == "empty":
                    return ()
                return None

            record = facts.targets[intent.target].level
            try:
                w = walk(record, [(ci, query.scope[ci]) for ci in intent.clauses], answer, budget=max(0, budget - used),
                         target=intent.target)
            except PlanLimitError as exc:
                if any(i.path for i in exc.issues):
                    raise  # a limit met while listing, named already
                raise PlanLimitError(_issue(
                    "plan.too_large",
                    f"The query needs more than {budget:,} leaves, listings and named places of its geography "
                    f"(budgets.partitions leaves room for {max(0, budget - used):,} more).",
                    field="settings", path=("budgets", "partitions"), value="partitions")) from None
            used += walk_count(w)
            discoveries = tuple(replace(d, work=made.get(d.prefix)) if d.outcome not in ("unlistable", "pending") else d
                                for d in w.discoveries)
            walks.append(replace(w, discoveries=discoveries))
        return tuple(walks), lookups, n

    def _resolve_clauses(self, intents: tuple, first_work: int, targets: Optional[Sequence[int]] = None) -> _Resolution:
        facts = self.facts
        query = facts.query
        walks, lookups, n = self.walk_targets(intents, first_work, targets)
        partitions = leaf_partitions(walks)
        resolved = ResolvedQuery(
            query=query, catalog_generation=self.generation, capability_version=self.engine._metadata.capability_version,
            intents=intents, columns=tuple(tuple(c.name for c in cols) for cols in facts.columns), partitions=partitions,
            lookups=tuple(ws.record() for ws in lookups), resolution=_evidence(facts, products=self.engine._metadata),
            discoveries=tuple(d for w in walks for d in w.discoveries),
        )
        return _Resolution(facts, resolved, facts.columns, tuple(lookups), n, walks)

    def lookup_at(self, n: int, target_index: int, path: tuple, level: str) -> _WorkState:
        """List the codes of ``level`` under ``path`` (explicit ``(name, code)``
        pairs). The work state carries ``found`` codes when answered."""
        target = self.facts.query.targets[target_index]
        facts = self.facts.targets[target_index]
        ws = _WorkState(P.lookup_work(n, target, path, level, facts.listing_column(level)), target_index, self.run_id)
        # A product whose rows are records names a place once per record.
        one_per_place = _unique_rows(self.engine._metadata, self.facts.query, self.facts)[target_index]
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
            # only HTTP 204 is empty without a header. ``(codes, reply)``. On
            # the send's thread: it reads only its request.
            if reply.outcome == "empty":
                return (), reply
            if reply.outcome != "table":
                return C.ReplyProblem("malformed_reply", "The lookup's reply is not a table.")
            rows: list = []
            for batch in C.paced(reply.table.batches(), skip=C.PACE_LONG // REPLY_BATCH_ROWS):
                rows.extend(batch)
            checked = C.check_lookup(reply.table.header, rows, request, one_per_place=one_per_place)
            return checked if isinstance(checked, C.ReplyProblem) else (checked, reply)

        sending = self.send(ws, "lookup", target_index, path, None, request=ws.work.request, check=check)
        try:
            status, outcome, started = self.ask(sending)
        except _Cancelled:
            ws.state = "cancelled"
            ws.failure = _failure(ws, "cancelled", "The run was cancelled during this lookup.", redact=self.redact)
            return ws
        if status == "limit":
            # A listing that cannot be made fails resolving: what it would
            # have found decides the ledger. A reply over the run's ceiling
            # names ``budgets.reply_bytes``.
            raise B.plan_refusal(outcome, what="Listing a level")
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
        self.attempt(ws, "ok" if found else "empty", status=reply.status, rows=len(found), nbytes=nbytes, started=started,
                     ended=sending.ended)
        ws.found = found
        ws.state = "answered" if found else "empty"
        ws.rows = len(found)
        return ws

    def initial_plan(self, resolution: _Resolution) -> Plan:
        """The first plan of a resolution: what a preview returns, and what
        a run executes. Each lookup that ended as a failure is a
        ``plan.lookup_failed`` warning of it (:func:`lookup_warnings`), and
        the requests under it are not in it. A preview raises for a key the
        service refused before it asks for this plan (:func:`key_error`); a
        run records the refusal in its own result and keeps the warning."""
        query = self.facts.query
        geometry = [p.id for p in resolution.partitions if p.state == "resolved" and resolution.intents[p.target].geometry]
        columns = tuple(tuple(c.name for c in cols) for cols in resolution.columns)
        return self._redacted_plan(P.make_plan(
            query=query,
            intents=resolution.intents,
            columns=columns,
            partitions=resolution.partitions,
            inputs=self.planning_inputs(columns, self.settings.plan),
            catalog_generation=self.generation,
            first_work=resolution.next_work,
            data=[p.id for p in resolution.partitions if p.state == "resolved"],
            geometry=geometry,
            lookups_sent=sum(len(w.attempts) for w in resolution.lookups),
            resolve_sends=self.account.used("attempts"),
            warnings=lookup_warnings(resolution.lookups),
        ))

    def _redacted_plan(self, plan: Plan) -> Plan:
        """The plan with its warnings redacted against the keys held, made
        once, where the plan is made: what ``plan()`` returns, what
        ``run.plan()`` returns and what the result's provenance names."""
        return redacted_plan(plan, self.redact)


# -- lookups that failed, as a plan tells them ----------------------------------

#: The key refused (or demanded when none was held), as a lookup's failure
#: names it in ``kind`` or ``cause``.
_KEY_REFUSED = "invalid_key"

#: The words of a warning for each cause of a failed lookup; ``{http}`` is
#: `` (HTTP n)`` when the status is known.
_CAUSE_WORDS = {
    "server_error": "the service answered an error{http}",
    "error_object": "the service answered an error{http}",
    "unexpected_status": "the service answered an error{http}",
    "http_error": "the service answered an error{http}",
    "redirect": "the service answered with a redirect{http}, which is not followed",
    "connection_error": "no reply came from the service",
    "certificate_unverified": "the service's certificate could not be verified",
    "malformed_reply": "the reply was not usable{http}",
    "schema_mismatch": "the reply was not usable{http}",
    "level_mismatch": "the reply was not usable{http}",
    "credential_echo": "the reply was not usable: it repeated the API key",
    _KEY_REFUSED: "the API refused the key",
}


def _failed(ws: _WorkState) -> bool:
    """Whether a lookup ended as a failure (failed, or not sent because the
    key had been refused); a cancelled one never reaches a plan."""
    return ws.failure is not None and ws.state in ("failed", "not_attempted")


def _cause(failure: Any) -> Optional[str]:
    return failure.cause if failure.kind == "lookup_failed" else failure.kind


def _lookup_warning(work: Any, failure: Any) -> Issue:
    """The ``plan.lookup_failed`` warning for a lookup ``work`` that ended
    with ``failure``: the level listed, under which parents and in which
    product, why (in a user's words, never the failure's reason, which may
    repeat what the service said), how many times it was tried, and that
    the requests under it are not counted."""
    request = work.request
    level = request.for_[0]
    parents = ", ".join(f"{name} {quoted(code)}" for name, code in work.expects.path)
    under = f" under {parents}" if parents else ""
    status = failure.status
    words = _CAUSE_WORDS.get(_cause(failure), "the request failed")
    cause = words.format(http=f" (HTTP {status:d})" if status is not None else "")
    tries = failure.attempts
    ended = f"could not be read after {tries:,} {'try' if tries == 1 else 'tries'}" if tries else "was not asked for"
    return Issue(
        code="plan.lookup_failed",
        message=f"The list of {quoted(level)} places{clipped(under)} in {clipped(str(request.product))} "
                f"{clipped(ended)}: {clipped(cause)}. The requests for the places it would have listed are not "
                f"counted in this plan.",
        product=request.product,
        retryable=failure.retryable,
        status=status,
    )


def lookup_warnings(lookups: Sequence[_WorkState]) -> tuple:
    """A ``plan.lookup_failed`` warning for each lookup of ``lookups`` that
    ended as a failure, in their order."""
    return tuple(_lookup_warning(ws.work, ws.failure) for ws in lookups if _failed(ws))


def key_error(lookups: Sequence[_WorkState], credential: Optional[Credential]) -> Optional[CredentialError]:
    """The ``CredentialError`` of a preview whose lookups met the service's
    refusal of the key, or None: ``credential.invalid`` when a key was
    held (the service refused it), ``credential.missing`` when none was
    (the service demanded one), worded as a listing of codes words it. The
    message never holds the key."""
    if not any(_failed(ws) and _KEY_REFUSED in (ws.failure.kind, ws.failure.cause) for ws in lookups):
        return None
    if credential is None:
        return CredentialError(_issue("credential.missing", "Listing codes for the plan sends a data request, which "
                                      "needs an API key; none is set.", field="key"))
    return CredentialError(_issue("credential.invalid", "The API refused the key while listing codes for the plan.",
                                  field="key"))
