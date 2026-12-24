"""A table with more rows than Qt can count is shown a window at a time, and
what cannot be sorted or read is said. The row counts are made up: a view
here makes the rows it is asked for and holds none."""

import gc
import threading
import tracemalloc
import weakref
from array import array
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QAbstractButton, QApplication, QLineEdit  # noqa: E402

from cendat.contracts import Column, Page, PositionPage  # noqa: E402
from cendat.testing import Scenario, county_case  # noqa: E402

from cendat_gui import table_model  # noqa: E402
from cendat_gui.controller import ControllerError  # noqa: E402
from cendat_gui.results import table_panel as table_module  # noqa: E402
from cendat_gui.rowindex import RowIndex, SORT_MAX_ROWS  # noqa: E402
from cendat_gui.table_model import (  # noqa: E402
    ABSENT_TEXT,
    FAILED_TEXT,
    NULL_TEXT,
    PLACEHOLDER,
    CellStateRole,
    PageFetcher,
    Table,
    TableModel,
)
from cendat_gui.theme.tokens import METRICS  # noqa: E402

from .test_table_model import Manual, Reader  # noqa: E402
from .windowkit import BOUND, harness, pump, qapp, run_checked  # noqa: E402, F401

#: The most rows Qt can count at the table's row height.
LIMIT = (2**31 - 1) // METRICS["row_height"]
BEYOND_32_BITS = 2**32 + 123
#: Rows this high make a table of a few thousand rows too tall for Qt: the
#: limit is then small enough to sort and filter on both sides of it.
TALL_ROW = 100_000
SMALL_LIMIT = (2**31 - 1) // TALL_ROW


class Tall:
    """``n_rows`` rows of two columns: the row's own number in the view, and
    one that counts down."""

    columns = (Column(index=0, name="row", role="context"), Column(index=1, name="down", role="context"))

    def __init__(self, n_rows):
        self.n_rows = n_rows
        self.reads = []  # (first, stop) of each page
        self.takes = 0
        self.orders = []
        self.lock = threading.Lock()

    def _row(self, i, columns):
        return tuple(i if j == 0 else self.n_rows - i for j in columns)

    def page(self, start, stop, *, columns=None, typed=False):
        assert 0 <= start < stop <= self.n_rows and stop - start <= 1_000, (start, stop)
        with self.lock:
            self.reads.append((start, stop))
        rows = tuple(self._row(i, columns) for i in range(start, stop))
        return Page(start=start, stop=stop, columns=tuple(self.columns[j] for j in columns), rows=rows)

    def take(self, positions, *, columns=None, typed=False):
        assert len(positions) <= 1_000
        with self.lock:
            self.takes += 1
        return PositionPage(positions=tuple(positions), columns=tuple(self.columns[j] for j in columns),
                            rows=tuple(self._row(i, columns) for i in positions), present=(None,) * len(columns))

    def order(self, keys, *, rows=None, cancel=None, progress=None):
        assert self.n_rows <= 1_000_000, "this many rows are not to be sorted"
        self.orders.append(rows)
        (key,) = keys
        down = (key.column == 1) != key.descending
        return array("I", range(self.n_rows - 1, -1, -1) if down else range(self.n_rows))

    def row_ids_at(self, rows):
        return tuple((0, i) for i in rows)


def cell(model, local, column=0, role=Qt.ItemDataRole.DisplayRole):
    return model.data(model.index(local, column), role)


def bottom_row(table):
    """Scroll to the end: the row at the bottom of the table."""
    QApplication.processEvents()
    table.scrollToBottom()
    QApplication.processEvents()
    return table.rowAt(table.viewport().height() - 1)


@pytest.fixture
def bare(qapp):  # noqa: F811
    """A table over a model whose reads the test runs by hand."""
    executor = Manual()
    model = TableModel(executor=executor, page_rows=64)
    table = Table()
    table.setModel(model)
    table.verticalHeader().setDefaultSectionSize(METRICS["row_height"])
    table.verticalHeader().hide()
    table.resize(400, 300)
    table.show()
    yield table, model, executor
    table.close()
    model.close()
    table.deleteLater()
    QApplication.sendPostedEvents(table, QEvent.Type.DeferredDelete)


def read(app, executor):
    """Run the reads asked for, and those they lead to."""
    for _ in range(3):
        app.processEvents()
    for _ in range(10):
        if not executor.run_all(app):
            return
    raise AssertionError("reads go on without end")


# --------------------------------------------------------------------------
# The limit
# --------------------------------------------------------------------------


