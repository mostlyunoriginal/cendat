"""The table over the engine's own reads (one read by position for a page
of a sorted table, the engine's ordering, identifiers in bulk), and the
model's runner: injected, and no page left counted as sent by a fetch that
never ran."""

import threading
from array import array
from concurrent.futures import Future, ThreadPoolExecutor

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication  # noqa: E402

from cendat.engine import Credential  # noqa: E402
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, county_case  # noqa: E402

from cendat_gui.rowindex import IndexCancelled, RowFilter, RowIndex, SortKey, build_index  # noqa: E402
from cendat_gui.table_model import PLACEHOLDER, PageFetcher, TableModel, fetch_page  # noqa: E402

from .test_rowindex import FakeView  # noqa: E402
from .test_table_model import Reader, pump  # noqa: E402

STATES = {"10": ["001", "003", "005"], "44": ["001", "003", "005", "007", "009"], "24": ["001", "003", "005", "510"]}


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication(["cendat-test"])


@pytest.fixture
def result():
    case = county_case(STATES)
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    result = engine.start(case.query).result(timeout=10)
    yield result
    result.close()
    engine.close(timeout=5)


class Plain:
    """The view without its reads by position and ordering: what the app
    does for a view that does not offer them."""

    def __init__(self, view):
        self._view = view

    def __getattr__(self, name):
        if name in ("take", "order"):
            raise AttributeError(name)
        return getattr(self._view, name)


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------


def test_a_page_of_a_sorted_table_is_one_read_by_position(result):
    view = result.view()
    calls = []
    original = view.take

    def take(*a, **kw):
        calls.append(a)
        return original(*a, **kw)

    view.take = take
    index = RowIndex(array("I", [9, 0, 4, 4, 11, 2]), view.n_rows)
    columns = list(range(len(view.columns)))
    got = fetch_page(view, index, 0, 6, columns)
    assert len(calls) == 1
    assert got == fetch_page(Plain(view), index, 0, 6, columns)
    assert fetch_page(view, RowIndex.identity(view.n_rows), 2, 5, columns) == fetch_page(
        Plain(view), RowIndex.identity(view.n_rows), 2, 5, columns)
    assert len(calls) == 1  # a run of consecutive rows is still one page


@pytest.mark.parametrize("sort, filters", [
    ([SortKey("NAME")], ()),
    ([SortKey("state", descending=True), SortKey(4)], ()),
    ([SortKey("GEO_ID", descending=True)], [RowFilter("state", lambda v: v != "44")]),
])
def test_the_order_is_the_engines_and_equals_the_apps_own(result, sort, filters):
    view = result.view()
    calls = []
    original = view.order

    def order(*a, **kw):
        calls.append(a)
        return original(*a, **kw)

    view.order = order
    mine = build_index(view, sort=sort, filters=filters)
    theirs = build_index(Plain(view), sort=sort, filters=filters)
    assert len(calls) == 1 and mine.positions.typecode == "I"
    assert list(mine.positions) == list(theirs.positions) and mine.source_rows == view.n_rows


def test_a_cancelled_engine_ordering_is_an_index_cancel(result):
    from cendat.engine import CancelToken

    token = CancelToken()
    token.cancel()
    with pytest.raises(IndexCancelled):
        build_index(result.view(), sort=[SortKey("NAME")], cancel=token)


def test_the_model_names_its_rows_for_the_map(app, result):
    view = result.view()
    model = TableModel(executor=lambda fn: fn(), page_rows=4)
    index = build_index(view, sort=[SortKey("NAME", descending=True)])
    model.set_source(view, index)
    assert model.row_ids([0, 3, 0]) == tuple(view.row_id(index.source(r)) for r in (0, 3, 0))
    model.close()


# --------------------------------------------------------------------------
# The runner
# --------------------------------------------------------------------------


