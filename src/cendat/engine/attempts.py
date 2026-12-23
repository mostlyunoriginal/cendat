"""One attempt of a send, and the attempts of one-at-a-time execution.
Internal to engines.

:func:`attempt` makes exactly one attempt of a request: it takes the
attempt's count from the run's account (:mod:`cendat.engine.budget`) and
then a place under the engine's limit on sends in flight, sends through the
engine's transport, counts the bytes that arrived, records the attempt, and
says what happened (an :class:`Outcome`) and, when another attempt may cure
it, how long to wait before it. It never sleeps and keeps nothing between
calls, so it can be driven from any thread, one attempt at a time.

:func:`send` is the loop today's execution runs over it: up to
``1 + retries`` attempts of one request, waiting on the engine's clock
between them. Metadata, lookups, data, confirmations and boundary pages all
go through it.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any, Callable, Optional

from cendat.contracts import FailureInfo, Reply, RetryScheduled
from cendat.contracts.transport import CANCELLED_REASON, SendContext, SendTrace, encoded_length

from . import budget as B
from . import checks as C
from .inflight import AttemptCancel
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

    * ``ok``: an answer; ``value`` is what ``check`` made of it (the reply
      itself without a check);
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

    ``started`` is when the attempt began, on the engine's clock."""

    status: str
    value: Any
    started: float
    wait: Optional[float] = None


class _Call:
    """One ``Transport.send``, made on the send's own thread. Before the
    send's claim, the engine's observer (when there is one) is told what
    the send is for. The claim supplies the time left to :meth:`prepare`."""

    __slots__ = ("transport", "request", "context", "observer", "what", "send_reservation")

    def __init__(self, transport: Any, request: Any, context: Any, observe: Any, what: tuple, reservation: Any) -> None:
        self.transport, self.request, self.context, self.observer, self.what = transport, request, context, observe, what
        self.send_reservation = reservation

    def observe(self) -> None:
        if self.observer is not None:
            self.observer(*self.what)

    def prepare(self, cancel: Any, left: float) -> Callable[[], Any]:
        """The send, given ``cancel`` (the attempt's) and ``left`` seconds:
        its deadline is the time left (and its inactivity timeout no
        longer)."""
        context = dataclasses.replace(self.context, cancel=cancel, deadline=left,
                                      timeout=min(self.context.timeout, left))
        transport, request = self.transport, self.request

        def send() -> Any:
            reply = transport.send(request, context)
            # The transport's own last look can refuse a claimed attempt.
            # Refund here even if the run has already stopped waiting.
            if (reply.outcome == "retryable" and reply.failure.kind == "connection_error"
                    and reply.failure.reason == CANCELLED_REASON):
                self.send_reservation.refund_send()
                cancel.abandon()
            return reply

        return send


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


