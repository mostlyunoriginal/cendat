"""The run handle and the state machine behind it.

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

Every other change raises :class:`~cendat.contracts.RunStateError` with
``run.bad_state``: an engine that asks for one has a bug. A terminal state
is reached exactly once.

The engine drives the state through a :class:`RunControl`; front ends hold
only the :class:`Run`. Both are safe to use from any thread. One condition
variable guards the state; it is never held while an event is emitted or a
callback runs.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from cendat.contracts import (
    CendatError,
    Issue,
    PhaseChanged,
    Plan,
    PlanReady,
    RunFinished,
    RunStarted,
    RunState,
    RunStateError,
)
from cendat.contracts.events import PHASES

from .clock import Clock
from .credential import CancelToken
from .dispatch import EventDispatcher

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


def _bad_state(message: str) -> RunStateError:
    return RunStateError(Issue(code="run.bad_state", message=message))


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
        self.state = RunState.PENDING
        self.plan: Optional[Plan] = None
        self.result: Any = None
        self.error: Optional[CendatError] = None
        self.started = clock.monotonic()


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
        once the run has ended."""
        self._core.cancel.cancel()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Wait until the run ends. Returns whether it has."""
        core = self._core
        with core.cond:
            return core.cond.wait_for(lambda: core.state.terminal, timeout)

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
                raise _bad_state(f"Run {core.run_id} ended {core.state.name} before it had a plan.")
            return core.plan

    def result(self, timeout: Optional[float] = None) -> Any:
        """The result, once the run has ended. A ``FAILED`` run raises the
        error that refused it; ``TimeoutError`` when ``timeout`` passes
        first. Does not wait for the callback to receive ``RunFinished``."""
        core = self._core
        with core.cond:
            if not core.cond.wait_for(lambda: core.state.terminal, timeout):
                raise TimeoutError(f"run {core.run_id} has not ended")
            if core.state == RunState.FAILED:
                raise core.error
            return core.result

    def retry(self, **kwargs: Any) -> "Run":
        """``engine.retry(self.result(), **kwargs)``."""
        return self._retry(self.result(), **kwargs)


class RunControl:
    """The engine's side of a run: it moves the state, sets the plan and the
    outcome, and emits events. Not for front ends."""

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
    ) -> None:
        dispatcher = EventDispatcher(run_id, on_event, **(dispatcher_options or {}))
        self._core = _Core(run_id, query, parent_run_id, clock, dispatcher, cancel or CancelToken())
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

    # -- changing state ------------------------------------------------------

    def _move(self, new: RunState, **updates: Any) -> None:
        core = self._core
        with core.cond:
            if not legal_transition(core.state, new):
                raise _bad_state(f"Run {core.run_id} cannot move from {core.state.name} to {new.name}.")
            for name, value in updates.items():
                setattr(core, name, value)
            core.state = new
            core.cond.notify_all()

    def begin(self, query_digest: str) -> None:
        """Emit ``RunStarted``."""
        self.emit(RunStarted, query_digest=query_digest)

    def advance(self, new: RunState) -> None:
        """Move to ``RESOLVING`` or ``EXECUTING`` (use :meth:`planned` for
        ``PLANNED``)."""
        if new in (RunState.PLANNED,) or new.terminal:
            raise _bad_state(f"Use planned() or finish() to move to {new.name}.")
        self._move(new)

    def planned(self, plan: Plan) -> None:
        """Fix the plan and move to ``PLANNED``; emit ``PlanReady``."""
        if not isinstance(plan, Plan):
            raise TypeError("planned() takes a Plan")
        self._move(RunState.PLANNED, plan=plan)
        self.emit(
            PlanReady,
            intents=len(plan.intents),
            work=len(plan.work),
            requests_exact=plan.estimates.requests_exact,
            requests_estimated=plan.estimates.requests_estimated,
            warnings=tuple(plan.warnings),
        )

    def phase(self, name: str) -> None:
        if name not in PHASES:
            raise ValueError(f"unknown phase {name!r}")
        self.emit(PhaseChanged, phase=name)

    def finish(self, state: RunState, *, result: Any = None, error: Optional[CendatError] = None,
               summary: Any = None) -> None:
        """Reach the terminal ``state``, exactly once, then emit
        ``RunFinished``. A ``FAILED`` run carries ``error`` and no result;
        every other terminal state carries ``result``."""
        if not state.terminal:
            raise _bad_state(f"{state.name} is not a terminal state.")
        if state == RunState.FAILED:
            if not isinstance(error, CendatError) or result is not None:
                raise ValueError("a failed run has an error and no result")
        elif result is None or error is not None:
            raise ValueError("a run that did not fail has a result and no error")
        self._move(state, result=result, error=error)
        complete = bool(state == RunState.COMPLETED)
        self.emit(
            RunFinished,
            state=state,
            complete=complete,
            summary=summary,
            issues=tuple(error.issues) if error is not None else (),
        )

    # -- events --------------------------------------------------------------

    def emit(self, cls: type, **fields: Any) -> None:
        """Build an event of ``cls`` for this run and queue it. ``seq`` is set
        when it is delivered."""
        event = cls(run_id=self._core.run_id, seq=1, at=self.elapsed(), **fields)
        self._core.dispatcher.emit(event)
