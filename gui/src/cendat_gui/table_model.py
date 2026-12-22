"""The table: a Qt model over a result's table view and a row index.

:meth:`TableModel.data` never calls the engine. On a miss it returns a
placeholder, queues one request for the page (``PAGE_ROWS`` display rows)
and returns; the request is fetched on a worker thread
(:func:`fetch_page`), delivered back on the window's thread, and only the
cells that arrived are announced (``dataChanged`` over the page's rows and
the columns fetched). The cache is bounded: at most ``max_pages`` pages,
each holding only the columns that were visible when it was fetched.

A page of a sorted or filtered view names scattered rows of the view.
:func:`fetch_page` groups them into as few engine page calls as it can
(runs of consecutive rows, and rows close enough that reading the gap costs
less than another call) and puts the rows back in display order.

Every request carries the model's revision; a change of source, of row
index or a reset raises it, and an answer from another revision is dropped.
"""

from __future__ import annotations

import threading
from collections import OrderedDict, deque
from typing import Any, Callable, Iterable, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt, QTimer
from PySide6.QtWidgets import QTableView, QWidget

from .rowindex import ABSENT, RowFilter, RowIndex, SortKey, build_index
from .wakeup import Wakeup

PAGE_ROWS = 128
MAX_PAGES = 64
#: Rows between two wanted rows that are read rather than making another
#: engine call (the cost of one call is about that of reading this many
#: extra rows).
GAP_ROWS = 8
PLACEHOLDER = "…"
NULL_TEXT = ""
ABSENT_TEXT = "—"
#: A role answering "loading", "value", "null" or "absent" for a cell.
CellStateRole = Qt.ItemDataRole.UserRole + 1
#: A role answering the cell's raw value (None when not loaded).
RawValueRole = Qt.ItemDataRole.UserRole + 2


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
               gap: int = GAP_ROWS, maybe_absent: Optional[set] = None) -> dict:
    """Display rows ``start`` to ``stop`` of ``columns``: ``{column: [cell,
    ...]}`` in display order, an absent cell as :data:`ABSENT`. Reads the
    view in as few page calls as the row index allows."""
    columns = list(columns)
    if maybe_absent is None:
        maybe_absent = absent_columns(view, columns)
    sources = index.sources(start, stop)
    if not len(sources) or not columns:
        return {j: [] for j in columns}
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
    screen now matter more than those scrolled past). ``close`` never
    waits for a call in progress."""

    def __init__(self, name: str = "cendat-pages") -> None:
        self._cond = threading.Condition()
        self._stack: deque = deque()
        self._closed = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name=name)
        self._thread.start()

    def __call__(self, fn: Callable[[], None]) -> None:
        with self._cond:
            if self._closed:
                return
            self._stack.append(fn)
            self._cond.notify()

    def _loop(self) -> None:
        while True:
            with self._cond:
                while not self._stack and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                fn = self._stack.pop()
            try:
                fn()
            except Exception:  # noqa: BLE001 - the call reports its own failure
                pass

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._stack.clear()
            self._cond.notify_all()


# --------------------------------------------------------------------------
# The model (window's thread)
# --------------------------------------------------------------------------


class _Source:
    """What the model shows: a view, its row index, and the reader that
    keeps the result open.

    A fetch that is running counts as a reader of its own: the model's
    reader is released only once the model no longer shows the view
    (:meth:`retire`) **and** no fetch is reading it, whichever comes last
    and on whichever thread. A fetch that has not started when the view is
    retired does not start (:meth:`begin` refuses it), so a result is never
    closed under a read and nobody waits."""

    def __init__(self, view: Any, index: RowIndex, reader: Any) -> None:
        self.view = view
        self.index = index
        self.maybe_absent = absent_columns(view, range(len(view.columns))) if view is not None else set()
        self._lock = threading.Lock()
        self._reader = reader
        self._reading = 0
        self._retired = False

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

    ``executor`` runs a fetch (a function of no arguments) somewhere off the
    window's thread; by default a :class:`PageFetcher` of the model's own.
    Tests give one they drive by hand."""

    def __init__(self, parent: Optional[QObject] = None, *, executor: Optional[Callable[[Callable], None]] = None,
                 max_pages: int = MAX_PAGES, page_rows: int = PAGE_ROWS) -> None:
        super().__init__(parent)
        self._own_fetcher = executor is None
        self._executor = executor or PageFetcher()
        self._max_pages = max_pages
        self._page_rows = page_rows
        self._source = _Source(None, RowIndex.identity(0), None)
        self._revision = 0
        self._cache: OrderedDict = OrderedDict()  # page -> {column: [cells]}
        self._wanted: dict = {}  # page -> columns, not yet sent
        self._sent: dict = {}  # page -> columns, in flight
        self._visible: Optional[set] = None
        self._dispatch_queued = False
        # Answers come back through a thread-safe queue and one wake-up per
        # batch; no Qt object is touched from the worker beyond the wake-up.
        self._arrivals: deque = deque()
        self._wakeup = Wakeup(self._drain_arrivals)
        self.stale_answers = 0
        self.requests_sent = 0
        self.failures: list = []

    # -- what is shown --------------------------------------------------------

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def view(self) -> Any:
        return self._source.view

    @property
    def row_index(self) -> RowIndex:
        return self._source.index

    def set_source(self, view: Any, index: Optional[RowIndex] = None, reader: Any = None) -> None:
        """Show ``view`` (None: nothing) through ``index`` (None: the view's
        order). ``reader`` (anything with ``release``) is released once the
        model no longer shows the view and no fetch reads it."""
        if index is None:
            index = RowIndex.identity(0 if view is None else view.n_rows)
        self.beginResetModel()
        old = self._source
        self._source = _Source(view, index, reader)
        self._forget()
        self.endResetModel()
        old.retire()

    def set_row_index(self, index: RowIndex) -> None:
        """Show the same view in another order or filter."""
        if self._source.view is None:
            raise ValueError("the model shows no view")
        if index.source_rows != self._source.view.n_rows:
            raise ValueError("the row index was made for another view")
        self.beginResetModel()
        self._source.index = index
        self._forget()
        self.endResetModel()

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
        if self._own_fetcher:
            self._executor.close()

    def _forget(self) -> None:
        self._revision += 1
        self._cache.clear()
        self._wanted.clear()
        self._sent.clear()

    # -- Qt's model interface --------------------------------------------------

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._source.index) if self._source.view is not None else 0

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
        return str(section + 1)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, CellStateRole, RawValueRole):
            return None
        row, col = index.row(), index.column()
        if not (0 <= row < self.rowCount() and 0 <= col < self.columnCount()):
            return None
        page_no, offset = divmod(row, self._page_rows)
        page = self._cache.get(page_no)
        if page is None or col not in page:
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
        self._wanted[page_no] = {j for j in self._columns_for(col) if j not in have and j not in sent}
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
        stop = min(start + self._page_rows, len(source.index))
        view, index, maybe_absent = source.view, source.index, source.maybe_absent & set(cols)
        arrivals, wake = self._arrivals, self._wakeup.request
        self.requests_sent += 1

        def fetch() -> None:
            if not source.begin():  # the model moved on before this started
                arrivals.append((source, revision, page_no, cols, None))
                wake()
                return
            try:
                answer: Any = fetch_page(view, index, start, stop, cols, maybe_absent=maybe_absent)
            except Exception as exc:  # noqa: BLE001 - delivered and recorded
                answer = exc
            finally:
                source.end()
            arrivals.append((source, revision, page_no, cols, answer))
            wake()

        self._executor(fetch)

    def _drain_arrivals(self) -> None:
        while True:
            try:
                message = self._arrivals.popleft()
            except IndexError:
                return
            self._arrived(message)

    def _arrived(self, message: tuple) -> None:
        source, revision, page_no, cols, answer = message
        if revision != self._revision or source is not self._source:
            self.stale_answers += 1
            return
        sent = self._sent.get(page_no)
        if sent is not None:
            sent.difference_update(cols)
            if not sent:
                del self._sent[page_no]
        if isinstance(answer, Exception):
            self.failures.append(answer)
            return
        page = self._cache.get(page_no)
        if page is None:
            page = self._cache[page_no] = {}
        self._cache.move_to_end(page_no)
        page.update(answer)
        while len(self._cache) > self._max_pages:
            self._cache.popitem(last=False)
        first = page_no * self._page_rows
        last = first + len(next(iter(answer.values()), ())) - 1
        if last < first:
            return
        for a, b in _runs(cols):
            self.dataChanged.emit(self.index(first, a), self.index(last, b),
                                  [Qt.ItemDataRole.DisplayRole, CellStateRole, RawValueRole])

    # -- for tests and measurements ---------------------------------------------

    def cached_pages(self) -> dict:
        return {p: set(cols) for p, cols in self._cache.items()}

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
# Wiring: a tab's controller to its model, and the view's visible columns
# --------------------------------------------------------------------------