@pytest.mark.parametrize("rows", [LIMIT - 1, LIMIT, LIMIT + 1, 100_000_000, BEYOND_32_BITS])
def test_the_bottom_row_is_reached_whatever_the_number_of_rows(bare, qapp, rows):  # noqa: F811
    table, model, executor = bare
    assert table.row_limit() == LIMIT
    view = Tall(rows)
    model.set_source(view)
    assert model.windowed == (rows > LIMIT) and model.total_rows == rows
    assert model.rowCount() == (1_000_000 if model.windowed else rows)
    local = model.show_row(rows - 1)
    assert local == model.rowCount() - 1 and table.verticalHeader().length() > 0
    assert bottom_row(table) == local
    read(qapp, executor)
    assert cell(model, local) == str(rows - 1) and cell(model, local, 1) == "1"
    assert model.row_ids([0, local]) == ((0, rows - 1 - local), (0, rows - 1))  # offset once
    assert model.headerData(local, Qt.Orientation.Vertical) == str(rows)
    # Only pages of the rows shown were read (the first rows' too, when they were on screen first).
    assert all(b <= 64 or a >= model.window.start for a, b in view.reads)


def test_a_table_of_billions_of_rows_costs_no_more_memory_than_a_small_one(bare, qapp):  # noqa: F811
    table, model, executor = bare
    tracemalloc.start()
    try:
        model.set_source(Tall(2**40))
        for row in (0, 2**33, 2**40 - 1):
            local = model.show_row(row)
            cell(model, local)
            read(qapp, executor)
            assert cell(model, local) == str(row)
        assert tracemalloc.get_traced_memory()[1] < 5_000_000
    finally:
        tracemalloc.stop()


def test_a_change_of_row_height_is_checked_and_keeps_the_row_at_the_top(bare, qapp):  # noqa: F811
    table, model, _executor = bare
    model.set_source(Tall(LIMIT))
    table.scrollTo(model.index(50_000_000, 0), Table.ScrollHint.PositionAtTop)
    assert not model.windowed and table.top_row() == 50_000_000
    lengths = []
    model.modelReset.connect(lambda: lengths.append(table.verticalHeader().length()))
    table.set_row_height(METRICS["row_height"] * 2)
    qapp.processEvents()
    assert model.windowed and model.window.holds(50_000_000) and table.top_row() == 50_000_000
    assert bottom_row(table) == model.rowCount() - 1 and min(lengths) > 0
    model.show_row(50_000_000)
    table.scrollTo(model.index(0, 0), Table.ScrollHint.PositionAtTop)
    table.set_row_height(METRICS["row_height"])
    assert not model.windowed and table.top_row() == 50_000_000


def test_a_height_changed_behind_the_tables_back_is_noticed(bare, qapp):  # noqa: F811
    table, model, _executor = bare
    model.set_source(Tall(SMALL_LIMIT + 1))
    qapp.processEvents()
    assert not model.windowed
    table.verticalHeader().setDefaultSectionSize(TALL_ROW)
    table.viewport().update()  # Qt does not even repaint for it
    pump(qapp, lambda: model.windowed)
    assert model.rowCount() == SMALL_LIMIT and table.verticalHeader().length() > 0


def test_a_change_of_style_checks_the_height(bare, qapp):  # noqa: F811
    table, model, _executor = bare
    model.set_source(Tall(1_000))
    qapp.processEvents()
    asked = []
    model.set_row_limit(lambda: asked.append(1) or 100)
    model.set_source(Tall(50))
    asked.clear()
    QApplication.sendEvent(table, QEvent(QEvent.Type.StyleChange))
    pump(qapp, lambda: bool(asked))


# --------------------------------------------------------------------------
# Changing windows
# --------------------------------------------------------------------------


def test_a_late_answer_for_an_earlier_window_is_discarded(bare, qapp):  # noqa: F811
    table, model, executor = bare
    reader = Reader()
    model.set_source(Tall(BEYOND_32_BITS), reader=reader)
    cell(model, 0)
    for _ in range(3):
        qapp.processEvents()
    late, executor.calls = executor.calls, []
    assert late
    model.show_row(2_000_000_000)
    read(qapp, executor)
    assert cell(model, 0) == "2000000000"
    stale = model.stale_answers
    executor.calls = late
    executor.run_all(qapp)
    assert model.stale_answers == stale + len(late)
    assert cell(model, 0) == "2000000000" and model.pending() == 0
    assert reader.released == 0  # still shown
    model.set_source(None)
    assert reader.released == 1