class GatedRunner:
    """A runner the test drives: ``submit`` queues and returns a future;
    nothing runs until the test says so."""

    def __init__(self, refuse=False):
        self.queue = []
        self.refuse = refuse

    def submit(self, fn):
        if self.refuse:
            raise RuntimeError("no capacity")
        future = Future()
        self.queue.append((future, fn))
        return future

    def run_all(self):
        queue, self.queue = self.queue, []
        for future, fn in queue:
            if future.set_running_or_notify_cancel():
                future.set_result(fn())

    def cancel_all(self):
        for future, _fn in self.queue:
            future.cancel()


class CountingSource(FakeView):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.page_calls = 0

    def page(self, *a, **kw):
        self.page_calls += 1
        return super().page(*a, **kw)


def ask(app, model, row=0, col=1):
    model.data(model.index(row, col))
    app.processEvents()  # the dispatch runs: the request is submitted


def test_refused_at_submit_leaves_nothing_sent_and_asks_again(app):
    runner = GatedRunner(refuse=True)
    view = CountingSource(list(range(20)))
    reader = Reader()
    model = TableModel(executor=runner, page_rows=4)
    model.set_source(view, reader=reader)
    changed = []
    model.dataChanged.connect(lambda *a: changed.append(a))
    ask(app, model)
    assert model.sent_columns(0) == set() and model.pending() == 0 and model.requests_dropped == 1
    runner.refuse = False
    ask(app, model)
    assert len(runner.queue) == 1  # asked again
    runner.run_all()
    assert pump(app, lambda: model.data(model.index(0, 1)) == "0")
    assert view.page_calls == 1 and len(changed) == 1
    model.close()
    assert reader.released == 1


def test_cancelled_before_it_starts_leaves_nothing_sent(app):
    runner = GatedRunner()
    view = CountingSource(list(range(20)))
    reader = Reader()
    model = TableModel(executor=runner, page_rows=4)
    model.set_source(view, reader=reader)
    changed = []
    model.dataChanged.connect(lambda *a: changed.append(a))
    ask(app, model)
    assert model.sent_columns(0)
    runner.cancel_all()
    assert pump(app, lambda: not model.sent_columns(0))
    runner.run_all()  # the cancelled fetch never runs
    app.processEvents()
    assert view.page_calls == 0 and changed == [] and model.data(model.index(0, 1)) == PLACEHOLDER
    app.processEvents()
    assert len(runner.queue) == 1  # the page is asked for again
    runner.run_all()
    assert pump(app, lambda: model.data(model.index(0, 1)) == "0")
    model.close()
    assert reader.released == 1


def test_shut_down_while_queued_leaves_nothing_sent(app):
    gate = threading.Event()
    pool = ThreadPoolExecutor(max_workers=1)
    pool.submit(gate.wait, 10)  # the pool's one worker is busy: the fetch stays queued
    view = CountingSource(list(range(20)))
    reader = Reader()
    model = TableModel(executor=pool, page_rows=4)
    model.set_source(view, reader=reader)
    ask(app, model)
    assert model.sent_columns(0)
    pool.shutdown(wait=False, cancel_futures=True)
    gate.set()
    assert pump(app, lambda: not model.sent_columns(0))
    assert view.page_calls == 0 and model.data(model.index(0, 1)) == PLACEHOLDER
    model.close()
    assert reader.released == 1


def test_the_models_own_fetcher_cancels_what_is_queued_when_it_closes():
    fetcher = PageFetcher()
    gate = threading.Event()
    fetcher.submit(lambda: gate.wait(10))
    queued = fetcher.submit(lambda: None)
    fetcher.close()
    gate.set()
    assert queued.cancelled()
    with pytest.raises(RuntimeError):
        fetcher.submit(lambda: None)


