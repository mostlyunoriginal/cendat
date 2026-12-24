"""One attempt of a send, and the attempts of one request. Internal to
engines.

A :class:`Sending` is one request of a run and how far its attempts have
come. An attempt is made in two halves on its owner's thread, with the send's
own thread between them:

* :func:`begin` takes the attempt's count from the run's account
  (:mod:`cendat.engine.budget`) and then asks for a place to send and room
  for the reply (:mod:`cendat.engine.scheduler`); once they are granted the
  send is issued on the owner's mailbox
  (:class:`~cendat.engine.inflight.Mailbox`). It waits for neither;
* on the send's thread, :meth:`_Call.examine` checks a reply that came in
  time, in a turn of the engine's permit (:mod:`cendat.engine.permit`),
  writes the rows it settles to storage of its own, and makes one value
  of it, :class:`Examined`: facts that never change, and a :class:`Handle` to
  what the check made, which has one owner at every moment;
* :func:`settle` takes what the attempt came to, counts the bytes that
  arrived, records the attempt, and says what happened (an :class:`Outcome`)
  and, when another attempt may cure it, how long to wait before it. It reads
  no row and checks nothing.

A check reads no state of the run: it is given plain values and the run's
locked account. Everything of the run (its records, its events, its bytes, its
stored rows) is written on its owner's thread alone.

A run executing its work begins and settles attempts as their outcomes
arrive. Whoever has one request and nothing else to do meanwhile (metadata, a
lookup, for a run that resolves or a preview) uses :func:`send`: up to
``1 + retries`` attempts of it, parked on the same mailbox for each outcome
and each wait. When an owner unwinds with something out, :func:`unwind`
accounts for it.

**A send that met a pause** was granted its place before its host asked for
one, and is not sent: it waits for a place again, in the turn it had, and is
the same attempt (nothing is counted or recorded twice).

**Who can give a finding back.** From the step that takes an attempt off the
mailbox's file, its finding is the :class:`Sending`'s (:meth:`Sending.hold`),
with the reply's plain facts; :func:`settle` takes it from there.
:func:`give_up` gives back whatever a sending still holds, and counts the
bytes of a reply that was never settled.
"""

from __future__ import annotations

import contextlib
import dataclasses
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

from cendat.contracts import FailureInfo, OperationCancelled, Reply, RetryScheduled
from cendat.contracts.transport import CANCELLED_REASON, EXPIRED_REASON, SendContext, SendTrace, encoded_length

from . import budget as B
from . import checks as C
from .inflight import AttemptCancel, bare
from .scheduler import Want
from .store import Pacer
from .work import SendDefect, SentRequest, _Cancelled, _Failure, _Internal

MAX_RETRY_WAIT = 120.0

#: What an attempt comes to when its send passed the run's deadline
#: (``RunSettings.deadline``, on the engine's clock) before it returned: a
#: timeout, retried by the work's ordinary rules. The send lingers until it
#: returns, and what it returns then is discarded.
_PAST_DEADLINE = Reply(outcome="retryable", failure=FailureInfo(
    kind="connection_error", retryable=True,
    reason="No reply came within the send's deadline; the engine stopped waiting for it."))

#: What a request comes to when its URL, with the key the send is made with,
#: is longer than the plan's URL budget: it is not sent.
_OVER_BUDGET = _Failure("http_error", None, False,
                        "The request's URL with the key in use is longer than the URL budget; it was not sent.")

#: What an attempt can come to (:attr:`Outcome.status`).
OUTCOMES = ("ok", "failed", "toolong", "retry", "limit")