def test_a_read_running_while_the_window_moves_keeps_the_result_until_it_returns(qapp):  # noqa: F811
    class Held(Tall):
        entered, go_on = threading.Event(), threading.Event()

        def page(self, start, stop, **kwargs):
            if start == 0:
                self.entered.set()
                assert self.go_on.wait(BOUND)
            return super().page(start, stop, **kwargs)

    view, reader = Held(BEYOND_32_BITS), Reader()
    model = TableModel(page_rows=64)
    model.set_row_limit(lambda: LIMIT)
    model.set_source(view, reader=reader)
    cell(model, 0)
    try:
        pump(qapp, view.entered.is_set)
        model.show_row(5_000_000)
        model.close()  # the tab was closed
        assert reader.released == 0
    finally:
        view.go_on.set()
    pump(qapp, lambda: reader.released == 1)
    assert model.cached_pages() == {}


def test_a_window_over_filtered_rows_reads_their_places_in_the_view(bare, qapp):  # noqa: F811
    table, model, executor = bare
    table.set_row_height(TALL_ROW)
    kept = array("I", range(0, 300_000, 3))  # every third row
    model.set_source(Tall(300_000), RowIndex(kept, 300_000))
    assert model.windowed and model.total_rows == 100_000 and model.row_index.source_rows == 300_000
    local = model.show_row(50_000)
    cell(model, local)
    read(qapp, executor)
    assert cell(model, local) == "150000" and model.row_ids([local]) == ((0, 150_000),)
    assert list(model.window.sources(local, local + 3)) == [150_000, 150_003, 150_006]


def test_a_selection_is_cleared_by_a_jump_and_kept_within_the_window(bare, qapp):  # noqa: F811
    table, model, _executor = bare
    table.setSelectionBehavior(Table.SelectionBehavior.SelectRows)
    model.set_source(Tall(BEYOND_32_BITS))
    table.selectAll()  # a million rows, held by Qt as one range
    assert len(table.selectionModel().selection()) == 1
    model.show_row(999_999)
    assert len(table.selectionModel().selection()) == 1
    model.show_row(1_000_000)
    assert not table.selectionModel().hasSelection() and not table.currentIndex().isValid()


# --------------------------------------------------------------------------
# The panel
# --------------------------------------------------------------------------


@pytest.fixture
def panel(harness, tmp_path):  # noqa: F811
    """The table of a finished run, in the app's window."""
    case = county_case()
    ctx, window = harness.launch(tmp_path, Scenario(case))
    tab = ctx.tabs.active
    window.choose(tab, case.query, "Counties")
    run_checked(harness, window, tab)
    table = window.views[tab.id].page.panels["table"]
    harness.pump(lambda: not tab.running and not tab.controller.jobs() and tab.archive is not None)
    harness.pump(lambda: table.model.view is not None and table.model.pending() == 0)
    window.activateWindow()
    return table


def show(panel, view, index=None):
    panel.model.set_source(view, index)
    panel._say()
    QApplication.processEvents()


def loaded(panel, local, text):
    return lambda: cell(panel.model, local) == text


def go(panel, text):
    panel.row_field.setFocus()
    panel.row_field.selectAll()
    QTest.keyClicks(panel.row_field, text)
    QTest.keyClick(panel.row_field, Qt.Key.Key_Return)


@pytest.mark.parametrize("rows, line", [
    (LIMIT - 1, None),
    (LIMIT, None),
    (LIMIT + 1, "Rows 82,000,001 to 82,595,525 of 82,595,525"),
    (100_000_000, "Rows 99,000,001 to 100,000,000 of 100,000,000"),
    (BEYOND_32_BITS, "Rows 4,294,000,001 to 4,294,967,419 of 4,294,967,419")])
def test_the_line_says_which_rows_are_shown(harness, panel, rows, line):  # noqa: F811
    show(panel, Tall(rows))
    assert panel.count.text() == f"{rows:,} rows · 2 columns"
    assert panel.window_bar.isVisible() == (line is not None)
    if line is not None:
        assert panel.window_line.text() == f"Rows 1 to 1,000,000 of {rows:,}"
        go(panel, str(rows))
        assert panel.window_line.text() == line
    last = panel.model.rowCount() - 1
    assert bottom_row(panel.table) == last
    harness.pump(loaded(panel, last, str(rows - 1)))
    assert panel.count.text() == f"{rows:,} rows · 2 columns"


def test_a_table_qt_can_show_has_no_new_control(panel):
    assert not panel.window_bar.isVisible() and not panel.sort_notice.isVisible() and not panel.read_notice.isVisible()
    for control in panel.window_bar.findChildren(QAbstractButton) + panel.window_bar.findChildren(QLineEdit):
        assert not control.isVisible()


