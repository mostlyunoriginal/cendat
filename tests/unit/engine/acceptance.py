"""The acceptance exercise: its checks and its scenarios.

Written only against :mod:`cendat.contracts`, the public names of
:mod:`cendat.engine` and the harness interface
(:mod:`cendat.testing.harness`); a test enforces it. The tests in
``test_acceptance.py`` and ``test_acceptance_generated.py`` run these
scenarios against the ``harness`` fixture; to run them against another
engine, override that fixture with that engine's harness.

**Expected answers come from outside the engine.** Every scenario compares
what an engine returns with ``harness.expected(name)``: the places each
target asks for, enumerated; the rows as a multiset; the columns in order;
the identifiers that have boundaries. Nothing here derives what was asked
from a result's own ledger.

**What every result is checked for** (:func:`check_result`):

* coverage: every place the query asks for is in exactly one leaf
  partition's extent, and no other place is in any;
* rows: the rows of the places whose data is settled are exactly the
  expected rows of those places, repeats included; no other row is held;
* columns: the expected names, in order;
* boundaries: every boundary held is a true one; the rows lacking one are
  those the coverage counts; a lookup by identifier gives the boundary of
  that identifier, in its shape, for every identifier of the set, and None
  for one that has none (:func:`check_feature_lookup`, which counts in
  :data:`CHECKS_RUN` whether it ran: only where boundaries were asked for);
* completeness: ``complete`` exactly when nothing is unresolved, with no
  failures; at the end of a scenario, exactly when the world allows it;
* row order (a complete result): each leaf's rows one block, the blocks in
  ledger order, each block in the order of the reply that answered it;
  and one query run twice gives the same order;
* missing (for an incomplete result, where the scenario says): the places
  left unresolved are exactly the places the faults withheld.

**What every run is checked for against the trace** (:func:`check_requests`,
:func:`check_trace`), the harness's record of what went on the wire, which
the engine cannot write. The transport reads each request off the wire as
the service would (endpoint, product, vintage, ``for``, ``in``, the ordered
``get``); the engine's account of a send (its kind, run, work and attempt)
only says which unit of work it claims the send for:

* requests: every request the run sent is one its query permits, by what
  it is on the wire: metadata of a product the query names, belonging to
  no work; a data request belonging to a unit of work, for a product and
  level of a target, asking only for the target's variables (or group) and
  the identifiers its options ask for, the variables in the query's order
  (a lookup: identifiers only, of a parent level); a boundary request
  belonging to a unit of work, when boundaries are asked for; every code
  it names existing in the world or named by the query. Nothing else;
* trace: every send of a run the result records is of a work item it
  records; every work record's attempts are the sends the trace shows for
  that work, one for one: the n-th send is attempt n by the engine's
  account and on record, the request sent is exactly the request on
  record (URL, product, predicate, projection), the status and bytes are
  the send's (a cancelled attempt is the last and records no reply); a
  work item that settled something settled it from the reply the trace
  shows for it (its rows, its codes, its features).

**Events** (:func:`check_events`) of every run, in full, once it has ended.

**Retries** (:func:`check_retry_sends`): every request a retry sends asks
only for what was outstanding, and nothing outstanding is left unasked; a
data request is for the targets whose columns it asks for (two targets of
one product and level differ by their variables).

**Rows** are compared as multisets everywhere: a microdata place's
identical rows count separately. The fake services order each reply's
rows by a hash of the request, so two chunks of columns of one partition
come in independent orders and a join by position is seen.

A failed check raises :class:`AcceptanceFailure` naming the check.

**Row identity** (``TableView.row_id``) is stable within a result and across
saving and loading; it is not promised across a retry, whose rows may come
in another order, so a retry is compared with the expected answer as a
multiset.
"""

from __future__ import annotations

import collections
import collections.abc
import dataclasses
import json
import threading

from cendat.contracts import (
    ALL,
    Clause,
    Group,
    LevelRef,
    Options,
    ProductRef,
    Query,
    Target,
    Variables,
    AttemptFinished,
    CendatError,
    EventsDropped,
    IncompleteResultError,
    OperationCancelled,
    PhaseChanged,
    Plan,
    PlanReady,
    Progress,
    Result,
    RetryScheduled,
    RunFinished,
    RunStarted,
    RunStateError,
    TableView,
    WorkAdded,
    WorkFinished,
    event_problems,
    request_url,
)
from cendat.engine import (
    Budgets,
    CancelToken,
    Credential,
    EngineSettings,
    PlanPolicy,
    RetrySelector,
    RunSettings,
    RunState,
    archive_info,
    load_result,
    retry_eligibility,
)
from cendat.testing.harness import Fault

PHASES = ("resolving", "planning", "executing", "reconciling", "finishing")
WORK_EVENTS = (WorkAdded, AttemptFinished, RetryScheduled, WorkFinished)
#: The outer limit on a wait for something that must happen.
WAIT = 30.0
#: How long a cancelled run may take to end.
CANCEL_SECONDS = 5.0
#: How long the exercise watches for something that must not happen.
QUIET = 0.5
#: A second synthetic key, for a retry after the first was refused.
OTHER_KEY = "fedcba9876543210fedcba9876543210"


class AcceptanceFailure(AssertionError):
    """A check of the exercise failed; :attr:`check` names it."""

    def __init__(self, check: str, detail: str) -> None:
        super().__init__(f"[{check}] {detail}")
        self.check = check


def expect(condition, check: str, detail: str) -> None:
    if not condition:
        raise AcceptanceFailure(check, detail)


# --------------------------------------------------------------------------
# Runs and their events
# --------------------------------------------------------------------------


class Recorder:
    """Collects a run's events, and lets the exercise wait for one."""

    def __init__(self) -> None:
        self.events: list = []
        self._cond = threading.Condition()

    def __call__(self, event) -> None:
        with self._cond:
            self.events.append(event)
            self._cond.notify_all()

    def wait_for(self, predicate, timeout: float = WAIT) -> bool:
        with self._cond:
            return self._cond.wait_for(lambda: any(predicate(e) for e in self.events), timeout)

    def snapshot(self) -> list:
        with self._cond:
            return list(self.events)


class Tracked:
    """A run, its query, its recorded events and the sends the trace
    attributes to it."""

    def __init__(self, run, recorder: Recorder, mark: int, query=None) -> None:
        self.run = run
        self.recorder = recorder
        self.mark = mark
        self.query = query
        self.sends: tuple = ()

    @property
    def id(self) -> str:
        return self.run.id


class Session:
    """Starts every run of a scenario with a recorder, and checks each run's
    events when it ends."""

    def __init__(self, harness) -> None:
        self.h = harness
        self.ended: list = []  # runs whose streams were checked
        self.results: list = []
        self.mark = len(harness.sends())
        _SESSIONS.append(self)

    def sends(self) -> tuple:
        """Every send made since the session began."""
        return tuple(self.h.sends()[self.mark:])

    def _tee(self, recorder: Recorder, on_event):
        if on_event is None:
            return recorder

        def both(event) -> None:
            recorder(event)
            on_event(event)

        return both

    def _settings(self, settings):
        """The harness's own run settings; of a scenario that gives some, those,
        with the harness's width unless it gives one."""
        own = getattr(self.h, "run_settings", RunSettings())
        if settings is None:
            return own
        return dataclasses.replace(settings, max_workers=own.max_workers) if settings.max_workers == RunSettings().max_workers else settings

    def start(self, what, *, engine=None, settings=None, on_event=None) -> Tracked:
        engine = engine or self.h.engine
        recorder = Recorder()
        mark = len(self.h.sends())
        run = engine.start(what, settings=self._settings(settings), on_event=self._tee(recorder, on_event))
        return Tracked(run, recorder, mark, query=what.query if isinstance(what, Plan) else what)

    def retry(self, result, *, engine=None, which=RetrySelector(), settings=None) -> Tracked:
        engine = engine or self.h.engine
        recorder = Recorder()
        mark = len(self.h.sends())
        run = engine.retry(result, which=which, settings=self._settings(settings), on_event=recorder)
        return Tracked(run, recorder, mark, query=result.query)

    def finish(self, tracked: Tracked, *, timeout: float = WAIT, events: bool = True, result_needed: bool = True,
               alone: bool = True):
        """The run's result (None for a failed run, unless ``result_needed``),
        once its events have been delivered and checked. The streams of the
        runs that ended earlier are looked at again: nothing may have come
        after their ``RunFinished`` meanwhile. The run's requests and its
        work records are checked against the trace; it has exactly as many
        attempts on record as the trace shows sends of it (``alone`` is
        kept for callers; the trace tells runs apart)."""
        expect(tracked.run.wait(timeout), "terminal", f"run {tracked.id} did not end within {timeout} s")
        tracked.sends = tuple(x for x in self.h.sends() if x.run == tracked.id)
        why = ""
        try:
            result = tracked.run.result(timeout=WAIT)
        except CendatError as error:
            result = None
            why = f" ({', '.join(error.codes)}: {error.issues[0].message[:300]})"
        if events:
            expect(tracked.recorder.wait_for(lambda e: isinstance(e, RunFinished), WAIT), "events",
                   f"run {tracked.id}: RunFinished was not delivered")
            check_events(tracked, result)
            for earlier in self.ended:
                late = earlier.recorder.snapshot()
                expect(sum(isinstance(e, RunFinished) for e in late) == 1 and isinstance(late[-1], RunFinished), "events",
                       f"run {earlier.id}: an event after RunFinished")
            self.ended.append(tracked)
        expect(result is not None or not result_needed, "terminal",
               f"run {tracked.id} ended {tracked.run.state.name} without a result{why}")
        if result is not None:
            self.results.append(result)
            _ORIGIN[id(result)] = self
        if tracked.query is not None:
            check_requests(self.h, tracked)
        if result is not None:
            attempts = sum(len(r.attempts) for r in result.coverage.work if r.run == tracked.id)
            unsent = sum(_cancelled_unsent(r, tracked.sends) for r in result.coverage.work if r.run == tracked.id)
            sent = sum(1 for x in tracked.sends if x.kind != "metadata")
            expect(attempts - unsent == sent, "attempts",
                   f"run {tracked.id}: {attempts} attempts on record ({unsent} cancelled before they were sent), {sent} sends")
            check_trace(result, self.h.sends())
        return result


def _cancelled_unsent(record, sends) -> bool:
    """Whether the last attempt on record was cancelled before its thread gave
    it to the transport: it has no reply, and no send of it is in the trace."""
    last = record.attempts[-1] if record.attempts else None
    return (last is not None and last.outcome == "cancelled" and last.status is None
            and not any(x.run == record.run and x.work == record.work.id and x.attempt == last.n for x in sends))


#: Every session of the scenarios that have run and not been closed.
_SESSIONS: list = []
#: The session whose run returned a result, by the result's id (the result
#: is kept alive by its session until the session is closed).
_ORIGIN: dict = {}


def close_sessions() -> None:
    """Close every result the scenarios' runs returned (a result that shares
    rows with a loaded one keeps its files open until it is closed)."""
    _ORIGIN.clear()
    while _SESSIONS:
        for result in _SESSIONS.pop().results:
            try:
                result.close()
            except Exception:  # noqa: BLE001 - closing is best effort here
                pass


def cancel_at(session: Session, tracked: Tracked, stall, condition=None):
    """Cancel the run once ``stall`` holds one of its sends (and, if given,
    once an event meets ``condition``): the result, CANCELLED."""
    expect(stall.wait_entered(WAIT), "boundary", f"run {tracked.id} never reached the boundary")
    if condition is not None:
        expect(tracked.recorder.wait_for(condition, WAIT), "boundary", f"run {tracked.id}: the boundary's event never came")
    tracked.run.cancel()
    expect(tracked.run.wait(CANCEL_SECONDS), "cancel", f"run {tracked.id} did not end within {CANCEL_SECONDS} s of a cancel")
    result = session.finish(tracked)
    expect(tracked.run.state == RunState.CANCELLED, "cancel", f"run {tracked.id} ended {tracked.run.state.name}")
    return result


def check_events(tracked: Tracked, result) -> None:
    """The whole event stream of an ended run (see the module docstring)."""
    events = tracked.recorder.snapshot()
    run = tracked.run
    who = f"run {run.id}"
    expect(events and isinstance(events[0], RunStarted), "events", f"{who}: the stream does not start with RunStarted")
    expect([e.seq for e in events] == list(range(1, len(events) + 1)), "events", f"{who}: seq is not 1, 2, 3 ...")
    expect(all(e.run_id == run.id for e in events), "events", f"{who}: an event of another run")
    expect(all(a.at <= b.at for a, b in zip(events, events[1:])), "events", f"{who}: 'at' decreases")
    finished = [i for i, e in enumerate(events) if isinstance(e, RunFinished)]
    expect(len(finished) == 1, "events", f"{who}: {len(finished)} RunFinished events")
    expect(finished[0] == len(events) - 1, "events", f"{who}: an event after RunFinished")
    phases = [PHASES.index(e.phase) for e in events if isinstance(e, PhaseChanged)]
    expect(all(a < b for a, b in zip(phases, phases[1:])), "events", f"{who}: phases out of order: {phases}")
    ready = [i for i, e in enumerate(events) if isinstance(e, PlanReady)]
    expect(len(ready) <= 1, "events", f"{who}: more than one PlanReady")
    for problem in event_problems(events, "run"):  # the shared statement of each operation's events
        expect(False, "events", f"{who}: {problem}")
    if result is not None:
        lookups = {r.work.id for r in result.coverage.work if r.work.kind == "lookup"}
        for i, e in enumerate(events):
            if isinstance(e, WORK_EVENTS):
                wid = e.parent if isinstance(e, WorkAdded) else e.work_id
                if wid not in lookups:
                    expect(ready and i > ready[0], "events", f"{who}: {type(e).__name__} of {wid} before PlanReady")
    final = events[-1]
    if not any(isinstance(e, EventsDropped) for e in events):
        for i, e in enumerate(events):
            if isinstance(e, RetryScheduled):
                again = any(isinstance(x, AttemptFinished) and x.work_id == e.work_id and x.attempt > e.attempt
                            for x in events[i + 1:])
                expect(again or final.state == RunState.CANCELLED, "events",
                       f"{who}: retry of {e.work_id} scheduled and never attempted")
    expect(final.state == run.state, "events", f"{who}: RunFinished says {final.state.name}, the run {run.state.name}")
    if result is None:
        expect(final.state == RunState.FAILED and final.issues, "events", f"{who}: no result, yet not a failed run")
        return
    expect(final.complete == result.complete, "events", f"{who}: RunFinished.complete differs from the result's")
    expect(final.summary == result.coverage.summary(), "events", f"{who}: RunFinished.summary differs from the result's")
    progress = [e for e in events if isinstance(e, Progress)]
    if progress:
        last = progress[-1]
        expect(last.done == last.total, "events", f"{who}: the last Progress is {last.done} of {last.total}")
        rows = sum(s.n_rows for s in result.sets)
        expect(last.rows == rows, "events", f"{who}: the last Progress has {last.rows} rows, the result {rows}")
        # Every reply body the run received, of every kind and outcome, by
        # the transport's own record of what it returned to this run; not one
        # that came after its attempt was cancelled, which the run never saw:
        # such an attempt records no bytes (one whose body was cut off does,
        # and was seen, whether or not it was asked for again).
        unseen = {(r.work.id, len(r.attempts)) for r in result.coverage.work
                  if r.run == tracked.id and r.attempts and r.attempts[-1].outcome == "cancelled" and r.attempts[-1].status is None
                  and r.attempts[-1].bytes is None}
        received = sum(x.nbytes or 0 for x in tracked.sends if (x.work, x.attempt) not in unseen)
        expect(last.bytes == received, "events",
               f"{who}: the last Progress has {last.bytes} bytes, the transport returned {received}")


