"""The table model: pages fetched off the window's thread, a bounded cache,
stale answers dropped."""

import threading
import time
from array import array

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QAbstractItemModelTester  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cendat.engine import Credential  # noqa: E402
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, county_case  # noqa: E402

from cendat_gui.controller import TabController  # noqa: E402
from cendat_gui.rowindex import IndexCancelled, RowFilter, RowIndex, SortKey, build_index  # noqa: E402
from cendat_gui.table_model import (  # noqa: E402
    ABSENT_TEXT,
    NULL_TEXT,
    PLACEHOLDER,
    CellStateRole,
    Table,
    TableBinding,
    TableModel,
    fetch_page,
    group_rows,
)

from .test_rowindex import FakeView  # noqa: E402

BOUND = 10.0


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(["cendat-test"])


class Manual:
    """An executor the test runs by hand, recording the thread a view is
    read on."""

    def __init__(self):
        self.calls = []

    def __call__(self, fn):
        self.calls.append(fn)

    def run_all(self, app):
        calls, self.calls = self.calls, []
        for fn in calls:
            fn()
        for _ in range(3):
            app.processEvents()
        return len(calls)


class CountingView(FakeView):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.page_calls = []

    def page(self, start, stop, *, columns=None, typed=False):
        self.page_calls.append((start, stop, tuple(columns or ())))
        return super().page(start, stop, columns=columns, typed=typed)


class Reader:
    def __init__(self):
        self.released = 0

    def release(self):
        self.released += 1


