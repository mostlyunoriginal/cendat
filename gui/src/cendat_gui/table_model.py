"""The table: a Qt model over a result's table view and a row index.

:meth:`TableModel.data` never calls the engine. On a miss it returns a
placeholder, queues one request for the page (``PAGE_ROWS`` display rows)
and returns; the request is fetched on a worker thread
(:func:`fetch_page`), delivered back on the window's thread, and only the
cells that arrived are announced (``dataChanged`` over the page's rows and
the columns fetched). The cache is bounded: at most ``max_pages`` pages,
each holding only the columns that were visible when it was fetched.

A page of a sorted or filtered view names scattered rows of the view.
:func:`fetch_page` reads them with the view's one read by position
(``TableView.take``: the rows in display order, and which cells are absent,
in one call). A view without it (a test's stand-in) is read in as few page
calls as can be (runs of consecutive rows, and rows close enough that
reading the gap costs less than another call), the rows put back in display
order.

**Who runs the fetches.** The model never makes a pool of its own in the
app: the window's shell passes its shared runner as ``executor``. The
runner needs one method, ``submit(fn)``, returning a
:class:`concurrent.futures.Future` (or anything with ``cancel()`` and
``add_done_callback()``); ``fn`` takes no argument. To refuse, ``submit``
raises. The model cancels a fetch it no longer needs through the future;
a fetch that never runs (refused, cancelled before it starts, dropped when
the runner shuts down) is seen through the future's done callback, and its
page's columns are no longer counted as sent, so the page is asked for
again when the view next needs it; nothing is announced for it. Without
``executor`` the model runs a :class:`PageFetcher` of its own (tests and
tools); a plain callable ``executor(fn)`` is accepted for tests too.

Every request carries the model's revision; a change of source, of row
index or a reset raises it, and an answer from another revision is dropped.

**Nothing that grows with the result runs on the window's thread.**
:meth:`TableModel.set_source` takes a view built elsewhere (the shell builds
it on a job) and asks nothing of it; which columns can be absent is asked of
the view on the fetch worker, a column at a time, the first time a page
needs it. One wake-up of the window's thread handles arrived pages for at
most :data:`DRAIN_SECONDS` and :data:`DRAIN_PAGES` pages, announces those,
and asks for one more wake-up if any are left.

**A table with more rows than Qt can count is shown a window at a time**
(:mod:`cendat_gui.rowwindow`). The model holds the whole row index and the
window over it; every row number it gives Qt or takes from Qt (``rowCount``,
``data``, ``dataChanged``, a page's number in the cache, ``row_ids``) is
local to the window, and :meth:`TableModel.show_row` moves the window as a
model reset, so answers for the earlier window are stale like any other. How
many rows Qt can count is asked (:class:`Table` answers, from its row height)
before a source is taken.

**A page that cannot be read** is asked for once more when it is next needed;
if that fails too its cells say so (state ``failed``) and it is not asked for
again until :meth:`TableModel.retry_failed`.

**No exception is kept.** An exception holds the frames it passed through,
and so the view, its files and the buffers of the read. What is kept of a
failure is a :class:`FailureNote` (text and numbers only), the newest
:data:`NOTES_KEPT` of them.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QEvent, QModelIndex, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QTableView, QWidget

from cendat.contracts import CendatError

from .controller import ControllerError
from .errors import describe
from .rowindex import ABSENT, IndexTooLarge, RowIndex
from .rowwindow import MAX_PIXELS, WINDOW_ROWS, RowWindow, safe_rows
from .wakeup import Wakeup

PAGE_ROWS = 128
MAX_PAGES = 64
#: One wake-up of the window's thread handles arrived pages for at most
#: this long, and at most :data:`DRAIN_PAGES` pages of the view shown (an
#: answer for a view no longer shown costs only its check, and is not
#: counted); what is left waits for one more wake-up.
DRAIN_SECONDS = 0.008
DRAIN_PAGES = 16
#: Rows between two wanted rows that are read rather than making another
#: engine call (the cost of one call is about that of reading this many
#: extra rows).
GAP_ROWS = 8
PLACEHOLDER = "…"
#: The answer of a fetch that never ran.
_DROPPED = object()
NULL_TEXT = ""
ABSENT_TEXT = "—"
#: The text of a cell whose page could not be read.
FAILED_TEXT = "not read"
#: How often a page is asked for before its cells say it could not be read.
READ_ATTEMPTS = 2
#: How many failures are remembered, the newest.
NOTES_KEPT = 20
#: The longest text kept of one.
NOTE_TEXT = 300
#: How many pages are remembered as failed, or as failed once: a page
#: forgotten is only asked for again when it is next needed.
FAILED_PAGES = 1_000
#: How many wake-ups :attr:`TableModel.drain_turns` remembers, the newest.
DRAIN_TURNS_KEPT = 1_000
#: A role answering "loading", "value", "null", "absent" or "failed" for a cell.
CellStateRole = Qt.ItemDataRole.UserRole + 1
#: A role answering the cell's raw value (None when not loaded).
RawValueRole = Qt.ItemDataRole.UserRole + 2


# --------------------------------------------------------------------------
# What is remembered of a failure
# --------------------------------------------------------------------------


def plain_reason(error: BaseException) -> Optional[str]:
    """An error the app expects, in the user's words; None for any other
    (its own text may say anything, and is for the log)."""
    if isinstance(error, MemoryError):
        return "There is not enough memory for it."
    if isinstance(error, IndexTooLarge):
        return str(error)
    if isinstance(error, (CendatError, ControllerError, OSError)):
        return describe(error)
    return None


@dataclass(frozen=True, slots=True)
class FailureNote:
    """A failure, without the exception: its ``kind`` (the exception's class
    name, or ``refused``), a plain ``message``, the rows it concerned
    (``first`` to ``stop`` of the whole index) and when (``at``, seconds
    since the epoch)."""

    kind: str
    message: str
    first: int
    stop: int
    at: float = field(default_factory=time.time)

    @classmethod
    def of(cls, error: BaseException, first: int, stop: int) -> "FailureNote":
        message = plain_reason(error) or "An error the app does not expect."
        return cls(type(error).__name__, message[:NOTE_TEXT], first, stop)


# --------------------------------------------------------------------------
# Fetching a page (worker thread; no Qt)
# --------------------------------------------------------------------------


def group_rows(rows: Iterable[int], gap: int = GAP_ROWS) -> list:
    """Sorted distinct ``rows`` as ``(start, stop)`` spans, joining two rows
    when fewer than ``gap`` rows lie between them."""
    spans: list = []
    for r in sorted(set(rows)):
        if spans and r - spans[-1][1] <= gap:
            spans[-1][1] = r + 1
        else:
            spans.append([r, r + 1])
    return [tuple(s) for s in spans]


def absent_columns(view: Any, columns: Sequence[int]) -> set:
    """The columns some row of the view may lack (its set does not have
    them)."""
    out = set()
    for j in columns:
        if view.columns[j].role == "context":
            continue
        if any(own is None for _, own in view.column_sources(j)):
            out.add(j)
    return out


def fetch_page(view: Any, index: RowIndex, start: int, stop: int, columns: Sequence[int], *,
               gap: int = GAP_ROWS, maybe_absent: Any = None) -> dict:
    """Display rows ``start`` to ``stop`` of ``columns``: ``{column: [cell,
    ...]}`` in display order, an absent cell as :data:`ABSENT`. Reads the
    view in as few calls as the row index allows. ``maybe_absent`` (the
    columns some row may lack, or a function of the columns giving them) is
    asked for only when the view's own read does not say which cells are
    absent; None: worked out here."""
    columns = list(columns)
    sources = index.sources(start, stop)
    if not len(sources) or not columns:
        return {j: [] for j in columns}
    if not isinstance(sources, range) and callable(getattr(view, "take", None)):
        taken = view.take(sources, columns=columns)
        out = dict(zip(columns, zip(*taken.rows)))
        for j, flags in zip(columns, taken.present):
            if flags is not None:
                out[j] = tuple(c if p else ABSENT for c, p in zip(out[j], flags))
        return out
    if maybe_absent is None:
        maybe_absent = absent_columns(view, columns)
    elif callable(maybe_absent):
        maybe_absent = maybe_absent(columns)
    maybe_absent = set(maybe_absent) & set(columns)
    if isinstance(sources, range):
        spans = [(sources.start, sources.stop)]
    else:
        spans = group_rows(sources, gap)
    if len(spans) == 1 and isinstance(sources, range):
        a, b = spans[0]
        ordered = view.page(a, b, columns=columns).rows
        flags = {j: view.present(j, a, b) for j in maybe_absent}
    else:
        found: dict = {}  # view row -> row tuple
        present: dict = {j: {} for j in maybe_absent}
        for a, b in spans:
            for k, row in enumerate(view.page(a, b, columns=columns).rows, a):
                found[k] = row
            for j in maybe_absent:
                for k, flag in enumerate(view.present(j, a, b), a):
                    present[j][k] = flag
        ordered = [found[r] for r in sources]
        flags = {j: [present[j][r] for r in sources] for j in maybe_absent}
    out = dict(zip(columns, zip(*ordered)))
    for j, column_flags in flags.items():
        out[j] = tuple(c if p else ABSENT for c, p in zip(out[j], column_flags))
    return out


class PageFetcher:
    """One worker thread running submitted calls, newest first (the rows on
    screen now matter more than those scrolled past): the model's own
    runner when none is given. :meth:`submit` returns a future; ``close``
    never waits for a call in progress, and cancels the futures of calls
    still queued (so their pages are not left counted as sent); after it,
    :meth:`submit` refuses (``RuntimeError``)."""

    def __init__(self, name: str = "cendat-pages") -> None:
        self._cond = threading.Condition()
        self._stack: deque = deque()
        self._busy = False
        self._closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name=name)
        self._thread.start()

    def submit(self, fn: Callable[[], Any]) -> Future:
        future: Future = Future()
        with self._cond:
            if self._closed:
                raise RuntimeError("the page fetcher is closed")
            self._stack.append((future, fn))
            self._cond.notify()
        return future

    def __call__(self, fn: Callable[[], None]) -> None:
        try:
            self.submit(fn)
        except RuntimeError:
            pass

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._stack and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                future, fn = self._stack.pop()
                self._busy = True
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(fn())
                except BaseException as exc:  # noqa: BLE001 - the call reports its own failure
                    future.set_exception(exc)
            # Let go before waiting, outside the lock, whether it ran or was
            # cancelled: a call holds the view it reads.
            future = fn = None
            with self._cond:
                self._busy = False
                self._cond.notify_all()

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """Wait until no call is queued or running and the worker has let go
        of the last one (its future ends a little before that)."""
        with self._cond:
            return self._cond.wait_for(lambda: not self._stack and not self._busy, timeout)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            queued, self._stack = list(self._stack), deque()
            self._cond.notify_all()
        for future, _fn in queued:
            future.cancel()


# --------------------------------------------------------------------------
# The model (window's thread)
# --------------------------------------------------------------------------


class _Source:
    """What the model shows: a view, its row index (through a window: the
    rows Qt sees), and the reader that keeps the result open.

    A fetch that is running counts as a reader of its own: the model's
    reader is released only once the model no longer shows the view
    (:meth:`retire`) **and** no fetch is reading it, whichever comes last
    and on whichever thread. A fetch that has not started when the view is
    retired does not start (:meth:`begin` refuses it), so a result is never
    closed under a read and nobody waits."""

    def __init__(self, view: Any, window: RowWindow, reader: Any) -> None:
        self.view = view
        self.window = window
        #: Per column, whether some row may lack it: asked of the view on
        #: the fetch worker, the first time a page needs the column, never
        #: on the window's thread (it grows with the result).
        self._absent: dict = {}
        self._lock = threading.Lock()
        self._reader = reader
        self._reading = 0
        self._retired = False

    def maybe_absent(self, columns: Sequence[int]) -> set:
        """Which of ``columns`` some row may lack (worker thread; cached)."""
        with self._lock:
            unknown = [j for j in columns if j not in self._absent]
        if unknown:
            found = absent_columns(self.view, unknown)
            with self._lock:
                for j in unknown:
                    self._absent[j] = j in found
        with self._lock:
            return {j for j in columns if self._absent.get(j)}

    @property
    def reading(self) -> int:
        with self._lock:
            return self._reading

    @property
    def reader(self) -> Any:
        return self._reader

    def begin(self) -> bool:
        """A fetch starts reading; False when the view is retired."""
        with self._lock:
            if self._retired:
                return False
            self._reading += 1
            return True

    def end(self) -> None:
        with self._lock:
            self._reading -= 1
            reader = self._take()
        if reader is not None:
            reader.release()

    def retire(self) -> None:
        with self._lock:
            self._retired = True
            reader = self._take()
        if reader is not None:
            reader.release()

    def _take(self) -> Any:
        if self._retired and self._reading == 0 and self._reader is not None:
            reader, self._reader = self._reader, None
            return reader
        return None


class TableModel(QAbstractTableModel):
    """A table model over a :class:`~cendat.contracts.TableView` and a
    :class:`~cendat_gui.rowindex.RowIndex`.

    ``executor`` runs a fetch (a function of no arguments) off the window's
    thread: the app's shared runner, an object whose ``submit(fn)`` returns
    a :class:`concurrent.futures.Future` (see the module docstring); by
    default a :class:`PageFetcher` of the model's own. A plain callable
    ``executor(fn)`` (tests drive one by hand) is accepted too; it has no
    future, so it must run every call it is given. ``window_rows`` is the
    size of a window over a table Qt cannot show whole."""

    #: Which pages could not be read changed (on the window's thread; see
    #: :meth:`failed_rows` and :attr:`failure`).
    failedChanged = Signal()

    def __init__(self, parent: Optional[QObject] = None, *, executor: Any = None,
                 max_pages: int = MAX_PAGES, page_rows: int = PAGE_ROWS, window_rows: int = WINDOW_ROWS,
                 clock: Callable[[], float] = time.perf_counter) -> None:
        super().__init__(parent)
        self._clock = clock
        self._own_fetcher = executor is None
        self._executor = executor or PageFetcher()
        self._max_pages = max_pages
        self._page_rows = page_rows
        self._window_rows = window_rows
        self._row_limit: Callable[[], int] = lambda: MAX_PIXELS
        self._source = _Source(None, self._window(RowIndex.identity(0), 0), None)
        self._revision = 0
        self._cache: OrderedDict = OrderedDict()  # page -> {column: [cells]}
        self._wanted: dict = {}  # page -> columns, not yet sent
        self._sent: dict = {}  # page -> columns, in flight
        self._attempts: dict = {}  # page -> {column: failed reads}, below READ_ATTEMPTS
        self._failed: dict = {}  # page -> columns not asked for again until retry_failed()
        self._failed_span: Optional[tuple] = None  # the first and last page that failed, forgotten ones too
        self.failure: Optional[str] = None  # why the first of them could not be read, for the user
        #: Says why a page could not be read (asked once for the pages that
        #: failed together; the error is not kept).
        self.explain: Callable[[Exception], str] = lambda error: plain_reason(error) or "It could not be read."
        self._visible: Optional[set] = None
        self._dispatch_queued = False
        # Answers come back through a thread-safe queue and one wake-up per
        # batch; no Qt object is touched from the worker beyond the wake-up.
        self._arrivals: deque = deque()
        self._wakeup = Wakeup(self._drain_arrivals)
        self._futures: set = set()  # fetches submitted and not yet finished
        self.stale_answers = 0
        self.requests_sent = 0
        self.requests_dropped = 0
        #: (pages handled, seconds) of the newest wake-ups, for tests and measurements.
        self.drain_turns: deque = deque(maxlen=DRAIN_TURNS_KEPT)
        #: The newest failed reads, as :class:`FailureNote`.
        self.failures: deque = deque(maxlen=NOTES_KEPT)

    # -- what is shown --------------------------------------------------------

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def view(self) -> Any:
        return self._source.view

    @property
    def row_index(self) -> RowIndex:
        """The whole display index, whatever part of it Qt sees."""
        return self._source.window.full

    @property
    def window(self) -> RowWindow:
        """The rows Qt sees."""
        return self._source.window

    @property
    def total_rows(self) -> int:
        """The rows of the whole display index (after a filter)."""
        return self._source.window.total

    @property
    def windowed(self) -> bool:
        return not self._source.window.whole

    def _window(self, index: RowIndex, row: int) -> RowWindow:
        return RowWindow.around(index, row, self._row_limit(), self._window_rows)

    def set_row_limit(self, limit: Callable[[], int]) -> None:
        """``limit()`` is how many rows the view can show. Asked each time
        before rows are given to Qt, so it may change."""
        self._row_limit = limit
        self.check_limit()

    def check_limit(self, row: Optional[int] = None) -> bool:
        """Show again what the limit now allows, if that is other rows than
        are shown: around ``row`` of the whole index (None: the window's
        first). Whether anything changed."""
        source = self._source
        window = self._window(source.window.full, source.window.start if row is None else row)
        if (window.start, window.n_rows) == (source.window.start, source.window.n_rows):
            return False
        self._move(window)
        return True

    def show_row(self, row: int) -> int:
        """Bring row ``row`` of the whole index into the window, and return
        its row there. A row already in it changes nothing; otherwise the
        window moves, as a reset."""
        if not 0 <= row < self.total_rows:
            raise IndexError(row)
        if not self._source.window.holds(row):
            self._move(self._window(self._source.window.full, row))
        return row - self._source.window.start

    def _move(self, window: RowWindow) -> None:
        self.beginResetModel()
        self._source.window = window
        self._forget()
        self.endResetModel()

    def set_source(self, view: Any, index: Optional[RowIndex] = None, reader: Any = None) -> None:
        """Show ``view`` (None: nothing) through ``index`` (None: the view's
        order). ``reader`` (anything with ``release``) is released once the
        model no longer shows the view and no fetch reads it."""
        if index is None:
            index = RowIndex.identity(0 if view is None else view.n_rows)
        window = self._window(index, 0)  # before Qt is told of any row
        self.beginResetModel()
        old = self._source
        self._source = _Source(view, window, reader)
        self._forget()
        self.endResetModel()
        old.retire()

    def set_row_index(self, index: RowIndex) -> None:
        """Show the same view in another order or filter, from its first
        row."""
        if self._source.view is None:
            raise ValueError("the model shows no view")
        if index.source_rows != self._source.view.n_rows:
            raise ValueError("the row index was made for another view")
        self._move(self._window(index, 0))

    def set_visible_columns(self, columns: Optional[Iterable[int]]) -> None:
        """The columns on screen (None: every column). Fetches ask for these
        only, and cached pages drop the others."""
        self._visible = None if columns is None else set(columns)
        if self._visible is not None:
            for page in self._cache.values():
                for j in [j for j in page if j not in self._visible]:
                    del page[j]

    def close(self) -> None:
        """Stop fetching and let go of the source. Never waits: a fetch
        still reading keeps the result open until it returns."""
        self.set_source(None)  # a fetch still running keeps its reader until it returns
        self._wakeup.close()
        self._arrivals.clear()
        self._arrivals = deque()  # an answer still to come goes with its fetch, not into this model
        if self._own_fetcher:
            self._executor.close()

    def _forget(self) -> None:
        self._revision += 1
        self._cache.clear()
        self._wanted.clear()
        self._sent.clear()
        self._attempts.clear()
        self._clear_failed()
        # Fetches for what is no longer shown are not wanted: those not yet
        # started are cancelled (their drop arrives stale and is ignored).
        for future in list(self._futures):
            future.cancel()

    # -- Qt's model interface --------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return self._source.window.n_rows if self._source.view is not None else 0

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid() or self._source.view is None:
            return 0
        return len(self._source.view.columns)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            view = self._source.view
            if view is None or not 0 <= section < len(view.columns):
                return None
            return view.columns[section].name
        return str(self._source.window.start + section + 1)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, CellStateRole, RawValueRole):
            return None
        row, col = index.row(), index.column()
        if not (0 <= row < self.rowCount() and 0 <= col < self.columnCount()):
            return None
        page_no, offset = divmod(row, self._page_rows)
        page = self._cache.get(page_no)
        if page is None or col not in page:
            if col in self._failed.get(page_no, ()):
                return {Qt.ItemDataRole.DisplayRole: FAILED_TEXT, CellStateRole: "failed"}.get(role)
            self._want(page_no, col)
            if role == CellStateRole:
                return "loading"
            return PLACEHOLDER if role == Qt.ItemDataRole.DisplayRole else None
        self._cache.move_to_end(page_no)
        value = page[col][offset]
        if role == RawValueRole:
            return None if value is ABSENT else value
        if role == CellStateRole:
            return "absent" if value is ABSENT else "null" if value is None else "value"
        if value is None:
            return NULL_TEXT
        if value is ABSENT:
            return ABSENT_TEXT
        return value if isinstance(value, str) else str(value)

    # -- requests ---------------------------------------------------------------

    def _columns_for(self, col: int) -> set:
        if self._visible is None:
            return set(range(self.columnCount()))
        return self._visible | {col}

    def _want(self, page_no: int, col: int) -> None:
        have = self._cache.get(page_no, {})
        sent = self._sent.get(page_no, set())
        if col in sent:
            return
        wanted = self._wanted.get(page_no)
        if wanted is not None:
            wanted.add(col)
            return
        failed = self._failed.get(page_no, ())
        self._wanted[page_no] = {j for j in self._columns_for(col)
                                 if j not in have and j not in sent and j not in failed}
        if not self._dispatch_queued:
            self._dispatch_queued = True
            QTimer.singleShot(0, self._dispatch)

    def _dispatch(self) -> None:
        """Send every page wanted since the last dispatch: one request each."""
        self._dispatch_queued = False
        source = self._source
        wanted, self._wanted = self._wanted, {}
        for page_no, cols in wanted.items():
            if not cols:
                continue
            self._sent.setdefault(page_no, set()).update(cols)
            self._send(source, self._revision, page_no, sorted(cols))

    def _send(self, source: _Source, revision: int, page_no: int, cols: list) -> None:
        start = page_no * self._page_rows
        stop = min(start + self._page_rows, source.window.n_rows)
        view, window, maybe_absent = source.view, source.window, source.maybe_absent
        arrivals, wake = self._arrivals, self._wakeup.request
        self.requests_sent += 1

        def fetch() -> None:
            nonlocal source, view, window, maybe_absent
            answer: Any = None
            if source.begin():  # else the model moved on before this started
                try:
                    answer = fetch_page(view, window, start, stop, cols, maybe_absent=maybe_absent)
                except Exception as exc:  # noqa: BLE001 - delivered and noted
                    answer = exc
                finally:
                    source.end()
            arrivals.append((source, revision, page_no, cols, answer))
            # Only the arrival holds these now. A finished future and the
            # callbacks on it refer to each other, and an error to this
            # frame: names left here would keep the view and what was read
            # until a collection.
            source = view = window = maybe_absent = answer = None
            wake()

        submit = getattr(self._executor, "submit", None)
        if submit is None:
            self._executor(fetch)
            return
        try:
            future = submit(fetch)
        except Exception:  # noqa: BLE001 - a runner that refuses: the page is asked for again later
            self._dropped(source, revision, page_no, cols)
            return
        futures = self._futures
        futures.add(future)

        def done(f: Any) -> None:  # any thread; the window's own if already done
            futures.discard(f)
            if f.cancelled():  # it never ran: no reader was taken, nothing arrives
                arrivals.append((source, revision, page_no, cols, _DROPPED))
                wake()

        future.add_done_callback(done)

    def _dropped(self, source: _Source, revision: int, page_no: int, cols: list) -> None:
        """A fetch that will never run: its page's columns are no longer
        counted as sent (for the view it was made for), and nothing is
        announced."""
        self.requests_dropped += 1
        if revision != self._revision or source is not self._source:
            self.stale_answers += 1
            return
        sent = self._sent.get(page_no)
        if sent is not None:
            sent.difference_update(cols)
            if not sent:
                del self._sent[page_no]

    def _drain_arrivals(self) -> None:
        """Handle arrived pages for at most :data:`DRAIN_SECONDS` and
        :data:`DRAIN_PAGES` pages of the view shown; if any are left, ask
        for exactly one more wake-up (a request that arrives meanwhile is
        the same one: the wake-up coalesces them)."""
        clock = self._clock
        began = clock()
        handled = 0
        while handled < DRAIN_PAGES and clock() - began < DRAIN_SECONDS:
            try:
                message = self._arrivals.popleft()
            except IndexError:
                self.drain_turns.append((handled, clock() - began))
                return
            if self._arrived(message):
                handled += 1
        self.drain_turns.append((handled, clock() - began))
        if self._arrivals:
            self._wakeup.request()

    def _arrived(self, message: tuple) -> bool:
        """Handle one arrival; whether it was a page of the view shown."""
        source, revision, page_no, cols, answer = message
        if answer is _DROPPED:
            self._dropped(source, revision, page_no, cols)
            return False
        if revision != self._revision or source is not self._source:
            self.stale_answers += 1
            return False
        sent = self._sent.get(page_no)
        if sent is not None:
            sent.difference_update(cols)
            if not sent:
                del self._sent[page_no]
        if isinstance(answer, Exception):
            self._read_failed(page_no, cols, answer)
            return True
        attempts = self._attempts.get(page_no)
        if attempts is not None:
            for j in cols:
                attempts.pop(j, None)
            if not attempts:
                del self._attempts[page_no]
        page = self._cache.get(page_no)
        if page is None:
            page = self._cache[page_no] = {}
        self._cache.move_to_end(page_no)
        page.update(answer)
        while len(self._cache) > self._max_pages:
            self._cache.popitem(last=False)
        self._announce(page_no, cols, len(next(iter(answer.values()), ())))
        return True

    def _announce(self, page_no: int, cols: Iterable[int], rows: int) -> None:
        """The first ``rows`` rows of a page changed, in ``cols``."""
        first = page_no * self._page_rows
        last = first + rows - 1
        if last < first:
            return
        for a, b in _runs(cols):
            self.dataChanged.emit(self.index(first, a), self.index(last, b),
                                  [Qt.ItemDataRole.DisplayRole, CellStateRole, RawValueRole])

    # -- pages that could not be read --------------------------------------------

    def _page_length(self, page_no: int) -> int:
        return max(0, min(self._page_rows, self.rowCount() - page_no * self._page_rows))

    def _read_failed(self, page_no: int, cols: list, error: Exception) -> None:
        """A page's read failed. The cells are announced, so that a view
        showing them asks again; the last attempt's failure is final, so the
        view then finds nothing to ask for."""
        first = self._source.window.start + page_no * self._page_rows
        self.failures.append(FailureNote.of(error, first, first + self._page_length(page_no)))
        attempts = self._attempts.setdefault(page_no, {})
        final = set()
        for j in cols:
            attempts[j] = attempts.get(j, 0) + 1
            if attempts[j] >= READ_ATTEMPTS:
                del attempts[j]
                final.add(j)
        if not attempts:
            del self._attempts[page_no]
        elif len(self._attempts) > FAILED_PAGES:
            del self._attempts[next(iter(self._attempts))]
        if final:
            if self.failure is None:
                self.failure = self.explain(error)
            self._failed.setdefault(page_no, set()).update(final)
            low, high = self._failed_span or (page_no, page_no)
            self._failed_span = (min(low, page_no), max(high, page_no))
            if len(self._failed) > FAILED_PAGES:
                del self._failed[next(iter(self._failed))]
        self._announce(page_no, cols, self._page_length(page_no))
        if final:
            self.failedChanged.emit()

    def failed_rows(self) -> Optional[tuple]:
        """The rows of the whole index that could not be read: ``(first,
        stop, whether every row between is one)``; None for none."""
        if self._failed_span is None:
            return None
        low, high = self._failed_span
        start = self._source.window.start
        return (start + low * self._page_rows, start + high * self._page_rows + self._page_length(high),
                len(self._failed) == high - low + 1)

    def retry_failed(self) -> None:
        """Ask again for what could not be read, as it is next needed (at
        once for what is on screen)."""
        pages = {p: sorted(cols) for p, cols in self._failed.items()}
        self._attempts.clear()
        self._clear_failed()
        for page_no, cols in pages.items():
            self._announce(page_no, cols, self._page_length(page_no))

    def _clear_failed(self) -> None:
        self.failure = None
        self._failed.clear()
        if self._failed_span is not None:
            self._failed_span = None
            self.failedChanged.emit()

    # -- for tests and measurements ---------------------------------------------

    def cached_pages(self) -> dict:
        return {p: set(cols) for p, cols in self._cache.items()}

    def sent_columns(self, page_no: int) -> set:
        """The columns of a page asked for and not yet answered."""
        return set(self._sent.get(page_no, ()))

    # -- identifiers ----------------------------------------------------------

    def row_ids(self, rows: Iterable[int]) -> tuple:
        """``(set index, row in the set)`` of ``rows`` (as Qt numbers them: of
        the window), in order: how
        the table names its selection to the map. One read of the view
        (``TableView.row_ids_at``) for every row asked; call it off the
        window's thread for a large selection."""
        view = self._source.view
        if view is None:
            raise ValueError("the model shows no view")
        window = self._source.window
        positions = [window.source(r) for r in rows]
        return view.row_ids_at(positions)

    def pending(self) -> int:
        return sum(1 for c in self._sent.values() if c) + sum(1 for c in self._wanted.values() if c)