def check_preview_events(recorder: Recorder) -> None:
    expect(recorder.wait_for(lambda e: isinstance(e, PlanReady), WAIT), "events", "a preview delivered no PlanReady")
    events = recorder.snapshot()
    expect(isinstance(events[0], RunStarted), "events", "a preview's events do not start with RunStarted")
    expect([e.seq for e in events] == list(range(1, len(events) + 1)), "events", "a preview's seq is not 1, 2, 3 ...")
    expect(isinstance(events[-1], PlanReady) and not any(isinstance(e, RunFinished) for e in events), "events",
           "a preview's events do not end with PlanReady")
    for problem in event_problems(events, "preview"):
        expect(False, "events", f"a preview: {problem}")


# --------------------------------------------------------------------------
# The trace
# --------------------------------------------------------------------------


def _named_codes(query, name: str) -> set:
    """Every code a clause of the query names for the level ``name``."""
    out = set()
    for clause in query.scope:
        codes = dict(clause.where).get(name, ALL)
        if codes is not ALL:
            out |= set(codes)
    return out


#: The identifier columns a query may ask for besides its measures.
IDENTIFIER_COLUMNS = ("NAME", "GEO_ID")


def permitted_columns(query, t: int) -> tuple:
    """What a data request for target ``t`` may name in ``get``, read from
    the query alone, in order: its variables (or its group), then ``NAME``
    when the options ask for names and ``GEO_ID`` when they ask for
    identifiers or boundaries."""
    target = query.targets[t]
    options = query.options
    out = [f"group({target.measures.name})"] if isinstance(target.measures, Group) else list(target.measures.names)
    if options.names:
        out.append("NAME")
    if options.geoids or options.geometry:
        out.append("GEO_ID")
    return tuple(dict.fromkeys(out))


def projection_fits(get, permitted) -> bool:
    """Whether a ``get`` asks only for what is permitted, each name once,
    the measures in the query's order (identifiers may stand anywhere: a
    chunk of columns repeats them to be joined on)."""
    get = tuple(get)
    if not get or len(set(get)) != len(get) or not set(get) <= set(permitted):
        return False
    measures = [g for g in get if g not in IDENTIFIER_COLUMNS]
    return _subsequence(measures, [p for p in permitted if p not in IDENTIFIER_COLUMNS])


def check_requests(h, tracked) -> None:
    """Every request the run sent, as the transport read it off the wire,
    is one its query permits (see the module docstring): a metadata request
    for a product the query names, belonging to no work; a data request
    belonging to a unit of work, for a product and level of a target, its
    ``get`` within what the query asks for (a lookup: identifiers of a
    parent level); a boundary request belonging to a unit of work, when
    boundaries are asked for; every code named existing in the world or
    named by the query. The endpoint decides what a request is, not the
    engine's account of it. A request that matches nothing is reported,
    not skipped."""
    query = tracked.query
    products = {t.product for t in query.targets}
    for sent in tracked.sends:
        what = f"run {tracked.id}: a {sent.endpoint} request (by the engine's account {sent.kind!r}, work {sent.work})"
        if sent.endpoint == "metadata":
            expect(sent.kind == "metadata" and sent.work is None, "requests", f"{what} belongs to work: {sent.url[:160]}")
            expect(sent.product in products, "requests",
                   f"{what} asks for the metadata of a product the query does not name: {sent.url[:160]}")
            continue
        if sent.endpoint == "data":
            expect(sent.kind in ("lookup", "data") and sent.work is not None, "requests",
                   f"{what} belongs to no unit of work: {sent.url[:160]}")
        elif sent.endpoint in ("tiger_query", "tiger_count"):
            expect(sent.kind == "geometry" and sent.work is not None, "requests",
                   f"{what} belongs to no unit of work: {sent.url[:160]}")
        else:
            expect(False, "requests", f"{what} is for nothing a query needs: {sent.url[:160]}")
        fits = []
        for i, t in enumerate(query.targets):
            names = tuple(t.level.hierarchy)
            if sent.kind == "geometry":
                if query.options.geometry and sent.vintage == t.product.vintage and sent.level == t.level.name:
                    fits.append(t)
            elif sent.kind == "lookup":
                if sent.product == t.product and sent.level in names[:-1] and sent.columns \
                        and set(sent.columns) <= set(IDENTIFIER_COLUMNS):
                    fits.append(t)
            elif sent.product == t.product and sent.level == t.level.name and projection_fits(sent.columns,
                                                                                              permitted_columns(query, i)):
                fits.append(t)
        expect(fits, "requests", f"{what} is for no target of its query (product, level or columns): {sent.url[:160]}")
        explained = False
        for t in fits:
            names = tuple(t.level.hierarchy)
            asked = [(n, c) for n, c in sent.path if c is not ALL]
            if sent.codes not in (None, ALL):
                asked += [(sent.level, c) for c in sent.codes]
            if all(c in _named_codes(query, n) or any(p[names.index(n)] == c for p in h.places(t.product, n))
                   for n, c in asked if n in names):
                explained = True
                break
        expect(explained, "requests", f"{what} names codes that exist nowhere: {sent.url[:160]}")


def counts_only(sent) -> bool:
    """Whether a boundary request only counts features (it fetches none, so
    asking it about a whole area asks for nothing again), as the service
    read it."""
    return sent.counts_only


#: The most of a reply behind another that is read whole when nobody limited one
#: (``budgets.reply_bytes`` at its default).
CUT_OFF = Budgets().reply_bytes


def _reply_codes(sent, level: str) -> set:
    if sent.reply is None or level not in sent.reply[0]:
        return set()
    k = list(sent.reply[0]).index(level)
    return {row[k] for row in sent.reply[1]}


def _same_request(sent, request) -> bool:
    """Whether the send, as the service read it, is the request on record:
    the same URL, and for a data request the same product, predicate
    (``for``, ``in``) and ``get``, in order."""
    if sent.url != request_url(request):
        return False
    if request.endpoint != "data":
        return True
    get = ((f"group({request.group})",) if request.group is not None else ()) + tuple(request.get)
    return (sent.endpoint == "data" and sent.product == request.product and tuple(sent.columns) == get
            and sent.for_ == tuple(request.for_) and tuple(sent.in_) == tuple(tuple(p) for p in request.in_))


def check_trace(result, trace) -> None:
    """The result's work records against the trace: every send the trace
    gives the result's own run is of a work item the result records (a
    retry keeps an earlier run's records only for the roots its fresh walk
    still makes, so an earlier run's send may have no record); each
    record's attempts are the sends of its work, one for one: the n-th send
    is attempt n by the engine's account and on record, the request sent is
    the request on record, and each attempt records the status and bytes
    of its send (a cancelled attempt is the last; it records no reply, or, one
    that came and was not used, its reply's status and bytes; and when it was
    cancelled before it was given to the transport it has no send. But one whose
    reply passed what is read whole of a reply behind another is followed by
    another attempt of the same request, and records no status and the bytes that
    came, no fewer than that); a
    record that settled something settled it from the reply the trace
    shows for its last attempt."""
    runs = {r.run for r in result.coverage.work}
    recorded = {(r.run, r.work.id) for r in result.coverage.work}
    by = collections.defaultdict(list)
    for sent in trace:
        if sent.run in runs and sent.work is not None:
            if sent.run != result.run_id and (sent.run, sent.work) not in recorded:
                continue
            expect((sent.run, sent.work) in recorded, "trace",
                   f"run {sent.run} sent for work {sent.work}, which the result does not record: {sent.url[:160]}")
            by[(sent.run, sent.work)].append(sent)
    for record in result.coverage.work:
        if record.work.request is None:
            continue
        sends = by.get((record.run, record.work.id), [])
        who = f"work {record.work.id} of run {record.run}"
        expect(len(sends) == len(record.attempts) - _cancelled_unsent(record, sends), "trace",
               f"{who}: {len(record.attempts)} attempts on record, {len(sends)} sends in the trace")
        for n, (attempt, sent) in enumerate(zip(record.attempts, sends), 1):
            expect(sent.attempt == n == attempt.n, "trace",
                   f"{who}: its send {n} is attempt {sent.attempt} by the engine's account, attempt {attempt.n} on record")
            expect(_same_request(sent, record.work.request), "trace",
                   f"{who}: attempt {n} sent {sent.url[:160]}; on record {request_url(record.work.request)[:160]}")
            if attempt.outcome == "cancelled":
                reply = attempt.status, attempt.bytes
                if n < len(record.attempts):
                    expect(attempt.status is None and (attempt.bytes or 0) >= CUT_OFF and attempt.bytes == sent.nbytes, "trace",
                           f"{who}: cancelled attempt {n} is not the last, and records {reply}")
                    continue
                expect(reply in ((None, None), (sent.status, sent.nbytes or None)), "trace",
                       f"{who}: cancelled attempt {n} is not the last, or records {reply}, the trace {sent.status}")
                continue
            expect(attempt.status == sent.status, "trace",
                   f"{who}: attempt {attempt.n} records status {attempt.status}, the trace {sent.status}")
            if attempt.bytes is not None or attempt.outcome in ("ok", "empty"):
                expect(attempt.bytes == sent.nbytes, "trace",
                       f"{who}: attempt {attempt.n} records {attempt.bytes} bytes, the trace {sent.nbytes}")
        if record.state not in ("answered", "empty", "expanded") or not sends:
            continue
        last = sends[-1]
        if record.state == "expanded" and last.status not in (200, 204):
            continue  # subdivided: an over-long request settles nothing
        expect(last.status in (200, 204), "trace", f"{who} settled from a reply of status {last.status}")
        kind = record.work.kind
        if kind in ("data", "confirm"):
            # Every row of a reply is kept: none is dropped for another leaf.
            rows = 0 if last.reply is None else len(last.reply[1])
            if record.state == "empty":
                expect(rows == 0, "trace", f"{who} settled as empty from a reply of {rows} rows")
            else:
                expect(record.rows == rows, "trace", f"{who} settled {record.rows} rows from a reply of {rows}")
        elif kind == "lookup":
            level = record.work.request.for_[0]
            found = _reply_codes(last, level)
            expect(set(record.found) == found, "trace", f"{who} found {sorted(record.found)[:4]}, the reply {sorted(found)[:4]}")
        elif kind.startswith("geometry"):
            features = (last.document or {}).get("features") if isinstance(last.document, collections.abc.Mapping) else None
            count = len(features) if isinstance(features, (list, tuple)) else 0
            expect((record.rows or 0) <= count, "trace", f"{who} settled {record.rows} boundaries from a reply of {count}")


def delivered_places(tracked, te, kind: str = "data") -> set:
    """The places of a target that the run's delivered, successful replies
    of ``kind`` answered (a boundary reply: the places it held a feature
    for)."""
    out = set()
    for sent in tracked.sends:
        if sent.kind != kind or sent.status not in (200, 204):
            continue
        if kind == "geometry":
            features = (sent.document or {}).get("features", ()) if sent.document is not None else ()
            ids = {f["properties"].get("GEOID") for f in features if isinstance(f.get("properties"), collections.abc.Mapping)}
            out |= {p for p in send_places(sent, te) if "".join(p) in ids}
        elif sent.status == 204:
            out |= send_places(sent, te)
        elif sent.reply is not None and all(n in sent.reply[0] for n in te.hierarchy):
            at = [list(sent.reply[0]).index(n) for n in te.hierarchy]
            out |= send_places(sent, te) & {tuple(row[q] for q in at) for row in sent.reply[1]}
    return out & te.places


# --------------------------------------------------------------------------
# Places
# --------------------------------------------------------------------------


def _pattern_has(pattern, place) -> bool:
    pattern = tuple(pattern)
    width = len(place)
    if len(pattern) < width:
        pattern = pattern[:-1] + (ALL,) * (width - len(pattern)) + pattern[-1:]
    return all(v is ALL or v == x for v, x in zip(pattern, place))


def partition_has(partition, place) -> bool:
    """Whether a place lies in a partition's own pattern (nothing is ever
    excluded from a partition)."""
    return _in_extent(_extent(partition, len(place)), place)


def _extent(partition, width: int) -> tuple:
    """A partition's pattern for places of ``width`` codes, made once: the
    patterns that name a whole place (looked up as a set), and the
    others."""
    values = tuple(code for _, code in partition.path)
    bases = [values + (ALL,)] if partition.codes is ALL else [values + (c,) for c in partition.codes]
    whole = frozenset(b for b in bases if len(b) == width and ALL not in b)
    rest = tuple(b for b in bases if not (len(b) == width and ALL not in b))
    return whole, rest


def _in_extent(extent, place) -> bool:
    whole, rest = extent
    return place in whole or any(_pattern_has(b, place) for b in rest)


def owed_places(result, te) -> set:
    """The places asked for that lie under a listing the result still owes
    (at a code that listing did not find): no leaf need hold them, and they
    are unresolved."""
    owed = [d for d in result.coverage.owed_discoveries() if d.target == te.target]
    return {p for p in te.places if any(d.under(p) for d in owed)}


def leaves(result, te) -> list:
    return [pc for pc in result.coverage.partitions if pc.is_leaf and pc.partition.target == te.target]


