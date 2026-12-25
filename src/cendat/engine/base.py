"""The interface every engine implements.

Front ends, the helper and the acceptance tests are written against
:class:`Engine` alone, so an engine is interchangeable whatever metadata
source, catalog and transport it was built with.
"""

from __future__ import annotations

import abc
import threading
from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Optional

from cendat.contracts import (
    Event,
    Issue,
    Plan,
    Query,
    QueryError,
    RetrySelector,
    RunSettings,
)

from cendat.contracts.catalog import Catalog

from .credential import CancelToken, Credential
from .run import Run

EventCallback = Callable[[Event], None]

#: The outcomes of :meth:`Engine.check_credential`.
KEY_CHECK_OUTCOMES = ("accepted", "refused", "unchecked")


@dataclass(frozen=True)
class KeyCheck:
    """What :meth:`Engine.check_credential` learned of a key.

    ``outcome`` is ``accepted`` (the service answered the request with
    data), ``refused`` (the service refused the key) or ``unchecked`` (no
    answer that says either: no reply, a timeout, an error of the service,
    the check cancelled). ``reason`` says why in plain words for
    ``refused`` and ``unchecked`` (never the key); ``status`` is the HTTP
    status of the reply, when there was one."""

    outcome: str
    reason: Optional[str] = None
    status: Optional[int] = None

    def __post_init__(self) -> None:
        if self.outcome not in KEY_CHECK_OUTCOMES:
            raise ValueError(f"KeyCheck.outcome is one of {KEY_CHECK_OUTCOMES}")

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"

    @property
    def refused(self) -> bool:
        return self.outcome == "refused"