@dataclass(frozen=True)
class Outcome:
    """What one attempt came to.

    ``status`` is one of :data:`OUTCOMES`:

    * ``ok``: an answer; ``value`` is what ``check`` made of it (without a
      check the reply, its plain facts alone:
      :func:`~cendat.engine.inflight.bare`);
    * ``failed``: a failure that ends the work (a :class:`~cendat.engine.work._Failure`
      or a :class:`~cendat.engine.checks.ReplyProblem` in ``value``), the
      attempt recorded;
    * ``toolong``: the service refused the request as too long, or its URL
      with the key in use passes the URL budget (then nothing was sent and
      nothing is recorded); ``value`` is the failure;
    * ``retry``: a failure another attempt may cure; ``wait`` is how many
      seconds to wait before it (the attempt and its wait are recorded, and
      ``RetryScheduled`` emitted);
    * ``limit``: a counted limit left no room for the attempt; ``value`` is
      the :class:`~cendat.engine.budget.Refused` naming it. Nothing was sent.

    ``started`` is when the attempt began, on the engine's clock (for an
    attempt that sent nothing, when that was decided)."""

    status: str
    value: Any
    started: float
    wait: Optional[float] = None


class Sending:
    """One request, for the work state ``ws`` (None: a metadata read), and
    how far its attempts have come: ``n`` attempts begun, the last at
    ``started``; ``reservation`` is that attempt's count in the run's account
    while it is out. ``kind``, ``target``, ``path``, ``codes`` and ``chunk``
    say what it is for. ``check`` (when given) is applied to an answer (a
    ``table``, ``document`` or ``empty`` :class:`~cendat.contracts.Reply`):
    it returns what the caller gets in place of the reply, or a
    :class:`~cendat.engine.checks.ReplyProblem`. A retryable problem is
    retried like a timeout; any other problem fails the work at once. It is
    called on the send's thread, with a pacer installed
    (:func:`cendat.engine.store.current_pacer`) whose step raises once the
    attempt is cancelled. ``drop`` gives back what the check returned, when
    that holds anything (None: it holds nothing). ``ended`` is when the last
    reply came. A data request whose URL is longer than ``url_budget`` is not
    sent. ``keep``: ``(group, sends)`` when its reply's body is kept until that
    many sends of the group have answered (the chunks of a join, say), or
    None. ``grant``: what the attempt that is out was
    granted (:class:`~cendat.engine.scheduler.Grant`). ``found``: the finding
    taken from the mailbox and not settled yet; ``facts``: ``(status, bytes)``
    of the attempt's reply (bytes None when no body arrived), while no record
    of the attempt says them; ``uncounted``: its bytes, while they are not
    among those the run received."""

    __slots__ = ("ws", "kind", "target", "path", "codes", "chunk", "request", "check", "url_budget", "n", "started",
                 "reservation", "result", "drop", "ended", "keep", "grant", "found", "facts", "uncounted", "logged")

    def __init__(self, ws: Any, kind: str, target: int, path: tuple, codes: Any, chunk: Optional[int] = None, *,
                 request: Any = None, check: Any = None, url_budget: Optional[int] = None, drop: Any = None) -> None:
        self.ws, self.kind, self.target, self.path, self.codes, self.chunk = ws, kind, target, path, codes, chunk
        self.request, self.check, self.url_budget = request, check, url_budget
        self.drop = drop
        self.keep: Optional[tuple] = None
        self.grant: Any = None
        self.n = 0
        self.started = 0.0
        self.ended: Optional[float] = None
        self.reservation: Any = None
        self.found: Any = None
        self.facts: Optional[tuple] = None
        self.uncounted = 0
        self.logged = False  # the attempt under way was told to the engine's log
        #: What it came to, ``(status, value, started)``, for whoever waits
        #: for it to :meth:`take`.
        self.result: Any = None

    def hold(self, verdict: str, value: Any) -> None:
        """Its attempt is over: what it came to is the sending's from here
        (:meth:`~cendat.engine.inflight.Mailbox.next`), until it is settled or
        given back."""
        self.found = value if isinstance(value, Examined) else None
        self.facts, self.uncounted = None, 0
        if verdict == "reply":
            reply = getattr(value, "reply", value)
            self.facts, self.uncounted = (reply.status, reply.bytes or None), reply.bytes

    def take(self) -> tuple:
        """What it came to, once: nothing else keeps the reply alive while
        its work settles."""
        result, self.result = self.result, None
        return result

    def give_back(self) -> None:
        """Whoever waited stops before it took the result: what its attempt
        was granted, a finding not settled and what an answer's check made are
        given back. Safe to repeat."""
        try:
            self.let_go()
        finally:
            found, self.found = self.found, None
            try:
                if found is not None:
                    found.discard()
            finally:
                result = self.take()
                if result is not None and result[0] == "ok" and self.drop is not None:
                    self.drop(result[1])

    def let_go(self) -> None:
        """Its attempt is no longer out: a send never dispatched gives its
        count back, and what the run reserved for a reply nobody holds is
        free."""
        grant, self.grant = self.grant, None
        reservation, self.reservation = self.reservation, None
        try:
            if grant is not None:
                grant.let_go()
        finally:
            if reservation is not None:
                reservation.close()