def _runs(columns: Iterable[int]) -> list:
    """Sorted columns as ``(first, last)`` runs of consecutive numbers."""
    out: list = []
    for j in sorted(columns):
        if out and j == out[-1][1] + 1:
            out[-1][1] = j
        else:
            out.append([j, j])
    return [tuple(r) for r in out]


# --------------------------------------------------------------------------
# The view's visible columns
# --------------------------------------------------------------------------


class Table(QTableView):
    """A table view that tells its :class:`TableModel` which columns are on
    screen, as it scrolls sideways and changes size, so pages are fetched
    for those columns only; and how many rows it can show, from the height
    of its rows, which are all of one height (:meth:`row_limit`)."""

    #: The row height the rows shown were chosen for; and whether a check is
    #: on its way. (On the class: Qt may lay the table out while it is made.)
    _checked_height = 0
    _check_queued = False

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._reported: Any = None
        self.horizontalHeader().sectionResized.connect(lambda *_: self._later())

    # -- how many rows ------------------------------------------------------------

    def row_limit(self) -> int:
        """How many rows Qt can count at the table's row height."""
        return safe_rows(self.verticalHeader().defaultSectionSize())

    def set_row_height(self, height: int) -> None:
        """Change the height of every row. When fewer rows fit in Qt's count
        at the new height, the model shows fewer before the rows grow."""
        header, model = self.verticalHeader(), self.model()
        top = self.top_row()
        height = max(header.minimumSectionSize(), min(height, header.maximumSectionSize()))
        if isinstance(model, TableModel) and model.rowCount() > safe_rows(height):
            model.set_row_limit(lambda: safe_rows(height))
        header.setDefaultSectionSize(height)
        if isinstance(model, TableModel):
            model.set_row_limit(self.row_limit)
            self._checked_height = height
        self.scheduleDelayedItemsLayout()
        if top is not None:
            self.bring(top, QTableView.ScrollHint.PositionAtTop)

    def top_row(self) -> Optional[int]:
        """The row at the top of the table, in the whole index."""
        model = self.model()
        if not isinstance(model, TableModel) or not model.rowCount():
            return None
        return model.window.start + max(0, self.rowAt(0))

    def bring(self, row: int, hint: Any) -> QModelIndex:
        """Scroll to row ``row`` of the whole index, moving the model's
        window when it is outside it; its index in the model."""
        model = self.model()
        index = model.index(model.show_row(row), max(0, self.columnAt(0)))
        # After a reset Qt lays the table out later; until then the scroll
        # bar has the earlier rows' range and would stop short.
        self.executeDelayedItemsLayout()
        self.scrollTo(index, hint)
        return index

    def _check_height(self) -> None:
        """The row height may have changed (another style, a new default):
        check the rows shown against it, once Qt has finished with the
        event."""
        if not self._check_queued:
            self._check_queued = True
            QTimer.singleShot(0, self, self._height_checked)

    def _height_checked(self) -> None:
        self._check_queued = False
        self._checked_height = self.verticalHeader().defaultSectionSize()
        model = self.model()
        if isinstance(model, TableModel):
            top = self.top_row()
            if model.check_limit(top) and top is not None:
                self.bring(top, QTableView.ScrollHint.PositionAtTop)

    def changeEvent(self, event: Any) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.Type.StyleChange, QEvent.Type.FontChange):
            self._check_height()

    def paintEvent(self, event: Any) -> None:  # noqa: N802
        super().paintEvent(event)
        # Qt says nothing of a new default height, so it is looked for here:
        # a comparison of two numbers.
        if self.verticalHeader().defaultSectionSize() != self._checked_height:
            self._check_height()

    def setModel(self, model: Any) -> None:  # noqa: N802
        if isinstance(model, TableModel):
            model.set_row_limit(self.row_limit)  # before Qt counts its rows
        super().setModel(model)
        if model is not None:
            model.modelReset.connect(self._later)
            model.columnsInserted.connect(self._later)
        self._later()

    def visible_columns(self) -> tuple:
        """The model columns on screen, left to right."""
        model = self.model()
        if model is None or model.columnCount() == 0:
            return ()
        header = self.horizontalHeader()
        width = self.viewport().width()
        first = header.visualIndexAt(0)
        last = header.visualIndexAt(max(0, width - 1))
        if first < 0:
            return ()
        if last < 0:
            last = header.count() - 1
        return tuple(header.logicalIndex(v) for v in range(first, last + 1))

    def report_columns(self) -> None:
        if not isinstance(self.model(), TableModel):
            return
        columns = self.visible_columns()
        if columns != self._reported:
            self._reported = columns
            self.model().set_visible_columns(columns if columns else None)
            self.viewport().update()

    def _later(self) -> None:
        self._reported = None
        # The view is the timer's context: a view deleted before the next
        # turn (its tab closed) is not called.
        QTimer.singleShot(0, self, self.report_columns)

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802
        super().scrollContentsBy(dx, dy)
        if dx:
            self.report_columns()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.report_columns()
