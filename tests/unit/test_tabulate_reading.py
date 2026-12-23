"""How ``cendat.tabulate`` reads a result: in typed batches of the columns
it needs, stopping at a cancel or a close between batches, reporting
progress on the calling thread at a bounded rate, with memory that grows
with the categories and not with the rows.

Interleavings are set up with callbacks the tabulation makes between
batches and with a clock the test drives; nothing waits on time.
"""

from __future__ import annotations

import threading
import tracemalloc

import pytest

from cendat.contracts import OperationCancelled, RunStateError
from cendat.contracts import errors as E
from cendat.engine import CancelToken

from tabulate_kit import S, make  # noqa: F401  (make is a fixture)

SEVEN = [(1, "x"), (2, "y"), (1, "x"), (3, "x"), (2, "y"), (1, "y"), (3, "x")]


@pytest.fixture
def tab(monkeypatch):
    """The module, reading two rows a batch, with a clock that moves one
    second each time it is read (so every batch may report progress)."""
    import cendat.tabulate as module

    ticks = iter(range(10**6))
    monkeypatch.setattr(module, "BATCH_ROWS", 2)
    monkeypatch.setattr(module, "_clock", lambda: float(next(ticks)))
    return module


def test_progress_is_reported_after_batches_and_at_the_end_on_the_calling_thread(make, tab):
    r = make(S("A:int T:string", SEVEN))
    calls = []
    t = tab.tabulate(r, "A", progress=lambda done, total: calls.append((done, total, threading.get_ident())))
    # 7 rows in batches of 2: 2, 4, 6, 7. The last batch already said 7 of 7.
    assert [(d, n) for d, n, _ in calls] == [(2, 7), (4, 7), (6, 7), (7, 7)]
    assert {ident for _, _, ident in calls} == {threading.get_ident()}
    assert t.rows[0][:2] == (1, 3)


def test_progress_is_called_at_most_once_per_interval(make, monkeypatch, tab):
    r = make(S("A:int T:string", SEVEN))
    now = [0.0]

    def clock():
        now[0] += 0.03  # each batch takes 0.03 s by this clock
        return now[0]

    monkeypatch.setattr(tab, "_clock", clock)
    calls = []
    tab.tabulate(r, "A", progress=lambda done, total: calls.append(done))
    # batches end at 0.03 (2 rows: the first, reported), 0.06 (4 rows: only
    # 0.03 s later), 0.09 (6 rows: 0.06 s after the last report: reported)
    # and 0.12 (7 rows: 0.03 s later); then the final report of 7.
    assert calls == [2, 6, 7]
    assert tab.PROGRESS_INTERVAL == 0.05


def test_an_empty_result_reports_zero_of_zero_once(make, tab):
    r = make(S("A:int", []))
    calls = []
    t = tab.tabulate(r, "A", progress=lambda done, total: calls.append((done, total)))
    assert t.rows == () and calls == [(0, 0)]


def test_a_cancel_between_two_batches_stops_with_the_cancellation_error(make, tab):
    r = make(S("A:int T:string", SEVEN))
    token = CancelToken()
    seen = []

    def progress(done, total):
        seen.append(done)
        if done == 4:
            token.cancel()  # between the second and the third batch

    with pytest.raises(OperationCancelled) as info:
        tab.tabulate(r, "A", cancel=token, progress=progress)
    assert info.value.codes == (E.OPERATION_CANCELLED,)
    assert seen == [2, 4]  # the third batch was never read


def test_a_token_already_cancelled_reads_nothing(make, tab):
    r = make(S("A:int", [(1,)]))
    token = CancelToken()
    token.cancel()
    calls = []
    with pytest.raises(OperationCancelled):
        tab.tabulate(r, "A", cancel=token, progress=lambda d, n: calls.append(d))
    assert calls == []


def test_anything_with_a_cancelled_flag_can_cancel(make, tab):
    r = make(S("A:int T:string", SEVEN))

    class Flag:
        def __init__(self):
            self.checks = 0

        @property
        def cancelled(self):
            self.checks += 1
            return self.checks > 2  # false before batches 1 and 2, true before batch 3

    flag = Flag()
    with pytest.raises(OperationCancelled):
        tab.tabulate(r, "A", cancel=flag)
    assert flag.checks == 3


def test_a_cancel_after_the_last_batch_still_returns_nothing(make, tab):
    r = make(S("A:int T:string", SEVEN))
    token = CancelToken()

    def progress(done, total):
        if done == total:
            token.cancel()

    with pytest.raises(OperationCancelled):
        tab.tabulate(r, "A", cancel=token, progress=progress)


def test_a_close_between_batches_raises_and_returns_nothing(make, tab):
    r = make(S("A:int T:string", SEVEN))
    seen = []

    def progress(done, total):
        seen.append(done)
        if done == 2:
            r.close()

    with pytest.raises(RunStateError) as info:
        tab.tabulate(r, "A", progress=progress)
    assert info.value.codes == (E.RUN_BAD_STATE,) and seen == [2]


def test_a_close_after_the_last_batch_raises_too(make, tab):
    r = make(S("A:int T:string", SEVEN))

    def progress(done, total):
        if done == total:
            r.close()

    with pytest.raises(RunStateError):
        tab.tabulate(r, "A", progress=progress)


def test_an_exception_from_progress_ends_the_tabulation(make, tab):
    r = make(S("A:int", [(1,)]))

    def progress(done, total):
        raise KeyError("front end")

    with pytest.raises(KeyError):
        tab.tabulate(r, "A", progress=progress)


class Spy:
    """A result whose views record how they are read."""

    def __init__(self, result):
        self._result = result
        self.reads = []

    @property
    def sets(self):
        return self._result.sets

    @property
    def closed(self):
        return self._result.closed

    def view(self, sets=None):
        spy = self
        real = self._result.view(sets)

        class View:
            columns = real.columns
            n_rows = real.n_rows

            def column_sources(self, which):
                return real.column_sources(which)

            def batches(self, size=10_000, *, columns=None, typed=False):
                spy.reads.append((size, tuple(real.columns[j].name for j in columns), typed))
                return real.batches(size, columns=columns, typed=typed)

        return View()


def test_rows_are_read_typed_in_batches_of_only_the_columns_needed(make):
    import cendat.tabulate as module

    r = make(S("A:int T:string W:float X:int Y:string", [(1, "x", 1.5, 7, "q")]))
    spy = Spy(r)
    module.tabulate(spy, "A", strat_by="T", weight_var="W", where="X > 0")
    assert spy.reads == [(module.BATCH_ROWS, ("T", "A", "W", "X"), True)]
    spy.reads.clear()
    module.tabulate(spy, "A", weight_var="A", where="A > 0")  # a column used three ways is read once
    assert spy.reads == [(module.BATCH_ROWS, ("A",), True)]


def _peak(fn):
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_memory_grows_with_the_categories_not_with_the_rows(make, monkeypatch):
    import cendat.tabulate as module

    monkeypatch.setattr(module, "BATCH_ROWS", 200)
    few = make(S("A:int W:float", [(i % 5, 1.5) for i in range(1_000)]))
    many = make(S("A:int W:float", [(i % 5, 1.5) for i in range(20_000)]))
    small = _peak(lambda: module.tabulate(few, "A", weight_var="W", where="A >= 0"))
    large = _peak(lambda: module.tabulate(many, "A", weight_var="W", where="A >= 0"))
    # Twenty times the rows, the same five categories: the peak is that of
    # one batch and the table, not of the rows (20,000 rows of two cells
    # would take well over a megabyte).
    assert large < small * 2 + 64 * 1024, (small, large)