class Handle:
    """What a check made of a reply, with one owner: it is taken once or
    discarded once, and a second of either is an internal error that names
    it. ``drop`` gives back what the value holds (None: nothing)."""

    __slots__ = ("name", "state", "_value", "_drop", "_lock")

    def __init__(self, name: str, value: Any, drop: Any = None) -> None:
        self.name = name
        self.state = "offered"
        self._value = value
        self._drop = drop
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"Handle({self.name!r}, {self.state})"

    def _leave(self, state: str) -> Any:
        with self._lock:
            if self.state != "offered":
                raise _Internal(f"what the check of {self.name} made was to be {state}, but it was already {self.state}")
            self.state = state
            value, self._value = self._value, None
            return value

    def take(self) -> Any:
        """The value, which is the caller's from here."""
        return self._leave("taken")

    def discard(self) -> None:
        """Give back what the value holds, and forget it."""
        value = self._leave("discarded")
        if self._drop is not None:
            self._drop(value)


#: What an examination can come to (:attr:`Examined.state`).
EXAMINED = ("unchecked", "passed", "problem", "stopped", "raised")


@dataclass(frozen=True)
class Examined:
    """A reply as its send's thread hands it over. ``reply`` is what the wire
    gave, at ``ended`` on the engine's clock (None: that could not be read):
    its plain facts (:func:`~cendat.engine.inflight.bare`), for nobody counts
    its body from here but what the check made of it, when that holds it.
    ``state`` is one of :data:`EXAMINED`:

    * ``unchecked``: there was nothing to check (a failure, or a body over the
      ceiling);
    * ``passed``: ``handle`` holds what the check made of it;
    * ``problem``: ``problem`` says what is wrong with it;
    * ``stopped``: the attempt was cancelled before the check was done;
    * ``raised``: the check raised ``error``."""

    reply: Any
    state: str
    ended: Optional[float] = None
    handle: Optional[Handle] = None
    problem: Any = None
    error: Optional[BaseException] = None

    @property
    def bytes(self) -> int:
        return self.reply.bytes

    def discard(self) -> None:
        """Its owner does not want it."""
        if self.handle is not None:
            self.handle.discard()


def _over_ceiling(reply: Any, ceiling: int) -> bool:
    return reply.bytes > ceiling or (reply.failure is not None and reply.failure.kind == "reply_too_large")


