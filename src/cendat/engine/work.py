"""The work of a run while it goes on. Internal to engines.

A work item's state (:class:`_WorkState`) and its failure record
(:func:`_failure`, every text redacted: :func:`_redacted`), the view of a
failed reply the work that sent it has (:class:`_Failure`), the log entry
of one send (:class:`SentRequest`), and the signals between the engine's
parts: a cancel seen at a checkpoint, a cancel before the plan was fixed,
an internal error while a reply is handled, and :class:`SendDefect`, which
a transport raises to stand for a defect in the engine's own send path.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any, Optional

from cendat.contracts import (
    CendatError,
    FailureRecord,
    Issue,
    Work,
    WorkRecord,
)
from cendat.contracts.transport import request_params, request_path

from . import credential as K
from .ledger import failure_status


class _Cancelled(Exception):
    """The run's cancel token was seen at a checkpoint."""


class _CancelledBeforePlan(Exception):
    def __init__(self, columns_known: bool, lookups: list) -> None:
        super().__init__("cancelled before the plan was fixed")
        self.columns_known = columns_known
        self.lookups = lookups


class _Internal(Exception):
    """An error inside the engine while handling a reply."""


class SendDefect(Exception):
    """Raised by a transport's ``send`` to stand for a defect in the
    engine's own send path (no service can send one). The engine treats it
    as an internal error of the work in hand: that work fails with kind
    ``exception`` and this exception's message as its reason, the rest is
    ``not_attempted``, and the result is built from what arrived. Before
    execution it ends the run ``FAILED`` (``engine.internal``)."""


@dataclass(frozen=True)
class SentRequest:
    """One send the engine made (an attempt of a work item)."""

    run_id: str
    work_id: str
    kind: str
    target: int
    path: tuple
    codes: Any
    get: tuple
    partitions: tuple


class _WorkState:
    """A work item while its run goes on."""

    __slots__ = ("work", "state", "attempts", "rows", "children", "failure", "target", "found", "run", "limit")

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
        #: The limit that stopped it, when it ended ``limit_exceeded``.
        self.limit: Optional[str] = None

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


@dataclass(frozen=True)
class _Failure:
    """A failed reply, as the work that sent it sees it."""

    kind: str
    status: Optional[int]
    retryable: bool
    reason: str

    @classmethod
    def of(cls, reply: Any) -> "_Failure":
        failure = reply.failure
        if failure.kind == "credential_echo":
            reason = "The reply contained the API key; it was refused."
        elif failure.kind == "malformed_reply":
            reason = failure.reason
        else:
            reason = f"The request failed: {failure.kind}."
        return cls(failure.kind, reply.status, failure.retryable, reason)


def _issue(code: str, message: str, **kw: Any) -> Issue:
    return Issue(code=code, message=message, **kw)


def _internal_error(exc: BaseException, what: str = "the run") -> CendatError:
    """The library's error for an internal failure (``engine.internal``),
    as a run ends with it and as ``plan()`` raises it (``what``: what was
    stopped). It names the class of the exception only, never its text, and
    never a private class of the engine (one whose name starts with an
    underscore)."""
    name = type(exc).__name__
    if name.startswith("_") or not name.isidentifier():
        return CendatError(_issue("engine.internal", f"An internal error stopped {what}."))
    return CendatError(_issue("engine.internal", f"An internal error stopped {what}: {name}."))


def _params(request: Any) -> tuple:
    """A data request's parameters, as the transport writes them (never the
    key)."""
    if request is None or request.endpoint != "data":
        return ()
    return request_params(request)


def _stage(kind: str) -> str:
    if kind == "lookup":
        return "discovery"
    if kind.startswith("geometry"):
        return "geometry"
    return "data"


def _failure(ws: _WorkState, kind: str, reason: str, *, status: Optional[int] = None, retryable: bool = False,
             redact: Any = None, cause: Optional[str] = None, limit: Optional[str] = None) -> FailureRecord:
    """The failure of a work item; every text in it redacted with ``redact``
    (:func:`_redacted`)."""
    w = ws.work
    request = w.request
    url = None
    product = None
    if request is not None:
        url = request_path(request)
        product = request.product
    if status is None:
        status = failure_status(ws.attempts)
    record = FailureRecord(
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
        limit=limit,
    )
    return record if redact is None else _redacted(record, redact)


def _redacted(record: Any, redact: Any) -> Any:
    """``record`` with every text in it redacted
    (:func:`cendat.engine.credential.redact_record`): what the engine
    publishes or stores. A record that cannot be rebuilt without a key is
    replaced by one that says only that."""
    try:
        return K.redact_record(record, redact)
    except ValueError:
        if isinstance(record, Issue):
            return Issue(code=record.code, message="A detail of this remark held the API key and was removed.")
        if isinstance(record, FailureRecord):
            return FailureRecord(stage=record.stage, kind=record.kind, reason="A detail of this failure held the API key and was removed.",
                                 work_id=record.work_id, attempts=record.attempts, retryable=record.retryable,
                                 limit=record.limit)
        raise


def _plain(value: Any) -> Any:
    """A value as JSON-shaped data (a dataclass as a mapping of its fields),
    for the reply checks."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value) if f.init}
    if isinstance(value, (tuple, list)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