def leaf_map(result, te) -> dict:
    """Each place the query asks for, and the one leaf that holds it; also
    checks that no other place is in a leaf. A result cancelled before its
    plan was fixed stands for a target's whole intent with unresolved
    placeholders, which must cover every place asked for."""
    own = leaves(result, te)
    out = {}
    unplanned = result.plan_digest is None
    width = len(te.hierarchy)
    owed = owed_places(result, te)
    extents = [(pc, _extent(pc.partition, width)) for pc in own]
    for place in te.universe:
        hits = [pc for pc, extent in extents if _in_extent(extent, place)]
        if unplanned:
            if place in te.places:
                expect(hits and all(pc.data == "unresolved" for pc in hits), "coverage",
                       f"target {te.target}: {place} is not covered before the plan")
                out[place] = hits[0]
            continue
        wanted = 1 if place in te.places else 0
        if place in owed and not hits:
            continue  # under a listing still owed: no leaf is made for it
        expect(len(hits) == wanted, "coverage",
               f"target {te.target}: {place} is in {len(hits)} leaves ({[pc.id for pc in hits]}), not {wanted}")
        if hits:
            out[place] = hits[0]
    return out


def row_place(row, te) -> tuple:
    return tuple(row[te.columns.index(n)] for n in te.hierarchy)


def send_places(sent, te) -> set:
    """The places of a target that a send asks about."""
    if sent.kind == "geometry":
        if sent.vintage != te.product.vintage or sent.level != te.level:
            return set()
    elif sent.product != te.product or sent.level not in te.hierarchy:
        return set()
    if sent.kind in ("data", "geometry") and sent.level != te.level:
        return set()
    k = te.hierarchy.index(sent.level)
    out = set()
    for place in te.universe:
        values = dict(zip(te.hierarchy, place))
        if any(c is not ALL and values.get(n) != c for n, c in sent.path):
            continue
        if sent.codes is not None and sent.codes is not ALL and place[k] not in sent.codes:
            continue
        out.add(place)
    return out


def faulted_places(sends, te, behaviors) -> set:
    out = set()
    for s in sends:
        if s.fault in behaviors:
            out |= send_places(s, te)
    return out & te.places


def places(te, **where) -> set:
    """The places asked for whose codes are as given."""
    return {p for p in te.places if all(dict(zip(te.hierarchy, p))[k] == v for k, v in where.items())}


def settled(result, te) -> set:
    return {p for p, pc in leaf_map(result, te).items() if pc.data in ("answered", "empty")}


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------


def check_result(result, expected, *, final: bool = False, withheld=None) -> None:
    """A result against the expected answer (see the module docstring).
    ``withheld``: for each target index, the places the faults withheld; the
    places left unresolved must be exactly those."""
    expect(isinstance(result, Result), "result", f"not a result: {result!r}")
    expect(len(result.sets) == len(expected.targets), "result", "a set per target")
    unresolved = False
    for te in expected.targets:
        s = result.sets[te.target]
        expect(s.target == expected.query.targets[te.target], "result", f"set {te.target} answers another target")
        where = leaf_map(result, te)
        # A place under a listing still owed is owed, even inside a leaf
        # that answered: its rows may or may not have arrived.
        owed = owed_places(result, te)
        done = {p for p, pc in where.items() if pc.data in ("answered", "empty")} - owed
        kept = {p for p, pc in where.items() if pc.data == "unresolved"} | owed
        unresolved = unresolved or any(pc.unresolved for pc in leaves(result, te)) or bool(
            [d for d in result.coverage.owed_discoveries() if d.target == te.target])
        if s.columns is None:
            # An engine that says it learned no columns still owes the rows of
            # every place it settled.
            owed = [r for r in te.rows if row_place(r, te) in done]
            expect(s.n_rows == 0, "rows", f"set {te.target} holds rows without columns")
            expect(not owed, "rows", f"set {te.target} has no columns, and {len(owed)} rows of places it settled are owed")
        else:
            names = tuple(c.name for c in s.columns)
            expect(names == te.columns, "columns", f"set {te.target}: columns {names}, expected {te.columns}")
            got = collections.Counter(s.page(0, s.n_rows).rows)
            want = collections.Counter(r for r in te.rows if row_place(r, te) in done)
            # An unresolved leaf keeps the rows that arrived for it: each a
            # row of the world, of a place in it.
            may = collections.Counter(r for r in te.rows if row_place(r, te) in kept)
            extra = got - want
            if want - got or extra - may:
                shown = sorted((extra - may).elements(), key=repr)[:3]
                lacking = sorted((want - got).elements(), key=repr)[:3]
                raise AcceptanceFailure("rows", f"set {te.target}: rows not expected {shown}; rows lacking {lacking}")
        check_boundaries(result, te)
        if withheld is not None:
            missing = {p for p, pc in where.items() if pc.data == "unresolved"} | owed_places(result, te)
            wanted = set(withheld.get(te.target, ()))
            expect(missing == wanted, "missing",
                   f"set {te.target}: unresolved {sorted(missing - wanted)[:4]} not withheld; "
                   f"withheld {sorted(wanted - missing)[:4]} not unresolved")
    expect(result.complete == (not unresolved), "complete", f"complete is {result.complete} with unresolved={unresolved}")
    session = _ORIGIN.get(id(result))
    if result.complete and session is not None:
        check_row_order(result, expected, session.sends())
    if result.complete:
        expect(result.failures == (), "complete", "a complete result with failures")
    if final:
        expect(result.data_complete, "complete", f"the data is not complete: {[f['kind'] for f in result.failures]}")
        expect(result.complete == expected.complete_possible, "complete",
               f"complete is {result.complete}; the world allows {expected.complete_possible}")


def _subsequence(short, long) -> bool:
    it = iter(long)
    return all(any(x == y for y in it) for x in short)


def check_row_order(result, expected, sends) -> None:
    """Rows are in ledger order, then in reply order: every leaf's rows are
    one block; the blocks follow the ledger; within a block the rows are in
    the order of the replies that answered them (each run of rows a
    subsequence of one reply: a leaf's own reply, then its checks')."""
    for te in expected.targets:
        s = result.sets[te.target]
        if s.columns is None or s.n_rows == 0:
            continue
        names = [c.name for c in s.columns]
        pos = [names.index(n) for n in te.hierarchy]
        where = leaf_map(result, te)
        order = {pc.id: k for k, pc in enumerate(leaves(result, te))}
        blocks: list = []
        for row in s.page(0, s.n_rows).rows:
            place = tuple(row[q] for q in pos)
            leaf = where[place].id
            if blocks and blocks[-1][0] == leaf:
                blocks[-1][1].append(place)
            else:
                blocks.append((leaf, [place]))
        ids = [b[0] for b in blocks]
        expect(len(ids) == len(set(ids)), "row-order", f"set {te.target}: the rows of a partition are not one block ({ids[:6]})")
        expect(ids == sorted(ids, key=order.__getitem__), "row-order", f"set {te.target}: partitions out of ledger order {ids[:6]}")
        replies: dict = {}
        for sent in sends:
            if sent.reply is None or sent.product != te.product or sent.level != te.level:
                continue
            header, rows = sent.reply
            if not all(n in header for n in te.hierarchy):
                continue
            at = [list(header).index(n) for n in te.hierarchy]
            got = [tuple(r[q] for q in at) for r in rows]
            for place in set(got):
                replies.setdefault(place, []).append(got)
        for leaf, block in blocks:
            expect(_in_reply_order(block, replies), "row-order",
                   f"set {te.target}: the rows of {leaf} are not in the order of any reply ({block[:4]})")


def _in_reply_order(block, replies) -> bool:
    """Whether ``block`` is made of consecutive runs, each a subsequence of
    a reply of its own (a leaf's reply, then each of its checks'): no reply
    gives two runs."""
    start = 0
    used: set = set()
    while start < len(block):
        best, which = 0, None
        for got in replies.get(block[start], ()):
            if id(got) in used:
                continue
            k = start
            for place in got:
                if k < len(block) and place == block[k]:
                    k += 1
            if k - start > best:
                best, which = k - start, got
        if not best:
            return False
        used.add(id(which))
        start += best
    return True


def check_same_order(a, b) -> None:
    """Two results of one query hold the same rows in the same order."""
    for x, y in zip(a.sets, b.sets):
        same = x.columns is None and y.columns is None or (
            x.n_rows == y.n_rows and x.page(0, x.n_rows).rows == y.page(0, y.n_rows).rows)
        expect(same, "row-order", "one query run twice gave its rows in different orders")


#: How often each check that can only run on some results ran, and how
#: often it did not and why: ``(check, "ran")`` or ``(check, reason)``.
CHECKS_RUN: collections.Counter = collections.Counter()
#: An identifier no place of the world has.
ABSENT_GEOID = "9990000US99999999999"


def check_boundaries(result, te) -> None:
    s = result.sets[te.target]
    if not te.geometry:
        expect(s.geometry is None, "boundaries", f"set {te.target} holds boundaries not asked for")
        check_feature_lookup(result, te)
        return
    if s.columns is None:
        check_feature_lookup(result, te)
        return
    g = s.geometry
    expect(g is not None, "boundaries", f"set {te.target} owes boundaries and holds none")
    for f in g.features():
        expect(f.geoid in te.geoids, "boundaries", f"set {te.target}: a boundary for {f.geoid}, which has none")
        # By content: the geometry is the world's, and the bounds are those
        # of its own coordinates.
        geometry = json.loads(f.geojson)
        expect(geometry == te.boundaries[f.geoid][0], "boundaries", f"set {te.target}: the boundary of {f.geoid} is not its shape")
        expect(tuple(f.bounds) == _bounds_of(geometry), "boundaries",
               f"set {te.target}: the bounds of {f.geoid} are not those of its coordinates")
    lacking = 0
    for row in range(s.n_rows):
        geoid = s.geoid(row)
        if geoid is None or g.feature(geoid) is None:
            lacking += 1
    counted = result.coverage.for_target(te.target).rows_without_geometry
    expect(lacking == counted, "boundaries", f"set {te.target}: {lacking} rows lack a boundary, coverage says {counted}")
    check_feature_lookup(result, te)


def check_feature_lookup(result, te) -> bool:
    """A lookup of a boundary by identifier returns the boundary of that
    identifier, in that place's shape in the world, for every identifier of
    the set's rows and of its boundaries; and None for an identifier that
    has none. Runs only when boundaries were asked for and the set holds
    rows; whether it ran, or why not, is counted in :data:`CHECKS_RUN`
    (and returned)."""
    s = result.sets[te.target]
    if not te.geometry:
        CHECKS_RUN["feature-lookup", "no boundaries asked for"] += 1
        return False
    if s.columns is None or s.geometry is None:
        CHECKS_RUN["feature-lookup", "no rows or no boundaries held"] += 1
        return False
    g = s.geometry
    held = {f.geoid for f in g.features()}
    identifiers = held | {x for x in (s.geoid(row) for row in range(s.n_rows)) if x is not None}
    for geoid in sorted(identifiers):
        f = g.feature(geoid)
        if geoid not in held:
            expect(f is None, "boundaries", f"set {te.target}: feature({geoid}) gives {getattr(f, 'geoid', f)}, which is not held")
            continue
        expect(f is not None and f.geoid == geoid, "boundaries",
               f"set {te.target}: feature({geoid}) gives the boundary of {getattr(f, 'geoid', None)}")
        expect(json.loads(f.geojson) == te.boundaries[geoid][0], "boundaries",
               f"set {te.target}: feature({geoid}) is not that place's shape")
    for absent in (ABSENT_GEOID, *sorted(te.geoids - held)[:3]):
        f = g.feature(absent)
        expect(f is None, "boundaries", f"set {te.target}: feature({absent}) gives {getattr(f, 'geoid', f)}, which is not held")
    CHECKS_RUN["feature-lookup", "ran"] += 1
    return True


def _bounds_of(geometry) -> tuple:
    """The bounds of a GeoJSON polygon or multipolygon, from its
    coordinates."""
    points = []

    def walk(value) -> None:
        if isinstance(value, list) and len(value) >= 2 and all(isinstance(v, (int, float)) for v in value[:2]):
            points.append(value)
        elif isinstance(value, list):
            for v in value:
                walk(v)

    walk(geometry.get("coordinates"))
    if not points:
        return ()
    return (min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points))


def lacking_boundaries(result, te) -> set:
    """The places of rows held that have no boundary."""
    s = result.sets[te.target]
    if not te.geometry or s.columns is None or s.geometry is None:
        return set()
    pos = [[c.name for c in s.columns].index(n) for n in te.hierarchy]
    out = set()
    for row, cells in enumerate(s.page(0, s.n_rows).rows):
        geoid = s.geoid(row)
        if geoid is None or s.geometry.feature(geoid) is None:
            out.add(tuple(cells[q] for q in pos))
    return out


def _base_places(partition, te) -> set:
    """The places of a partition's own pattern, before anything was carved
    out of it: what a request for it covers on the wire."""
    values = tuple(code for _, code in partition.path)
    bases = [values + (ALL,)] if partition.codes is ALL else [values + (c,) for c in partition.codes]
    return {p for p in te.universe if any(_pattern_has(b, p) for b in bases)}


def _widen(pattern, width: int) -> tuple:
    pattern = tuple(pattern)
    return pattern[:-1] + (ALL,) * (width - len(pattern)) + pattern[-1:]


def _root_key(p) -> tuple:
    """A root partition apart from its id: what a retry matches a fresh
    root of its walk with."""
    return (p.target, tuple(p.path), p.codes, tuple(p.expect))


def _fresh_roots(before, after) -> list:
    """The roots of ``after`` that ``before`` has no identical root for:
    places a retry fetches whole."""
    if after is None:
        return []
    old = {_root_key(pc.partition) for pc in before.coverage.partitions if pc.partition.split_from is None}
    return [pc.partition for pc in after.coverage.partitions if pc.partition.split_from is None
            and _root_key(pc.partition) not in old]


class _Root:
    """A fresh root of a retry, seen as an outstanding leaf of it."""

    data = "unresolved"

    def __init__(self, partition) -> None:
        self.partition = partition
        self.id = partition.id


def _descendants(result, ids) -> set:
    out = set(ids)
    grew = True
    while grew:
        grew = False
        for pc in result.coverage.partitions:
            if pc.partition.split_from in out and pc.id not in out:
                out.add(pc.id)
                grew = True
    return out