def test_go_to_a_row_by_number(harness, panel):  # noqa: F811
    show(panel, Tall(BEYOND_32_BITS))
    for text, line, local in (("4,294,967,419", "Rows 4,294,000,001 to 4,294,967,419 of 4,294,967,419", 967_418),
                              ("1", "Rows 1 to 1,000,000 of 4,294,967,419", 0),
                              ("3000000500", "Rows 3,000,000,001 to 3,001,000,000 of 4,294,967,419", 499)):
        go(panel, text)
        assert panel.window_line.text() == line and not panel.row_message.isVisible()
        assert panel.table.currentIndex().row() == local
        assert [i.row() for i in panel.table.selectionModel().selectedRows()] == [local]
        assert 0 <= panel.table.rowViewportPosition(local) < panel.table.viewport().height()
        assert panel.table.hasFocus() and panel.row_field.text() == ""
        harness.pump(loaded(panel, local, str(panel.model.window.start + local)))


def test_from_a_short_last_window_to_the_end_of_a_full_one(panel):
    show(panel, Tall(LIMIT + 1))
    go(panel, str(LIMIT + 1))
    go(panel, "1000000")  # further down its window than the last window is long
    assert panel.table.rowAt(panel.table.viewport().height() - 1) == 999_999


def test_what_is_no_row_of_the_table_is_said_and_moves_nothing(panel):
    show(panel, Tall(100_000_000))
    go(panel, "50000000")
    line = panel.window_line.text()
    for text, says in (("100000001", "The table has only 100,000,000 rows."), ("0", "Rows are numbered from 1."),
                       ("seven", "That is not a row number."), ("", "Type a number from 1 to 100,000,000.")):
        panel.row_field.clear()
        go(panel, text)
        assert says in panel.row_message.text() and panel.row_message.isVisible()
        assert panel.row_field.accessibleDescription() == panel.row_message.text()
        assert panel.window_line.text() == line and panel.row_field.hasFocus()
        assert panel.table.currentIndex().row() == 999_999
    QTest.keyClicks(panel.row_field, "5")
    assert not panel.row_message.isVisible()  # said until the number is changed


def test_previous_and_next_by_keyboard_to_a_short_last_window(harness, panel):  # noqa: F811
    show(panel, Tall(LIMIT + 1))
    go(panel, "81000001")
    assert panel.window_line.text() == "Rows 81,000,001 to 82,000,000 of 82,595,525"
    panel.next_button.setFocus()
    QTest.keyClick(panel.next_button, Qt.Key.Key_Space)
    assert panel.window_line.text() == "Rows 82,000,001 to 82,595,525 of 82,595,525"
    assert not panel.next_button.isEnabled() and panel.previous_button.isEnabled()
    assert panel.table.rowAt(0) == 0  # from its first row
    harness.pump(loaded(panel, 0, "82000000"))
    panel.previous_button.click()
    assert panel.window_line.text().startswith("Rows 81,000,001") and panel.next_button.isEnabled()
    go(panel, "5")
    assert not panel.previous_button.isEnabled()
    for button in (panel.previous_button, panel.next_button):
        assert not button.shortcut().isEmpty()


def test_every_control_has_a_name_and_takes_the_keyboard(panel):
    show(panel, Tall(100_000_000))
    panel.next_rows()
    controls = panel.window_bar.findChildren(QAbstractButton) + panel.window_bar.findChildren(QLineEdit)
    assert len(controls) == 4
    for control in controls + [panel.dismiss_sort_button, panel.retry_read_button]:
        assert control.accessibleName(), control.objectName()
        assert control.focusPolicy() & Qt.FocusPolicy.TabFocus, control.objectName()


def test_the_shortcuts_work_from_the_table(harness, panel):  # noqa: F811
    show(panel, Tall(100_000_000))
    panel.table.setFocus()
    QTest.keyClick(panel.table, Qt.Key.Key_PageDown, Qt.KeyboardModifier.AltModifier)
    harness.pump(lambda: panel.model.window.start == 1_000_000)  # Qt shows the button pressed first
    QTest.keyClick(panel.table, Qt.Key.Key_PageUp, Qt.KeyboardModifier.AltModifier)
    harness.pump(lambda: panel.model.window.start == 0)
    QTest.keyClick(panel.table, Qt.Key.Key_G, Qt.KeyboardModifier.ControlModifier)
    assert panel.row_field.hasFocus()


def test_a_filtered_count_also_says_the_whole(panel):
    show(panel, Tall(300_000), RowIndex(array("I", range(0, 300_000, 3)), 300_000))
    assert panel.count.text() == "100,000 of 300,000 rows · 2 columns"


# --------------------------------------------------------------------------
# Sorting
# --------------------------------------------------------------------------