class _Call:
    """One ``Transport.send``, made on the send's own thread. Before the
    send's claim, the engine's observer (when there is one) is told what
    the send is for. The claim supplies the time left to :meth:`prepare`.
    With a ``check`` the reply is examined there too (:meth:`examine`).
    ``decoding`` is what its mailbox lent it (:meth:`lend`): given to the
    transport, and the permit it is examined under."""

    __slots__ = ("transport", "request", "context", "observer", "what", "send_reservation", "name", "check", "drop",
                 "decoding")

    def __init__(self, transport: Any, request: Any, context: Any, observe: Any, what: tuple, reservation: Any,
                 name: str = "a send", check: Any = None, drop: Any = None) -> None:
        self.transport, self.request, self.context, self.observer, self.what = transport, request, context, observe, what
        self.send_reservation = reservation
        self.name, self.check, self.drop = name, check, drop
        self.decoding: Any = None

    def lend(self, decoding: Any) -> None:
        self.decoding = decoding

    @property
    def examines(self) -> bool:
        return self.check is not None

    def observe(self) -> None:
        if self.observer is not None:
            self.observer(*self.what)

    def prepare(self, cancel: Any, left: float) -> Callable[[], Any]:
        """The send, given ``cancel`` (the attempt's) and ``left`` seconds:
        its deadline is the time left (and its inactivity timeout no
        longer)."""
        context = dataclasses.replace(self.context, cancel=cancel, deadline=left, decoding=self.decoding,
                                      timeout=min(self.context.timeout, left))
        transport, request = self.transport, self.request

        def send() -> Any:
            reply = transport.send(request, context)
            # The transport's own last look can refuse a claimed attempt:
            # nothing went out. (One cancelled in flight says something else,
            # and stays counted.) Refund here even if the run has already
            # stopped waiting.
            # So can one whose deadline passed before that look.
            if reply.outcome == "retryable" and reply.failure.kind == "connection_error":
                if reply.failure.reason in (CANCELLED_REASON, EXPIRED_REASON):
                    self.send_reservation.refund_send()
                if reply.failure.reason == CANCELLED_REASON:
                    cancel.abandon()
            # Without a check nobody reads the reply but for its facts, and
            # nobody counts its body once this send has ended.
            return reply if self.examines else bare(reply)

        return send

    def _turn(self, cancel: Any) -> Any:
        return self.decoding.permit.turn(cancel) if self.decoding is not None else contextlib.nullcontext()

    def examine(self, reply: Any, cancel: Any, at: Optional[float], *, stopped: bool = False) -> Examined:
        """What the check makes of ``reply``, recorded at ``at``. A pacer
        over ``cancel`` (the attempt's) is installed while it runs; its stop
        is a finding like any other, and so is an exception. Whatever is not
        in the finding's handle holds nothing: a check that fails gives back
        what it held. The check runs in a turn of the permit; a cancel ends
        the wait for it, and the check then stops where it always does."""
        if reply.outcome not in ("table", "document", "empty") or _over_ceiling(reply, self.context.max_reply_bytes):
            return Examined(bare(reply), "unchecked", at)
        if stopped:
            return Examined(bare(reply), "stopped", at)
        made: Any = None
        try:
            with self._turn(cancel), Pacer(cancel, what="check").installed():
                made = self.check(reply)
            if isinstance(made, C.ReplyProblem):
                return Examined(bare(reply), "problem", at, problem=made)
            return Examined(bare(reply), "passed", at, handle=Handle(self.name, made, self.drop))
        except BaseException as exc:  # noqa: BLE001 - the owner's to raise
            if made is not None and self.drop is not None:
                self.drop(made)
            if isinstance(exc, OperationCancelled) and cancel.cancelled:
                return Examined(bare(reply), "stopped", at)
            return Examined(bare(reply), "raised", at, error=exc)


def send_name(run_id: str, ws: Any, request: Any, attempt_no: int) -> str:
    """The register name of a send: ``cendat-send-<run>-<work>-<attempt>``;
    a send that reads metadata names what it reads in place of a work
    (``metadata-<dataset>-<vintage>``, the dataset's ``/`` written ``-``)."""
    if ws is not None:
        what = ws.work.id
    elif request is not None and getattr(request, "product", None) is not None:
        product = request.product
        what = f"metadata-{product.dataset.replace('/', '-')}-{product.vintage}"
    else:
        what = "metadata"
    return f"cendat-send-{run_id}-{what}-{attempt_no}"


def _over_budget(ctx: Any, request: Any, url_budget: Optional[int]) -> bool:
    """Whether a data request's URL, with the key the run sends, is longer
    than ``url_budget`` (a plan is sized with the key held when it was made;
    a key set since may be longer)."""
    if url_budget is None or request is None or getattr(request, "endpoint", None) != "data":
        return False
    length = ctx.credential.length if ctx.credential is not None else 0
    return encoded_length(request, key_length=length) > url_budget


