"""A short-lived reader of the Census metadata for bulk consumers:
:class:`CatalogScan`.

The :class:`~cendat.engine.catalog.MetadataCatalog` is built for runs: it
reads each document once a generation and keeps it, so that every later
question of the same generation costs nothing. A consumer that walks the
whole service (a search index filled one product at a time, in the
background) would fill the process through it: every product's variables
together are about three million records. A scan reads the same metadata
and keeps nothing it has returned::

    with engine.catalog_scan() as scan:
        for record in scan.products():          # the product list, read once per scan
            batch = scan.read(record.ref)       # one product: levels, groups, variables
            ...                                 # keep what is needed, drop the batch

**What it shares, and what it does not touch.** A scan reads through the
catalog it is made over and shares, without copying: the catalog's request
builders and parsers (a batch's records equal the catalog's for the same
documents), its one path for fetching a document (its attempts, its waits
on the clock, its classification of failures), the transport and its
throttle, the register (a read is a ``fetch`` activity named
``cendat-fetch-scan-<product>``, its sends ``cendat-send-fetch-scan-
<product>-<endpoint>-<attempt>``, under the engine's limit on sends in
flight, reported and cancelled by the engine's ``close()``), and the checks
that keep a key out of every text. Metadata requests carry no key. A scan
never reads or fills the catalog's generations, never pins a snapshot, and
never joins or starts one of the catalog's shared fetches.

**What it keeps.** The product directory (:meth:`CatalogScan.products`):
the product records, at most :data:`MAX_SCAN_PRODUCTS` of them, read once
per scan. Nothing else: a batch is built on the read's own thread and
handed to the caller, and once the caller drops it its memory is free.

**One bulk read at a time across the engine.** A read (and the directory's
read) waits, cancellably, until no other read of any scan over the same
register is on it: a read that was cancelled still holds its turn until
its send has really returned, so two large documents are never on the wire
or in memory at once.

**Cancellation.** Each call takes a ``cancel`` token; the scan has one of
its own too (given to :meth:`~cendat.engine.core.CoreEngine.catalog_scan`,
else made), which :meth:`CatalogScan.close` cancels and which is cancelled
when the scan finds the engine closing. A cancel ends the call with
``OperationCancelled``; a read in progress stops making sends and waits,
and keeps its turn until its send returns; the scan stays usable for the
next call unless its own token was cancelled or it was closed. After the
engine has begun closing, every call is ``RunStateError``
(``run.bad_state``), as it is after :meth:`CatalogScan.close`.

**Failures.** A read fails with the catalog's own error for the document
that could not be read (``metadata.unavailable``, retryable or not, after
the catalog's attempts), and changes nothing else: nothing is remembered,
so the next read of the same product reads again. A product with no groups
or no levels is an empty tuple, as the catalog answers it. A product not in
the directory is ``selection.unknown_product``.

**A large document and the interpreter.** The transport's decoder turns a
large body into a document in pieces (:mod:`cendat.engine.jsonpieces`);
the scan then builds a variable list's records an entry at a time and lets
go of each entry of the document once its record is built, so that neither
building the records nor freeing the document is one long step. (The
document a reply holds is frozen by the reply itself; the scan reads it as
the catalog does.) A consumer lets a large batch go in pieces too, as
:class:`ProductBatch` says: dropping one of tens of thousands of records at
once is a single step of about 20 ms.
"""

from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass
from typing import Any, Callable, Optional

from cendat.contracts import Issue, MetadataUnavailableError, ProductRecord, ProductRef, Request, RunStateError
from cendat.contracts.catalog import cancelled_error, check_cancel

from .catalog import (
    MetadataCatalog,
    _bad_value,
    _capped,
    _Fetch,
    _fresh,
    _Generation,
    _unavailable,
    _unknown_product,
    _variables_of,
    finish_variables,
    parse_catalog,
    parse_groups,
    parse_levels,
    variable_record,
)
from .credential import CancelToken
from .permit import crossing, put_down
from .supervisor import Supervisor

__all__ = ["CatalogScan", "MAX_SCAN_PRODUCTS", "ProductBatch", "SCAN_PREFIX", "waiting_reads"]

#: The most products a scan's directory holds (1,727 listed when measured,
#: in December 2026); a product list with more is refused, with the
#: catalog's error for a document over its caps.
MAX_SCAN_PRODUCTS = 20_000
#: The start of the name of every read of a scan on the register.
SCAN_PREFIX = "cendat-fetch-scan-"
#: How long a wait blocks at once (so that an interruption reaches the
#: waiting thread), and how often a token that cannot notify is looked at.
_INTERRUPTIBLE = 0.25
_POLL = 0.02