def test_a_sort_orders_every_row_and_the_window_shows_its_order(harness, panel):  # noqa: F811
    rows = 2 * SMALL_LIMIT + 10
    panel.table.set_row_height(TALL_ROW)
    view = Tall(rows)
    show(panel, view)
    panel.next_rows()
    assert panel.model.window.start == SMALL_LIMIT and view.orders == []  # moving sorts nothing
    panel.sort(1)
    harness.pump(lambda: not panel.sorting)
    assert view.orders == [None] and panel.model.sorted_by == (1, False)  # once, over the whole view
    assert panel.window_line.text() == f"Rows 1 to {SMALL_LIMIT:,} of {rows:,}"
    harness.pump(loaded(panel, 0, str(rows - 1)))
    go(panel, str(rows))
    harness.pump(loaded(panel, 9, "0"))  # the view's first row, last in the whole order
    assert view.orders == [None]


def test_a_sort_of_too_many_rows_is_refused_at_once_and_the_order_stays(panel):
    view = Tall(SORT_MAX_ROWS + 1)
    show(panel, view)
    go(panel, "3000000")
    line, jobs = panel.window_line.text(), panel.tab.controller.jobs()
    assert panel.sort(0) is None
    assert "This table has 85,000,001 rows, and the app can sort at most 85,000,000." in panel.sort_notice.text.text()
    assert "stay in the order they were in" in panel.sort_notice.text.text() and panel.sort_notice.isVisible()
    assert view.orders == [] and panel.tab.controller.jobs() == jobs and not panel.sorting
    assert panel.window_line.text() == line and panel.model.sorted_by is None and panel.model.busy_section == -1
    panel.dismiss_sort_button.click()
    assert not panel.sort_notice.isVisible()


@pytest.mark.parametrize("error, says, noted", [
    (MemoryError(), "not enough memory", "There is not enough memory for it."),
    (KeyError("text of its own"), "Something went wrong", "An error the app does not expect.")])
def test_a_sort_that_fails_is_said_and_the_order_stays(harness, panel, monkeypatch, error, says, noted):  # noqa: F811
    show(panel, Tall(1_000))
    panel.sort(1)
    harness.pump(lambda: not panel.sorting)
    before = panel.model.row_index

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(table_module, "build_index", fail)
    panel.sort(0)
    harness.pump(lambda: not panel.sorting)
    assert says in panel.sort_notice.text.text()
    (note,) = panel.sort_failures
    assert (note.kind, note.message, note.first, note.stop) == (type(error).__name__, noted, 0, 1_000)
    assert panel.model.row_index is before and panel.model.sorted_by == (1, False)
    monkeypatch.undo()
    panel.sort(0)
    assert not panel.sort_notice.isVisible()  # a new sort begins
    harness.pump(lambda: not panel.sorting)
    assert panel.model.sorted_by == (0, False)


def test_a_late_sort_of_a_table_since_replaced_is_dropped(harness, panel):  # noqa: F811
    class Held(Tall):
        entered, go_on = threading.Event(), threading.Event()

        def order(self, *args, **kwargs):
            self.entered.set()
            assert self.go_on.wait(BOUND)
            return super().order(*args, **kwargs)

    view = Held(1_000)
    show(panel, view)
    panel.sort(1)
    try:
        assert view.entered.wait(BOUND)
        show(panel, Tall(BEYOND_32_BITS))
        go(panel, "2000001")
        dropped = panel.dropped
    finally:
        view.go_on.set()
    harness.pump(lambda: panel.dropped == dropped + 1)
    assert panel.model.window.start == 2_000_000 and panel.model.row_index.is_identity


def held_none(panel, monkeypatch):
    monkeypatch.setattr(panel, "_held_now", lambda: None)


def held_newer(panel, monkeypatch):
    monkeypatch.setattr(panel, "_held_now", object)


def controller_refuses(panel, monkeypatch):
    def refuse(*_args):
        raise ControllerError("There is no result to read.")

    monkeypatch.setattr(panel.tab.controller, "submit", refuse)


def runner_refuses(panel, monkeypatch):
    def refuse(*_args):
        raise RuntimeError("text of its own")

    monkeypatch.setattr(panel.tab.controller, "_executor", refuse)


def runner_closed(panel, monkeypatch):
    runner_refuses(panel, monkeypatch)
    monkeypatch.setattr(panel, "ctx", SimpleNamespace(jobs=SimpleNamespace(closed=True), log=None))


@pytest.mark.parametrize("refuse, kind, says", [
    (held_none, "refused", "The result it shows is no longer open."),
    (held_newer, "refused", "A newer result is about to take its place."),
    (controller_refuses, "ControllerError", "There is no result to read."),
    (runner_refuses, "RuntimeError", "Something went wrong inside the app"),
    (runner_closed, "refused", "The app is closing.")], ids=lambda v: getattr(v, "__name__", None))
