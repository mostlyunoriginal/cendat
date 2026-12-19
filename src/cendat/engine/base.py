"""The interface every engine implements.

Front ends, the helper and the acceptance tests are written against
:class:`Engine` alone, so the reference engine in :mod:`cendat.testing` and
the production engine are interchangeable.
"""

from __future__ import annotations

import abc
from typing import Any, Callable, Optional

from cendat.contracts import (
    Event,
    Issue,
    Plan,
    Query,
    QueryError,
    RetrySelector,
    RunSettings,
)

from .credential import CancelToken, Credential
from .run import Run

EventCallback = Callable[[Event], None]


class Engine(abc.ABC):
    """Runs queries. Safe to use from any thread; any number of runs may be
    in progress at once, and none waits on another.

    * :meth:`plan` resolves a query and returns its plan (the preview),
      blocking; it is cancellable through its token.
    * :meth:`start` returns a :class:`~cendat.engine.Run` at once. It raises
      only for a malformed query, settings out of range, a missing key or a
      closed engine; everything found later ends the run ``FAILED``.
    * :meth:`retry` starts a new run from a result's query and ledger.
    * :meth:`close` cancels the engine's runs and releases what it holds.
    """

    @property
    @abc.abstractmethod
    def catalog(self) -> Any:
        """The engine's metadata catalog."""

    @abc.abstractmethod
    def set_credential(self, credential: Optional[Credential]) -> None:
        """Replace or clear the key. Affects later runs only."""

    @abc.abstractmethod
    def plan(
        self,
        query: Query,
        *,
        settings: RunSettings = RunSettings(),
        cancel: Optional[CancelToken] = None,
        on_event: Optional[EventCallback] = None,
    ) -> Plan:
        """Resolve ``query`` and return its plan. Blocks."""

    @abc.abstractmethod
    def start(
        self,
        what: Any,
        *,
        settings: RunSettings = RunSettings(),
        on_event: Optional[EventCallback] = None,
    ) -> Run:
        """Start a run of a :class:`~cendat.contracts.Query` or of a
        :class:`~cendat.contracts.Plan` this engine made. Returns at once."""

    @abc.abstractmethod
    def retry(
        self,
        result: Any,
        *,
        which: RetrySelector = RetrySelector(),
        settings: Optional[RunSettings] = None,
        on_event: Optional[EventCallback] = None,
    ) -> Run:
        """Start a run that retries what ``result`` left unresolved."""

    @abc.abstractmethod
    def close(self, timeout: float = 5.0) -> tuple:
        """Cancel the engine's runs, wait up to ``timeout`` seconds for every
        thread the engine started (run threads and event delivery threads,
        of runs that already ended too), and release what it holds. Returns
        the names of the threads still alive when the timeout passed (they
        are daemon threads); empty when every one has ended."""

    def __enter__(self) -> "Engine":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def check_settings(settings: Any) -> RunSettings:
    """``settings`` if it is a :class:`~cendat.contracts.RunSettings`, else
    ``QueryError`` (``settings.out_of_range``)."""
    if not isinstance(settings, RunSettings):
        raise QueryError(
            Issue(code="settings.out_of_range", message="settings is a RunSettings value.", field="settings")
        )
    return settings


def check_what(what: Any) -> Any:
    """``what`` if it is a query or a plan, else ``QueryError``."""
    if not isinstance(what, (Query, Plan)):
        raise QueryError(
            Issue(code="query.bad_value", message="A run is started from a Query or a Plan.", field="targets")
        )
    return what