def begin(ctx: Any, sending: Sending) -> Optional[Outcome]:
    """Issue the next attempt of ``sending`` for the run whose context is
    ``ctx``, on ``ctx.mailbox``. None: it is out, or waits for its place and
    will be, and the mailbox will hand its outcome over for :func:`settle`. An
    :class:`Outcome`: it ended here, nothing sent.

    In order: a data request whose URL with the key in use passes
    ``url_budget`` is ``toolong``; the attempt takes its expansion's reserved
    first send or reserves one from the run's account (``attempts``, and
    during execution the plan's ``planned_sends``) before it asks for a place,
    and is ``limit`` when it does not fit; it then asks for a place and for
    room for its reply (:meth:`~cendat.engine.inflight.Mailbox.ask`); and once
    they are granted, here or while the owner is parked, the transport
    carries the send.

    Raises ``_Cancelled`` at a checkpoint, or once the engine is closing, and
    ``_Internal`` when the send cannot be handed to its thread
    (:class:`~cendat.engine.inflight.SendNotHandedOver`: nothing was sent, or,
    when its start was interrupted after its thread took it, it may be on the
    wire)."""
    ws, request = sending.ws, sending.request
    sending.n += 1
    sending.logged = False
    sending.found = sending.facts = None
    if _over_budget(ctx, request, sending.url_budget):
        return Outcome("toolong", _OVER_BUDGET, ctx.clock.monotonic())
    ctx.checkpoint()
    counted = ctx.account.reserve_send(ws.work.id if ws is not None else None, ctx.send_quantities())
    if not counted:
        return Outcome("limit", counted, ctx.clock.monotonic())
    # From here the attempt's count is the sending's: settle() or unwind()
    # lets it go, once the attempt is decided or its place is no longer
    # waited for. Dispatch commits it under the attempt's lock.
    sending.reservation = counted
    _ask(ctx, sending)
    return None


def _ask(ctx: Any, sending: Sending, place: Any = None) -> None:
    """Ask for the attempt's place, and send once it is granted. ``place``:
    where it stood in the queue, for an attempt whose grant met a pause."""
    ws, request, counted = sending.ws, sending.request, sending.reservation
    try:
        ctx.checkpoint()
        attempt_no = len(ws.attempts) + 1 if ws is not None else sending.n
        box = ctx.mailbox
        requester = box.requester if box.requester is not None else _join_queue(ctx, box)
        name = send_name(ctx.run_id, ws, request, attempt_no)
        # The attempt's own cancel: set when the run's is, or when the
        # attempt is given up; it is what the transport is given.
        token = AttemptCancel(ctx.cancel)
        want = Want(name, cancel=token, ceiling=ctx.settings.budgets.reply_bytes, run_id=ctx.run_id, account=ctx.account,
                    host=requester.grants.host(ctx.engine._transport, request, ctx.clock),
                    keep=None if sending.keep is None else ((ctx.run_id, sending.keep[0]), sending.keep[1]), place=place)
        # A place under the engine's limit is a send on its register, granted
        # before Transport.send is entered and held until it returns.
        grant = box.ask(sending, want, lambda grant: _go(ctx, sending, name, attempt_no, counted, token, grant))
        if grant is not None:
            _go(ctx, sending, name, attempt_no, counted, token, grant)
    except BaseException:
        sending.let_go()
        raise


def resume(ctx: Any, sending: Sending) -> None:
    """Ask for the place ``sending`` was put off from
    (:meth:`~cendat.engine.inflight.Mailbox.resume`): the same attempt, whose
    count it still has."""
    try:
        ctx.checkpoint()
        ctx.mailbox.resume(sending)
    except BaseException:
        sending.let_go()
        raise