def test_a_sort_that_cannot_start_is_said_and_the_order_stays(harness, panel, monkeypatch, refuse, kind, says):  # noqa: F811
    show(panel, Tall(1_000))
    panel.sort(1)
    harness.pump(lambda: not panel.sorting)
    before, readers = panel.model.row_index, panel.tab.controller.readers()
    with monkeypatch.context() as patch:
        refuse(panel, patch)
        assert panel.sort(0) is None
        assert panel.sort_notice.isVisible()
        text = panel.sort_notice.text.text()
        assert says in text and "stay in the order they were in" in text and "text of its own" not in text
    assert panel.model.row_index is before and panel.model.sorted_by == (1, False)
    assert not panel.sorting and panel.model.busy_section == -1 and not panel.cancel_sort_button.isVisible()
    assert panel.sort_failures[-1].kind == kind and "text of its own" not in panel.sort_failures[-1].message
    assert panel.tab.controller.readers() == readers and not panel.tab.controller.jobs()
    panel.sort(0)
    harness.pump(lambda: not panel.sorting)
    assert panel.model.sorted_by == (0, False) and not panel.sort_notice.isVisible()


def test_a_sort_with_no_table_is_said(panel):
    panel.model.set_source(None)
    assert panel.sort(0) is None
    assert panel.sort_notice.text.text() == "There is no table to sort yet."


def test_a_sort_overtaken_by_a_newer_result_is_said_on_the_new_table(harness, panel, monkeypatch):  # noqa: F811
    entered, go_on = threading.Event(), threading.Event()
    real = table_module.build_index

    def held(*args, **kwargs):
        entered.set()
        assert go_on.wait(BOUND)
        return real(*args, **kwargs)

    monkeypatch.setattr(table_module, "build_index", held)
    (_ctx, window, _engine), tab, old = harness.made[-1], panel.tab, panel.model.view
    panel.sort(0)
    try:
        assert entered.wait(BOUND)
        run_checked(harness, window, tab)
        harness.pump(lambda: panel.model.view not in (None, old))
        assert "a newer result took its place" in panel.sort_notice.text.text() and panel.sort_notice.isVisible()
        assert panel.model.sorted_by is None and not panel.sorting
    finally:
        go_on.set()
    panel.sort(0)
    harness.pump(lambda: not panel.sorting)
    assert panel.model.sorted_by == (0, False) and not panel.sort_notice.isVisible()


# --------------------------------------------------------------------------
# Pages that cannot be read
# --------------------------------------------------------------------------


class Broken(Tall):
    """Reads fail until :attr:`mended`."""

    mended = False

    def page(self, start, stop, **kwargs):
        if not self.mended:
            with self.lock:
                self.reads.append((start, stop))
            raise OSError(5, "Input/output error")
        return super().page(start, stop, **kwargs)


def test_rows_that_cannot_be_read_are_said_once_and_read_again_when_asked(harness, panel):  # noqa: F811
    view = Broken(100_000_000)
    show(panel, view)
    harness.pump(panel.read_notice.isVisible)
    assert panel.read_notice.text.text() == ('Rows 1 to 128 could not be read; their cells say "not read".\n'
                                             "A file could not be read or written (Input/output error).")
    assert cell(panel.model, 0) == FAILED_TEXT and cell(panel.model, 0, role=CellStateRole) == "failed"
    assert len(view.reads) == 2  # asked for twice, then no more
    sent = panel.model.requests_sent
    for _ in range(20):
        panel.table.viewport().repaint()
        QApplication.processEvents()
    assert panel.model.requests_sent == sent and panel.model.pending() == 0
    view.mended = True
    panel.retry_read_button.click()
    assert not panel.read_notice.isVisible()
    harness.pump(loaded(panel, 0, "0"))
    assert panel.model.requests_sent == sent + 1


def test_a_read_that_fails_once_is_made_again_without_a_word(harness, panel):  # noqa: F811
    class Once(Tall):
        def page(self, start, stop, **kwargs):
            if not self.reads:
                self.reads.append((start, stop))
                raise OSError(5, "Input/output error")
            return super().page(start, stop, **kwargs)

    said = []
    panel.model.failedChanged.connect(lambda: said.append(1))
    show(panel, Once(1_000))
    harness.pump(loaded(panel, 0, "0"))
    assert said == [] and not panel.read_notice.isVisible() and len(panel.model.failures) == 1