@pytest.mark.parametrize("move", ["source", "order"])
def test_a_fetch_completed_after_the_model_moved_on_is_dropped(app, move):
    runner = GatedRunner()
    view = CountingSource(list(range(20)))
    reader = Reader()
    model = TableModel(executor=runner, page_rows=4)
    model.set_source(view, reader=reader)
    ask(app, model)
    old = runner.queue[:]
    runner.queue.clear()
    if move == "source":
        model.set_source(CountingSource(list(range(5))))
    else:
        model.set_row_index(build_index(view, sort=[SortKey(1, descending=True)]))
    ask(app, model)  # the current view's page is sent
    assert model.sent_columns(0)
    for future, fn in old:  # the old fetch: cancelled by the move, or run if it had started
        if future.set_running_or_notify_cancel():
            future.set_result(fn())
    app.processEvents()
    assert model.sent_columns(0)  # the current view's pending state is untouched
    assert model.stale_answers >= 1 and view.page_calls == 0
    runner.run_all()
    assert pump(app, lambda: model.data(model.index(0, 1)) != PLACEHOLDER)
    model.close()
    assert reader.released == 1


def test_a_fetch_that_started_before_the_move_still_ends_its_read_once(app):
    """A fetch already running when the model moves on: its answer is dropped
    by identity, and the reader is released exactly once, after it."""
    runner = GatedRunner()
    entered, go_on = threading.Event(), threading.Event()

    class Held(CountingSource):
        def page(self, *a, **kw):
            entered.set()
            assert go_on.wait(10)
            return super().page(*a, **kw)

    view = Held(list(range(20)))
    reader = Reader()
    model = TableModel(executor=runner, page_rows=4)
    model.set_source(view, reader=reader)
    ask(app, model)
    (future, fn), = runner.queue
    assert future.set_running_or_notify_cancel()
    worker = threading.Thread(target=lambda: future.set_result(fn()))
    worker.start()
    assert entered.wait(10)
    model.set_source(None)
    assert reader.released == 0
    go_on.set()
    worker.join(10)
    assert pump(app, lambda: reader.released == 1)
    assert model.stale_answers == 1
    model.close()
    assert reader.released == 1


# --------------------------------------------------------------------------
# Nothing that grows with the result on the window's thread
# --------------------------------------------------------------------------


class Recording:
    """A view double of several hundred columns that records the thread of
    every method called on it."""

    def __init__(self, n_cols=600, n_rows=40):
        from cendat.contracts import Column

        self.calls = []
        self.n_rows = n_rows
        self.columns = (Column(index=0, name="product", role="context"),) + tuple(
            Column(index=j, name=f"c{j}", effective_type="string") for j in range(1, n_cols))

    def _record(self, name):
        self.calls.append((name, threading.get_ident()))

    def column_sources(self, which):
        self._record("column_sources")
        return ((0, self.columns[which]), (1, None)) if which % 2 else ((0, self.columns[which]), (1, self.columns[which]))

    def page(self, start, stop, *, columns=None, typed=False):
        from cendat.contracts import Page

        self._record("page")
        cols = list(columns)
        rows = tuple(tuple(f"{r}:{j}" for j in cols) for r in range(start, stop))
        return Page(start=start, stop=stop, columns=tuple(self.columns[j] for j in cols), rows=rows)

    def present(self, which, start=0, stop=None):
        self._record("present")
        stop = self.n_rows if stop is None else stop
        half = self.n_rows // 2
        return tuple(r < half or which % 2 == 0 for r in range(start, stop))