def _join_queue(ctx: Any, box: Any) -> Any:
    """The run (or preview) takes its turns for places as one requester. What
    there is to tell of a host goes out before the events that end its stream
    or fix its plan."""
    grants = ctx.engine._supervisor.grants
    requester = box.requester = grants.requester(ctx.run_id, limit=ctx.account.limit("bytes_in_flight"), tell=ctx.emit,
                                                 wake=box.wake, clock=ctx.clock)
    dispatcher = getattr(ctx.emitter, "dispatcher", None)
    if dispatcher is not None:
        dispatcher.before_last(requester.flush)
    return requester


def _go(ctx: Any, sending: Sending, name: str, attempt_no: int, counted: Any, token: Any, grant: Any) -> None:
    """The second half of :func:`begin`, on the owner's thread, once the
    attempt was granted its place: owns ``grant`` from its entry."""
    ws, request, box = sending.ws, sending.request, ctx.mailbox
    sending.grant = grant
    activity = grant.activity
    try:
        try:
            ctx.checkpoint()
            sending.started = started = ctx.clock.monotonic()
            if ws is not None and not sending.logged:
                sending.logged = True
                ctx.engine._log(
                    SentRequest(ctx.run_id, ws.work.id, ws.work.kind, sending.target, sending.path, sending.codes,
                                tuple(request.get) if request is not None else (), tuple(ws.work.partitions))
                )
            context = SendContext(
                credential=ctx.credential,
                timeout=ctx.settings.timeout,
                deadline=ctx.settings.deadline,
                max_reply_bytes=ctx.settings.budgets.reply_bytes,  # what was granted
                cancel=token,
                held=ctx.keys,
                trace=SendTrace(run=ctx.run_id, work=None if ws is None else ws.work.id, attempt=attempt_no,
                                kind="metadata" if ws is None else ws.work.kind),
            )
            call = _Call(ctx.engine._transport, request, context, ctx.observe,
                         (sending.kind, sending.target, sending.path, sending.codes, sending.chunk), counted,
                         name, sending.check, sending.drop)
        except BaseException:
            activity.end()  # never sent
            raise
        try:
            # _put owns the activity from its entry: it ends it, or hands it
            # to the send's thread.
            ctx.engine._put(box, sending, activity, call, started + ctx.settings.deadline, ctx.credential, token=token,
                            grant=grant)
        except RuntimeError as exc:
            # The send could not be handed to its thread: either nothing was
            # sent (it has ended), or its start was interrupted after its
            # thread took it, and it may be on the wire, lingering in its
            # place until it returns. The error's text says which.
            raise _Internal(str(exc)) from None
    except BaseException:
        sending.let_go()
        raise


def settle(ctx: Any, sending: Sending, verdict: str, value: Any) -> Optional[Outcome]:
    """What the attempt of ``sending`` that is no longer out came to, given
    its verdict (:meth:`cendat.engine.inflight.Mailbox.next`); the value of a
    ``reply`` is an :class:`Examined`, or the bare reply of a request without
    a check. None when it met a pause before it was sent: it waits for its
    place again, or is out, as after :func:`begin`.

    Every reply body that arrives is counted once (``ctx.received_bytes``),
    whatever its kind and outcome, and a failed attempt records its reply's
    bytes (None when no body arrived); an attempt that succeeds is recorded
    by the caller, with the same reply's bytes. ``sending.n`` decides the
    wait before another attempt, and whether another may be made (at most
    ``1 + retries``).

    Every record says how long the wire took, not how long the check did.

    Raises ``_Cancelled`` when the attempt was cancelled: with no reply (the
    send keeps its place until it returns), or with one whose check the
    cancel stopped, which is recorded ``cancelled`` with the status and the
    bytes it had. Raises what the check raised, and ``_Internal`` when the transport raised
    :class:`~cendat.engine.work.SendDefect`. When it raises what ends the
    work, nobody has recorded the attempt: ``sending.facts`` stays."""
    if verdict == "paused":
        grant, sending.grant = sending.grant, None
        if grant is not None:
            grant.let_go()
        _ask(ctx, sending, None if grant is None else grant.place)
        return None
    sending.let_go()
    outcome = _settled(ctx, sending, verdict, value)
    sending.found = sending.facts = None
    return outcome