def test_moving_to_other_rows_takes_the_notice_away(harness, panel):  # noqa: F811
    show(panel, Broken(100_000_000))
    harness.pump(panel.read_notice.isVisible)
    panel.model.view.mended = True
    panel.next_rows()
    assert not panel.read_notice.isVisible()
    harness.pump(loaded(panel, 0, "1000000"))


def test_loading_null_absent_and_failed_are_four_different_things(qapp):  # noqa: F811
    from .test_rowindex import FakeView

    class Half(FakeView):
        def page(self, start, stop, **kwargs):
            if start >= 4:
                raise OSError(5, "Input/output error")
            return super().page(start, stop, **kwargs)

    executor = Manual()
    model = TableModel(executor=executor, page_rows=4)
    model.set_source(Half([1, None], second=[7] * 10))
    assert cell(model, 0, 1, CellStateRole) == "loading" and cell(model, 0, 1) == PLACEHOLDER
    for _ in range(2):
        for local in (0, 4):
            cell(model, local, 1)
        read(qapp, executor)
    states = [cell(model, local, 1, CellStateRole) for local in (1, 2, 4)]
    shown = [cell(model, local, 1) for local in (1, 2, 4)]
    assert states == ["null", "absent", "failed"] and shown == [NULL_TEXT, ABSENT_TEXT, FAILED_TEXT]
    assert len({PLACEHOLDER, *shown}) == 4 and model.failed_rows() == (4, 8, True)
    model.close()


# --------------------------------------------------------------------------
# What is let go of
# --------------------------------------------------------------------------


class Buffer:
    """Stands for what a read holds: a file, a block."""


class Leaky(Tall):
    """Reads fail, each with a buffer in its frame, until :attr:`mended`."""

    mended = False

    def __init__(self, n_rows):
        super().__init__(n_rows)
        self.buffers = []

    def _fail(self):
        buffer = Buffer()
        self.buffers.append(weakref.ref(buffer))
        raise OSError(5, "Input/output error")

    def page(self, *args, **kwargs):
        return super().page(*args, **kwargs) if self.mended else self._fail()

    def order(self, *args, **kwargs):
        return super().order(*args, **kwargs) if self.mended else self._fail()


def alive(refs):
    gc.collect()
    return sum(ref() is not None for ref in refs)


def fail_pages(qapp, model, executor, pages):  # noqa: F811
    """Fail each page for good."""
    for page in pages:
        for _ in range(table_model.READ_ATTEMPTS):
            cell(model, page * 4)
            read(qapp, executor)


@pytest.mark.parametrize("how", ["retry", "source", "window", "close"])
def test_a_failed_read_keeps_neither_its_buffer_nor_its_view(qapp, how):  # noqa: F811
    executor = Manual()
    model = TableModel(executor=executor, page_rows=4)
    model.set_row_limit(lambda: 100)
    view = Leaky(1_000)
    buffers, kept = view.buffers, weakref.ref(view)
    model.set_source(view)
    fail_pages(qapp, model, executor, range(3))
    assert len(buffers) == 6 and model.failed_rows() == (0, 12, True)
    if how == "retry":
        view.mended = True
        model.retry_failed()
        cell(model, 0)
        read(qapp, executor)
        assert cell(model, 0) == "0"
    elif how == "source":
        model.set_source(Tall(5))
    elif how == "window":
        model.show_row(500)
    else:
        model.close()
    assert alive(buffers) == 0
    if how in ("retry", "window"):
        model.set_source(None)
    del view
    assert alive([kept]) == 0
    assert len(model.failures) == 6 and model.failures[-1].first == 8
    model.close()


def test_what_is_kept_of_failures_is_bounded_and_plain(qapp):  # noqa: F811
    class Secret(Tall):
        def page(self, *args, **kwargs):
            raise KeyError("text of its own")

    executor = Manual()
    model = TableModel(executor=executor, page_rows=4)
    model.set_source(Secret(1_000))
    fail_pages(qapp, model, executor, range(50))
    assert len(model.failures) == table_model.NOTES_KEPT < 50
    last = model.failures[-1]
    assert (last.kind, last.first, last.stop) == ("KeyError", 196, 200) and last.at > 0
    for note in model.failures:
        for name in note.__slots__:
            assert type(getattr(note, name)) in (str, int, float)
        assert "text of its own" not in note.message
    assert isinstance(model.failure, str) and "text of its own" not in model.failure
    model.close()