@dataclass(frozen=True)
class ProductBatch:
    """One product as a scan read it: its record, and its levels, groups
    and variables, the same records the catalog gives for the same
    documents (:class:`~cendat.contracts.LevelRecord` in the document's
    order, :class:`~cendat.contracts.GroupRecord` and
    :class:`~cendat.contracts.VariableRecord` sorted by name). Immutable;
    the scan keeps no reference to it.

    Letting go of a large batch at once is one step that holds the
    interpreter (a batch of tens of thousands of records takes about 20 ms
    to free). A consumer that must not stall lets it go in pieces: it takes
    ``records = list(batch.variables)``, drops the batch, then deletes the
    list a slice of about a thousand records at a time
    (``del records[-1000:]`` until it is empty)."""

    product: ProductRecord
    levels: tuple
    groups: tuple
    variables: tuple


# --------------------------------------------------------------------------
# One bulk read at a time, per register
# --------------------------------------------------------------------------


class _Turn:
    """Whose turn it is to read, on one register: the read that holds it
    (its fetch's ``done`` and its activity) and how many reads wait."""

    __slots__ = ("lock", "done", "activity", "waiting")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.done: Optional[threading.Event] = None
        self.activity: Any = None
        self.waiting = 0

    def free(self) -> bool:
        """Whether no read holds the turn: the last one's activity has ended
        (its thread has had its sends return), or it never had one (its
        start was refused or taken back, and its fetch was ended). Called
        with the lock held."""
        if self.done is None:
            return True
        if self.activity is not None:
            return self.activity.ended
        return self.done.is_set()


_TURNS: Any = weakref.WeakKeyDictionary()
_TURNS_LOCK = threading.Lock()


def _turn(supervisor: Supervisor) -> _Turn:
    with _TURNS_LOCK:
        turn = _TURNS.get(supervisor)
        if turn is None:
            turn = _TURNS[supervisor] = _Turn()
        return turn


def waiting_reads(supervisor: Supervisor) -> int:
    """How many reads of scans over ``supervisor`` wait for their turn now:
    for tests and diagnostics."""
    turn = _turn(supervisor)
    with turn.lock:
        return turn.waiting


# --------------------------------------------------------------------------
# The scan
# --------------------------------------------------------------------------


def _scan_closed() -> RunStateError:
    return RunStateError(Issue(code="run.bad_state", message="This catalog scan has been closed."))


def _engine_closed() -> RunStateError:
    return RunStateError(Issue(code="run.bad_state", message="This engine has been closed."))


def _link(token: Any, callback: Callable[[], None]) -> Optional[Callable[[], None]]:
    """``token.on_cancel(callback)`` when the token can notify (its
    unsubscribe, or a function that does nothing); None when it cannot (it
    is then looked at while waiting)."""
    if token is None:
        return lambda: None
    subscribe = getattr(token, "on_cancel", None)
    if not callable(subscribe):
        return None
    unlink = subscribe(callback)
    return unlink if callable(unlink) else (lambda: None)