def _settled(ctx: Any, sending: Sending, verdict: str, value: Any) -> Outcome:
    """:func:`settle`, of an attempt that was sent."""
    ws, n, started = sending.ws, sending.n, sending.started
    found = value if isinstance(value, Examined) else None
    sending.ended = ended = found.ended if found is not None else None
    last = n >= 1 + ctx.settings.retries
    if verdict == "raised":
        if isinstance(value, SendDefect):
            raise _Internal(str(value)) from None
        raise value
    if verdict == "cancelled":
        # The run stops now; the send lingers on the register, holding its
        # place, until it returns. No reply reached the run: no bytes.
        ctx.attempt(ws, "cancelled", started=started)
        raise _Cancelled()
    # Past its deadline the send is given up on as a timeout (it lingers
    # until it returns); otherwise the reply is the run's.
    reply = _PAST_DEADLINE if verdict != "reply" else value if found is None else found.reply
    # Every reply body is counted once, here, as it arrives: used, failed or
    # refused (by a check here, or a budget later).
    sending.uncounted = 0
    ctx.received_bytes += reply.bytes
    # What a failed attempt records: its reply's bytes, None when no body
    # arrived.
    nbytes = reply.bytes or None
    ceiling = ctx.settings.budgets.reply_bytes
    if _over_ceiling(reply, ceiling):
        # Apply the ceiling before checking, retrying or staging any part
        # of the reply, even for a transport that did not enforce it, and
        # for every kind of send: a metadata document or a listing over it
        # stops resolving with the limit named, as data stops its work.
        ctx.attempt(ws, "fatal", status=reply.status, kind="reply_too_large", nbytes=nbytes, started=started, ended=ended)
        return Outcome("limit", B.Refused("reply_bytes", max(reply.bytes, ceiling + 1), ceiling), started)
    if reply.outcome == "retryable":
        failure = _Failure.of(reply)
        if last:
            ctx.attempt(ws, "retryable", status=reply.status, kind=failure.kind, nbytes=nbytes, started=started, ended=ended)
            return Outcome("failed", failure, started)
        delay = min(MAX_RETRY_WAIT, reply.retry_after if reply.retry_after is not None else float(2 ** (n - 1)))
        return _retry(ctx, ws, n, failure.kind, failure, reply.status, nbytes, started, delay, ended)
    if reply.outcome in ("final", "key_refused"):
        failure = _Failure.of(reply)
        ctx.attempt(ws, "refused" if reply.outcome == "key_refused" else "fatal", status=reply.status,
                    kind=failure.kind, nbytes=nbytes, started=started, ended=ended)
        return Outcome("failed", failure, started)
    if reply.outcome == "too_long":
        failure = _Failure.of(reply)
        ctx.attempt(ws, "fatal", status=reply.status, kind=failure.kind, nbytes=nbytes, started=started, ended=ended)
        return Outcome("toolong", failure, started)
    if found is None:
        if sending.check is not None:
            raise _Internal(f"a reply to {ws.work.id if ws is not None else 'a request'} was handed over unchecked")
        return Outcome("ok", reply, started)
    if found.state == "stopped":
        ctx.attempt(ws, "cancelled", status=reply.status, nbytes=nbytes, started=started, ended=ended)
        raise _Cancelled()
    if found.state == "raised":
        raise found.error
    if found.state == "passed":
        # What the check made may hold reserved bytes and staged rows: from
        # here the sending keeps it until whoever waits for it takes it.
        sending.result, sending.found = ("ok", found.handle.take(), started), None
        if sending.request is not None and sending.request.keyed and getattr(sending.result[1], "validated", True):
            ctx.key_accepted = True
        return Outcome("ok", sending.result[1], started)
    checked = found.problem
    if not checked.retryable:
        ctx.attempt(ws, "fatal", status=reply.status, kind=checked.kind, nbytes=nbytes, started=started, ended=ended)
        return Outcome("failed", checked, started)
    if last:
        ctx.attempt(ws, "retryable", status=reply.status, kind=checked.kind, nbytes=nbytes, started=started, ended=ended)
        return Outcome("failed", checked, started)
    return _retry(ctx, ws, n, checked.kind, checked, reply.status, nbytes, started, min(MAX_RETRY_WAIT, float(2 ** (n - 1))),
                  ended)