def test_the_pages_remembered_as_failed_are_bounded_and_the_rows_said_stay_true(qapp, monkeypatch):  # noqa: F811
    monkeypatch.setattr(table_model, "FAILED_PAGES", 5)
    executor = Manual()
    model = TableModel(executor=executor, page_rows=4)
    view = Leaky(1_000)
    model.set_source(view)
    for page in range(12):  # each fails once, and is scrolled past
        cell(model, page * 4)
        read(qapp, executor)
    assert len(model._attempts) == 5 and model.failed_rows() is None
    fail_pages(qapp, model, executor, range(12))
    assert len(model._failed) == 5 and model.failed_rows() == (0, 48, False)
    view.mended = True
    model.retry_failed()
    assert model.failed_rows() is None and not model._failed and not model._attempts
    model.close()


def test_the_wake_ups_remembered_are_bounded(qapp, monkeypatch):  # noqa: F811
    monkeypatch.setattr(table_model, "DRAIN_TURNS_KEPT", 10)
    executor = Manual()
    model = TableModel(executor=executor, page_rows=4)
    model.set_source(Tall(1_000))
    for page in range(30):
        cell(model, page * 4)
        read(qapp, executor)
    assert model._wakeup.drains >= 30 and len(model.drain_turns) == 10
    model.close()


@pytest.mark.parametrize("rows", [1_000, SORT_MAX_ROWS + 1], ids=["failed", "refused"])
def test_a_sort_that_did_not_happen_keeps_neither_its_view_nor_its_error(harness, panel, rows):  # noqa: F811
    view = Leaky(rows)
    buffers, kept = view.buffers, weakref.ref(view)
    show(panel, view)
    del view
    for _ in range(table_model.NOTES_KEPT + 5):
        panel.sort(1)
        harness.pump(lambda: not panel.sorting)
    assert len(panel.sort_failures) == table_model.NOTES_KEPT and panel.sort_notice.isVisible()
    harness.pump(lambda: panel.model.pending() == 0)
    show(panel, Tall(5))
    harness.pump(lambda: alive([kept]) == 0 and alive(buffers) == 0)
    assert {note.kind for note in panel.sort_failures} == {"OSError" if rows == 1_000 else "IndexTooLarge"}


def test_a_hidden_table_holds_no_sort_but_the_last(panel):
    class Ended:
        name, value, error, cancelled = "index", None, None, False

        def cancel(self):
            pass

    jobs = [Ended() for _ in range(5)]
    refs = [weakref.ref(job) for job in jobs]
    panel._sort = (jobs[-1], panel._op, None, None, 0, False)
    dropped = panel.dropped
    panel.note(SimpleNamespace(jobs=tuple(jobs)))
    assert panel._waiting_jobs == [jobs[-1]] and panel.dropped == dropped + 4
    jobs.clear()
    assert alive(refs) == 1
    panel._drop_sort()


# --------------------------------------------------------------------------
# A worker with nothing to do holds nothing
# --------------------------------------------------------------------------


@pytest.fixture(params=["page lane", "fetcher"])
def lane(request):
    """A worker that reads pages, as ``(executor, wait_idle)``. A future ends
    before its worker lets go of the call: ``wait_idle`` returns after."""
    from cendat_gui.jobs import JobRunner

    if request.param == "fetcher":
        fetcher = PageFetcher()
        yield fetcher, fetcher.wait_idle
        fetcher.close()
        return
    runner = JobRunner(workers=1, page_workers=1)
    yield runner.page_executor(), runner.wait_idle
    assert runner.close(timeout=BOUND)


def shown_by(executor):
    view, positions = Tall(1_000), array("I", range(1_000))
    model = TableModel(executor=executor, page_rows=8)
    model.set_source(view, RowIndex(positions, 1_000))
    return model, (weakref.ref(view), weakref.ref(positions))


@pytest.mark.parametrize("how", ["source", "close"])
def test_an_idle_worker_does_not_keep_the_view_it_last_read(qapp, lane, how):  # noqa: F811
    executor, wait_idle = lane
    model, refs = shown_by(executor)
    cell(model, 0)
    pump(qapp, lambda: cell(model, 0) == "0")
    if how == "source":
        model.set_source(None)
    else:
        model.close()
    assert wait_idle(BOUND) and alive(refs) == 0  # nothing else was sent to the worker
    model.close()


def test_a_read_cancelled_before_it_began_is_not_kept_by_the_worker(qapp, lane):  # noqa: F811
    entered, go_on = threading.Event(), threading.Event()
    executor, wait_idle = lane
    executor.submit(lambda: (entered.set(), go_on.wait(BOUND)))
    try:
        assert entered.wait(BOUND)
        model, refs = shown_by(executor)
        cell(model, 0)
        pump(qapp, lambda: model.requests_sent == 1)
        model.set_source(None)  # cancels it, queued
    finally:
        go_on.set()
    pump(qapp, lambda: model.requests_dropped == 1)
    assert wait_idle(BOUND) and alive(refs) == 0
    model.close()