def pump(app, predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


def make(app, view, index=None, *, page_rows=4, max_pages=8, reader=None):
    executor = Manual()
    model = TableModel(executor=executor, page_rows=page_rows, max_pages=max_pages)
    model.set_source(view, index, reader)
    return model, executor


def test_a_miss_returns_a_placeholder_and_queues_one_request_for_the_page(app):
    view = CountingView(list(range(20)))
    model, ex = make(app, view)
    view.reads.clear()
    for row in range(4):
        for col in range(3):
            assert model.data(model.index(row, col)) == PLACEHOLDER
            assert model.data(model.index(row, col), CellStateRole) == "loading"
    assert view.reads == [] and view.page_calls == []  # data() never read the view
    app.processEvents()  # the dispatch is queued, not run inside data()
    assert len(ex.calls) == 1
    assert model.requests_sent == 1


def test_only_the_cells_that_arrived_are_announced(app):
    view = CountingView(list(range(20)))
    model, ex = make(app, view)
    model.set_visible_columns({1, 2})
    changed = []
    model.dataChanged.connect(lambda a, b, roles: changed.append((a.row(), a.column(), b.row(), b.column())))
    model.data(model.index(5, 1))
    app.processEvents()
    assert ex.run_all(app) == 1
    assert changed == [(4, 1, 7, 2)]
    assert view.page_calls == [(4, 8, (1, 2))]
    assert model.data(model.index(5, 1)) == "5"
    assert model.data(model.index(5, 0)) == PLACEHOLDER  # not visible, not fetched


def test_null_and_absent_cells_are_shown_differently(app):
    view = FakeView([1, None], second=[7, 7])
    model, ex = make(app, view)
    model.data(model.index(0, 1))
    app.processEvents()
    ex.run_all(app)
    shown = [model.data(model.index(r, 1)) for r in range(4)]
    states = [model.data(model.index(r, 1), CellStateRole) for r in range(4)]
    assert shown == ["1", NULL_TEXT, ABSENT_TEXT, ABSENT_TEXT]
    assert states == ["value", "null", "absent", "absent"]


def test_a_stale_answer_is_dropped(app):
    view = FakeView(list(range(20)))
    model, ex = make(app, view)
    model.data(model.index(0, 1))
    app.processEvents()
    model.set_row_index(build_index(view, sort=[SortKey(1, descending=True)]))
    ex.run_all(app)
    assert model.stale_answers == 1
    assert model.data(model.index(0, 1)) == PLACEHOLDER
    app.processEvents()
    ex.run_all(app)
    assert model.data(model.index(0, 1)) == "19"


def test_a_page_of_a_sorted_view_is_read_in_as_few_calls_as_it_can():
    view = CountingView(list(range(300)))
    index = RowIndex(array("I", [205, 3, 4, 5, 206, 100, 6]), 300)
    out = fetch_page(view, index, 0, 7, [1], gap=0)
    assert list(out[1]) == [205, 3, 4, 5, 206, 100, 6]  # back in display order
    assert [c[:2] for c in view.page_calls] == [(3, 7), (100, 101), (205, 207)]
    view.page_calls.clear()
    fetch_page(view, index, 0, 7, [1], gap=8)
    assert [c[:2] for c in view.page_calls] == [(3, 7), (100, 101), (205, 207)]
    view.page_calls.clear()
    fetch_page(view, index, 0, 7, [1], gap=110)
    assert [c[:2] for c in view.page_calls] == [(3, 207)]


def test_group_rows():
    assert group_rows([9, 1, 2, 2, 3, 5], gap=0) == [(1, 4), (5, 6), (9, 10)]
    assert group_rows([9, 1, 2, 3, 5], gap=1) == [(1, 6), (9, 10)]
    assert group_rows([]) == []


def test_the_cache_is_bounded(app):
    view = FakeView(list(range(100)))
    model, ex = make(app, view, max_pages=2)
    for row in (0, 10, 20, 30):
        model.data(model.index(row, 1))
    app.processEvents()
    ex.run_all(app)
    assert len(model.cached_pages()) == 2
    model.set_visible_columns({1})
    assert all(cols <= {1} for cols in model.cached_pages().values())


def test_a_fetch_not_yet_started_holds_no_reader_and_never_reads(app):
    view = CountingView(list(range(20)))
    reader = Reader()
    model, ex = make(app, view, reader=reader)
    model.data(model.index(0, 1))
    app.processEvents()
    model.set_source(FakeView([1, 2]))
    assert reader.released == 1  # nothing was reading the old view
    ex.run_all(app)
    assert view.page_calls == []  # the queued fetch did not start
    assert model.stale_answers == 1


class HeldView(FakeView):
    """A view whose page read holds until the test lets it go."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.entered = threading.Event()
        self.go_on = threading.Event()

    def page(self, *a, **kw):
        self.entered.set()
        assert self.go_on.wait(BOUND)
        return super().page(*a, **kw)


@pytest.mark.parametrize("how", ["close", "set_source"])
def test_a_running_fetch_keeps_its_reader_until_it_returns(app, how):
    view = HeldView(list(range(20)))
    reader = Reader()
    model = TableModel(page_rows=4)
    model.set_source(view, reader=reader)
    model.data(model.index(0, 1))
    assert pump(app, view.entered.is_set)
    t0 = time.monotonic()
    if how == "close":
        model.close()
    else:
        model.set_source(None)
    assert time.monotonic() - t0 < 0.5  # never waits for the read
    assert reader.released == 0  # the read in progress still holds the result
    view.go_on.set()
    assert pump(app, lambda: reader.released == 1)
    model.close()


def test_a_failed_fetch_is_recorded_and_can_be_asked_again(app):
    class Broken(FakeView):
        fail = True

        def page(self, *a, **kw):
            if Broken.fail:
                raise RuntimeError("closed")
            return super().page(*a, **kw)

    model, ex = make(app, Broken([1, 2, 3]))
    model.data(model.index(0, 1))
    app.processEvents()
    ex.run_all(app)
    assert len(model.failures) == 1 and model.pending() == 0
    Broken.fail = False
    model.data(model.index(0, 1))
    app.processEvents()
    ex.run_all(app)
    assert model.data(model.index(0, 1)) == "1"


def test_pages_arrive_from_the_model_own_worker_thread(app):
    main = threading.get_ident()
    threads = set()

    class Watched(FakeView):
        def page(self, *a, **kw):
            threads.add(threading.get_ident())
            return super().page(*a, **kw)

    model = TableModel(page_rows=8)
    try:
        model.set_source(Watched(list(range(50))))
        model.data(model.index(20, 1))
        assert pump(app, lambda: model.data(model.index(20, 1)) == "20")
        assert threads and main not in threads
    finally:
        model.close()


def test_the_model_under_qabstractitemmodeltester(app):
    case = county_case()
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    result = engine.start(case.query).result(timeout=BOUND)
    model = TableModel(page_rows=3)
    try:
        tester = QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Fatal)
        view = result.view()
        model.set_source(view)
        assert model.rowCount() == view.n_rows and model.columnCount() == len(view.columns)
        for r in range(model.rowCount()):
            for c in range(model.columnCount()):
                model.data(model.index(r, c))
        assert pump(app, lambda: model.pending() == 0 and len(model.cached_pages()) == 3)
        name_col = next(c.index for c in view.columns if c.name == "NAME")
        assert model.data(model.index(0, name_col)) == view.page(0, 1).rows[0][name_col]
        model.set_row_index(build_index(view, sort=[SortKey("NAME", descending=True)]))
        for r in range(model.rowCount()):
            model.data(model.index(r, name_col))
        assert pump(app, lambda: model.pending() == 0 and model.data(model.index(0, name_col)) != "…")
        names = [model.data(model.index(r, name_col)) for r in range(model.rowCount())]
        assert names == sorted(names, reverse=True)
        assert model.headerData(name_col, Qt.Orientation.Horizontal) == "NAME"
        model.set_source(None)
        assert model.rowCount() == 0
        del tester
    finally:
        model.close()
        result.close()
        engine.close(timeout=5)


def test_close_lets_go_of_the_reader_even_with_a_fetch_in_flight(app):
    reader = Reader()
    model, ex = make(app, FakeView(list(range(20))), reader=reader)
    model.data(model.index(0, 1))
    app.processEvents()
    assert len(ex.calls) == 1
    model.close()
    assert reader.released == 1
    ex.run_all(app)  # the late answer is never read
    assert reader.released == 1 and model.rowCount() == 0


# --------------------------------------------------------------------------
# Wiring with a real controller and a real result
# --------------------------------------------------------------------------


@pytest.fixture
def tab(app):
    """A controller whose run has finished, driven by draining by hand."""
    from cendat.contracts import RunState

    case = county_case({f"{s:02d}": ["001", "003", "005"] for s in range(1, 12)})
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    ctl = TabController(engine, lambda: None)
    ctl.start(case.query)
    assert ctl.run.wait(BOUND)
    deadline = time.monotonic() + BOUND
    while ctl.last_state is None and time.monotonic() < deadline:
        ctl.drain()
    assert ctl.last_state == RunState.COMPLETED
    yield ctl
    ctl.close()
    engine.close(timeout=5)


def drain_until_job(ctl, binding, job, app):
    deadline = time.monotonic() + BOUND
    while time.monotonic() < deadline:
        update = ctl.drain()
        binding.on_update(update)
        app.processEvents()
        if job in update.jobs:
            return update
        time.sleep(0.002)
    raise AssertionError("the job did not end in time")


def names_shown(model, app, col):
    for r in range(model.rowCount()):
        model.data(model.index(r, col))
    assert pump(app, lambda: model.pending() == 0 and all(
        model.data(model.index(r, col)) != PLACEHOLDER for r in range(model.rowCount())))
    return [model.data(model.index(r, col)) for r in range(model.rowCount())]


def test_sort_and_filter_end_to_end(tab, app):
    model = TableModel(page_rows=8)
    binding = TableBinding(tab, model)
    try:
        binding.show()
        view = model.view
        name_col = next(c.index for c in view.columns if c.name == "NAME")
        state_col = next(c.index for c in view.columns if c.name == "state")
        job = binding.order(sort=[SortKey("NAME", descending=True)],
                            filters=[RowFilter("state", lambda v: v in ("01", "02"))])
        drain_until_job(tab, binding, job, app)
        assert model.rowCount() == 6 and binding.dropped == 0
        names = names_shown(model, app, name_col)
        assert names == sorted(names, reverse=True)
        assert {model.data(model.index(r, state_col)) for r in range(6)} <= {"01", "02"}
    finally:
        binding.hide()
        model.close()


def test_an_older_ordering_and_one_for_another_view_are_dropped(tab, app):
    model = TableModel(page_rows=8)
    binding = TableBinding(tab, model)
    try:
        binding.show()
        n = model.rowCount()
        first = binding.order(sort=[SortKey("NAME")])
        second = binding.order(filters=[RowFilter("state", lambda v: v == "01")])
        assert first.cancelled
        for job in (first, second):
            assert job.done.wait(BOUND)
        drain_until_job(tab, binding, second, app)
        update = tab.drain()
        binding.on_update(update)
        assert model.rowCount() == 3  # the second ordering, not the first
        # The model is given another view (another result, or the same one
        # shown again) while an ordering builds: its answer is dropped.
        third = binding.order(sort=[SortKey("NAME")])
        assert third.done.wait(BOUND)
        model.set_source(tab.result.view(), reader=tab.acquire())
        drain_until_job(tab, binding, third, app)
        assert model.rowCount() == n and model.row_index.is_identity
        assert binding.dropped >= 2
    finally:
        binding.hide()
        model.close()


def test_cancel_while_the_index_builds(tab, app):
    model = TableModel(page_rows=8)
    binding = TableBinding(tab, model)
    entered, go_on = threading.Event(), threading.Event()

    def keep(value):
        entered.set()
        go_on.wait(BOUND)
        return True

    try:
        binding.show()
        before = model.row_index
        job = binding.order(filters=[RowFilter("state", keep)])
        assert entered.wait(BOUND)
        t0 = time.monotonic()
        binding.cancel_order()
        assert time.monotonic() - t0 < 0.5
        go_on.set()
        assert job.done.wait(BOUND)
        drain_until_job(tab, binding, job, app)
        assert isinstance(job.error, IndexCancelled)
        assert model.row_index is before and binding.failures == []
        assert tab.readers() == 1  # the model's own reader; the job's is gone
    finally:
        go_on.set()
        binding.hide()
        model.close()


def test_release_if_idle_is_refused_while_the_model_holds_its_reader(tab, app):
    model = TableModel(page_rows=8)
    binding = TableBinding(tab, model)
    try:
        binding.show()
        names_shown(model, app, 4)
        assert tab.readers() == 1
        assert tab.release_if_idle() is False
        result = tab.result
        assert not result.closed
        binding.hide()
        assert tab.readers() == 0
        assert tab.release_if_idle() is True and result.closed
    finally:
        model.close()


class WideView(FakeView):
    """Forty columns of numbers."""

    def __init__(self, n_rows=50, n_cols=40):
        from cendat.contracts import Column

        self.n_rows = n_rows
        self.columns = tuple(Column(index=j, name=f"c{j}", role="measure", effective_type="int", declared_type="int")
                             for j in range(n_cols))

    def column_sources(self, which):
        return ((0, self.columns[which]),)

    def page(self, start, stop, *, columns=None, typed=False):
        from cendat.contracts import Page

        cols = list(range(len(self.columns))) if columns is None else list(columns)
        stop = min(stop, self.n_rows)
        rows = tuple(tuple(r * 100 + j for j in cols) for r in range(start, stop))
        return Page(start=start, stop=stop, columns=tuple(self.columns[j] for j in cols), rows=rows)


def test_the_table_tells_the_model_which_columns_are_visible(app):
    model = TableModel(page_rows=16)
    table = Table()
    try:
        table.setModel(model)
        table.horizontalHeader().setDefaultSectionSize(100)
        table.verticalHeader().hide()
        table.resize(420, 300)
        table.show()  # offscreen: nothing is drawn on a screen
        model.set_source(WideView())
        assert pump(app, lambda: model._visible is not None and min(model._visible) == 0)
        first = set(model._visible)
        assert 3 <= len(first) <= 6 and max(first) < 10
        assert pump(app, lambda: model.pending() == 0 and model.cached_pages())
        assert all(cols <= first for cols in model.cached_pages().values())
        table.horizontalScrollBar().setValue(table.horizontalScrollBar().maximum())
        assert pump(app, lambda: max(model._visible) == 39)
        assert min(model._visible) > 30
        table.scrollToTop()
        assert pump(app, lambda: model.pending() == 0 and all(39 in c for c in model.cached_pages().values()))
        table.resize(1000, 300)
        assert pump(app, lambda: len(model._visible) >= 9)
    finally:
        table.close()
        model.close()