class CatalogScan:
    """A short-lived reader of the metadata ``catalog`` reads (see the
    module docstring); an engine hands one out
    (:meth:`~cendat.engine.core.CoreEngine.catalog_scan`).

    ``catalog`` is a :class:`~cendat.engine.catalog.MetadataCatalog`;
    ``cancel`` the scan's own token (one is made when None);
    ``supervisor``, when given, the register the catalog must be on
    (an engine gives its own: a scan's reads must be the engine's
    activities). A scan is safe to use from any thread; it is also a
    context manager that closes it."""

    def __init__(self, catalog: Any, *, cancel: Any = None, supervisor: Optional[Supervisor] = None) -> None:
        if not isinstance(catalog, MetadataCatalog):
            raise TypeError("catalog is a MetadataCatalog")
        if supervisor is not None and catalog.supervisor is not supervisor:
            raise _unavailable("This catalog cannot be scanned for the engine: its fetches are not the engine's.")
        self._catalog = catalog
        self._supervisor = catalog.supervisor
        self._given = cancel
        self._token = CancelToken()
        self._unlink_given = _link(cancel, self._token.cancel) if cancel is not None else (lambda: None)
        self._lock = threading.Lock()
        self._directory_lock = threading.Lock()
        self._records: Optional[tuple] = None
        self._by_ref: dict = {}
        self._closed = False

    def __repr__(self) -> str:
        return f"CatalogScan({'closed' if self._closed else 'open'})"

    def __enter__(self) -> "CatalogScan":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @property
    def cancel(self) -> CancelToken:
        """The scan's own token: cancelled by :meth:`close`, when the scan
        finds the engine closing, and when the token given to the scan is."""
        return self._token

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """End the scan: a read in progress is cancelled (its send lingers
        on the register until it returns), the directory is let go, and
        every later call is ``RunStateError``. Safe to repeat."""
        with self._lock:
            self._closed = True
            self._records, self._by_ref = None, {}
        self._token.cancel()
        unlink, self._unlink_given = self._unlink_given, (lambda: None)
        if unlink is not None:
            unlink()

    # -- the calls ---------------------------------------------------------------

    @put_down
    def products(self, *, cancel: Any = None) -> tuple:
        """Every listed product, as :class:`~cendat.contracts.ProductRecord`
        sorted by dataset then vintage (what the catalog's ``products()``
        gives): read once per scan, on the first call (of this or of
        :meth:`read`), and kept for the scan's life. A list of more than
        :data:`MAX_SCAN_PRODUCTS` products is ``MetadataUnavailableError``."""
        self._usable(cancel)
        records = self._records
        if records is not None:
            return records
        while not self._directory_lock.acquire(timeout=_POLL):
            self._usable(cancel)
        try:
            self._usable(cancel)
            if self._records is None:
                records = self._bulk("products", self._directory_work, cancel)
                with self._lock:
                    if self._closed:
                        raise _scan_closed()
                    self._records, self._by_ref = records, {r.ref: r for r in records}
            return self._records
        finally:
            self._directory_lock.release()

    @put_down
    def read(self, product: Any, *, cancel: Any = None) -> ProductBatch:
        """``product``'s levels, groups and variables (its
        ``geography.json``, ``groups.json`` and ``variables.json``, in that
        order, on one thread of its own), as one :class:`ProductBatch`. See
        the module docstring for its turn, its cancellation and its
        failures."""
        self._usable(cancel)
        if not isinstance(product, ProductRef):
            raise _bad_value("A product is a ProductRef.", "products", product)
        self._catalog._refuse_keyed(product.dataset)
        self.products(cancel=cancel)
        record = self._by_ref.get(product)
        if record is None:
            self._usable(cancel)
            raise _unknown_product(product)

        def work(fetch: _Fetch) -> ProductBatch:
            levels = self._document(fetch, "geography", product, parse_levels, "geography metadata")
            groups = self._document(fetch, "groups", product, parse_groups, "group list")
            entries = self._document(fetch, "variables", product, _entries_of, "variable list")
            # The reply has gone; only the entries remain, each let go once its record is built.
            variables = _variables_from(product, entries)
            return ProductBatch(product=record, levels=levels, groups=groups, variables=variables)

        return self._bulk(str(product), work, cancel)

    # -- reading -----------------------------------------------------------------

    def _usable(self, cancel: Any) -> None:
        """Refuse a call on a closed scan or engine, or a cancelled one."""
        if self._closed:
            raise _scan_closed()
        if not self._supervisor.is_open:
            self._token.cancel()
            raise _engine_closed()
        if self._token.cancelled or (self._given is not None and self._given.cancelled):
            self._token.cancel()
            raise cancelled_error("The catalog scan was cancelled.")
        check_cancel(cancel)

    def _directory_work(self, fetch: _Fetch) -> tuple:
        records = self._catalog._document(Request(endpoint="catalog"), fetch, parse_catalog, what="product list",
                                          product=None)
        _capped(records, MAX_SCAN_PRODUCTS, "product list", None)
        return records

    def _document(self, fetch: _Fetch, endpoint: str, product: ProductRef, parse: Callable[[ProductRef, Any], tuple],
                  what: str) -> tuple:
        """One of the product's documents, through the catalog's own path
        (attempts, waits, failures), its sends named for the endpoint and
        stopped by the read's token."""
        if fetch.token.cancelled:
            raise cancelled_error("The metadata fetch was cancelled.")
        part = _Fetch(fetch.key + (endpoint,), f"{fetch.name}-{endpoint}", fetch.generation)
        part.token = fetch.token
        return self._catalog._document(Request(endpoint=endpoint, product=product), part, lambda d: parse(product, d),
                                       what=what, product=product)

    def _bulk(self, label: str, work: Callable[[_Fetch], Any], cancel: Any) -> Any:
        """Run ``work`` as one read on a thread of its own, when it is the
        read's turn, and wait for its outcome (see the module docstring)."""
        # A token of the read's own: the caller's token, the scan's and
        # close() each cancel it, and it cancels the fetch.
        stop = CancelToken()
        fetch = _Fetch(("scan", label), f"{SCAN_PREFIX}{label}", _Generation(0))
        polled = [t for t in (cancel, self._given) if t is not None]
        unlinks: list = []
        try:
            for token in (cancel, self._token):
                unlink = _link(token, stop.cancel)
                if unlink is not None:
                    unlinks.append(unlink)
                    if token in polled:
                        polled.remove(token)
            unlinks.append(stop.on_cancel(fetch.token.cancel))
            self._take_turn(fetch, work, stop, polled)
            return self._outcome(fetch, stop, polled)
        finally:
            for unlink in unlinks:
                unlink()
            fetch.value = None

    def _look(self, stop: CancelToken, polled: list) -> None:
        """Pass on the cancel of a token that cannot notify."""
        if any(t.cancelled for t in polled):
            stop.cancel()

    def _take_turn(self, fetch: _Fetch, work: Callable[[_Fetch], Any], stop: CancelToken, polled: list) -> None:
        """Start ``fetch`` when no other read holds the turn on the
        register; wait, cancellably, until then. A cancel, the scan's close
        and the engine's close each end the wait."""
        supervisor = self._supervisor
        turn = _turn(supervisor)
        counted = False
        try:
            while True:
                self._look(stop, polled)
                if self._closed:
                    raise _scan_closed()
                if not supervisor.is_open:
                    self._token.cancel()
                    raise _engine_closed()
                if stop.cancelled:
                    raise cancelled_error("The catalog scan's read was cancelled before it began.")
                since = supervisor.version
                with turn.lock:
                    if turn.free():
                        if counted:
                            turn.waiting -= 1
                            counted = False
                        self._start(turn, fetch, work)
                        return
                    if not counted:
                        turn.waiting += 1
                        counted = True
                supervisor.wait_for_change(since, stop, timeout=_POLL if polled else _INTERRUPTIBLE)
        finally:
            if counted:
                with turn.lock:
                    turn.waiting -= 1

    def _start(self, turn: _Turn, fetch: _Fetch, work: Callable[[_Fetch], Any]) -> None:
        """Hand ``fetch`` to a thread of its own, through the catalog (its
        activity is admitted on the register, or it is ended for its
        waiter), and give it the turn. Called with the turn's lock held."""
        try:
            self._catalog._start(fetch, work)
        except BaseException:
            self._catalog._abandon(fetch, _unavailable("The metadata could not be read: its fetch was not started.",
                                                       retryable=True))
            raise
        finally:
            turn.done, turn.activity = fetch.done, fetch.activity

    def _outcome(self, fetch: _Fetch, stop: CancelToken, polled: list) -> Any:
        """The read's value, for its caller. The caller wakes when the read
        is settled, its token or the scan's is cancelled, or the engine's
        close cancels the read; a caller that cancelled gets
        ``OperationCancelled`` (the read stops its sends and keeps its turn
        until its send returns)."""
        catalog = self._catalog
        wake = threading.Event()
        with catalog._lock:
            if fetch.done.is_set():
                wake.set()
            else:
                fetch.wakes.add(wake)
        unlinks = [stop.on_cancel(wake.set), fetch.token.on_cancel(wake.set)]
        try:
            crossing("a wait for a fetch")
            while not wake.wait(_POLL if polled else _INTERRUPTIBLE):
                self._look(stop, polled)
        finally:
            with catalog._lock:
                fetch.wakes.discard(wake)
            for unlink in unlinks:
                unlink()
        if stop.cancelled:
            if self._closed:
                raise _scan_closed()
            raise cancelled_error("The catalog scan's read was cancelled.")
        if not fetch.done.is_set():  # the engine's close cancelled the read
            self._token.cancel()
            raise cancelled_error("The catalog scan's read was cancelled: the engine is closing.")
        if fetch.error is not None:
            raise _fresh(fetch.error)
        return fetch.value


# --------------------------------------------------------------------------
# A variable list, an entry at a time
# --------------------------------------------------------------------------


def _entries_of(product: ProductRef, document: Any) -> list:
    """The entries of a full ``variables.json`` as ``(name, details)``
    pairs, in the order the catalog reads them, its shape and its cap
    checked as the catalog checks them. Only the entries are kept: once the
    reply is let go, the document's containers are freed and its entries
    stay, to be let go one at a time (:func:`_variables_from`)."""
    return list(_variables_of(document, "variable list", product).items())


def _variables_from(product: ProductRef, entries: list) -> tuple:
    """The records of ``entries`` (from :func:`_entries_of`): what the
    catalog's ``parse_variables`` gives for the same document, built an
    entry at a time; each entry is let go (its place in ``entries``
    emptied) before the next record is built, and ``entries`` is empty
    afterwards. Freeing a 13.7 MB document whole holds the interpreter for
    about 20 ms; an entry at a time, each step is one entry."""
    records: dict = {}
    details = None
    for i in range(len(entries)):
        name, details = entries[i]
        entries[i] = None
        records[name] = variable_record(product, name, details)
    del details
    entries.clear()
    return finish_variables(records)
