"""The run handle and the state machine behind it.

Front ends hold a :class:`Run` (exported by :mod:`cendat.engine`);
:class:`RunControl` and :func:`legal_transition` are internal to engines.

A :class:`Run` is what ``Engine.start`` and ``Engine.retry`` return at once.
Its state moves ``PENDING -> RESOLVING -> PLANNED -> EXECUTING`` and ends in
exactly one terminal state:

================  =============================================  ======================
From              To                                             Why
================  =============================================  ======================
``PENDING``       ``RESOLVING``, ``PLANNED``                     work begins; a run of a plan starts planned
``RESOLVING``     ``PLANNED``                                    the plan is fixed
``PLANNED``       ``EXECUTING``                                  requests may now be sent
``PENDING`` ...   ``CANCELLED``                                  from any state that is not terminal
``PENDING``,      ``FAILED``                                     refused before any data request was sent
``RESOLVING``,
``PLANNED``
``EXECUTING``     ``COMPLETED``, ``INCOMPLETE``                  every obligation met, or not
================  =============================================  ======================

:meth:`RunControl.finish` then lets the result decide: a run ending
``CANCELLED`` (from any state) whose result is complete ends ``COMPLETED``.

Every other change raises :class:`~cendat.contracts.RunStateError` with
``run.bad_state``: an engine that asks for one has a bug. The one exception
is :meth:`RunControl.abort`, which ends a run ``FAILED`` from any state that
is not terminal, ``EXECUTING`` included (see **Outcome**). A terminal state
is reached exactly once.

The engine drives the state through a :class:`RunControl`; front ends hold
only the :class:`Run`. Both are safe to use from any thread.

**Publication.** A change of state and the event that announces it
(``PlanReady``, ``RunFinished``) are one step: the control serializes them
under one lock, so concurrent control calls cannot interleave, suppress a
required event or leave a terminal state without its ``RunFinished``.
Waiters wake only once the event is queued. The event is built before the
state changes: a ``RunFinished`` that :meth:`RunControl.finish` cannot
build is an internal error raised before anything changes (the engine then
ends the run through :meth:`RunControl.abort`), never replaced by a smaller
event that could contradict the result. Only :meth:`RunControl.abort` falls
back to a minimal ``RunFinished`` (a ``FAILED`` run has no result to
contradict); an event that cannot be queued stops the delivery
(:attr:`EventDispatcher.stopped`), never the transition. No lock is held
while a callback runs.

**Outcome.** Which terminal states carry a result is the rule stated in
:class:`cendat.engine.Engine` (and, for the events, in
:mod:`cendat.contracts.events`); :meth:`finish` and :meth:`abort` keep it.
``RunFinished.complete`` and its summary are read from the
result itself, in every terminal state. One terminal decision: the state
follows the result, from whatever state the run is in. A run whose result
has every obligation met is ``COMPLETED`` even when a cancel arrived
meanwhile (there was nothing left to cancel), also before its plan (a retry
of a complete result, cancelled while it resolves); ``CANCELLED`` is for a
cancelled run whose result is not complete; a result with something
unresolved is never ``COMPLETED``.

**Errors.** A ``FAILED`` run keeps the class, issues and plain attributes
of its error, every text in them redacted at any depth, not the exception object: :meth:`Run.result`
raises a fresh exception for each caller, so tracebacks never accumulate.
:meth:`RunControl.abort` is the last resort of a run thread that could not
finish normally: it cannot fail, and it always reaches a terminal state.
"""

from __future__ import annotations

import dataclasses
import threading
from typing import Any, Callable, Optional

from cendat.contracts import (
    CendatError,
    Issue,
    PhaseChanged,
    Plan,
    PlanReady,
    Result,
    RunFinished,
    RunStarted,
    RunState,
    RunStateError,
)
from cendat.contracts.errors import shown_text
from cendat.contracts.events import PHASES

from .clock import Clock
from . import credential as _credential
from .credential import CancelToken
from .dispatch import EventDispatcher
from .permit import put_down

_FORWARD = {
    RunState.PENDING: (RunState.RESOLVING, RunState.PLANNED),
    RunState.RESOLVING: (RunState.PLANNED,),
    RunState.PLANNED: (RunState.EXECUTING,),
    RunState.EXECUTING: (),
}
_FAILABLE = (RunState.PENDING, RunState.RESOLVING, RunState.PLANNED)
_SUCCEEDABLE = (RunState.EXECUTING,)