def check_retry_sends(before, sends, expected, *, which=RetrySelector(), proceeds: bool = True, after=None) -> None:
    """The requests of a retry of ``before`` asked only for what was
    outstanding there (within ``which``), and, when the retry could
    ``proceed``, left nothing outstanding unasked.

    A data request is for what was outstanding when it lies within the
    pattern of a leaf whose data was outstanding, or within a root of the
    retry's result (``after``) that ``before`` has no identical root for
    (the retry walked its target afresh and fetches such a root whole); a
    boundary request likewise, for a leaf with rows lacking a boundary or
    whose data was outstanding (boundaries are planned before the data is
    known). A lookup walks a target with an unresolved leaf, a listing
    still owed or an outstanding boundary for a selected, answered leaf."""
    chosen_ids = None if which.partitions is None else _descendants(before, which.partitions)
    fresh = _fresh_roots(before, after) if which.what in ("all", "data") else []
    owed = {}
    for te in expected.targets:
        own = [pc for pc in leaves(before, te) if chosen_ids is None or pc.id in chosen_ids]
        existing = {row_place(r, te) for r in te.rows}
        lacking = lacking_boundaries(before, te)
        data_leaves, geo_leaves = [], []
        for pc in own:
            extent = {p for p in te.universe if partition_has(pc.partition, p)}
            if pc.data == "unresolved" and which.what in ("all", "data"):
                data_leaves.append((pc, extent))
                if te.geometry:
                    geo_leaves.append((pc, extent & existing))
            elif pc.data == "answered" and which.what in ("all", "geometry") and extent & lacking:
                geo_leaves.append((pc, extent & lacking))
        for p in fresh:
            if p.target == te.target:
                extent = {x for x in te.universe if partition_has(p, x)}
                data_leaves.append((_Root(p), extent))
                if te.geometry:
                    geo_leaves.append((_Root(p), extent & existing))
        listed = chosen_ids is None and which.what in ("all", "data") and any(
            d.target == te.target for d in before.coverage.owed_discoveries())
        owed[te.target] = (existing, lacking, data_leaves, geo_leaves, listed)
    data_cover = collections.defaultdict(set)
    lookup_cover = collections.defaultdict(set)
    geo_cover = collections.defaultdict(set)
    for sent in sends:
        asked = {te.target: send_places(sent, te) for te in expected.targets}
        touched = [te for te in expected.targets if asked[te.target]]
        if not touched:
            continue
        if sent.kind == "data":
            # A data request is for the targets whose columns it asks for (two
            # targets of one product and level differ by their variables).
            mine = [te for te in touched if projection_fits(sent.columns, permitted_columns(expected.query, te.target))]
            mine = mine or touched
            fits = [te for te in mine
                    if any(asked[te.target] <= _base_places(pc.partition, te) for pc, _ in owed[te.target][2])]
            expect(fits, "retry-sends", f"set {mine[0].target}: a retry asked again for "
                                        f"{sorted(asked[mine[0].target] & mine[0].places)[:3]}")
            for te in fits:
                data_cover[te.target] |= asked[te.target]
        elif sent.kind == "lookup":
            under = [te for te in touched if owed[te.target][4]
                     or any(pc.data == "unresolved" for pc, _ in owed[te.target][2])
                     or any(pc.data == "answered" for pc, _ in owed[te.target][3])]
            expect(under, "retry-sends", f"set {touched[0].target}: a retry listed a branch with nothing outstanding ({sent.path})")
            for te in touched:
                lookup_cover[te.target] |= asked[te.target]
        elif sent.kind == "geometry" and not counts_only(sent):
            rows = [te for te in touched if asked[te.target] & owed[te.target][0]]
            if not rows:
                continue
            fits = [te for te in rows
                    if any(asked[te.target] <= _base_places(pc.partition, te) for pc, _ in owed[te.target][3])]
            expect(fits, "retry-sends", f"set {rows[0].target}: a retry asked again for boundaries of "
                                        f"{sorted(asked[rows[0].target] & owed[rows[0].target][0])[:3]}")
            for te in fits:
                geo_cover[te.target] |= asked[te.target]
    if proceeds:
        held = None if after is None else {pc.id for pc in after.coverage.partitions if pc.is_leaf}
        for te in expected.targets:
            existing, lacking, data_leaves, geo_leaves, _ = owed[te.target]
            # What the retry's fresh walk no longer asks for is not owed by it.
            data_out = set().union(*(e for pc, e in data_leaves if held is None or pc.id in held)) & te.places
            geo_out = set().union(*(e & lacking for pc, e in geo_leaves if pc.data == "answered"))
            skipped = {p for p in data_out - data_cover[te.target] if p in existing or p not in lookup_cover[te.target]}
            expect(not skipped, "retry-sends", f"set {te.target}: a retry left {sorted(skipped)[:3]} unasked")
            skipped = geo_out - geo_cover[te.target]
            expect(not skipped, "retry-sends", f"set {te.target}: a retry left the boundaries of {sorted(skipped)[:3]} unasked")


def check_history(result, tracked_runs) -> None:
    """Every work record names one of the runs, each run appears, and each
    run's attempts are its sends."""
    ids = [t.id for t in tracked_runs]
    runs = {r.run for r in result.coverage.work}
    expect(runs == set(ids), "history", f"work records name runs {sorted(runs)}, not {sorted(ids)}")
    for t in tracked_runs:
        mine = [r for r in result.coverage.work if r.run == t.id]
        attempts = sum(len(r.attempts) - _cancelled_unsent(r, t.sends) for r in mine)
        sent = sum(1 for s in t.sends if s.kind != "metadata")
        expect(attempts == sent, "history", f"run {t.id}: {attempts} attempts on record, {sent} sends")


def save_and_load(result, folder):
    """Save, read the archive's summary, load and compare cell for cell; the
    loaded result (close it)."""
    info = result.save(folder)
    total = sum(s.n_rows for s in result.sets)
    expect(archive_info(folder).n_rows == info.n_rows == total, "archive", "the archive's row count")
    loaded = load_result(folder)
    try:
        expect(loaded.query == result.query and loaded.coverage == result.coverage, "archive", "query or coverage changed")
        expect(loaded.failures == result.failures and loaded.notices == result.notices, "archive", "failures or notices changed")
        expect(loaded.run_id == result.run_id and loaded.parent_run_id == result.parent_run_id, "archive", "run ids changed")
        for a, b in zip(result.sets, loaded.sets):
            expect(a.columns == b.columns and a.state == b.state, "archive", "a set's columns or state changed")
            expect(a.columns is None or a.page(0, a.n_rows).rows == b.page(0, b.n_rows).rows, "archive", "a set's cells changed")
            expect([(f.id, f.partition, f.columns, f.page(0, f.n_rows).rows) for f in a.fragments]
                   == [(f.id, f.partition, f.columns, f.page(0, f.n_rows).rows) for f in b.fragments], "archive",
                   "a set's fragments changed")
            if a.geometry is not None:
                expect(b.geometry is not None and sorted((f.geoid, f.geojson) for f in a.geometry.features())
                       == sorted((f.geoid, f.geojson) for f in b.geometry.features()), "archive", "boundaries changed")
        va, vb = result.view(), loaded.view()
        expect([va.row_id(k) for k in range(va.n_rows)] == [vb.row_id(k) for k in range(vb.n_rows)], "row-identity",
               "row identity changed across saving and loading")
    except BaseException:
        loaded.close()
        raise
    return loaded


def key_absent(result, key: str) -> None:
    for s in result.sets:
        if s.columns is not None:
            expect(not any(key in c for r in s.page(0, s.n_rows).rows for c in r if c), "key", "the key is in a cell")
    for f in result.failures:
        expect(key not in f["reason"] and not any(key in str(v) for v in dict(f["params"]).values()), "key", "the key is in a failure")
    for n in result.notices:
        expect(key not in n.message and key not in str(n.value), "key", "the key is in a notice")


def key_nowhere(result, tracked, key: str) -> None:
    """Nothing the run published or stored holds ``key``, in any text
    field: its failures, those in its coverage, every partition's reason,
    its notices and every event delivered."""
    def holds(value) -> bool:
        return key.lower() in repr(value).lower()

    expect(not any(holds(dict(f)) for f in result.failures), "key", "the key is in a failure")
    expect(not any(holds(w.failure) for w in result.coverage.work if w.failure is not None), "key",
           "the key is in a failure in the coverage")
    expect(not any(holds(pc.reason) for pc in result.coverage.partitions), "key", "the key is in a partition's reason")
    expect(not any(holds(n) for n in result.notices), "key", "the key is in a notice")
    expect(not any(holds(e) for e in tracked.recorder.snapshot()), "key", "the key is in an event")


def recover(session, before, expected, folder, lift=(), *, which=RetrySelector(), settings=None):
    """Save and load ``before``, lift the faults, retry the loaded result and
    check the retry's sends and its result, which must be final."""
    loaded = save_and_load(before, folder)
    try:
        for f in lift:
            f.lift()
        tracked = session.retry(loaded, which=which, settings=settings)
        after = session.finish(tracked)
        expect(after.parent_run_id == loaded.run_id, "history", "a retry does not name its parent")
        check_retry_sends(loaded, tracked.sends, expected, which=which, after=after)
        check_result(after, expected, final=True)
        return after, tracked
    finally:
        loaded.close()


def run_case(session, name, *, settings=None, final=False, withheld=None):
    h = session.h
    tracked = session.start(h.query(name), settings=settings)
    result = session.finish(tracked)
    check_result(result, h.expected(name), final=final, withheld=withheld)
    return result, tracked


# --------------------------------------------------------------------------
# Scenarios: running, previewing, reading
# --------------------------------------------------------------------------


def exercise_preview_then_start(h, tmp_path) -> None:
    """A preview is the plan, and the plan runs as shown."""
    s = Session(h)
    q = h.query("tracts")
    recorder = Recorder()
    plan = h.engine.plan(q, on_event=recorder)
    expect(isinstance(plan, Plan) and plan.query == q, "plan", "plan() returns the query's plan")
    check_preview_events(recorder)
    expect(h.engine.plan(q).digest() == plan.digest(), "plan", "two previews of one query differ")
    summary = plan.summary()
    expect(summary.lookups_sent >= 1 and summary.data_requests >= 1, "plan", "the preview counts lookups and requests")
    tracked = s.start(plan)
    result = s.finish(tracked)
    expect(result.plan_digest == plan.digest() and tracked.run.plan().digest() == plan.digest(), "plan",
           "the run did not run the plan shown")
    expect(not any(x.kind == "lookup" for x in tracked.sends), "plan", "a run of a preview resolved again")
    check_result(result, h.expected("tracts"), final=True)


def exercise_complete_cases(h, tmp_path) -> None:
    """Cases with nothing scripted end complete with the expected answer:
    repeated microdata rows count separately, a product without names has
    its parents listed by a column it has, and a lookup that finds nothing
    settles its branch as empty."""
    s = Session(h)
    for name in ("counties", "counties_listed", "tracts_two_states", "tracts_open", "tracts_named", "asserted", "micro",
                 "many", "tracts_unnamed"):
        first, _ = run_case(s, name, final=True)
        second, _ = run_case(s, name, final=True)
        check_same_order(first, second)
    te = h.expected("micro").targets[0]
    expect(len(te.rows) > len(set(te.rows)), "rows", "the microdata case has repeated rows")
    result, tracked = run_case(s, "tracts_nowhere", final=True)
    expect(not h.expected("tracts_nowhere").targets[0].places and result[0].n_rows == 0, "rows", "rows for no place")
    expect(any(x.kind == "lookup" and dict(x.path).get("state") == "99" for x in tracked.sends), "lookup",
           "the branch was settled without listing it")


def exercise_group_with_boundaries(h, tmp_path) -> None:
    """A whole group, with boundaries, ends complete with the expected
    answer, twice in the same order."""
    s = Session(h)
    first, _ = run_case(s, "group", final=True)
    second, _ = run_case(s, "group", final=True)
    check_same_order(first, second)


def exercise_refresh_during_a_run(h, tmp_path) -> None:
    """A run records the catalog generation its metadata was read from,
    on its plan and its result, whatever refresh comes while it runs; the
    next run reads the new generation."""
    s = Session(h)
    before = h.engine.catalog.generation
    held = h.barrier("submitted", "lookup", times=1)
    tracked = s.start(h.query("tracts"))  # its counties are listed first
    expect(held.wait_entered(WAIT), "generation", "the run never listed the counties")
    after = h.engine.catalog.refresh()
    held.lift()
    result = s.finish(tracked)
    check_result(result, h.expected("tracts"), final=True)
    expect(after != before, "generation", "a refresh did not start a new generation")
    expect(result.catalog_generation == before and tracked.run.plan().catalog_generation == before, "generation",
           f"a run that read generation {before} records {result.catalog_generation} (its plan "
           f"{tracked.run.plan().catalog_generation}) after a refresh to {after} while it ran")
    second, _ = run_case(s, "tracts", final=True)
    expect(second.catalog_generation == after, "generation",
           f"a run started after a refresh to {after} records generation {second.catalog_generation}")


def exercise_products_with_different_levels(h, tmp_path) -> None:
    """Every county of two products whose level records differ: one lets
    the state stay a wildcard, the other does not, so its states are listed
    before its counties are asked for. Each product is planned by its own
    records."""
    s = Session(h)
    name = "two_products"
    ex = h.expected(name)
    result, tracked = run_case(s, name, final=True)
    micro = ex.targets[1].product
    expect(any(x.kind == "lookup" and x.product == micro and x.level == "state" for x in tracked.sends), "lookup",
           "the states of the product that does not let them stay open were not listed")