def test_set_source_makes_no_call_on_a_wide_view_and_pages_ask_on_the_worker(app):
    window = threading.get_ident()
    view = Recording()
    model = TableModel(page_rows=8)  # its own fetch worker
    try:
        model.set_source(view, reader=Reader())
        assert view.calls == []  # nothing asked of the view on the window's thread
        assert model.rowCount() == 40 and model.columnCount() == 600
        model.set_visible_columns({1, 2})
        model.data(model.index(30, 1))
        assert pump(app, lambda: model.data(model.index(30, 1)) not in (PLACEHOLDER,))
        assert view.calls and all(thread != window for _, thread in view.calls)
        assert model.data(model.index(30, 1)) == "—" and model.data(model.index(30, 2)) == "30:2"
        asked = sum(1 for name, _ in view.calls if name == "column_sources")
        assert asked <= 3  # only the columns a page needed, not all 600
        model.data(model.index(31, 1))
        model.data(model.index(1, 2))
        assert pump(app, lambda: model.data(model.index(1, 2)) == "1:2")
        assert sum(1 for name, _ in view.calls if name == "column_sources") == asked  # cached
    finally:
        model.close()


def test_the_table_binding_is_gone():
    import cendat_gui.table_model as table_model

    assert not hasattr(table_model, "TableBinding")


# --------------------------------------------------------------------------
# One wake-up does a bounded amount of work
# --------------------------------------------------------------------------


class Ticking:
    """A clock that moves half a millisecond each time it is read."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 0.0005
        return self.now


def backlog(app, n_pages, *, max_pages=8):
    from cendat_gui import table_model

    calls = []
    view = CountingSource(list(range(n_pages)))
    model = TableModel(executor=calls.append, page_rows=1, max_pages=max_pages, clock=Ticking())
    model.set_source(view, reader=Reader())
    for row in range(n_pages):
        model.data(model.index(row, 1))
    app.processEvents()  # the dispatch: one fetch a page, none run yet
    assert len(calls) == n_pages
    return model, calls, table_model


def test_a_backlog_is_emptied_over_several_wake_ups_each_within_its_budget(app):
    model, calls, table_model = backlog(app, 300)
    for fn in calls:
        fn()  # every page arrives before the window's thread drains any
    assert len(model._arrivals) == 300
    sizes = []
    for _ in range(200):
        app.processEvents()
        sizes.append(len(model.cached_pages()))
        if not model._arrivals:
            break
    assert not model._arrivals and model.pending() == 0
    turns = [t for t in model.drain_turns if t[0]]
    assert len(turns) >= 300 // table_model.DRAIN_PAGES
    assert all(pages <= table_model.DRAIN_PAGES for pages, _ in turns)
    assert all(seconds <= table_model.DRAIN_SECONDS + 0.0015 for _, seconds in model.drain_turns)
    assert sum(pages for pages, _ in model.drain_turns) == 300  # each page once
    assert max(sizes) <= 8  # the cache bound holds throughout
    assert model.data(model.index(299, 1)) == "299"
    model.close()


def test_stale_arrivals_do_not_count_against_the_pages_of_a_wake_up(app):
    model, calls, table_model = backlog(app, 100)
    for fn in calls:
        fn()
    model.set_source(CountingSource(list(range(5))), reader=Reader())  # every arrival is now for another view
    for _ in range(50):
        app.processEvents()
    assert not model._arrivals and model.stale_answers == 100
    assert all(pages == 0 for pages, _ in model.drain_turns)
    model.close()


def test_an_arrival_while_the_continuation_is_armed_is_handled_without_a_second_one(app):
    model, calls, table_model = backlog(app, table_model_pages() + 2, max_pages=64)
    held = calls.pop()  # one fetch held back: it lands while the continuation is armed
    for fn in calls:
        fn()
    wakeup = model._wakeup
    original = wakeup.request
    armed = []

    def request():
        if not armed:
            armed.append(True)
            held()  # the worker's arrival and its own wake-up request land first
        original()

    wakeup.request = request
    drains_before = wakeup.drains
    for _ in range(10):
        app.processEvents()
    assert armed and not model._arrivals
    assert wakeup.drains - drains_before == 2  # the first turn and exactly one continuation
    assert sum(pages for pages, _ in model.drain_turns) == table_model_pages() + 2
    model.close()


def table_model_pages():
    from cendat_gui import table_model

    return table_model.DRAIN_PAGES
