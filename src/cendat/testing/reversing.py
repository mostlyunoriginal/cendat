"""Transports whose replies come in the reverse of the order they were asked
for.

:class:`ReversingTransport` is the :class:`~cendat.testing.transport.FakeTransport`
and :class:`ReversingScenarioTransport` the
:class:`~cendat.testing.scenario_transport.ScenarioTransport`, each with
:class:`Reverses`: every data and boundary reply is held as it is to be
delivered, and the newest is let go whenever nothing else can happen: every
send that is out is held here (or at a gate of the test's own), and every owner
on the engine's virtual clock is parked with nothing to do. That every send on
the wire is held would not be enough: it is so when the first of several has
been sent and its run is about to send the second.

With one request at a time the order is the usual one. No order depends on how
long anything takes; the holds look every few milliseconds."""

from __future__ import annotations

import threading
import time
from typing import Any

from cendat.contracts.transport import cancelled_in_flight_reply

from .scenario_transport import ScenarioTransport
from .transport import FakeTransport

__all__ = ["Reverses", "ReversingScenarioTransport", "ReversingTransport"]


class Reverses:
    """What makes a test transport deliver in reverse (see the module
    docstring). ``clock`` is the engine's virtual clock. ``delivered`` lists the
    works whose replies were let go, in that order, and ``most`` is the most
    that were held at once. A send whose attempt is cancelled is dropped at once,
    as a real transport ends it: no reply of it comes."""

    clock: Any
    #: How long, in real seconds, a reply is held before the test has failed.
    LIMIT = 30.0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not hasattr(self.clock, "idle"):
            raise ValueError("a transport that reverses needs its engine's virtual clock")
        self._turn = threading.Condition()
        self._held: list = []
        self._gated = 0  # held at a gate of the test's own, not here
        self.delivered: list = []
        self.most = 0

    def _in_reverse(self, request: Any, context: Any) -> bool:
        """Hold the calling send until it is its turn; whether it came."""
        if request is None or request.endpoint not in ("data", "tiger_query"):
            return True
        trace = getattr(context, "trace", None)
        me = object()
        ends = time.monotonic() + self.LIMIT
        with self._turn:
            self._held.append(me)
            self.most = max(self.most, len(self._held))
            try:
                while not context.cancel.cancelled:
                    if self._held[-1] is me and self.clock.idle(len(self._held) + self._gated):
                        self.delivered.append(None if trace is None else trace.work)
                        return True
                    if time.monotonic() > ends:
                        raise TimeoutError(f"{len(self._held)} replies held and {self._gated} at a gate, and something else is "
                                           f"still to happen: {self.clock.held_back()}")
                    self._turn.wait(0.002)
                return False
            finally:
                self._held.remove(me)
                self._turn.notify_all()


class ReversingTransport(Reverses, FakeTransport):
    """The fake services' transport, delivering in reverse."""

    def _hold(self, gate: Any, context: Any, started: float) -> bool:
        with self._turn:
            self._gated += 1
        try:
            return super()._hold(gate, context, started)
        finally:
            with self._turn:
                self._gated -= 1

    def _deliver(self, index: int, response: Any, request: Any, received: Any, full: str, context: Any, **kw: Any) -> Any:
        if not self._in_reverse(request, context):
            return cancelled_in_flight_reply()
        return super()._deliver(index, response, request, received, full, context, **kw)


class ReversingScenarioTransport(Reverses, ScenarioTransport):
    """The scripted transport, delivering in reverse."""

    def _reply(self, note: Any, request: Any, outcome: Any, context: Any) -> Any:
        if not self._in_reverse(request, context):
            return cancelled_in_flight_reply()
        return super()._reply(note, request, outcome, context)