def exercise_paging_and_view(h, tmp_path) -> None:
    """A large table pages, and the combined view stacks the sets."""
    import random

    s = Session(h)
    big, _ = run_case(s, "large", final=True)
    s0 = big[0]
    expect(s0.n_rows >= 10_000, "rows", "the large case is large")
    rng = random.Random(1)
    for start in [0, s0.n_rows - 100] + [rng.randrange(0, s0.n_rows - 100) for _ in range(20)]:
        page = s0.page(start, start + 100)
        expect(len(page.rows) == 100 and page.start == start, "view", "a page of a hundred rows")
    expect(s0.page(s0.n_rows - 10, s0.n_rows + 50).stop == s0.n_rows, "view", "a page clips to the rows that exist")
    typed = s0.page(0, 5, typed=True)
    expect(all(isinstance(c, int) or c is None for c in typed.rows[0][:1]), "view", "typed cells")
    view = big.view()
    expect(isinstance(view, TableView) and view.n_rows == sum(x.n_rows for x in big.sets), "view", "the view's rows")
    expect([c.name for c in view.columns][:4] == ["product", "vintage", "sumlev", "desc"], "view", "context columns")
    boundary = big[0].n_rows
    vpage = view.page(boundary - 2, boundary + 2)
    vintages = [str(big[0].target.product.vintage)] * 2 + [str(big[1].target.product.vintage)] * 2
    expect([r[1] for r in vpage.rows] == vintages, "view", "the vintage column")
    for k in (0, boundary - 1, boundary, view.n_rows - 1):
        i, row = view.row_id(k)
        own = big[i].page(row, row + 1).rows[0]
        expect(view.page(k, k + 1).rows[0][4:4 + len(own)] == own, "view", "a view row is its set's row")
    expect(sum(len(p) for p in view.batches(7_000)) == view.n_rows, "view", "batches cover the view")


def exercise_boundaries(h, tmp_path) -> None:
    """Rows and boundaries link both ways; a boundary that does not exist
    leaves its row without one, and a retry asks only for that one."""
    s = Session(h)
    geo, _ = run_case(s, "geometry", final=True)
    link(geo, h.expected("geometry"))
    gap, _ = run_case(s, "boundary_gap", final=True)
    ex = h.expected("boundary_gap")
    expect(gap.data_complete and not gap.complete, "boundaries", "a boundary that does not exist")
    expect(any(f["stage"] == "geometry" for f in gap.failures), "boundaries", "no failure for a missing boundary")
    tracked = s.retry(gap)
    again = s.finish(tracked)
    check_retry_sends(gap, tracked.sends, ex, after=again)
    check_result(again, ex, final=True)


def link(result, expected=None) -> None:
    """Every row with a boundary links to it, and every boundary to its
    rows; with ``expected``, a lookup by identifier gives each row's own
    boundary (:func:`check_feature_lookup`, which must run)."""
    for te in expected.targets if expected is not None else ():
        expect(check_feature_lookup(result, te), "boundaries", f"set {te.target}: the lookup by identifier was not checked")
    for i, s in enumerate(result.sets):
        g = s.geometry
        expect(g is not None, "links", f"set {i} has no boundaries")
        linked = 0
        for row in range(s.n_rows):
            geoid = s.geoid(row)
            if geoid is not None and g.feature(geoid) is not None:
                expect(row in g.rows(geoid), "links", f"set {i}: row {row} is not among its boundary's rows")
                linked += 1
        expect(linked == g.matched_rows, "links", f"set {i}: {linked} linked rows, {g.matched_rows} matched")
        for feature in g.features():
            rows = g.rows(feature.geoid)
            expect(rows and all(s.geoid(r) == feature.geoid for r in rows), "links", f"set {i}: a boundary's rows")
            expect(feature.geometry()["type"], "links", "a boundary's geometry")


# --------------------------------------------------------------------------
# Scenarios: recovery at every boundary
# --------------------------------------------------------------------------


def _answered(event) -> bool:
    return isinstance(event, WorkFinished) and event.state == "answered"


def exercise_cancel_after_first_lookup(h, tmp_path) -> None:
    """Cancel while the second listing is held (whichever it is): every
    listing delivered before is on record; saved, loaded and retried, the
    result is whole."""
    s = Session(h)
    name = "tracts_two_states"
    ex = h.expected(name)
    stall = h.barrier("submitted", "lookup", skip=1)
    tracked = s.start(h.query(name))
    first = cancel_at(s, tracked, stall)
    check_result(first, ex)
    answered = [r for r in first.coverage.work if r.work.kind == "lookup" and r.state in ("answered", "empty")]
    delivered = [x for x in tracked.sends if x.kind == "lookup" and x.status in (200, 204)]
    expect(answered and len(answered) == len(delivered), "kept",
           f"{len(answered)} listings on record, {len(delivered)} delivered before the cancel")
    expect(all(pc.data == "unresolved" for pc in leaves(first, ex.targets[0])), "kept", "data before any data request")
    recover(s, first, ex, tmp_path / "lookup", lift=[stall])


def exercise_cancel_after_first_batch_twice(h, tmp_path) -> None:
    """Cancel while the second data request is held; retry the loaded result
    and cancel again while its second data request is held; retry again:
    the whole answer, every attempt attributed to one of the three runs.
    What is kept each time is exactly what the delivered replies answered,
    whatever order the engine asked in."""
    s = Session(h)
    name = "batches"
    ex = h.expected(name)
    te = ex.targets[0]
    stall = h.barrier("submitted", "data", skip=1)
    t1 = s.start(h.query(name))
    r1 = cancel_at(s, t1, stall)
    check_result(r1, ex)
    kept1 = settled(r1, te)
    expect(kept1 and kept1 == delivered_places(t1, te), "kept",
           f"kept {sorted(kept1)}; delivered {sorted(delivered_places(t1, te))}")
    expect(kept1 != te.places, "kept", "everything was kept though a request was held")
    loaded1 = save_and_load(r1, tmp_path / "one")
    try:
        stall.lift()
        again = h.barrier("submitted", "data", skip=1)
        t2 = s.retry(loaded1)
        r2 = cancel_at(s, t2, again)
        check_retry_sends(loaded1, t2.sends, ex, proceeds=False, after=r2)
        check_result(r2, ex)
        kept2 = settled(r2, te)
        expect(kept2 == kept1 | delivered_places(t2, te), "kept", f"kept {sorted(kept2)}")
        expect(r2.parent_run_id == r1.run_id, "history", "the second run does not name the first")
    finally:
        loaded1.close()
    r3, t3 = recover(s, r2, ex, tmp_path / "two", lift=[again])
    check_history(r3, [t1, t2, t3])


def exercise_cancel_after_first_chunk(h, tmp_path) -> None:
    """Cancel while the second chunk of columns is held: the chunks that
    arrived are kept as fragments, for inspection; a retry fetches the whole
    partition again (every chunk), never joining a kept fragment."""
    s = Session(h)
    name = "wide"
    ex = h.expected(name)
    te = ex.targets[0]
    settings = RunSettings(plan=PlanPolicy(max_columns=3))
    measures = [c for c in te.columns if c not in te.hierarchy and c not in ("NAME", "GEO_ID")]
    stall = h.barrier("submitted", "data", skip=1)
    tracked = s.start(h.query(name), settings=settings)
    first = cancel_at(s, tracked, stall)
    check_result(first, ex)
    fragments = first[0].fragments
    ignore = set(te.hierarchy) | {"GEO_ID", "NAME"}
    kept = {c.name for f in fragments for c in f.columns} - ignore
    arrived = {c for x in tracked.sends if x.kind == "data" and x.status == 200 for c in x.columns} - ignore
    expect(fragments and kept and kept == arrived and kept != set(measures), "kept",
           f"chunks kept as fragments {sorted(kept)}; arrived {sorted(arrived)}")
    after, retry = recover(s, first, ex, tmp_path / "chunk", lift=[stall])
    asked = {c for x in retry.sends if x.kind == "data" for c in x.columns}
    expect(set(measures) <= asked, "retry-sends", f"a retry did not fetch every chunk again: {sorted(set(measures) - asked)[:3]}")
    expect(not after[0].fragments, "kept", "a retry's complete result still holds fragments")


def exercise_cancel_before_confirmation(h, tmp_path) -> None:
    """Cancel after a batch came back without a code and before that code's
    confirmation: the codes that came back are kept; a retry confirms the
    missing one, and only it."""
    s = Session(h)
    name = "counties_listed"
    ex = h.expected(name)
    te = ex.targets[0]
    stall = h.inject(Fault("data", "stall", codes=("999",)))
    tracked = s.start(h.query(name))
    first = cancel_at(s, tracked, stall)
    check_result(first, ex)
    expect({("10", "001"), ("10", "003")} <= settled(first, te) and ("10", "999") not in settled(first, te), "kept",
           f"kept {sorted(settled(first, te))}")
    after, retry = recover(s, first, ex, tmp_path / "confirm", lift=[stall])
    expect(leaf_map(after, te)[("10", "999")].data == "empty", "confirmation", "the missing code is not confirmed empty")


def exercise_cancel_before_geometry(h, tmp_path) -> None:
    """Cancel after the data and before any boundary: the data is kept; a
    retry asks for boundaries only."""
    s = Session(h)
    name = "geometry"
    ex = h.expected(name)
    rows = len(ex.targets[0].rows)
    stall = h.inject(Fault("geometry", "stall"))
    tracked = s.start(h.query(name))
    first = cancel_at(s, tracked, stall, lambda e: isinstance(e, Progress) and e.rows >= rows)
    check_result(first, ex)
    expect(first.data_complete and not first.complete, "kept", "the data was not kept")
    after, retry = recover(s, first, ex, tmp_path / "geometry", lift=[stall])
    expect(not any(x.kind == "data" for x in retry.sends), "retry-sends", "a retry of boundaries asked for data")


def exercise_cancel_after_first_geometry_reply(h, tmp_path) -> None:
    """Cancel once the data has settled and a boundary request touching
    state 44 is held: the boundaries that were delivered are kept, and only
    those, however many boundary requests the engine made and in whatever
    order; a retry asks for the rest."""
    s = Session(h)
    name = "geometry"
    ex = h.expected(name)
    te = ex.targets[0]
    rows = len(te.rows)
    stall = h.barrier("submitted", "geometry", path={"state": "44"})
    tracked = s.start(h.query(name))
    first = cancel_at(s, tracked, stall, lambda e: isinstance(e, Progress) and e.rows >= rows)
    check_result(first, ex)
    lacking = lacking_boundaries(first, te)
    held = {row_place(r, te) for r in te.rows}
    expect(first.data_complete and lacking == held - delivered_places(tracked, te, "geometry"), "kept",
           f"rows lacking boundaries: {sorted(lacking)}")
    expect(places(te, state="44") <= lacking, "kept", "a boundary held on the wire was kept")
    recover(s, first, ex, tmp_path / "pages", lift=[stall])


# --------------------------------------------------------------------------
# Scenarios: retries narrowed
# --------------------------------------------------------------------------


def exercise_retry_named_partitions(h, tmp_path) -> None:
    """A retry narrowed to named partitions asks only inside them and leaves
    the others unresolved."""
    s = Session(h)
    name = "batches"
    ex = h.expected(name)
    te = ex.targets[0]
    settings = RunSettings(retries=1)
    faults = [h.inject(Fault("data", "fail", path={"state": st})) for st in ("44", "72")]
    first, t1 = run_case(s, name, settings=settings, withheld={0: places(te, state="44") | places(te, state="72")})
    for st in ("44", "72"):
        hits = [x for x in t1.sends if x.kind == "data" and dict(x.path).get("state") == st]
        expect(len(hits) == 2, "attempts", f"state {st}: {len(hits)} sends, expected 1 + 1 retry")
    for f in faults:
        f.lift()
    pid = leaf_map(first, te)[("44", "001")].id
    which = RetrySelector(partitions=(pid,))
    tracked = s.retry(first, which=which)
    second = s.finish(tracked)
    check_retry_sends(first, tracked.sends, ex, which=which, after=second)
    check_result(second, ex, withheld={0: places(te, state="72")})
    tracked = s.retry(second)
    third = s.finish(tracked)
    check_retry_sends(second, tracked.sends, ex, after=third)
    check_result(third, ex, final=True)


def exercise_retry_data_then_geometry(h, tmp_path) -> None:
    """A retry of data only leaves boundaries owed to rows already held; a
    retry of geometry only asks for no data."""
    s = Session(h)
    name = "geometry"
    ex = h.expected(name)
    te = ex.targets[0]
    fd = h.inject(Fault("data", "fail", path={"state": "44"}))
    fg = h.inject(Fault("geometry", "fail", path={"state": "10"}))
    first, _ = run_case(s, name, settings=RunSettings(retries=0), withheld={0: places(te, state="44")})
    expect(lacking_boundaries(first, te) == places(te, state="10"), "boundaries", "the boundaries withheld")
    fd.lift()
    fg.lift()
    which = RetrySelector(what="data")
    tracked = s.retry(first, which=which)
    second = s.finish(tracked)
    check_retry_sends(first, tracked.sends, ex, which=which, after=second)
    check_result(second, ex)
    expect(second.data_complete and lacking_boundaries(second, te) == places(te, state="10"), "retry-sends",
           "a retry of data changed the boundaries owed to rows already held")
    which = RetrySelector(what="geometry")
    tracked = s.retry(second, which=which)
    third = s.finish(tracked)
    check_retry_sends(second, tracked.sends, ex, which=which, after=third)
    expect(not any(x.kind in ("data", "lookup") for x in tracked.sends), "retry-sends", "a retry of geometry asked for data")
    check_result(third, ex, final=True)


def exercise_geometry_retry_asks_only_for_missing(h, tmp_path) -> None:
    """After rows came back without boundaries, a retry asks for the
    boundaries of those rows only: of the codes of an explicit leaf whose
    rows lack one (the leaf's own codes, never a value read from a row);
    a wildcard leaf's boundaries are asked for whole."""
    s = Session(h)
    base = h.query("geometry")
    name = "geometry_named"
    counties = sorted({p[1] for p in h.places(base.targets[0].product, "county") if p[0] == "44"})
    h.add_case(name, dataclasses.replace(base, scope=(Clause(where={"state": "44", "county": counties}),)))
    ex = h.expected(name)
    te = ex.targets[0]
    missing = {("44", "003"), ("44", "007")}
    f = h.inject(Fault("geometry", "withhold", withhold=tuple(f"0500000US{a}{b}" for a, b in sorted(missing))))
    first, _ = run_case(s, name)
    expect(first.data_complete and lacking_boundaries(first, te) == missing, "boundaries", "the boundaries withheld")
    expect(first.coverage.summary().rows_without_geometry == 2, "boundaries", "rows without boundaries")
    f.lift()
    tracked = s.retry(first)
    second = s.finish(tracked)
    check_retry_sends(first, tracked.sends, ex, after=second)
    asked = set().union(*(send_places(x, te) for x in tracked.sends if x.kind == "geometry" and not counts_only(x)))
    expect(asked & te.places == missing, "retry-sends", f"a retry asked for boundaries of {sorted(asked & te.places)}")
    check_result(second, ex, final=True)


# --------------------------------------------------------------------------
# Scenarios: faults and wrong replies
# --------------------------------------------------------------------------


