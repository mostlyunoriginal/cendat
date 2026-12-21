"""The sends in flight, and how a held send waits. Internal to engines.

A :class:`Wire` counts the sends that are inside a transport's ``send``:
entered and not yet returned. A transport enters and leaves it; an engine
that shares it can see the count. A send held at a gate (any object with
``enter(cancel)``, ``released`` and ``wait_released(timeout)``) whose run
is cancelled may stop holding its caller (:func:`hold`): it is then
*lingering*, still on the wire and still holding its place under its
engine's shared limit, until its gate is released (its reply comes, and is
discarded) or its deadline passes on the clock; :meth:`Wire.reap` ends
those. The engine's side of that is the cancel token each send is given
(:class:`_SendToken`).
"""

from __future__ import annotations

import threading
from typing import Any

__all__ = ["Wire", "hold"]


class Wire:
    """The sends of one or more transports that are on the wire (see the
    module docstring). Shared by everything that counts together."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._now = 0
        self._peak = 0
        self._lingering: list = []  # (gate, clock, deadline, release)

    def enter(self) -> None:
        with self._lock:
            self._now += 1
            self._peak = max(self._peak, self._now)

    def exit(self) -> None:
        with self._lock:
            self._now -= 1

    def linger(self, gate: Any, clock: Any, deadline: float, release: Any) -> None:
        """Keep a send that its caller stopped waiting for on the wire until
        ``gate`` is released or ``clock`` reaches ``deadline``; then call
        ``release`` (which gives back its place under its engine's limit)."""
        with self._lock:
            self._lingering.append((gate, clock, deadline, release))

    def reap(self) -> None:
        """End the lingering sends whose reply came or whose deadline
        passed."""
        with self._lock:
            done = [x for x in self._lingering if x[0].released or x[1].monotonic() >= x[2]]
            self._lingering = [x for x in self._lingering if x not in done]
            self._now -= len(done)
        for _, _, _, release in done:
            release()

    def in_flight(self) -> int:
        self.reap()
        with self._lock:
            return self._now

    def peak(self, *, reset: bool = False) -> int:
        with self._lock:
            peak = self._peak
            if reset:
                self._peak = self._now
            return peak


class _Waiting:
    """A cancel token as a gate's ``enter`` reads one, for a token that
    offers only a ``cancelled`` flag."""

    def __init__(self, token: Any) -> None:
        self._token = token

    @property
    def cancelled(self) -> bool:
        return self._token is not None and bool(self._token.cancelled)

    def on_cancel(self, callback: Any) -> Any:
        hook = getattr(self._token, "on_cancel", None)
        return hook(callback) if hook is not None else (lambda: None)


def hold(gate: Any, context: Any, clock: Any, started: float) -> str:
    """Hold a send at ``gate``. Returns ``"released"`` when the gate is
    released (or its safety net passes), ``"lingering"`` when the send's
    run was cancelled first and its cancel token takes the send over
    (a token with a ``linger(gate)`` method: the engine's
    :class:`_SendToken`, so its run may end while the send stays on the
    wire), and ``"deadline"`` when
    the run was cancelled, nothing took the send over, and the send's
    deadline passed on ``clock`` before the gate was released (the caller
    keeps waiting, as on a real wire, until then)."""
    token = getattr(context, "cancel", None)
    if gate.enter(_Waiting(token)):
        return "released"
    if token is None or not token.cancelled:
        return "released"  # the gate's safety net: answer rather than hang
    linger = getattr(token, "linger", None)
    if linger is not None:
        linger(gate)
        return "lingering"
    deadline = started + getattr(context, "deadline", 300.0)
    while not gate.released:
        if clock.monotonic() >= deadline:
            return "deadline"
        gate.wait_released(0.05)
    return "released"


class _SendToken:
    """The cancel token one send is given: the run's flag, and a way for a
    transport holding the send when the run is cancelled to let the run end
    while the send stays on the wire (:meth:`linger`): the send keeps its
    place under the engine's shared limit until its gate is released or its
    deadline passes."""

    def __init__(self, cancel: Any, wire: Wire, clock: Any, release: Any) -> None:
        self._cancel = cancel
        self._wire = wire
        self._clock = clock
        self._release = release
        self.deadline = 0.0
        self.lingering = False

    @property
    def cancelled(self) -> bool:
        return self._cancel.cancelled

    def on_cancel(self, callback: Any) -> Any:
        return self._cancel.on_cancel(callback)

    def linger(self, gate: Any) -> None:
        self.lingering = True
        self._wire.linger(gate, self._clock, self.deadline, self._release)