def _retry(ctx: Any, ws: Any, n: int, kind: str, failure: Any, status: Optional[int], nbytes: Optional[int],
           started: float, delay: float, ended: Optional[float]) -> Outcome:
    ctx.attempt(ws, "retryable", status=status, kind=kind, nbytes=nbytes, started=started, ended=ended, wait=delay)
    if ws is not None:
        ctx.emit(RetryScheduled, work_id=ws.work.id, attempt=n, delay=delay, reason=kind)
    return Outcome("retry", failure, started, delay)


def attempt(ctx: Any, sending: Sending) -> Outcome:
    """One attempt of ``sending``, begun, waited for and settled: for an
    owner with nothing else out."""
    try:
        outcome = begin(ctx, sending)
        while outcome is None:
            _, _, verdict, value = ctx.mailbox.next()
            outcome = settle(ctx, sending, verdict, value)
        return outcome
    except BaseException:
        unwind(ctx)
        give_up(ctx, sending)
        raise


def send(ctx: Any, sending: Sending) -> tuple:
    """Attempt ``sending`` until it gives an answer, fails for good, runs out
    of retries or meets a limit, parked between attempts: ``(status, value,
    started)`` with the status of the last :class:`Outcome` (never
    ``retry``). Raises ``_Cancelled`` when the run is cancelled, waiting
    included. For an owner with nothing else out: it takes whatever its mailbox
    hands over next for its own."""
    if ctx._mailbox is not None and ctx._mailbox.busy:
        raise _Internal("a request was to be waited for alone while its owner has others out")
    while True:
        outcome = attempt(ctx, sending)
        if outcome.status != "retry":
            sending.take()  # it is returned here instead
            return outcome.status, outcome.value, outcome.started
        ctx.mailbox.later(sending, outcome.wait)
        ctx.mailbox.next()


def give_up(ctx: Any, sending: Sending) -> Optional[tuple]:
    """Nobody goes on with ``sending``: what it still holds is given back, and
    a reply it never settled is counted among the bytes received. What that
    reply was, ``(status, bytes)``, when no record says it yet. Safe to
    repeat."""
    received, sending.uncounted = sending.uncounted, 0
    ctx.received_bytes += received
    sending.give_back()
    return sending.facts


def unwind(ctx: Any, *, cancelled: bool = False, spare: Any = ()) -> None:
    """The owner stops with attempts out, or waiting for their places: give
    each up (one never sent gives its count back, and leaves no record), or
    discard its outcome when it had come. A discarded reply's bytes are counted, as every
    body's that arrived, and nothing else of it is kept. Returns once nothing
    of any of them is held, by this thread or a send's. ``cancelled``: each
    attempt is recorded so, once, with the status and the bytes of the reply it
    had; but for those of the works in ``spare``, whose attempts the caller
    records."""
    if ctx._mailbox is None:
        return  # it never sent
    for sending, verdict, value, ended in ctx._mailbox.stop():
        sending.let_go()
        sending.hold(verdict, value)
        facts = give_up(ctx, sending)
        cancelled_here = cancelled and not any(ws is sending.ws for ws in spare)
        if facts is not None:
            if cancelled_here:
                status, nbytes = facts
                ctx.attempt(sending.ws, "cancelled", status=status, nbytes=nbytes, started=sending.started, ended=ended)
                sending.facts = None
        elif verdict not in ("raised", "paused") and cancelled_here:
            ctx.attempt(sending.ws, "cancelled", started=sending.started)