def _hits(tracked, **where) -> list:
    return [x for x in tracked.sends if x.kind == "data" and all(dict(x.path).get(k) == v for k, v in where.items())]


def exercise_missing_code_confirmed_empty(h, tmp_path) -> None:
    s = Session(h)
    ex = h.expected("counties_listed")
    te = ex.targets[0]
    result, tracked = run_case(s, "counties_listed", final=True)
    confirms = [x for x in tracked.sends if x.kind == "data" and x.codes == ("999",)]
    expect(len(confirms) == 1, "confirmation", f"{len(confirms)} confirmations of the missing code")
    expect(leaf_map(result, te)[("10", "999")].data == "empty", "confirmation", "the missing code is not empty")
    expect(any(n.code == "scope.code_returned_nothing" for n in result.notices), "confirmation", "no notice")


def exercise_missing_code_recovered(h, tmp_path) -> None:
    s = Session(h)
    h.inject(Fault("data", "withhold", path={"state": "10"}, withhold=("003",), times=1))
    result, tracked = run_case(s, "counties_listed", final=True)
    confirms = [x for x in tracked.sends if x.kind == "data" and x.codes == ("003",)]
    expect(len(confirms) == 1 and confirms[0].fault is None, "confirmation", "the withheld code was not asked for alone")
    expect(any(n.code == "scope.code_recovered" for n in result.notices), "confirmation", "no notice of the recovery")


def exercise_confirmation_fails(h, tmp_path) -> None:
    s = Session(h)
    name = "counties_listed"
    ex = h.expected(name)
    h.inject(Fault("data", "withhold", path={"state": "10"}, withhold=("003",), times=1))
    fail = h.inject(Fault("data", "fail", codes=("003",)))
    first, tracked = run_case(s, name, settings=RunSettings(retries=2), withheld={0: {("10", "003")}})
    expect(len([x for x in tracked.sends if x.codes == ("003",)]) == 3, "attempts", "a confirmation sent 1 + 2 times")
    expect([f["kind"] for f in first.failures] == ["code_unconfirmed"], "missing", f"failures {[f['kind'] for f in first.failures]}")
    recover(s, first, ex, tmp_path / "unconfirmed", lift=[fail])


def exercise_subdivided_half_fails(h, tmp_path) -> None:
    s = Session(h)
    name = "counties_listed"
    ex = h.expected(name)
    te = ex.targets[0]
    h.inject(Fault("data", "too_long", path={"state": "10"}, times=1))
    fail = h.inject(Fault("data", "fail", path={"state": "10"}, touching=("003",)))
    tracked = s.start(h.query(name), settings=RunSettings(retries=1))
    first = s.finish(tracked)
    long = [x for x in tracked.sends if x.fault == "too_long"]
    expect(len(long) == 1, "subdivision", "the over-long request")
    parts = [x for x in tracked.sends if x.kind == "data" and dict(x.path).get("state") == "10" and x.fault != "too_long"]
    expect(parts and all(set(x.codes) < set(long[0].codes) for x in parts), "subdivision", "not subdivided")
    withheld = faulted_places(tracked.sends, te, ("fail",))
    expect(("10", "003") in withheld and ("10", "001") not in withheld, "subdivision", f"withheld {sorted(withheld)}")
    check_result(first, ex, withheld={0: withheld})
    recover(s, first, ex, tmp_path / "subdivided", lift=[fail])


def exercise_asserted_code_missing_from_wildcard(h, tmp_path) -> None:
    s = Session(h)
    h.inject(Fault("data", "withhold", path={"state": "10"}, codes="*", withhold=("003",), times=1))
    result, tracked = run_case(s, "asserted", final=True)
    wild = [x for x in tracked.sends if x.kind == "data" and x.codes is ALL]
    alone = [x for x in tracked.sends if x.kind == "data" and x.codes == ("003",)]
    expect(len(wild) == 1 and len(alone) == 1, "confirmation", "the asserted code was not asked for alone, once")


def exercise_expected_place_checked_after_an_empty_wildcard_reply(h, tmp_path) -> None:
    """Every county of state 10, and county 003 named: the reply for every
    county comes back empty (HTTP 204). An empty wildcard reply settles no
    named place: county 003 is asked for alone, and its row is held."""
    s = Session(h)
    h.inject(Fault("data", "empty", path={"state": "10"}, codes="*", times=1))
    tracked = s.start(h.query("asserted"))
    result = s.finish(tracked)
    te = h.expected("asserted").targets[0]
    alone = [x for x in tracked.sends if x.kind == "data" and x.codes == ("003",)]
    expect(len(alone) == 1, "confirmation", "the named county was not asked for alone after an empty wildcard reply")
    held = {row_place(r, te) for r in result.sets[0].page(0, result.sets[0].n_rows).rows} if result.sets[0].n_rows else set()
    expect(("10", "003") in held, "confirmation", "the named county's row is not held")


def _contradicted_case(h):
    """Every tract of state 44 and tract 000100 under each of its counties
    (the county may stay a wildcard): the counties are listed for the
    named tracts."""
    target = h.query("tracts_open").targets[0]
    name = "contradicted"
    h.add_case(name, Query(targets=(target,), scope=(Clause(where={"state": "44"}), Clause(where={"state": "44", "tract": "000100"})),
                           options=Options(geoids=True)))
    return name


def exercise_contradicted_listing(h, tmp_path) -> None:
    """The listing of state 44's counties leaves out county 005, and the
    reply for every tract of 44 shows it: the listing is contradicted. The
    result is incomplete with ``listing_conflict``, nothing is listed again
    within the run, and its tract 000100, never named a check, is owed; a
    retry lists afresh and checks it."""
    s = Session(h)
    name = _contradicted_case(h)
    ex = h.expected(name)
    te = ex.targets[0]
    short = h.inject(Fault("lookup", "withhold", path={"state": "44"}, withhold=("005",), times=1))
    h.inject(Fault("data", "withhold", path={"state": "44"}, codes="*", withhold=("000100",), times=1))
    tracked = s.start(h.query(name))
    first = s.finish(tracked)
    check_result(first, ex, withheld={0: {p for p in te.places if p[1] == "005"}})
    kinds = [f["kind"] for f in first.failures]
    expect(not first.complete and "listing_conflict" in kinds, "conflict", f"a contradicted listing ended complete ({kinds})")
    expect(len([x for x in tracked.sends if x.kind == "lookup"]) == 1, "conflict", "a listing was made again within the run")
    after, retry = recover(s, first, ex, tmp_path / "contradicted", lift=[short])
    expect(after.complete, "conflict", "a retry did not complete")


def exercise_lookup_fails_then_walked_again(h, tmp_path) -> None:
    s = Session(h)
    name = "tracts"
    ex = h.expected(name)
    fail = h.inject(Fault("lookup", "fail", path={"state": "44"}))
    first, tracked = run_case(s, name, settings=RunSettings(retries=1), withheld={0: ex.targets[0].places})
    expect(len([x for x in tracked.sends if x.kind == "lookup"]) == 2, "attempts", "a lookup sent 1 + 1 times")
    expect({f["kind"] for f in first.failures} == {"lookup_failed"}, "missing", "the failure of a lookup")
    after, retry = recover(s, first, ex, tmp_path / "lookup", lift=[fail])
    expect(any(x.kind == "lookup" for x in retry.sends), "retry-sends", "the branch was not listed again")


def exercise_malformed_replies(h, tmp_path) -> None:
    s = Session(h)
    name = "counties"
    ex = h.expected(name)
    te = ex.targets[0]
    h.inject(Fault("data", "malformed", path={"state": "44"}, times=1))
    _, tracked = run_case(s, name, final=True)
    expect(len(_hits(tracked, state="44")) == 2, "attempts", "a malformed reply was not sent again, once")
    bad = h.inject(Fault("data", "malformed", path={"state": "44"}))
    first, tracked = run_case(s, name, settings=RunSettings(retries=2), withheld={0: places(te, state="44")})
    expect(len(_hits(tracked, state="44")) == 3, "attempts", "a malformed reply sent 1 + 2 times")
    expect([f["kind"] for f in first.failures] == ["malformed_reply"], "missing", "the failure of a malformed reply")
    for f in first.failures:
        expect(set(f) >= {"stage", "kind", "url", "params", "status", "reason", "product", "vintage", "sumlev", "level",
                          "work_id", "attempts", "retryable"} and "key" not in dict(f["params"]), "failures", "a failure's fields")
    try:
        first.raise_for_incomplete()
        raise AcceptanceFailure("complete", "raise_for_incomplete() did not raise")
    except IncompleteResultError as error:
        expect(error.result is first, "complete", "the error does not carry its result")
    recover(s, first, ex, tmp_path / "malformed", lift=[bad])


def exercise_wrong_columns(h, tmp_path) -> None:
    s = Session(h)
    name = "counties"
    ex = h.expected(name)
    te = ex.targets[0]
    bad = h.inject(Fault("data", "wrong_columns", path={"state": "44"}))
    first, tracked = run_case(s, name, withheld={0: places(te, state="44")})
    expect(len(_hits(tracked, state="44")) == 1, "attempts", "a wrong reply was sent again")
    expect([f["kind"] for f in first.failures] == ["schema_mismatch"], "missing", "the failure of a wrong reply")
    recover(s, first, ex, tmp_path / "wrong", lift=[bad])


def exercise_key_refused_mid_run(h, tmp_path) -> None:
    """After the key is refused nothing keyed is sent; a retry with the same
    key sends nothing; with another key it completes. One request at a time:
    with several, those on their way when the refusal comes are answered."""
    s = Session(h)
    name = "batches"
    ex = h.expected(name)
    te = ex.targets[0]
    refuse = h.inject(Fault("data", "refuse_key", path={"state": "44"}))
    outstanding = {0: places(te, state="44") | places(te, state="72")}
    first, tracked = run_case(s, name, settings=RunSettings(max_workers=1), withheld=outstanding)
    k = next(i for i, x in enumerate(tracked.sends) if x.fault == "refuse_key")
    expect(not any(x.keyed for x in tracked.sends[k + 1:]), "key", "a keyed request after the key was refused")
    expect(retry_eligibility(first.coverage).answer == "after_new_key", "key", "the retry answer")
    tracked = s.retry(first)
    second = s.finish(tracked)
    expect(not any(x.keyed for x in tracked.sends), "key", "a retry with the refused key sent a keyed request")
    check_result(second, ex, withheld=outstanding)
    refuse.lift()
    h.engine.set_credential(Credential(OTHER_KEY))
    tracked = s.retry(second)
    third = s.finish(tracked)
    check_retry_sends(second, tracked.sends, ex, after=third)
    check_result(third, ex, final=True)


def exercise_key_echoed(h, tmp_path) -> None:
    s = Session(h)
    name = "counties"
    ex = h.expected(name)
    te = ex.targets[0]
    echo = h.inject(Fault("data", "echo_key", path={"state": "44"}))
    first, tracked = run_case(s, name, withheld={0: places(te, state="44")})
    expect(len(_hits(tracked, state="44")) == 1, "attempts", "a reply echoing the key was sent again")
    expect([f["kind"] for f in first.failures] == ["credential_echo"], "missing", "the failure of an echo")
    key_absent(first, h.key_text())
    recover(s, first, ex, tmp_path / "echo", lift=[echo])


def exercise_header_only_replies(h, tmp_path) -> None:
    """A table with a header and no rows settles nothing until its header is
    checked: a lookup's that lacks ``NAME`` and the parent fails the
    lookup, a data reply's that lacks a column fails the request; lifted,
    a retry completes."""
    s = Session(h)
    name = "tracts"
    ex = h.expected(name)
    bare = h.inject(Fault("lookup", "bare_header", path={"state": "44"}))
    first, _ = run_case(s, name, settings=RunSettings(retries=0), withheld={0: ex.targets[0].places})
    expect({f["kind"] for f in first.failures} == {"lookup_failed"}, "header-only", "a lookup's header without rows settled")
    recover(s, first, ex, tmp_path / "bare-lookup", lift=[bare])
    name = "counties"
    ex = h.expected(name)
    te = ex.targets[0]
    bare = h.inject(Fault("data", "bare_header", path={"state": "44"}))
    first, _ = run_case(s, name, withheld={0: places(te, state="44")})
    expect([f["kind"] for f in first.failures] == ["schema_mismatch"], "header-only", "a data header without rows settled")
    recover(s, first, ex, tmp_path / "bare-data", lift=[bare])


def exercise_key_echoed_from_another_live_run(h, tmp_path) -> None:
    """While one run is held, the engine is given another key, and a second
    run gets replies that repeat the first key: every key the engine holds
    is looked for, not only the run's own."""
    s = Session(h)
    held_name, echo_name = "counties", "micro"
    held_ex, echo_ex = h.expected(held_name), h.expected(echo_name)
    stall = h.inject(Fault("data", "stall", product=held_ex.targets[0].product, path={"state": "10"}))
    held = s.start(h.query(held_name))
    expect(stall.wait_entered(WAIT), "boundary", "the first run never reached the stall")
    h.engine.set_credential(Credential(OTHER_KEY))
    h.inject(Fault("data", "echo_key", product=echo_ex.targets[0].product))
    tracked = s.start(h.query(echo_name))
    second = s.finish(tracked, alone=False)
    key_absent(second, h.key_text())
    expect({f["kind"] for f in second.failures} == {"credential_echo"}, "key", "a reply repeating another live run's key was kept")
    check_result(second, echo_ex, withheld={0: echo_ex.targets[0].places})
    stall.lift()
    first = s.finish(held, alone=False)
    check_result(first, held_ex, final=True)


