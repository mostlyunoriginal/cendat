"""Transports whose hosts throttle when a test says so.

:class:`ThrottlingTransport` is the :class:`~cendat.testing.transport.FakeTransport`
and :class:`ThrottlingScenarioTransport` the
:class:`~cendat.testing.scenario_transport.ScenarioTransport`, each with
:class:`Throttles`: a limit and a pause for each host, set by the test at any
moment (:meth:`Throttles.slow`), or published by a reply that is refused
(:meth:`Throttles.refuse`), as a real service's HTTP 429 is: before ``send``
returns."""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

from cendat.contracts import FailureInfo, Reply
from cendat.contracts.transport import HOSTS, HostThrottle

from .scenario_transport import ScenarioTransport
from .transport import FakeTransport

__all__ = ["Throttles", "ThrottlingScenarioTransport", "ThrottlingTransport"]

_SAME: Any = object()


class _Refusal:
    __slots__ = ("host", "left", "limit", "pause", "when")

    def __init__(self, host: str, times: int, limit: Any, pause: Optional[float], when: Any) -> None:
        self.host, self.left, self.limit, self.pause, self.when = host, times, limit, pause, when


class Throttles:
    """What makes a test transport throttle (see the module docstring).
    ``clock`` (the transport's, which must be the engine's) says when a pause
    is over. ``on_read(host, reading)``, when set, is called with each
    reading before it is returned: a test holds a reader there. ``sent_at`` lists
    ``(host, time)`` of every send that was given to the service or
    refused."""

    clock: Any

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.clock is None:
            raise ValueError("a transport that throttles needs its engine's clock")
        self._throttles = threading.Lock()
        self._slowed: dict = {}  # host -> [limit, when its pause ends, version]
        self._version = 0
        self._refusals: list = []
        self.on_read: Optional[Callable[[str, HostThrottle], None]] = None
        self.sent_at: list = []

    def slow(self, host: str = HOSTS[0], *, limit: Any = _SAME, pause: Optional[float] = None) -> None:
        """From now, at most ``limit`` sends at once to ``host`` (None: no
        limit; unchanged when not given), and none for ``pause`` seconds."""
        now = self.clock.monotonic()
        with self._throttles:
            state = self._slowed.setdefault(host, [None, None, 0])
            self._version += 1
            state[2] = self._version
            if limit is not _SAME:
                state[0] = limit
            if pause is not None:
                state[1] = now + pause

    def refuse(self, host: str = HOSTS[0], *, times: int = 1, limit: Any = _SAME, pause: Optional[float] = None,
               when: Optional[Callable[[Any, Any], bool]] = None) -> None:
        """Answer the next ``times`` sends to ``host`` (those for which
        ``when(request, context)`` holds) with HTTP 429 asking for ``pause``
        seconds, and slow the host as :meth:`slow` does, first."""
        with self._throttles:
            self._refusals.append(_Refusal(host, times, limit, pause, when))

    def throttle(self, host: str) -> HostThrottle:
        now = self.clock.monotonic()
        with self._throttles:
            limit, until, version = self._slowed.get(host, (None, None, 0))
        reading = HostThrottle(limit=limit, pause_until=until if until is not None and until > now else None, version=version)
        if self.on_read is not None:
            self.on_read(host, reading)
        return reading

    def send(self, request: Any, context: Any) -> Reply:
        host = HOSTS[1] if request.endpoint.startswith("tiger_") else HOSTS[0]
        refusal = None
        now = self.clock.monotonic()
        with self._throttles:
            self.sent_at.append((host, now))
            for one in self._refusals:
                if one.left > 0 and one.host == host and (one.when is None or one.when(request, context)):
                    one.left -= 1
                    refusal = one
                    break
        if refusal is None:
            return super().send(request, context)  # type: ignore[misc]
        self.slow(host, limit=refusal.limit, pause=refusal.pause)
        return Reply(outcome="retryable", status=429, retry_after=refusal.pause,
                     failure=FailureInfo(kind="server_error", retryable=True, reason="HTTP 429: too many requests."))


class ThrottlingTransport(Throttles, FakeTransport):
    """The fake services, throttling."""


class ThrottlingScenarioTransport(Throttles, ScenarioTransport):
    """A scenario's scripts, throttling."""