def attempt(ctx: Any, ws: Any, kind: str, target: int, path: tuple, codes: Any, chunk: Optional[int] = None, *,
            request: Any = None, check: Any = None, n: int = 1, url_budget: Optional[int] = None) -> Outcome:
    """Make exactly one attempt of ``request`` for the work state ``ws``
    (None: a metadata read) of the run whose context is ``ctx``; ``n`` is
    the attempt's number among the attempts of this request (it decides the
    wait before another, and whether another may be made: at most
    ``1 + retries``). Returns an :class:`Outcome`; never sleeps.

    In order: a data request whose URL with the key in use passes
    ``url_budget`` is ``toolong``, nothing sent; the attempt takes its
    expansion's reserved first send or reserves one from the run's
    account (``attempts``, and during execution the plan's
    ``planned_sends``) before it takes a place, and is ``limit``
    when it does not fit; it then takes a place under the engine's limit on
    sends in flight, and the transport carries the send. Every reply body
    that arrives is counted once (``ctx.received_bytes``), whatever its kind
    and outcome, and a failed attempt records its reply's bytes (None when
    no body arrived); an attempt that succeeds is recorded by the caller,
    with the same reply's bytes.

    ``check`` (when given) is applied to an answer (a ``table``,
    ``document`` or ``empty`` :class:`~cendat.contracts.Reply`): it returns
    what the caller gets in place of the reply, or a
    :class:`~cendat.engine.checks.ReplyProblem`. A retryable problem is
    retried like a timeout; any other problem fails the work at once.

    Raises ``_Cancelled`` at a checkpoint or when the send is cancelled
    (the send keeps its place until it returns), and ``_Internal`` when the
    transport raises :class:`~cendat.engine.work.SendDefect` or the send
    cannot be handed to its thread
    (:class:`~cendat.engine.inflight.SendNotHandedOver`: nothing was sent,
    or, when its start was interrupted after its thread took it, it may be
    on the wire)."""
    if _over_budget(ctx, request, url_budget):
        return Outcome("toolong", _OVER_BUDGET, ctx.clock.monotonic())
    ctx.checkpoint()
    budget = 1 + ctx.settings.retries
    last = n >= budget
    attempt_no = len(ws.attempts) + 1 if ws is not None else n
    counted = ctx.account.reserve_send(ws.work.id if ws is not None else None, ctx.send_quantities())
    if not counted:
        return Outcome("limit", counted, ctx.clock.monotonic())
    with counted:
        name = send_name(ctx.run_id, ws, request, attempt_no)
        # The attempt's own cancel: set when the run's is, or when the
        # attempt is given up; it is what the transport is given.
        token = AttemptCancel(ctx.cancel)
        # A place under the engine's limit is a send on its register, taken
        # before Transport.send is entered and held until it returns. From
        # here until _carry has it, this function owns it.
        activity = ctx.engine._take_place(name, ctx.run_id, token)
        try:
            ctx.checkpoint()
            started = ctx.clock.monotonic()
            if ws is not None:
                ctx.engine._log(
                    SentRequest(ctx.run_id, ws.work.id, ws.work.kind, target, path, codes,
                                tuple(request.get) if request is not None else (), tuple(ws.work.partitions))
                )
            context = SendContext(
                credential=ctx.credential,
                timeout=ctx.settings.timeout,
                deadline=ctx.settings.deadline,
                max_reply_bytes=ctx.settings.budgets.reply_bytes,
                cancel=token,
                held=ctx.keys,
                trace=SendTrace(run=ctx.run_id, work=None if ws is None else ws.work.id, attempt=attempt_no,
                                kind="metadata" if ws is None else ws.work.kind),
            )
            # Dispatch commits this reservation under the attempt lock.
            # On any earlier exit the surrounding context gives it back.
            call = _Call(ctx.engine._transport, request, context, ctx.observe, (kind, target, path, codes, chunk), counted)
        except BaseException:
            activity.end()  # never sent
            raise
        try:
            # _carry owns the activity from its entry: it ends it, or hands
            # it to the send's thread.
            verdict, value = ctx.engine._carry(activity, call, ctx.cancel, started + ctx.settings.deadline,
                                               ctx.credential, token=token)
        except RuntimeError as exc:
            # The send could not be handed to its thread: either nothing was
            # sent (it has ended), or its start was interrupted after its
            # thread took it, and it may be on the wire, lingering in its
            # place until it returns. The error's text says which.
            raise _Internal(str(exc)) from None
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
    reply = value if verdict == "reply" else _PAST_DEADLINE
    # Every reply body is counted once, here, as it arrives: used, failed or
    # refused (by a check here, or a budget later).
    ctx.received_bytes += reply.bytes
    # What a failed attempt records: its reply's bytes, None when no body
    # arrived.
    nbytes = reply.bytes or None
    ceiling = ctx.settings.budgets.reply_bytes
    if reply.bytes > ceiling or (reply.failure is not None and reply.failure.kind == "reply_too_large"):
        # Apply the ceiling before checking, retrying or staging any part
        # of the reply, even for a transport that did not enforce it, and
        # for every kind of send: a metadata document or a listing over it
        # stops resolving with the limit named, as data stops its work.
        ctx.attempt(ws, "fatal", status=reply.status, kind="reply_too_large", nbytes=nbytes, started=started)
        return Outcome("limit", B.Refused("reply_bytes", max(reply.bytes, ceiling + 1), ceiling), started)
    if reply.outcome == "retryable":
        failure = _Failure.of(reply)
        if last:
            ctx.attempt(ws, "retryable", status=reply.status, kind=failure.kind, nbytes=nbytes, started=started)
            return Outcome("failed", failure, started)
        delay = min(MAX_RETRY_WAIT, reply.retry_after if reply.retry_after is not None else float(2 ** (n - 1)))
        return _retry(ctx, ws, n, failure.kind, failure, reply.status, nbytes, started, delay)
    if reply.outcome in ("final", "key_refused"):
        failure = _Failure.of(reply)
        ctx.attempt(ws, "refused" if reply.outcome == "key_refused" else "fatal", status=reply.status,
                    kind=failure.kind, nbytes=nbytes, started=started)
        return Outcome("failed", failure, started)
    if reply.outcome == "too_long":
        failure = _Failure.of(reply)
        ctx.attempt(ws, "fatal", status=reply.status, kind=failure.kind, nbytes=nbytes, started=started)
        return Outcome("toolong", failure, started)
    if check is None:
        return Outcome("ok", reply, started)
    checked = check(reply)
    if not isinstance(checked, C.ReplyProblem):
        return Outcome("ok", checked, started)
    if not checked.retryable:
        ctx.attempt(ws, "fatal", status=reply.status, kind=checked.kind, nbytes=nbytes, started=started)
        return Outcome("failed", checked, started)
    if last:
        ctx.attempt(ws, "retryable", status=reply.status, kind=checked.kind, nbytes=nbytes, started=started)
        return Outcome("failed", checked, started)
    return _retry(ctx, ws, n, checked.kind, checked, reply.status, nbytes, started, min(MAX_RETRY_WAIT, float(2 ** (n - 1))))


def _retry(ctx: Any, ws: Any, n: int, kind: str, failure: Any, status: Optional[int], nbytes: Optional[int],
           started: float, delay: float) -> Outcome:
    ctx.attempt(ws, "retryable", status=status, kind=kind, nbytes=nbytes, started=started, wait=delay)
    if ws is not None:
        ctx.emit(RetryScheduled, work_id=ws.work.id, attempt=n, delay=delay, reason=kind)
    return Outcome("retry", failure, started, delay)


def send(ctx: Any, ws: Any, kind: str, target: int, path: tuple, codes: Any, chunk: Optional[int] = None, *,
         request: Any = None, check: Any = None, url_budget: Optional[int] = None) -> tuple:
    """Attempt a request (:func:`attempt`) until it gives an answer, fails
    for good, runs out of retries or meets a limit, waiting on the engine's
    clock between attempts: ``(status, value, started)`` with the status of
    the last :class:`Outcome` (never ``retry``). Raises ``_Cancelled`` when
    the run is cancelled, waiting included."""
    n = 0
    while True:
        n += 1
        outcome = attempt(ctx, ws, kind, target, path, codes, chunk, request=request, check=check, n=n,
                          url_budget=url_budget)
        if outcome.status != "retry":
            return outcome.status, outcome.value, outcome.started
        if ctx.clock.sleep(outcome.wait, ctx.cancel):
            raise _Cancelled()