def exercise_key_set_during_a_run(h, tmp_path) -> None:
    """A query whose variable is spelled like the key the engine is given
    while the run is held. The query is checked again for a held key when
    its result is to be published: the run ends ``FAILED`` with
    ``query.contains_key``, publishing nothing, and neither its error nor
    any event holds the key. With the key replaced again, the query runs
    afresh and completes."""
    s = Session(h)
    base = h.query("counties")
    target = base.targets[0]
    names = tuple(target.measures.names) + (OTHER_KEY,)
    query = dataclasses.replace(base, targets=(dataclasses.replace(target, measures=dataclasses.replace(target.measures, names=names)),))
    name = "counties_keyed"
    h.add_case(name, query)
    ex = h.expected(name)
    stall = h.inject(Fault("data", "stall", path={"state": "10"}, columns=(OTHER_KEY,)))
    tracked = s.start(query)
    expect(stall.wait_entered(WAIT), "boundary", "the run never reached the stall")
    h.engine.set_credential(Credential(OTHER_KEY))
    stall.lift()
    first = s.finish(tracked, result_needed=False)
    expect(first is None and tracked.run.state == RunState.FAILED, "key",
           f"a result was published for a query holding a key the engine held (run ended {tracked.run.state.name})")
    try:
        tracked.run.result(timeout=WAIT)
        codes, issues = (), ()
    except CendatError as error:
        codes, issues = error.codes, error.issues
    expect(codes == ("query.contains_key",), "key", f"the run ended with {codes}, not query.contains_key")
    expect(OTHER_KEY.lower() not in repr(issues).lower(), "key", "the key is in the run's error")
    expect(not any(OTHER_KEY.lower() in repr(e).lower() for e in tracked.recorder.snapshot()), "key", "the key is in an event")
    h.engine.set_credential(Credential(h.key_text()))
    again = s.start(query)
    check_result(s.finish(again), ex, final=True)


def exercise_chunks_joined_by_place(h, tmp_path) -> None:
    """Partitions asked for in chunks of columns, three or more rows to a
    partition, whose chunks the service answers in different orders of
    rows: the joined rows are the expected rows (a join that paired rows by
    position would not be)."""
    s = Session(h)
    for name, settings in (("wide", RunSettings(plan=PlanPolicy(max_columns=3))), ("many", None)):
        result, tracked = run_case(s, name, settings=settings, final=True)
        te = h.expected(name).targets[0]
        joins = [r for r in result.coverage.work if r.work.kind == "join" and r.state == "answered"]
        expect(joins, "join", f"{name}: no partition was asked for in chunks")
        orders = collections.defaultdict(set)
        for x in tracked.sends:
            if x.kind == "data" and x.reply is not None and len(x.reply[1]) >= 3:
                at = [list(x.reply[0]).index(n) for n in te.hierarchy]
                orders[(x.for_, x.in_)].add(tuple(tuple(r[q] for q in at) for r in x.reply[1]))
        expect(any(len(o) > 1 for o in orders.values()), "join",
               f"{name}: the chunks of no partition came in different orders of rows, so a join by position would pass")


def exercise_retry_the_second_of_two_targets(h, tmp_path) -> None:
    """Two targets of one product and level with different variables: the
    second target's requests fail; a retry asks only for the second
    target's missing part (the first is complete) and completes."""
    s = Session(h)
    base = h.query("counties")
    target = base.targets[0]
    first = dataclasses.replace(target, measures=dataclasses.replace(target.measures, names=("B01001_001E",)))
    second = dataclasses.replace(target, measures=dataclasses.replace(target.measures, names=("B01001_002E",)))
    name = "counties_two_targets"
    h.add_case(name, dataclasses.replace(base, targets=(first, second)))
    ex = h.expected(name)
    fail = h.inject(Fault("data", "fail", columns=("B01001_002E",)))
    before, tracked = run_case(s, name, settings=RunSettings(retries=0), withheld={1: ex.targets[1].places})
    expect(not any(pc.unresolved for pc in leaves(before, ex.targets[0])), "missing", "the first target is not complete")
    recover(s, before, ex, tmp_path / "second", lift=[fail])


def exercise_join_fails_then_retry(h, tmp_path) -> None:
    s = Session(h)
    name = "wide"
    ex = h.expected(name)
    te = ex.targets[0]
    measures = [c for c in te.columns if c not in te.hierarchy and c not in ("NAME", "GEO_ID")]
    settings = RunSettings(plan=PlanPolicy(max_columns=3))
    h.inject(Fault("data", "withhold", columns=(measures[0],), withhold=("003",), times=1))
    first, _ = run_case(s, name, settings=settings, withheld={0: te.places})
    expect([f["kind"] for f in first.failures] == ["chunk_join_failed"], "missing", "the failure of a join")
    recover(s, first, ex, tmp_path / "join")


def exercise_listing_fails_under_a_broader_clause(h, tmp_path) -> None:
    """Every county, and county 003 under every state: the listing of states
    that county 003 needs fails. The leaf asking for every county is
    answered (its reply lacks 003), but the places it must check cannot be
    enumerated: the listing stays owed, and with it every place under it,
    until a retry lists the states and checks county 003 under each."""
    s = Session(h)
    base = h.query("counties")
    name = "counties_and_003"
    query = dataclasses.replace(base, scope=(Clause(where=()), Clause(where={"county": "003"})))
    h.add_case(name, query)
    ex = h.expected(name)
    te = ex.targets[0]
    fail = h.inject(Fault("lookup", "fail"))
    h.inject(Fault("data", "withhold", codes="*", withhold=("003",), times=1))
    first, _ = run_case(s, name, settings=RunSettings(retries=0), withheld={0: set(te.places)})
    expect({f["kind"] for f in first.failures} == {"lookup_failed"}, "missing", "the failure of the listing county 003 needed")
    after, _ = recover(s, first, ex, tmp_path / "owed", lift=[fail])
    checks = [w for w in after.coverage.work if w.work.kind == "confirm" and w.run == after.run_id]
    expect(checks and {c for w in checks for c in w.work.expects.codes} == {"003"}, "confirmation",
           "county 003 was not checked under each state the retry listed")


def exercise_chunk_fails_then_retry(h, tmp_path) -> None:
    """A chunk of columns fails for good: the partition's chunks are not
    joined (no rows, none padded), the chunk that arrived is kept, and a
    retry fetches the missing chunk."""
    s = Session(h)
    name = "wide"
    ex = h.expected(name)
    te = ex.targets[0]
    measures = [c for c in te.columns if c not in te.hierarchy and c not in ("NAME", "GEO_ID")]
    settings = RunSettings(plan=PlanPolicy(max_columns=3), retries=0)
    fail = h.inject(Fault("data", "fail", columns=(measures[-1],)))
    first, _ = run_case(s, name, settings=settings, withheld={0: te.places})
    kinds = [f["kind"] for f in first.failures]
    expect(first.plan_digest is not None and "server_error" in kinds and "exception" not in kinds, "missing",
           f"the failure of a chunk: {kinds}")
    recover(s, first, ex, tmp_path / "chunk", lift=[fail])