def legal_transition(current: RunState, new: RunState) -> bool:
    """Whether a run may move from ``current`` to ``new``."""
    if current.terminal:
        return False
    if new == RunState.CANCELLED:
        return True
    if new == RunState.FAILED:
        return current in _FAILABLE
    if new in (RunState.COMPLETED, RunState.INCOMPLETE):
        return current in _SUCCEEDABLE
    return new in _FORWARD[current]


_INTERNAL = Issue(code="engine.internal", message="An internal error stopped the run.")


def _bad_state(message: str) -> RunStateError:
    return RunStateError(Issue(code="run.bad_state", message=message))


def _identity(text: Any) -> Any:
    return text


class _ErrorInfo:
    """What is kept of a run's error: its class, its issues and its plain
    attributes. Never the exception object, its traceback or its context."""

    __slots__ = ("cls", "issues", "state")

    def __init__(self, error: CendatError, redact: Callable[[Any], Any]) -> None:
        self.cls = type(error)
        self.issues = tuple(_redact_issue(i, redact) for i in error.issues)
        self.state = _redact_state({k: v for k, v in vars(error).items() if k != "issues"}, redact)

    def build(self) -> CendatError:
        """A fresh exception, equal in class, issues and attributes."""
        exc = self.cls.__new__(self.cls)
        Exception.__init__(exc, self.issues)
        exc.__dict__.update(self.state)
        exc.issues = self.issues
        return exc


def _redact_issue(issue: Issue, redact: Callable[[Any], Any]) -> Issue:
    """``issue`` with every text field redacted
    (:func:`~cendat.engine.credential.redact_record`); an issue that cannot
    be rebuilt without the key keeps its code and nothing else of what it
    said."""
    try:
        return _credential.redact_record(issue, redact)
    except ValueError:
        return Issue(code=issue.code, message="A detail of this problem held the API key and was removed.")


def redacted_plan(plan: Plan, redact: Callable[[Any], Any]) -> Plan:
    """``plan`` with every text of its warnings redacted
    (:func:`~cendat.engine.credential.redact_record`): the same object when
    nothing changes. Only the warnings hold free text; the rest of a plan is
    made of names and codes the query refusal has already checked. The
    digest covers the warnings, so an engine redacts a plan where it makes
    it and uses that one plan everywhere."""
    warnings = tuple(_redact_issue(w, redact) for w in plan.warnings)
    if all(a is b for a, b in zip(warnings, plan.warnings)):
        return plan
    return dataclasses.replace(plan, warnings=warnings)


def _redact_state(state: dict, redact: Callable[[Any], Any]) -> dict:
    out = {}
    for name, value in state.items():
        try:
            out[name] = _credential.redact_record(value, redact)
        except ValueError:
            out[name] = None
    return out


class _Core:
    """The shared state of one run."""

    def __init__(self, run_id: str, query: Any, parent_run_id: Optional[str], clock: Clock,
                 dispatcher: EventDispatcher, cancel: CancelToken) -> None:
        self.run_id = run_id
        self.query = query
        self.parent_run_id = parent_run_id
        self.clock = clock
        self.dispatcher = dispatcher
        self.cancel = cancel
        self.cond = threading.Condition(threading.Lock())
        # Serializes every change of state with the event announcing it.
        self.publish = threading.RLock()
        self.state = RunState.PENDING
        self.plan: Optional[Plan] = None
        self.result: Any = None
        self.error: Optional[_ErrorInfo] = None
        self.started = clock.monotonic()
        #: Runs cancel callbacks that are more than a wake elsewhere than
        #: on the thread that cancels (see :meth:`Run.cancel`).
        self.defer: Callable[[Callable[[], None]], None] = _defer_on_a_thread


def _defer_on_a_thread(pending: Callable[[], None]) -> None:
    """Run ``pending`` on a thread of its own: what a run made without an
    engine (only in tests) does with cancel callbacks that are more than a
    wake. No engine owns that thread."""
    threading.Thread(target=pending, name="cendat-cancel-callbacks", daemon=True).start()


