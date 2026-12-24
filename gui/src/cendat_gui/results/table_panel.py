"""The Table panel: the tab's current result in a table. Qt.

* The table is a :class:`~cendat_gui.table_model.Table` over a
  :class:`LabelledModel` (the table model, with headers that show each
  column's label above its identifier, or the identifier alone as the
  settings say, and a busy mark while it is being sorted). A change of
  that setting is applied to an open table at once, through the model's
  headers: the table and its rows are not made again. Pages are fetched on the job runner's page lane, so slow work
  elsewhere never holds up the rows on screen.
* **Showing a result** takes a reader from the tab's controller (on the
  window's thread: a count under a lock) and builds the result's view as a
  job; the table shows it when the job hands it over. The reader stays held
  until then, and is released in every other case: the job's completion is
  stale, its owner (this panel) has gone, or the runner closed.
* **Sorting**: a click on a header sorts by that column (again: the other
  way) as one of the controller's jobs (it holds its own reader), with a
  busy mark on the header and a Cancel button while it runs. A later sort
  cancels the earlier one.
* **Stale completions are rejected by identity**: a completion carries the
  tab's instance, the result it was made for and an operation number, and
  is dropped unless all three are current.
* When the result has something missing, a notice above the table says what,
  always.
* **A table with more rows than Qt can count is shown in parts** (see
  :mod:`cendat_gui.rowwindow`): a bar above it says which rows are shown and
  of how many, with Previous, Next and a field that goes to a row by number.
  The count, a sort and an export are of every row all the same. Moving to
  other rows clears the selection: Qt's selection is of the rows it was
  shown, and those are no longer there. Below that size there is no bar.
* **What fails is said**: a sort that was asked for and does not happen
  (refused before it starts, failed, or overtaken by a newer result) says why
  and leaves the rows in the order they were in; only a sort the user cancels
  or replaces with another says nothing. Rows that could not be read say so
  in their cells and in a notice with Try again. No error is kept, only the
  newest few as notes (see :class:`~cendat_gui.table_model.FailureNote`).
"""

from __future__ import annotations

import functools
import textwrap
from collections import deque
from typing import Any, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QLineEdit, QStackedWidget, QWidget

from ..applog import log_unexpected
from ..controller import ControllerError
from ..rowindex import IndexTooLarge, SortKey, build_index, check_capacity
from ..rowwindow import describe_window, parse_row
from ..shell.widgets import Notice, box, button, label, plain_tip
from ..table_model import FAILED_TEXT, NOTES_KEPT, FailureNote, Table, TableModel, plain_reason
from ..jobs import Outcome, Owner
from ..theme.tokens import METRICS
from . import Panel

BUSY_MARK = "⋯ "
ASCENDING_MARK = " ▲"
DESCENDING_MARK = " ▼"


#: A header's label is wrapped to lines of about this many characters, at
#: most this many lines (the whole label is in the tooltip).
LABEL_WIDTH = 28
LABEL_LINES = 2
#: How many columns one pass fits to their headers (see
#: :meth:`TablePanel._fit_visible`).
FIT_PER_PASS = 12


@functools.lru_cache(maxsize=4096)
def header_label(text: str) -> str:
    """A label wrapped for a header (kept: a header is asked for its text
    often, by every repaint and size hint)."""
    lines = textwrap.wrap(text, LABEL_WIDTH) or [text]
    if len(lines) > LABEL_LINES:
        lines = lines[:LABEL_LINES]
        lines[-1] = lines[-1].rstrip(" ,;:") + "…"
    return "\n".join(lines)