class TableBinding:
    """Shows a tab's current result in a :class:`TableModel` and orders it.

    * :meth:`show` takes a reader from the controller for the model (the
      model releases it when it moves on, or once its last fetch returns);
    * :meth:`order` builds a row index as one of the controller's jobs (the
      job holds its own reader and is cancellable);
    * :meth:`on_update` is called with each :class:`~cendat_gui.controller.Update`
      the controller's drain returns: the answer of the latest ordering job
      is applied to the model, unless the model now shows another view (a
      new result, or the same result shown again); the answer of an older
      ordering, and a cancelled or failed one, is dropped."""

    def __init__(self, controller: Any, model: TableModel) -> None:
        self.controller = controller
        self.model = model
        self._job: Any = None
        self._job_view: Any = None
        self.dropped = 0
        self.failures: list = []

    def show(self) -> None:
        """Show the controller's current result in the model."""
        self.cancel_order()
        reader = self.controller.acquire()
        try:
            view = reader.result.view()
        except BaseException:
            reader.release()
            raise
        self.model.set_source(view, reader=reader)

    def hide(self) -> None:
        self.cancel_order()
        self.model.set_source(None)

    def order(self, sort: Sequence[SortKey] = (), filters: Sequence[RowFilter] = ()) -> Any:
        """Sort and filter the shown table on a worker. Returns the job; a
        later call supersedes it (and cancels it)."""
        view = self.model.view
        if view is None:
            raise ValueError("the model shows no table")
        self.cancel_order()
        sort, filters = tuple(sort), tuple(filters)

        def work(result: Any, token: Any) -> RowIndex:
            return build_index(view, sort=sort, filters=filters, cancel=token)

        self._job = self.controller.submit("index", work)
        self._job_view = view
        return self._job

    def cancel_order(self) -> None:
        job, self._job = self._job, None
        if job is not None:
            job.cancel()

    def on_update(self, update: Any) -> bool:
        """Apply an ordering that arrived in ``update``; whether one was."""
        applied = False
        for job in update.jobs:
            if job.name != "index":
                continue
            if job is not self._job:
                self.dropped += 1
                continue
            self._job = None
            if job.error is not None:
                if not job.cancelled:
                    self.failures.append(job.error)
                self.dropped += 1
                continue
            if self.model.view is not self._job_view:
                self.dropped += 1
                continue
            self.model.set_row_index(job.value)
            applied = True
        return applied


class Table(QTableView):
    """A table view that tells its :class:`TableModel` which columns are on
    screen, as it scrolls sideways and changes size, so pages are fetched
    for those columns only."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._reported: Any = None
        self.horizontalHeader().sectionResized.connect(lambda *_: self._later())

    def setModel(self, model: Any) -> None:  # noqa: N802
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
        QTimer.singleShot(0, self.report_columns)

    def scrollContentsBy(self, dx: int, dy: int) -> None:  # noqa: N802
        super().scrollContentsBy(dx, dy)
        if dx:
            self.report_columns()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.report_columns()