class Run:
    """The handle of one run. Every method is safe from any thread."""

    __slots__ = ("_core", "_retry")

    def __init__(self, core: _Core, retry: Callable[..., "Run"]) -> None:
        self._core = core
        self._retry = retry

    def __repr__(self) -> str:
        return f"Run({self.id}, {self.state.name})"

    @property
    def id(self) -> str:
        return self._core.run_id

    @property
    def state(self) -> RunState:
        return self._core.state

    @property
    def query(self) -> Any:
        return self._core.query

    @property
    def parent_run_id(self) -> Optional[str]:
        return self._core.parent_run_id

    def cancel(self) -> None:
        """Ask the run to stop. Returns at once; safe to repeat, and harmless
        once the run has ended. It sets the run's flag and wakes what waits
        on it, and nothing else: it runs no caller's code and nothing that
        can block, so a user-interface thread may call it. Anything more
        than a wake subscribed to the run's token goes to the engine's
        helper for cancel callbacks."""
        core = self._core
        pending = core.cancel.cancel_and_wake()
        if pending is not None:
            try:
                core.defer(pending)
            except Exception:  # noqa: BLE001 - the flag is set; only those callbacks are lost
                pass

    @put_down
    def wait(self, timeout: Optional[float] = None) -> bool:
        """Wait until the run ends. Returns whether it has."""
        core = self._core
        with core.cond:
            return core.cond.wait_for(lambda: core.state.terminal, timeout)

    @put_down
    def plan(self, timeout: Optional[float] = None) -> Plan:
        """The plan, once the state is ``PLANNED`` or later. Raises
        ``RunStateError`` when the run ended without one, and
        ``TimeoutError`` when ``timeout`` passes first."""
        core = self._core
        with core.cond:
            ready = core.cond.wait_for(lambda: core.plan is not None or core.state.terminal, timeout)
            if not ready:
                raise TimeoutError(f"run {core.run_id} has no plan yet")
            if core.plan is None:
                raise _bad_state(f"Run {core.run_id} ended {shown_text(core.state.name)} before it had a plan.")
            return core.plan

    @put_down
    def result(self, timeout: Optional[float] = None) -> Result:
        """The result, once the run has ended; ``TimeoutError`` when
        ``timeout`` passes first. Does not wait for the callback to receive
        ``RunFinished``.

        A ``FAILED`` run, and only a ``FAILED`` run, raises: the error that
        ended it, a fresh exception for each call. Every other terminal state
        returns its result."""
        core = self._core
        with core.cond:
            if not core.cond.wait_for(lambda: core.state.terminal, timeout):
                raise TimeoutError(f"run {core.run_id} has not ended")
            result, error = core.result, core.error
        if result is None and error is not None:
            raise error.build()
        return result

    def retry(self, **kwargs: Any) -> "Run":
        """``engine.retry(self.result(), **kwargs)``."""
        return self._retry(self.result(), **kwargs)


def _completeness(result: Any) -> Optional[bool]:
    """``result.complete`` when the result says, else None."""
    try:
        complete = getattr(result, "complete", None)
    except Exception:  # noqa: BLE001 - a result that cannot say
        return None
    return complete if isinstance(complete, bool) else None


def _summary_of(result: Any, fallback: Any) -> Any:
    try:
        coverage = getattr(result, "coverage", None)
        return fallback if coverage is None else coverage.summary()
    except Exception:  # noqa: BLE001 - the summary is informative only
        return fallback