class LabelledModel(TableModel):
    """The table model with headers of label and identifier."""

    busy_section = -1
    sorted_by: Optional[tuple] = None  # (column, descending)
    #: ``labels`` (label above identifier) or ``identifiers`` (identifier only).
    headers = "labels"

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
        view = self.view
        if orientation != Qt.Orientation.Horizontal or view is None or not 0 <= section < len(view.columns):
            return super().headerData(section, orientation, role)
        column = view.columns[section]
        if role == Qt.ItemDataRole.DisplayRole:
            labelled = column.label and self.headers != "identifiers"
            text = f"{header_label(column.label)}\n{column.name}" if labelled else column.name
            if section == self.busy_section:
                text = BUSY_MARK + text
            elif self.sorted_by is not None and self.sorted_by[0] == section:
                text += DESCENDING_MARK if self.sorted_by[1] else ASCENDING_MARK
            return text
        if role == Qt.ItemDataRole.ToolTipRole:
            parts = [column.name]
            if column.label:
                parts.append(column.label)
            if column.concept:
                parts.append(column.concept)
            return plain_tip("\n".join(parts))
        return None

    def set_headers(self, mode: str) -> bool:
        """Show ``labels`` or ``identifiers`` in the headers; whether it
        changed."""
        if mode == self.headers:
            return False
        self.headers = mode
        self.announce_header()
        return True

    def announce_header(self, section: Optional[int] = None) -> None:
        count = self.columnCount()
        if count:
            first = 0 if section is None else section
            last = count - 1 if section is None else section
            self.headerDataChanged.emit(Qt.Orientation.Horizontal, first, last)