class Engine(abc.ABC):
    """Runs queries. Safe to use from any thread; any number of runs may be
    in progress at once, and none waits on another.

    * :meth:`plan` resolves a query and returns its plan (the preview),
      blocking; it is cancellable through its token.
    * :meth:`start` returns a :class:`~cendat.engine.Run` at once. It raises
      at once only for: a malformed query, or a plan this engine cannot
      start (``QueryError``); settings out of range; budgets whose replies
      the engine could never hold at once, however long it waited
      (``PlanLimitError``, ``plan.too_large`` with the path ``("engine",
      "bytes_in_flight")``: :meth:`plan` and :meth:`retry` raise it too); a
      query that holds a
      key the engine holds (``query.contains_key``); a missing key; a
      closed engine (``run.bad_state``); a run whose event delivery cannot
      be made (``engine.internal``); and an interruption of the calling
      thread (``KeyboardInterrupt`` and the like), raised as it is.
      Everything found later ends the run ``FAILED``: a run whose own thread
      (or whose delivery's thread) cannot be started is returned already
      ``FAILED``.
    * :meth:`retry` starts a new run from a result's query and ledger. It
      takes a lease on the result's rows before it returns
      (:func:`cendat.engine.store.lease_result`) and holds it until the new
      run ends, so the caller may close the result meanwhile. Whether a
      result can be retried is decided nominally (it offers a lease:
      :class:`cendat.engine.store.Leasable`), never by a runtime protocol
      check, whose answer differs between Python versions.
    * :meth:`close` cancels the engine's runs and releases what it holds.
    * :meth:`holds_key` says whether a text holds a key the engine holds,
      and :meth:`owns_thread` whether a thread is one the engine started:
      the two questions a front end asks before it shows a value or closes
      the engine from a callback.

    Every started run reaches exactly one terminal state, whatever goes
    wrong inside the engine.

    **A run with no result is ``FAILED``.** ``COMPLETED``, ``INCOMPLETE``
    and ``CANCELLED`` always carry a result, possibly one holding nothing,
    and :meth:`Run.result` returns it. ``FAILED`` never carries one: it is
    the only terminal state from which :meth:`Run.result` raises (the error
    that ended the run), and its ``RunFinished`` carries that error's
    issues. A run fails when it is refused before any data request was
    sent, or, once requests have been sent, only when the engine cannot
    build even a result holding nothing; otherwise it ends with a result
    holding everything that arrived.
    """

    @property
    @abc.abstractmethod
    def catalog(self) -> Catalog:
        """The engine's metadata catalog, a
        :class:`~cendat.contracts.catalog.Catalog`."""

    @abc.abstractmethod
    def catalog_scan(self, *, cancel: Optional[CancelToken] = None) -> Any:
        """A short-lived reader of the catalog's metadata for a bulk
        consumer (one that walks every product, such as an index filled in
        the background): a :class:`~cendat.engine.catalog_scan.CatalogScan`.
        It reads the product list once, then one product at a time
        (``scan.read(product)``: its levels, groups and variables in one
        immutable batch), and keeps nothing it has returned; it never reads
        or fills the catalog's generations. Its reads are the engine's
        activities, one at a time across the engine, under the engine's
        limit on sends in flight, and ``close()`` names and cancels them.
        ``cancel`` is the scan's own token. Raises ``RunStateError``
        (``run.bad_state``) once the engine is closing, and
        ``MetadataUnavailableError`` for an engine whose catalog does not
        read the service."""

    @abc.abstractmethod
    def set_credential(self, credential: Optional[Credential]) -> None:
        """Replace or clear the key. Affects later runs only (and the
        catalog's next listing of codes)."""

    @abc.abstractmethod
    def holds_key(self, text: Any) -> bool:
        """Whether ``text`` (text, or bytes) contains a key this engine
        holds now: its own key, or a key that a run, preview or key check
        still in progress uses (a key replaced while a run uses it is held
        until that run ends). Exactly the keys its redaction removes from
        text, found in any letter case and under the encodings that
        redaction undoes. A key the engine no longer holds is not looked
        for, as it is no longer removed from text either: once the engine
        is closed and its runs have ended it holds none, and the answer is
        False. Anything that is not text or bytes holds no key (False).

        It logs nothing and never returns or shows the key or any part of
        it: the answer is the only thing it gives. It never raises: when
        the search itself fails (a text too large for memory), the answer
        is True."""

    @property
    @abc.abstractmethod
    def has_credential(self) -> bool:
        """Whether the engine holds a key of its own at this moment: the
        one a run started now would send. False once :meth:`close` has
        begun. A cheap read, safe from any thread."""

    @abc.abstractmethod
    def owns_thread(self, thread: Optional[threading.Thread] = None) -> bool:
        """Whether ``thread`` (the calling thread when None) is one this
        engine started and that has not yet ended: a run's thread, an event
        delivery (where every ``on_event`` callback runs), a send, the timer
        that watches the sends' deadlines, the thread that runs cancel
        callbacks, a fetch of its catalog. A thread another engine started,
        and any thread the caller made (whatever its name), is not. Raises
        ``TypeError`` for anything that is not a thread or None. Answers
        after :meth:`close` too.

        What it is for: code that may be called back from an engine thread
        and wants to close the engine hands the close to a thread of its
        own, so that ``close()`` does not wait on the thread it runs on."""

    @property
    @abc.abstractmethod
    def sends_in_flight(self) -> int:
        """How many requests are in flight now, across every run, preview,
        key check and the catalog's fetches (sends a cancelled run stopped
        waiting for included, until they return). A cheap read, safe from
        any thread."""

    @property
    @abc.abstractmethod
    def sends_limit(self) -> int:
        """The most requests that may be in flight at once: the limit
        everything :attr:`sends_in_flight` counts shares
        (``EngineSettings.max_in_flight``, until :meth:`set_sends_limit`
        changes it)."""

    @abc.abstractmethod
    def set_sends_limit(self, limit: int) -> None:
        """Change :attr:`sends_limit` while the engine runs. Raised: requests
        that wait for a place are sent at once. Lowered: no request is
        interrupted, and none is sent until fewer than ``limit`` are out. Never
        waits for a request; of two calls at once, one is made whole before the
        other. A turn of the caller's (:meth:`turn`) is put aside meanwhile.
        ``QueryError`` (``settings.out_of_range``) for what
        ``EngineSettings.max_in_flight`` refuses; ``RunStateError``
        (``run.bad_state``) once the engine is closing.

        A transport that keeps a limit of its own for each host, as the HTTP
        transport does, moves it to this one; a host it has slowed stays
        slowed, and recovers up to the new limit. A transport shared with
        another engine is moved for both."""

    @abc.abstractmethod
    def turn(self, *, cancel: Optional[CancelToken] = None) -> ContextManager[Any]:
        """A turn of the engine's one permit for work that holds the
        interpreter (decoding, sorting, laying out labels), lent to the
        caller: a ``with`` block. While it lasts, the caller's work and the
        engine's take turns fairly instead of competing, so that a window's
        thread, which must never enter one, stays answered.

        ``with engine.turn(cancel=token) as turn:`` waits its turn, from any
        thread. Inside, call ``turn.step()`` between short pieces of work (a
        few milliseconds): there the permit goes to whoever has waited
        longest and comes back in turn. The engine's own long calls made
        inside (ordering a view, saving or loading a result) step it by
        themselves. Around any wait of the caller's own (a file, a lock,
        another thread) use ``with turn.aside():``, which holds nothing.

        A call that waits for the engine (:meth:`plan`, :meth:`check`,
        :meth:`check_credential`, :meth:`start`, :meth:`retry`,
        :meth:`close`, a run's ``wait``, ``plan`` and ``result``), and
        :meth:`set_sends_limit`, may be made
        inside a turn: it holds nothing meanwhile, keeps the time limit it was
        given (which begins with the call, and which nothing it waits for
        extends), and the turn is taken up again at its next step. So may a
        call of :attr:`catalog`, or of a scan of it, that reads the service.

        ``cancel`` (anything with ``cancelled``) ends a wait, and is looked at
        at every step: ``OperationCancelled``. However the block is left, the
        permit is given back. Works after :meth:`close` too: results outlive
        the engine."""

    @abc.abstractmethod
    def check_credential(self, credential: Optional[Credential] = None, *,
                         cancel: Optional[CancelToken] = None, timeout: float = 15.0) -> KeyCheck:
        """Whether the service accepts ``credential`` (the engine's own key
        when None), by one small keyed request: a :class:`KeyCheck`. A
        refused key is an outcome, never an exception; nothing that says
        why ever holds the key; the key given is held only while the request
        is on the wire (for redaction) and never kept. The request takes a
        place under the engine's limit on sends in flight like any other,
        and ``close()`` names it while it is out. ``cancel`` ends the check
        (``unchecked``); so does ``timeout`` (seconds) passing. That is one
        instant, fixed as the call begins: waiting for a place, or for the end
        of a pause the service asked for, is part of it. A check that cannot be
        sent by then is not sent. One that was is given up as a cancelled one
        is, and held by the transport to the
        same deadline, so that nothing of the check stays in flight longer
        than a cancelled send does. Raises ``CredentialError`` (``credential.missing``)
        when there is no key to check, and ``RunStateError``
        (``run.bad_state``) once the engine is closing."""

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
    def check(self, query: Query, *, cancel: Optional[CancelToken] = None) -> tuple:
        """Every problem the engine can find in ``query`` without the key,
        all at once, as a tuple of :class:`~cendat.contracts.Issue` (empty
        when there is none): what the metadata's facts report (an unknown
        product, level, group or variable; an option a product cannot
        meet), the scope's misfits (:func:`~cendat.contracts.applicable_clauses`),
        and a query that holds a key the engine holds (``query.contains_key``,
        the value never repeated). Blocks; reads metadata only and sends
        nothing keyed, with a key set or without one. ``cancel`` ends it
        with ``OperationCancelled``; a failure to read the metadata raises
        as the metadata source raised it; ``RunStateError``
        (``run.bad_state``) once the engine is closing. The problems
        :meth:`plan` raises before its first keyed send are among those
        reported here; a query with none can still fail later (a listing,
        a limit of the run's settings)."""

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
        """Stop admitting work, cancel the engine's runs and previews, wait up
        to ``timeout`` seconds for everything the engine owns to end, and
        release what it holds, credentials included.

        What the engine owns: run threads, event delivery (of runs that
        already ended too), :meth:`plan` calls in progress, sends on the wire
        (a send whose run was cancelled, or that passed its deadline, until
        it really returns), and the threads the engine started for itself.
        The deadline is fixed before anything else; cancel callbacks never
        consume it, and nothing waits for the calling thread's own activity,
        so an event callback may close the engine.

        Returns the names of everything still outstanding at the deadline
        (the calling thread's own activity aside), threads still returning
        included (a thread the engine started is outstanding until it has
        returned, even one whose start was taken back); empty only when
        nothing is, and then nothing of the engine is running. Called from
        an event callback, it does not wait for the delivery it runs on, nor
        for a :meth:`plan` call waiting on that delivery, but reports that
        call; two threads closing the engine at once do not wait for each
        other's activity, and each reports the other's. The engine stays
        closing until everything has ended and every thread it started has
        returned, and only then is closed: a second call reports what is
        outstanding then, and reports nothing only once it has ended.

        ``timeout`` bounds the call for everything the engine controls. Three
        things are outside it: the start of the thread that runs cancel
        callbacks; the logging handlers that write the warning about
        what is outstanding (they run on the calling thread, once the report
        is made, and are the caller's); and the closing of what the engine was
        given to own (the connections of the transport it made), which happens
        after the timed wait, once nothing is outstanding, on the calling
        thread, and is not bounded. It happens once: a second call, made
        meanwhile or later, does not wait for it and returns at once.
        A send admitted before its run was cancelled may still go out,
        and its run may finish as it would have without the call to close.

        From the moment it is called, :meth:`start`, :meth:`plan`,
        :meth:`retry` and :meth:`set_credential` raise ``RunStateError``
        (``run.bad_state``). A :meth:`plan` call's plan is published at one
        moment, its commit, taken while the engine is open: a plan
        committed before ``close()`` began is returned (its call may still
        be finishing, its ``PlanReady`` being delivered, and ``close()``
        reports it meanwhile); a plan not yet committed when ``close()``
        began is never returned, and that call raises the same
        ``RunStateError`` instead."""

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