class RunControl:
    """The engine's side of a run: it moves the state, sets the plan and the
    outcome, and emits events. Not for front ends.

    ``redact`` rewrites text against the credentials in use; it is applied,
    to every text field at any depth, to a failed run's issues and
    attributes, to every event the run emits and to what the dispatcher
    logs. With
    ``start_events=False`` the delivery thread is started later, by
    :meth:`start_events`, so that an engine can start it while it registers
    the run. ``defer(pending)`` runs, elsewhere than on the cancelling
    thread, the cancel callbacks :meth:`Run.cancel` must not run itself. The
    engine always gives it: they run on the engine's registered helper,
    which ``close()`` waits for and names. The default (a thread of their
    own, owned by no engine) is only for a control made without an engine,
    which happens only in tests: no shipped path makes one."""

    def __init__(
        self,
        run_id: str,
        query: Any,
        *,
        clock: Clock,
        on_event: Optional[Callable] = None,
        retry: Callable[..., Run],
        parent_run_id: Optional[str] = None,
        cancel: Optional[CancelToken] = None,
        dispatcher_options: Optional[dict] = None,
        redact: Optional[Callable[[Any], Any]] = None,
        start_events: bool = True,
        defer: Optional[Callable[[Callable[[], None]], None]] = None,
    ) -> None:
        self._redact = redact or _identity
        options = dict(dispatcher_options or {})
        options.setdefault("redact", self._redact)
        dispatcher = EventDispatcher(run_id, on_event, start=start_events, **options)
        self._core = _Core(run_id, query, parent_run_id, clock, dispatcher, cancel or CancelToken())
        if defer is not None:
            self._core.defer = defer
        self.run = Run(self._core, retry)

    # -- reading -------------------------------------------------------------

    @property
    def run_id(self) -> str:
        return self._core.run_id

    @property
    def state(self) -> RunState:
        return self._core.state

    @property
    def cancel_token(self) -> CancelToken:
        return self._core.cancel

    @property
    def cancelled(self) -> bool:
        return self._core.cancel.cancelled

    @property
    def dispatcher(self) -> EventDispatcher:
        return self._core.dispatcher

    @property
    def clock(self) -> Clock:
        return self._core.clock

    def elapsed(self) -> float:
        """Seconds since the run started, by the run's clock."""
        return max(0.0, self._core.clock.monotonic() - self._core.started)

    def start_events(self) -> None:
        """Start delivering events (when made with ``start_events=False``)."""
        self._core.dispatcher.start()

    # -- changing state ------------------------------------------------------

    def _queue(self, event: Any) -> None:
        """Queue an event as part of a transition. A dispatcher that cannot
        take it is stopped; the transition goes on."""
        try:
            self._core.dispatcher.emit(event)
        except BaseException:  # noqa: BLE001 - delivery can stop; the run cannot
            self._core.dispatcher.shutdown("error")

    def _move(self, new: RunState, event: Any = None, *, checked: bool = True, **updates: Any) -> None:
        """Change the state, set ``updates`` and queue ``event``, as one step.
        Called with the publication lock held. ``checked=False``: the caller
        has checked the transition (:meth:`finish`, where the result decides
        the terminal state); only a terminal run is refused."""
        core = self._core
        with core.cond:
            refused = core.state.terminal if not checked else not legal_transition(core.state, new)
            if refused:
                raise _bad_state(f"Run {core.run_id} cannot move from {shown_text(core.state.name)} to {shown_text(new.name)}.")
            for name, value in updates.items():
                setattr(core, name, value)
            core.state = new
            if event is not None:
                self._queue(event)
            core.cond.notify_all()

    def _check(self, new: RunState) -> RunState:
        core = self._core
        current = core.state
        if not legal_transition(current, new):
            raise _bad_state(f"Run {core.run_id} cannot move from {shown_text(current.name)} to {shown_text(new.name)}.")
        return current

    def begin(self, query_digest: str) -> None:
        """Emit ``RunStarted``."""
        self.emit(RunStarted, query_digest=query_digest)

    def advance(self, new: RunState) -> None:
        """Move to ``RESOLVING`` or ``EXECUTING`` (use :meth:`planned` for
        ``PLANNED``)."""
        if new in (RunState.PLANNED,) or new.terminal:
            raise _bad_state(f"Use planned() or finish() to move to {shown_text(new.name)}.")
        with self._core.publish:
            self._move(new)

    def planned(self, plan: Plan) -> None:
        """Fix the plan and move to ``PLANNED``, with ``PlanReady``."""
        if not isinstance(plan, Plan):
            raise TypeError("planned() takes a Plan")
        plan = redacted_plan(plan, self._redact)
        with self._core.publish:
            self._check(RunState.PLANNED)
            event = self._event(
                PlanReady,
                intents=len(plan.intents),
                work=len(plan.work),
                requests_exact=plan.estimates.requests_exact,
                requests_estimated=plan.estimates.requests_estimated,
                warnings=tuple(plan.warnings),
            )
            self._move(RunState.PLANNED, event, plan=plan)

    def phase(self, name: str) -> None:
        if name not in PHASES:
            raise ValueError(f"unknown phase {name!r}")
        self.emit(PhaseChanged, phase=name)

    def finish(self, state: RunState, *, result: Any = None, error: Optional[CendatError] = None,
               summary: Any = None) -> RunState:
        """Reach a terminal state, exactly once, with ``RunFinished``; returns
        the state reached. A ``FAILED`` run carries ``error`` and no result;
        every other terminal state carries ``result``.

        The result decides between ``COMPLETED`` and the rest, from any
        state: a complete result ends ``COMPLETED`` (also when ``state`` is
        ``CANCELLED``: nothing was left to cancel), and an incomplete one is
        never ``COMPLETED``. ``RunFinished`` carries the result's own
        ``complete`` and coverage summary (``summary`` is used only for a
        result without coverage). A ``RunFinished`` that cannot be built
        raises, and nothing changes."""
        if not state.terminal:
            raise _bad_state(f"{shown_text(state.name)} is not a terminal state.")
        if state == RunState.FAILED:
            if not isinstance(error, CendatError) or result is not None:
                raise ValueError("a failed run has an error and no result")
        elif result is None or error is not None:
            raise ValueError("a run that did not fail has a result and no error")
        with self._core.publish:
            self._check(state)
            complete = False
            info = None
            issues: tuple = ()
            if state == RunState.FAILED:
                info = _ErrorInfo(error, self._redact)
                issues = info.issues
                summary = None
            else:
                said = _completeness(result)
                # One terminal decision: the state follows the result, from
                # whatever state the run is in. A complete result ends
                # COMPLETED (a cancel that arrived found nothing left to
                # cancel); an incomplete one never does.
                if said is True:
                    state = RunState.COMPLETED
                elif said is False and state == RunState.COMPLETED:
                    state = RunState.INCOMPLETE
                # The event says what the result says, in every state.
                complete = state == RunState.COMPLETED if said is None else said
                summary = _summary_of(result, summary)
            # A terminal event that cannot be built is an internal error of
            # the run, raised here before anything changes: never replaced by
            # a smaller event that would contradict the result.
            event = self._event(RunFinished, state=state, complete=complete, summary=summary, issues=issues)
            self._move(state, event, checked=False, result=result, error=info)
        return state

    def abort(self, error: CendatError) -> bool:
        """The last resort of a run thread that cannot finish normally (not
        even with a result holding nothing): reach a terminal state now,
        whatever else fails. From any state that is not terminal,
        ``EXECUTING`` included, the run ends ``FAILED`` with ``error``, no
        result, and a ``RunFinished`` carrying the error's issues;
        ``result()`` raises ``error``. Returns whether this call ended the
        run (False when it had already ended)."""
        core = self._core
        try:
            info = _ErrorInfo(error, self._redact)
            if not info.issues:
                raise ValueError("an error with no issues")
        except BaseException:  # noqa: BLE001
            info = _ErrorInfo(CendatError(_INTERNAL), _identity)
        with core.publish:
            with core.cond:
                if core.state.terminal:
                    return False
                state = RunState.FAILED
                core.state = state
                core.result = None
                core.error = info
                try:
                    event = self._finished_event(state, False, None, info.issues)
                    if event is not None:
                        self._queue(event)
                except BaseException:  # noqa: BLE001
                    core.dispatcher.shutdown("error")
                core.cond.notify_all()
        return True

    def _finished_event(self, state: RunState, complete: bool, summary: Any, issues: tuple) -> Any:
        """The ``RunFinished`` of :meth:`abort` (a ``FAILED`` run, whose
        event holds nothing a result could contradict), or a minimal one
        when the full one cannot be built, or None (the delivery is then
        stopped)."""
        try:
            return self._event(RunFinished, state=state, complete=complete, summary=summary, issues=issues)
        except Exception:  # noqa: BLE001 - publication never fails for want of an event
            pass
        try:
            return self._event(RunFinished, state=state, complete=state == RunState.COMPLETED, summary=None,
                               issues=issues if state == RunState.FAILED else ())
        except Exception:  # noqa: BLE001
            self._core.dispatcher.shutdown("error")
            return None

    # -- events --------------------------------------------------------------

    def _event(self, cls: type, **fields: Any) -> Any:
        return cls(run_id=self._core.run_id, seq=1, at=self.elapsed(), **fields)

    def emit(self, cls: type, **fields: Any) -> None:
        """Build an event of ``cls`` for this run and queue it. ``seq`` is set
        when it is delivered."""
        self._core.dispatcher.emit(self._event(cls, **fields))