class TablePanel(Panel):
    key = "table"
    title = "Table"

    def __init__(self, ctx: Any, tab: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(ctx, tab, parent)
        self.owner = Owner(f"table of tab {tab.id}")
        self.model = LabelledModel(self, executor=ctx.jobs.page_executor())
        self.model.headers = ctx.settings.headers
        self.model.explain = lambda error: self._why(error, "reading rows of a table")
        self._stop_listening = ctx.listen_settings(self._settings_changed)
        self._shown: Any = None  # the Held object whose rows the table shows (or is about to)
        self._op = 0  # operation number: a completion of any other is stale
        self._sort: Optional[tuple] = None  # (job, op, view, held, column, descending)
        self.view_job: Any = None
        self._waiting_jobs: list = []
        self.dropped = 0
        #: The newest sorts that did not happen, as notes.
        self.sort_failures: deque = deque(maxlen=NOTES_KEPT)
        self._sort_lost = False  # a sort asked for was overtaken by a newer result: said when that is shown
        self._fitted: set = set()  # columns fitted to their headers since the headers last changed
        self._fit_queued = False
        #: Passes of fitting that finished (tests).
        self.fit_passes = 0

        col = box("v", spacing=None, parent=self)
        self.notice = Notice("incompleteNotice")
        col.addWidget(self.notice)
        bar = QWidget()
        bar.setObjectName("tableBar")
        row = box("h", spacing="gap", parent=bar)
        row.setContentsMargins(*(self._pad(),) * 4)
        self.count = label("", name="rowCount", small=True, muted=True)
        self.cancel_sort_button = button("Cancel sort", name="cancelSort", role="plain")
        self.cancel_sort_button.clicked.connect(self.cancel_sort)
        self.cancel_sort_button.hide()
        row.addWidget(self.count, 1)
        row.addWidget(self.cancel_sort_button)
        col.addWidget(bar)
        self.window_bar = self._make_window_bar()
        col.addWidget(self.window_bar)
        self.sort_notice = Notice("sortNotice")
        self.dismiss_sort_button = self.sort_notice.add_button(button("Dismiss", name="dismissSortNotice"))
        self.dismiss_sort_button.setAccessibleName("Dismiss the message about the sort")
        self.dismiss_sort_button.clicked.connect(lambda: self.sort_notice.say(None))
        col.addWidget(self.sort_notice)
        self.read_notice = Notice("readNotice")
        self.retry_read_button = self.read_notice.add_button(button("Try again", name="retryRead"))
        self.retry_read_button.setAccessibleName("Try again to read the rows that could not be read")
        self.retry_read_button.clicked.connect(self.model.retry_failed)
        col.addWidget(self.read_notice)
        self.stack = QStackedWidget()
        self.empty = label("", name="tableEmpty", muted=True, wrap=True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table = Table()
        self.table.setObjectName("resultTable")
        self.table.setModel(self.model)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSortingEnabled(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setDefaultSectionSize(METRICS["row_height"])
        header = self.table.horizontalHeader()
        header.setSectionsClickable(True)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setDefaultSectionSize(METRICS["column_width"])
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        header.sectionClicked.connect(self.sort)
        # Columns that come into view (by scrolling, or as the table grows)
        # are fitted then.
        bar = self.table.horizontalScrollBar()
        bar.valueChanged.connect(lambda _value: self._fit_visible())
        bar.rangeChanged.connect(lambda _low, _high: self._fit_visible())
        self.table.verticalHeader().setVisible(False)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.table)
        col.addWidget(self.stack, 1)
        self.model.modelReset.connect(self._say_window)
        self.model.failedChanged.connect(self._say_reads)
        self.refresh()

    def _make_window_bar(self) -> QWidget:
        """The controls of a table shown in parts; hidden for any other."""
        bar = QWidget()
        bar.setObjectName("windowBar")
        rows = box("v", spacing=None, parent=bar)
        rows.setContentsMargins(METRICS["gap"], 0, METRICS["gap"], METRICS["gap"])
        row = box("h", spacing="gap")
        self.window_line = label("", name="windowRows", wrap=True)
        self.previous_button = button("Previous", name="previousRows", tip="The rows before these (Alt+Page Up)")
        self.previous_button.setAccessibleName("Previous rows")
        self.previous_button.setShortcut(QKeySequence("Alt+PgUp"))
        self.previous_button.clicked.connect(self.previous_rows)
        self.next_button = button("Next", name="nextRows", tip="The rows after these (Alt+Page Down)")
        self.next_button.setAccessibleName("Next rows")
        self.next_button.setShortcut(QKeySequence("Alt+PgDown"))
        self.next_button.clicked.connect(self.next_rows)
        self.row_field = QLineEdit()
        self.row_field.setObjectName("goToRow")
        self.row_field.setAccessibleName("Go to row")
        self.row_field.setPlaceholderText("Go to row")
        self.row_field.setToolTip(plain_tip("The number of the row to show (Ctrl+G)"))
        self.row_field.setFixedWidth(METRICS["row_field"])
        self.row_field.returnPressed.connect(self.go_to_typed_row)
        self.row_field.textEdited.connect(lambda _text: self._say_row(None))
        self.go_button = button("Go", name="goToRowButton")
        self.go_button.setAccessibleName("Go to the row typed")
        self.go_button.clicked.connect(self.go_to_typed_row)
        row.addWidget(self.window_line, 1)
        for widget in (self.previous_button, self.next_button, self.row_field, self.go_button):
            row.addWidget(widget)
        rows.addLayout(row)
        self.row_message = label("", name="goToRowMessage", wrap=True, need="urgent")
        self.row_message.hide()
        rows.addWidget(self.row_message)
        self._to_field = QShortcut(QKeySequence("Ctrl+G"), bar)
        self._to_field.activated.connect(self._focus_row_field)
        bar.hide()
        return bar

    @staticmethod
    def _pad() -> int:
        from ..theme.tokens import METRICS

        return METRICS["gap"]

    # -- what is shown ------------------------------------------------------------

    def _held_now(self) -> Any:
        held = self.tab.controller.held
        return held if held is not None and not held.released else None

    def _identity(self, held: Any, op: int) -> tuple:
        return (self.tab.controller.instance, held, op)

    def _current(self, key: tuple) -> bool:
        instance, held, op = key
        return (not self.tab.closed and instance == self.tab.controller.instance and held is self._held_now()
                and op == self._op)

    def note(self, update: Any = None) -> None:
        super().note(update)
        if update is not None:  # a sort that ended while hidden is applied when shown
            for job in update.jobs:
                if job.name != "index":
                    continue
                if self._sort is not None and job is self._sort[0]:
                    self._waiting_jobs = [job]
                else:
                    self._sorted(job)  # an earlier sort's: only counted

    def refresh(self, update: Any = None) -> None:
        jobs, self._waiting_jobs = self._waiting_jobs, []
        if update is not None:
            jobs.extend(update.jobs)
        for job in jobs:
            if job.name == "index":
                self._sorted(job)
        held = self._held_now()
        if held is not self._shown:
            if held is None:
                self._hide()
            else:
                self._show(held)
        self._say()

    def _say(self) -> None:
        tab = self.tab
        facts = tab.facts
        if self._shown is not None and facts is not None and not facts.complete:
            lines = "\n".join(facts.missing)
            what = {"cancelled": "Cancelled", "interrupted": "Interrupted"}.get(tab.badge, "Incomplete")
            self.notice.say(f"{what}: {facts.rows:,} rows arrived, and something is missing.\n{lines}", "warn")
        else:
            self.notice.say(None)
        if self.model.view is not None:
            total, source = self.model.total_rows, self.model.row_index.source_rows
            rows = f"{total:,}" if total == source else f"{total:,} of {source:,}"
            self.count.setText(f"{rows} rows · {self.model.columnCount():,} columns"
                               + (" · from an earlier version of the query" if tab.stale else ""))
            self.stack.setCurrentWidget(self.table)
        else:
            self.count.setText("")
            if tab.loading or (self._shown is not None):
                text = "Loading the table…"
            elif tab.running:
                text = "The table appears when the run ends."
            elif tab.query is None:
                text = "This tab has no query yet."
            else:
                text = "Run the query to see its table."
            self.empty.setText(text)
            self.stack.setCurrentWidget(self.empty)

    # -- a table shown in parts -----------------------------------------------------

    def _say_window(self) -> None:
        """Which rows are shown, after every change of them."""
        window = self.model.window
        line = describe_window(window) if self.model.view is not None else None
        self._say_row(None)
        if line is None:
            self.window_bar.hide()
            return
        self.window_line.setText(line)
        self.previous_button.setEnabled(window.start > 0)
        self.next_button.setEnabled(window.stop < window.total)
        self.window_bar.show()

    def _say_row(self, text: Optional[str]) -> None:
        """What is wrong with the row number typed (None: nothing)."""
        self.row_message.setText(text or "")
        self.row_message.setVisible(bool(text))
        self.row_field.setAccessibleDescription(text or "")

    def _focus_row_field(self) -> None:
        self.row_field.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.row_field.selectAll()

    def previous_rows(self) -> None:
        window = self.model.window
        if window.start > 0:
            self.model.show_row(window.start - 1)
            self.table.scrollToTop()

    def next_rows(self) -> None:
        window = self.model.window
        if window.stop < window.total:
            self.model.show_row(window.stop)
            self.table.scrollToTop()

    def go_to_typed_row(self) -> None:
        """Show the row whose number was typed, selected, with the keyboard
        in the table; or say what is wrong with the number."""
        row, problem = parse_row(self.row_field.text(), self.model.total_rows)
        if row is None:
            self._say_row(problem)
            self._focus_row_field()
            return
        hint = QAbstractItemView.ScrollHint.PositionAtCenter
        self.table.setCurrentIndex(self.table.bring(row, hint))  # which may scroll by itself, to an edge
        self.table.bring(row, hint)
        self.row_field.clear()
        self._say_row(None)
        self.table.setFocus(Qt.FocusReason.OtherFocusReason)

    # -- what failed -----------------------------------------------------------------

    def _why(self, error: BaseException, where: str) -> str:
        """An error in the user's words; one the app does not expect is
        logged."""
        return plain_reason(error) or log_unexpected(error, self.ctx.log, where)

    def _sort_failed(self, error: BaseException, rows: int) -> None:
        self.sort_failures.append(FailureNote.of(error, 0, rows))
        self._say_not_sorted(self._why(error, "a sort"))

    def _sort_refused(self, reason: str) -> None:
        """A sort that could not start, for a reason that is no error."""
        view = self.model.view
        self.sort_failures.append(FailureNote("refused", reason, 0, 0 if view is None else view.n_rows))
        if view is None:
            self.sort_notice.say(reason, "warn")
        else:
            self._say_not_sorted(reason)

    def _say_not_sorted(self, reason: str) -> None:
        self.sort_notice.say(f"The table was not sorted: its rows stay in the order they were in.\n{reason}", "warn")

    def _say_sort_lost(self) -> None:
        """A newer table is shown: say so if it overtook a sort."""
        lost, self._sort_lost = self._sort_lost, False
        self.sort_notice.say("The table was not sorted: a newer result took its place. Choose the column again to "
                             "sort it." if lost else None, "warn")

    def _say_reads(self) -> None:
        """Rows could not be read, or all that could not are asked for again."""
        failed = self.model.failed_rows()
        if failed is None:
            self.read_notice.say(None)
            return
        first, stop, solid = failed
        rows = f"Rows {first + 1:,} to {stop:,}" if solid else f"Some of rows {first + 1:,} to {stop:,}"
        self.read_notice.say(f"{rows} could not be read; their cells say \"{FAILED_TEXT}\".\n{self.model.failure}",
                             "bad")

    def _show(self, held: Any) -> None:
        self._op += 1
        self._sort_lost = self._sort_lost or self._sort is not None
        self._drop_sort()
        try:
            reader = self.tab.controller.acquire()
        except ControllerError:
            self._shown = None
            return
        self._shown = held
        key = self._identity(held, self._op)

        def work(_token: Any) -> Any:
            return reader.result.view()

        def done(outcome: Outcome) -> None:
            self.view_job = None
            if outcome.ok and self._current(key):
                self.model.sorted_by = None
                self.model.busy_section = -1
                self._say_sort_lost()
                self.model.set_source(outcome.value, reader=reader)
                self._fit_columns()
                self._say()
                return
            reader.release()
            if not outcome.ok and self._current(key):
                self._shown = None
            self.dropped += 1

        self.view_job = self.ctx.jobs.submit("table view", work, done, owner=self.owner, cleanup=reader.release)

    def _fit_columns(self) -> None:
        """The headers changed (a new view, or the header setting): every
        column is to be fitted again, those in view now."""
        self._fitted = set()
        self._fit_visible()

    def _fit_visible(self) -> None:
        """Each column in view not fitted yet is made as wide as its header
        asks, within the theme's bounds (the header only: reading the cells
        would mean loading rows). Columns that scroll into view later are
        fitted then. At most :data:`FIT_PER_PASS` columns a pass, so the
        work is bounded however wide the result; what is left in view is
        fitted on the next pass of the event loop."""
        count = self.model.columnCount()
        if not count or self._fit_queued:
            return
        header = self.table.horizontalHeader()
        width = header.viewport().width()
        low, high = METRICS["column_width"] // 2, METRICS["column_max"]
        section = max(0, header.logicalIndexAt(0))
        done = 0
        while section < count and header.sectionViewportPosition(section) <= width:
            if section not in self._fitted:
                if done >= FIT_PER_PASS:
                    self._fit_queued = True
                    QTimer.singleShot(0, self, self._fit_again)  # not after the panel has gone
                    return
                header.resizeSection(section, max(low, min(header.sectionSizeHint(section), high)))
                self._fitted.add(section)
                done += 1
            section += 1
        self.fit_passes += 1

    def _fit_again(self) -> None:
        self._fit_queued = False
        if not self.tab.closed and self.model.view is not None:
            self._fit_visible()

    def _hide(self) -> None:
        self._op += 1
        self._sort_lost = self._sort_lost or self._sort is not None
        self._drop_sort()
        self._shown = None
        self.sort_notice.say(None)
        self.model.set_source(None)

    def _settings_changed(self, _before: Any, after: Any) -> None:
        if self.model.set_headers(after.headers) and self.model.view is not None:
            self._fit_columns()

    # -- sorting ------------------------------------------------------------------

    def sort(self, column: int) -> Any:
        """Sort by ``column`` (again: the other way). Returns the job, or None
        when it could not start; the reason is then shown."""
        view = self.model.view
        held = self._held_now()
        if view is None:
            self._sort_refused("There is no table to sort yet.")
            return None
        if held is None:
            self._sort_refused("The result it shows is no longer open.")
            return None
        if held is not self._shown:
            self._sort_lost = True  # said again on the table that takes this one's place
            self._sort_refused("A newer result is about to take its place. Sort that one when it is shown.")
            return None
        descending = self.model.sorted_by == (column, False)
        keys = (SortKey(column, descending),)
        try:
            check_capacity(view.n_rows, sort=keys)
        except IndexTooLarge as exc:  # said now: nothing is started
            self._sort_failed(exc, view.n_rows)
            return None
        self.sort_notice.say(None)
        self._op += 1
        self._drop_sort()

        def work(_result: Any, token: Any) -> Any:
            return build_index(view, sort=keys, cancel=token)

        try:
            job = self.tab.controller.submit("index", work)
        except Exception as exc:  # noqa: BLE001 - refused, by the controller or by the runner: said
            if self.ctx.jobs.closed:
                self._sort_refused("The app is closing.")
            else:
                self._sort_failed(exc, view.n_rows)
            return None
        self._sort = (job, self._op, view, held, column, descending)
        self.model.busy_section = column
        self.model.announce_header()
        self.cancel_sort_button.show()
        return job

    def _sorted(self, job: Any) -> None:
        """A sort's job ended."""
        try:
            self._use_sort(job)
        finally:
            if job.error is not None:
                # The job holds its error, and the error the frames of the
                # job: without them neither keeps the view.
                job.error.__traceback__ = job.error.__cause__ = job.error.__context__ = None

    def _use_sort(self, job: Any) -> None:
        sort = self._sort
        if sort is None or job is not sort[0]:
            self.dropped += 1  # an earlier sort's late answer
            return
        _job, op, view, held, column, descending = sort
        self._sort = None
        self._busy_off()
        if op != self._op or view is not self.model.view or held is not self._held_now():
            self._sort_lost = self._sort_lost or (op == self._op and held is not self._held_now())
            self.dropped += 1
            return
        if job.error is not None or job.cancelled:
            if not job.cancelled:
                self._sort_failed(job.error, view.n_rows)
            self.dropped += 1
            return
        self.model.set_row_index(job.value)  # a table shown in parts goes to the first of them
        if self.model.windowed:
            self.table.scrollToTop()
        self.model.sorted_by = (column, descending)
        self.model.announce_header()
        self._say()

    def cancel_sort(self) -> None:
        self._op += 1
        self._drop_sort()

    def _drop_sort(self) -> None:
        sort, self._sort = self._sort, None
        if sort is not None:
            sort[0].cancel()
        self._busy_off()

    def _busy_off(self) -> None:
        if self.model.busy_section != -1:
            self.model.busy_section = -1
            self.model.announce_header()
        self.cancel_sort_button.hide()

    @property
    def sorting(self) -> bool:
        return self._sort is not None

    # -- closing ------------------------------------------------------------------

    def dispose(self) -> None:
        self._op += 1
        self._stop_listening()
        self.owner.close()
        self._drop_sort()
        self._waiting_jobs = []
        self._shown = None
        self.model.close()
