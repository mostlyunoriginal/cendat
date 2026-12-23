"""The Table panel: the tab's current result in a table. Qt.

* The table is a :class:`~cendat_gui.table_model.Table` over a
  :class:`LabelledModel` (the table model, with headers that show each
  column's label above its identifier, and a busy mark while it is being
  sorted). Pages are fetched on the job runner's page lane, so slow work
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
"""

from __future__ import annotations

import textwrap
from typing import Any, Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QStackedWidget, QWidget

from ..controller import ControllerError
from ..rowindex import SortKey, build_index
from ..shell.widgets import Notice, box, button, label, plain_tip
from ..table_model import Table, TableModel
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


def header_label(text: str) -> str:
    lines = textwrap.wrap(text, LABEL_WIDTH) or [text]
    if len(lines) > LABEL_LINES:
        lines = lines[:LABEL_LINES]
        lines[-1] = lines[-1].rstrip(" ,;:") + "…"
    return "\n".join(lines)


class LabelledModel(TableModel):
    """The table model with headers of label and identifier."""

    busy_section = -1
    sorted_by: Optional[tuple] = None  # (column, descending)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
        view = self.view
        if orientation != Qt.Orientation.Horizontal or view is None or not 0 <= section < len(view.columns):
            return super().headerData(section, orientation, role)
        column = view.columns[section]
        if role == Qt.ItemDataRole.DisplayRole:
            text = f"{header_label(column.label)}\n{column.name}" if column.label else column.name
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
        self._shown: Any = None  # the Held object whose rows the table shows (or is about to)
        self._op = 0  # operation number: a completion of any other is stale
        self._sort: Optional[tuple] = None  # (job, op, view, held, column, descending)
        self.view_job: Any = None
        self._waiting_jobs: list = []
        self.dropped = 0
        self.sort_failures: list = []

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
        self.table.verticalHeader().setVisible(False)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.table)
        col.addWidget(self.stack, 1)
        self.refresh()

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
            self._waiting_jobs.extend(job for job in update.jobs if job.name == "index")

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
            self.count.setText(f"{self.model.rowCount():,} rows · {self.model.columnCount():,} columns"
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

    def _show(self, held: Any) -> None:
        self._op += 1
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
        """Each column as wide as its header asks, within the theme's bounds
        (the header only: reading the cells would mean loading rows)."""
        header = self.table.horizontalHeader()
        low, high = METRICS["column_width"] // 2, METRICS["column_max"]
        for section in range(self.model.columnCount()):
            header.resizeSection(section, max(low, min(header.sectionSizeHint(section), high)))

    def _hide(self) -> None:
        self._op += 1
        self._drop_sort()
        self._shown = None
        self.model.set_source(None)

    # -- sorting ------------------------------------------------------------------

    def sort(self, column: int) -> Any:
        """Sort by ``column`` (again: the other way). Returns the job."""
        view = self.model.view
        held = self._held_now()
        if view is None or held is None or held is not self._shown:
            return None
        descending = self.model.sorted_by == (column, False)
        self._op += 1
        self._drop_sort()
        keys = (SortKey(column, descending),)

        def work(_result: Any, token: Any) -> Any:
            return build_index(view, sort=keys, cancel=token)

        try:
            job = self.tab.controller.submit("index", work)
        except (ControllerError, RuntimeError):
            return None
        self._sort = (job, self._op, view, held, column, descending)
        self.model.busy_section = column
        self.model.announce_header()
        self.cancel_sort_button.show()
        return job

    def _sorted(self, job: Any) -> None:
        sort = self._sort
        if sort is None or job is not sort[0]:
            self.dropped += 1  # an earlier sort's late answer
            return
        _job, op, view, held, column, descending = sort
        self._sort = None
        self._busy_off()
        if op != self._op or view is not self.model.view or held is not self._held_now():
            self.dropped += 1
            return
        if job.error is not None or job.cancelled:
            if not job.cancelled:
                self.sort_failures.append(job.error)
            self.dropped += 1
            return
        self.model.set_row_index(job.value)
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
        self.owner.close()
        self._drop_sort()
        self._shown = None
        self.model.close()