def _edit_archive(folder, manifest=None, ledger=None) -> None:
    """Edit a saved result: ``manifest(document)`` changes its manifest,
    ``ledger(records)`` its ledger's records by kind (``intent``,
    ``partition``, ...; lists of the parsed objects, edited in place, never
    added to or removed). The inventory's lengths and checksums are made to
    agree, so only the loader's deeper checks can tell."""
    import hashlib

    path = folder / "manifest.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    if ledger is not None:
        lines = [json.loads(line) for line in (folder / "ledger.jsonl").read_bytes().splitlines()]
        records: dict = {}
        for line in lines:
            ((kind, value),) = line.items()
            records.setdefault(kind, []).append(value)
        ledger(records)
        data = b"".join(json.dumps(line, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n" for line in lines)
        (folder / "ledger.jsonl").write_bytes(data)
    if manifest is not None:
        manifest(document)
    for entry in document["files"]:
        data = (folder / entry["path"]).read_bytes()
        # the sum of a data file is that of its trailer, which vouches for the rest
        summed = data[-128:] if entry["path"].startswith("sets/") else data
        entry.update(bytes=len(data), sha256=hashlib.sha256(summed).hexdigest())
    rest = {k: v for k, v in document.items() if k != "sum"}  # its own sum: of the rest, in one way of writing it
    document["sum"] = hashlib.sha256(json.dumps(rest, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
    path.write_text(json.dumps(document, separators=(",", ":")), encoding="utf-8")


def _refused(folder) -> bool:
    try:
        load_result(folder).close()
    except CendatError as error:
        expect("file.damaged" in error.codes, "archive", f"an edited archive refused with {error.codes}, not file.damaged")
        return True
    return False


def exercise_saved_intents_are_not_authority(h, tmp_path) -> None:
    """A saved result whose stored intents say boundaries are owed, though
    its query does not ask for them: the file is refused when it is loaded;
    an engine that loads it anyway must not send a boundary request."""
    s = Session(h)
    name = "counties"
    ex = h.expected(name)
    te = ex.targets[0]
    fail = h.inject(Fault("data", "fail", path={"state": "44"}))
    first, _ = run_case(s, name, settings=RunSettings(retries=0), withheld={0: places(te, state="44")})
    folder = tmp_path / "intents"
    first.save(folder)
    fail.lift()

    def owe_boundaries(records):
        # Edited so the coverage is consistent with itself: only the query
        # says boundaries are not owed.
        for intent in records["intent"]:
            intent["geometry"] = True
        for pc in records["partition"]:
            if pc["data"] == "answered":
                pc.update(geometry="unresolved", reason="not_attempted", rows_without_geometry=pc["rows"])
            elif pc["data"] == "unresolved":
                pc.update(geometry="unresolved")

    _edit_archive(folder, ledger=owe_boundaries)
    if _refused(folder):
        return
    loaded = load_result(folder)
    try:
        tracked = s.retry(loaded)
        s.finish(tracked)
        expect(not any(x.kind == "geometry" for x in tracked.sends), "retry-sends",
               "a retry asked for boundaries its query does not ask for")
    finally:
        loaded.close()
    raise AcceptanceFailure("archive", "a saved result whose intents are not its query's was loaded")


def exercise_saved_state_is_not_authority(h, tmp_path) -> None:
    """A saved incomplete result whose set's recorded state says ``data``:
    the file is refused when it is loaded; an engine that loads it anyway
    must still refuse to export it unacknowledged."""
    s = Session(h)
    name = "counties"
    te = h.expected(name).targets[0]
    h.inject(Fault("data", "fail", path={"state": "44"}))
    first, _ = run_case(s, name, settings=RunSettings(retries=0), withheld={0: places(te, state="44")})
    folder = tmp_path / "state"
    first.save(folder)
    _edit_archive(folder, manifest=lambda m: m["sets"][0].update(state="data"))
    if _refused(folder):
        return
    loaded = load_result(folder)
    try:
        try:
            list(loaded.to_records())
        except IncompleteResultError:
            pass
        else:
            raise AcceptanceFailure("export", "an incomplete result was exported unacknowledged")
    finally:
        loaded.close()
    raise AcceptanceFailure("archive", "a saved result whose set state is not its coverage's was loaded")


def exercise_budget_reached(h, tmp_path) -> None:
    s = Session(h)
    name = "batches"
    ex = h.expected(name)
    te = ex.targets[0]
    first, _ = run_case(s, name, settings=RunSettings(budgets=Budgets(rows=3)),
                        withheld={0: places(te, state="44") | places(te, state="72")})
    expect({f["kind"] for f in first.failures} == {"limit_exceeded"}, "missing", "the failure of a budget")
    recover(s, first, ex, tmp_path / "budget")


#: The most codes one request may list: the service answers a longer list
#: from its first 999 codes only, the rest dropped without a sign.
MOST_CODES = 1000


def exercise_long_lists_of_codes(h, tmp_path) -> None:
    """1,200 codes named under one path, at the default URL budget and at
    the largest one: no request lists more than 1,000 codes, the result is
    complete with no code recovered on its own, and the run makes exactly
    the sends its plan states (the preview, those it made to resolve it:
    the sends the trace gives the preview's own run; a catalog's reads of
    the metadata, shared by every run, are its own)."""
    s = Session(h)
    product = ProductRef(dataset="test/large", vintage=2023)
    tracts = sorted(p[2] for p in h.places(product, "tract") if p[:2] == ("06", "001"))[:1200]
    expect(len(tracts) == 1200, "setup", f"the world holds {len(tracts)} tracts under one county, not 1,200")
    level = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
    measures = tuple(v for v in h.variables(product) if v.endswith("_001E"))[:2]
    query = Query(targets=(Target(product=product, level=level, measures=Variables(names=measures)),),
                  scope=(Clause(where={"state": "06", "county": "001", "tract": tracts}),), options=Options(names=True))
    h.add_case("long_list", query)
    for budget in (None, 7000):
        settings = RunSettings() if budget is None else RunSettings(plan=PlanPolicy(url_budget=budget))
        mark = len(h.sends())
        recorder = Recorder()
        plan = h.engine.plan(query, settings=settings, on_event=recorder)
        preview = recorder.snapshot()[0].run_id
        resolving = [x for x in h.sends()[mark:] if x.run == preview]
        expect(len(resolving) == plan.summary().resolve_sends, "plan",
               f"the preview made {len(resolving)} sends and says {plan.summary().resolve_sends}")
        tracked = s.start(plan, settings=settings)
        result = s.finish(tracked)
        check_result(result, h.expected("long_list"), final=True)
        lists = [x for x in tracked.sends if x.kind == "data"]
        longest = max(len(x.codes) for x in lists)
        expect(longest <= MOST_CODES, "requests", f"a request lists {longest:,} codes")
        expect(not any(n.code == "scope.code_recovered" for n in result.notices), "confirmation",
               "codes were left out of a long list and recovered one by one")
        expect(len(tracked.sends) == plan.estimates.requests_exact, "plan",
               f"{len(tracked.sends)} sends against the {plan.estimates.requests_exact} the plan states")


# --------------------------------------------------------------------------
# Scenarios: concurrency, callbacks, closing
# --------------------------------------------------------------------------


def exercise_two_runs_share_the_limit(h, tmp_path) -> None:
    """Two runs on one engine whose shared limit is one send: while one send
    is held, the other run sends nothing; both finish, each stream whole."""
    s = Session(h)
    engine = h.make_engine(EngineSettings(max_in_flight=1))
    hold_a = h.inject(Fault("data", "stall", product=h.expected("counties").targets[0].product, level="county",
                            path={"state": "44"}))
    hold_b = h.inject(Fault("data", "stall", level="tract"))
    try:
        h.peak_in_flight(reset=True)
        ta = s.start(h.query("counties"), engine=engine)
        expect(hold_a.wait_entered(WAIT), "boundary", "run A never sent")
        expect(h.in_flight() == 1, "shared-limit", f"{h.in_flight()} sends in flight while A holds the only place")
        tb = s.start(h.query("tracts"), engine=engine)
        expect(not hold_b.wait_entered(QUIET), "shared-limit", "run B sent while A held the only place")
        expect(h.in_flight() == 1 and h.peak_in_flight() <= 1, "shared-limit", f"peak {h.peak_in_flight()}")
        hold_a.lift()
        ra = s.finish(ta, alone=False)
        expect(hold_b.wait_entered(WAIT), "shared-limit", "run B never sent once the place was free")
        expect(h.in_flight() == 1, "shared-limit", f"{h.in_flight()} sends in flight while B holds the only place")
        hold_b.lift()
        rb = s.finish(tb, alone=False)
        expect(h.peak_in_flight() <= 1 and h.in_flight() == 0, "shared-limit", f"peak {h.peak_in_flight()}")
        check_result(ra, h.expected("counties"), final=True)
        check_result(rb, h.expected("tracts"), final=True)
        expect(ra.run_id != rb.run_id, "events", "two runs with one id")
    finally:
        # A held send keeps the engine from closing until it returns.
        hold_a.lift()
        hold_b.lift()
        engine.close()


def _entered(holds, count: int, timeout: float) -> list:
    """Wait until ``count`` of ``holds`` hold a send, or the timeout; the
    holds holding one."""
    import time

    end = time.monotonic() + timeout
    while True:
        now = [x for x in holds if x.entered]
        if len(now) >= count or time.monotonic() >= end:
            return now
        for x in holds:
            if not x.entered and x.wait_entered(0.01):
                break


def exercise_three_runs_share_a_limit_of_two(h, tmp_path) -> None:
    """Three runs started together on an engine whose shared limit is two
    sends: two sends are held, the third run waits; each held send released
    in turn lets the waiting run take its place, and never are three on the
    wire. Each run has one request out at a time, so two that are held are two
    runs'."""
    s = Session(h)
    engine = h.make_engine(EngineSettings(max_in_flight=2))
    names = ("counties", "tracts", "boundary_gap")
    products = {n: h.expected(n).targets[0] for n in names}
    holds = {n: h.inject(Fault("data", "stall", product=products[n].product, level=products[n].level)) for n in names}
    try:
        h.peak_in_flight(reset=True)
        runs = {n: s.start(h.query(n), engine=engine, settings=RunSettings(max_workers=1)) for n in names}
        held = _entered(list(holds.values()), 2, WAIT)
        expect(len(held) >= 2, "boundary", f"{len(held)} runs hold a send, not two")
        expect(len(held) == 2, "shared-limit", "three runs hold a send under a limit of two")
        expect(h.in_flight() == 2, "shared-limit", f"{h.in_flight()} sends in flight under a limit of two")
        waiting = [x for x in holds.values() if x not in held]
        expect(not waiting[0].wait_entered(QUIET), "shared-limit", "a third run sent while two sends held both places")
        expect(h.in_flight() == 2 and h.peak_in_flight() == 2, "shared-limit", f"peak {h.peak_in_flight()}")
        held[0].lift()
        expect(waiting[0].wait_entered(WAIT), "shared-limit", "the third run never sent once a place was free")
        expect(h.in_flight() == 2 and h.peak_in_flight() == 2, "shared-limit", f"peak {h.peak_in_flight()}")
        held[1].lift()
        waiting[0].lift()
        results = {n: s.finish(t, alone=False) for n, t in runs.items()}
        expect(h.peak_in_flight() == 2 and h.in_flight() == 0, "shared-limit", f"peak {h.peak_in_flight()}")
        for n, r in results.items():
            check_result(r, h.expected(n), final=True)
    finally:
        for x in holds.values():
            x.lift()
        engine.close()


def exercise_replies_delivered_in_reverse(h, tmp_path) -> None:
    """Two runs on an engine whose shared limit is two sends: the first
    run's first data reply is held after the service answered it, while
    the second run's replies are all delivered; then the first's. Replies
    delivered in the reverse of the order they were asked for change
    neither answer."""
    s = Session(h)
    engine = h.make_engine(EngineSettings(max_in_flight=2))
    first, second = "counties", "tracts"
    held = h.barrier("delivered", "data", product=h.expected(first).targets[0].product, level="county", times=1)
    try:
        ta = s.start(h.query(first), engine=engine)
        expect(held.wait_entered(WAIT), "boundary", "the first run's reply was never held")
        tb = s.start(h.query(second), engine=engine)
        rb = s.finish(tb)
        expect(not ta.run.wait(0), "boundary", "the first run ended while its reply was held")
        held.lift()
        ra = s.finish(ta)
        trace = h.sends()
        a = [i for i, x in enumerate(trace) if x.run == ta.id and x.fault == "hold_reply"]
        b = [i for i, x in enumerate(trace) if x.run == tb.id and x.kind != "metadata"]
        expect(a and b and a[0] < b[0], "boundary", "the held reply was not asked for first")
        check_result(ra, h.expected(first), final=True)
        check_result(rb, h.expected(second), final=True)
    finally:
        held.lift()
        engine.close()


def exercise_cancelled_send_keeps_its_place(h, tmp_path) -> None:
    """A send cancelled while on the wire keeps its place under the shared
    limit until it reaches its deadline; then another run may use it."""
    s = Session(h)
    engine = h.make_engine(EngineSettings(max_in_flight=1))
    hold = h.inject(Fault("data", "stall", level="county", path={"state": "44"}))
    try:
        h.peak_in_flight(reset=True)
        ta = s.start(h.query("counties"), engine=engine)
        cancel_at(s, ta, hold)
        expect(h.in_flight() == 1, "cancelled-send-place", "a cancelled send still on the wire gave up its place")
        tb = s.start(h.query("tracts"), engine=engine)
        expect(not tb.run.wait(QUIET), "cancelled-send-place", "another run used the place of a send still on the wire")
        expect(h.peak_in_flight() <= 1, "cancelled-send-place", f"peak {h.peak_in_flight()}")
        h.advance_clock(RunSettings().deadline + 1.0)
        rb = s.finish(tb)
        check_result(rb, h.expected("tracts"), final=True)
        expect(h.peak_in_flight() <= 1 and h.in_flight() == 0, "cancelled-send-place", f"peak {h.peak_in_flight()}")
    finally:
        hold.lift()
        engine.close()


def exercise_send_past_its_deadline(h, tmp_path) -> None:
    """A send held on the wire past its run's deadline (on the harness's
    clock) is given up on as a timeout: the run goes on by its retry rules
    and ends complete without waiting for the hold, and what the held send
    returns afterwards changes nothing."""
    s = Session(h)
    hold = h.inject(Fault("data", "stall", level="county", path={"state": "44"}, times=1))
    try:
        tracked = s.start(h.query("counties"), settings=RunSettings(timeout=1.0, deadline=1.0))
        expect(hold.wait_entered(WAIT), "boundary", "the run never sent")
        expect(not tracked.run.wait(QUIET), "deadline", "the run ended while its send was held within its deadline")
        h.advance_clock(30.0)
        result = s.finish(tracked)
        check_result(result, h.expected("counties"), final=True)
        timed = [a for r in result.coverage.work for a in r.attempts if a.kind == "connection_error"]
        expect(len(timed) == 1 and timed[0].status is None, "deadline", f"attempts given up at the deadline: {timed}")
        hold.lift()
        expect(tracked.recorder.wait_for(lambda e: isinstance(e, RunFinished), WAIT), "events", "no RunFinished")
        check_result(tracked.run.result(timeout=WAIT), h.expected("counties"), final=True)
    finally:
        hold.lift()


def exercise_callbacks(h, tmp_path) -> None:
    """A callback that raises, always or once, and one that blocks, never
    break or stall a run."""
    s = Session(h)
    q = h.query("counties")
    ex = h.expected("counties")
    calls = []
    called = threading.Event()

    def always(event):
        calls.append(event)
        called.set()
        raise RuntimeError("a broken front end")

    tracked = s.start(q, on_event=always)
    result = s.finish(tracked, events=False)
    check_result(result, ex, final=True)
    expect(called.wait(WAIT) and isinstance(calls[0], RunStarted), "callbacks", "the failing callback was never called")

    once = []

    def first_only(event):
        once.append(event)
        if len(once) == 1:
            raise RuntimeError("a front end that fails once")

    tracked = s.start(q, on_event=first_only)
    check_result(s.finish(tracked), ex, final=True)

    gate = threading.Event()
    blocked = threading.Event()

    def blocking(event):
        blocked.set()
        gate.wait(WAIT)

    tracked = s.start(q, on_event=blocking)
    try:
        expect(blocked.wait(WAIT), "callbacks", "the blocking callback was never called")
        expect(tracked.run.wait(WAIT), "callbacks", "a blocked callback stalled the run")
        check_result(tracked.run.result(timeout=WAIT), ex, final=True)
    finally:
        gate.set()
    s.finish(tracked)


def exercise_close_during_run_and_preview(h, tmp_path) -> None:
    """close() during a run cancels it; close() during a preview interrupts
    it; a closed engine refuses later calls. close() tells the truth: while
    a send is held on the wire it reports something outstanding, every
    time it is called, and once the send has returned it reports
    nothing."""
    s = Session(h)
    q = h.query("counties")
    engine = h.make_engine()
    hold = h.inject(Fault("data", "stall", path={"state": "44"}))
    try:
        tracked = s.start(q, engine=engine)
        expect(hold.wait_entered(WAIT), "boundary", "the run never sent")
        left = engine.close(QUIET)
        expect(left, "close", "close() reported nothing outstanding while a send was held on the wire")
        expect(tracked.run.state == RunState.CANCELLED, "close", "close() did not cancel the run")
        expect(h.in_flight() == 1, "close", f"{h.in_flight()} sends on the wire while one is held")
        again = engine.close(QUIET)
        expect(again, "close", "a second close() reported nothing outstanding while the send was still held")
        check_result(s.finish(tracked), h.expected("counties"))
        try:
            engine.start(q)
            raise AcceptanceFailure("close", "a closed engine started a run")
        except RunStateError:
            pass
        hold.lift()
        left = engine.close(WAIT)
        expect(not left, "close", f"close() gave up on {left} after the held send returned")
    finally:
        hold.lift()
    engine = h.make_engine()
    hold = h.inject(Fault("metadata", "stall"))
    outcome = []
    helper = threading.Thread(target=lambda: outcome.append(_call(engine.plan, q)), name="acceptance-preview")
    helper.start()
    try:
        expect(hold.wait_entered(WAIT), "boundary", "the preview never asked for metadata")
        left = engine.close(QUIET)
        helper.join(WAIT)
        expect(not helper.is_alive(), "close", "a preview interrupted by close() did not return")
        expect(left, "close", "close() reported nothing outstanding while the preview's send was held on the wire")
        expect(outcome and isinstance(outcome[0], (RunStateError, OperationCancelled)), "close",
               f"a preview interrupted by close() returned {outcome}")
        hold.lift()
        left = engine.close(WAIT)
        expect(not left, "close", f"close() gave up on {left} after the held send returned")
    finally:
        hold.lift()
        helper.join(WAIT)


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except Exception as error:  # noqa: BLE001 - returned to the exercise
        return error


def exercise_slow_catalog(h, tmp_path) -> None:
    """A catalog call held by a slow catalog stops waiting when cancelled."""
    hold = h.hold_catalog()
    token = CancelToken()
    product = h.expected("counties").targets[0].product
    outcome = []
    helper = threading.Thread(target=lambda: outcome.append(_call(h.engine.catalog.levels, product, cancel=token)),
                              name="acceptance-catalog")
    helper.start()
    try:
        expect(hold.wait_entered(WAIT), "catalog", "the catalog call never waited")
        token.cancel()
        helper.join(WAIT)
        expect(outcome and isinstance(outcome[0], OperationCancelled), "catalog", f"a cancelled catalog call gave {outcome}")
    finally:
        hold.lift()
        helper.join(WAIT)
    expect(any(r.level.name == "county" for r in h.engine.catalog.levels(product)), "catalog", "the catalog after the hold")


# --------------------------------------------------------------------------
# A case shaped like the app
# --------------------------------------------------------------------------


def exercise_app_shaped(h, tmp_path) -> None:
    """Two levels and two vintages with differing columns, with boundaries:
    the combined view, rows linked to boundaries, a saved session restored,
    and an incomplete version (one vintage's boundaries withheld) retried
    to completion after loading. Row identity holds within a result and
    across saving and loading; a retry is compared as a multiset."""
    s = Session(h)
    name = "app"
    ex = h.expected(name)
    result, _ = run_case(s, name, final=True)
    view = result.view()
    data_names = []
    for te in ex.targets:
        data_names += [c for c in te.columns if c not in data_names]
    names = [c.name for c in view.columns]
    expect(names == ["product", "vintage", "sumlev", "desc"] + data_names, "view", f"the view's columns {names}")
    expect(view.n_rows == sum(len(te.rows) for te in ex.targets), "view", "the view's rows")
    rows = view.page(0, view.n_rows).rows
    ids = [view.row_id(k) for k in range(view.n_rows)]
    expect(ids == [view.row_id(k) for k in range(view.n_rows)], "row-identity", "row identity changed within a result")
    expect(sorted(ids) == sorted((te.target, j) for te in ex.targets for j in range(len(te.rows))), "row-identity",
           "row ids are not every row of every set once")
    present = {n: view.present(n, 0, view.n_rows) for n in data_names}
    for k, row in enumerate(rows):
        i, j = ids[k]
        te = ex.targets[i]
        own = result[i].page(j, j + 1).rows[0]
        expect(row[1] == str(te.product.vintage) and row[2] == ex.query.targets[i].level.sumlev, "view",
               f"row {k}: context {row[:4]}")
        expect(te.product.dataset in str(row[0]), "view", f"row {k}: product {row[0]}")
        for q, n in enumerate(data_names):
            has = n in te.columns
            expect(present[n][k] == has, "view", f"row {k}: present({n}) is {present[n][k]}")
            expect(row[4 + q] == (own[te.columns.index(n)] if has else None), "view", f"row {k}: cell {n}")
    link(result, ex)
    loaded = save_and_load(result, tmp_path / "app")
    loaded.close()
    product = ex.targets[0].product
    withheld = h.inject(Fault("geometry", "fail", product=product))
    partial, _ = run_case(s, name, settings=RunSettings(retries=0))
    expect(partial.data_complete and not partial.complete, "boundaries", "a vintage's boundaries withheld")
    for te in ex.targets:
        lacking = lacking_boundaries(partial, te)
        expect(lacking == (te.places if te.product == product else set()) & {row_place(r, te) for r in te.rows},
               "boundaries", f"set {te.target}: rows lacking boundaries {sorted(lacking)[:3]}")
    recover(s, partial, ex, tmp_path / "partial", lift=[withheld])
