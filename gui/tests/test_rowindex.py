"""Sort and filter as packed row positions."""

import threading

import pytest

from cendat.contracts import Column, Page
from cendat.engine import CancelToken, Credential
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, county_case

from cendat_gui.rowindex import ABSENT, IndexCancelled, RowFilter, RowIndex, SortKey, build_index, read_column


class FakeView:
    """A table view of two stacked sets: column ``x`` is in the first set
    only, so the second set's rows lack it (absent, not null)."""

    def __init__(self, first, second=(), *, xs=None, on_read=None):
        self.first = list(first)
        self.second = list(second)
        self.n_rows = len(self.first) + len(self.second)
        self.columns = (
            Column(index=0, name="product", role="context"),
            Column(index=1, name="x", role="measure", declared_type="int", effective_type="int"),
            Column(index=2, name="name", role="name"),
        )
        self.reads = []
        self.on_read = on_read
        self.names = [f"n{i}" for i in range(self.n_rows)]

    def _index(self, which):
        if isinstance(which, int):
            return which
        return next(c.index for c in self.columns if c.name == which)

    def column_sources(self, which):
        j = self._index(which)
        if j == 1:
            return ((0, self.columns[1]), (1, None))
        return ((0, None), (1, None)) if j == 0 else ((0, self.columns[2]), (1, self.columns[2]))

    def column(self, which, start=0, stop=None, *, typed=False):
        j = self._index(which)
        stop = self.n_rows if stop is None else min(stop, self.n_rows)
        self.reads.append((j, start, stop))
        if self.on_read:
            self.on_read()
        if j == 1:
            cells = self.first + [None] * len(self.second)
        elif j == 2:
            cells = self.names
        else:
            cells = ["acs/acs5"] * self.n_rows
        return tuple(cells[start:stop])

    def present(self, which, start=0, stop=None):
        j = self._index(which)
        stop = self.n_rows if stop is None else min(stop, self.n_rows)
        flags = [True] * len(self.first) + [j != 1] * len(self.second)
        return tuple(flags[start:stop])

    def page(self, start, stop, *, columns=None, typed=False):
        cols = list(range(3)) if columns is None else [self._index(c) for c in columns]
        stop = min(stop, self.n_rows)
        data = [self.column(j, start, stop) for j in cols]
        rows = tuple(zip(*data)) if cols else ((),) * (stop - start)
        return Page(start=start, stop=stop, columns=tuple(self.columns[j] for j in cols), rows=rows)


def positions(index):
    return list(index.sources(0, len(index)))


def test_no_sort_and_no_filter_is_the_identity_and_costs_nothing():
    view = FakeView([3, 1, 2])
    index = build_index(view)
    assert index.is_identity and index.nbytes == 0 and positions(index) == [0, 1, 2]
    assert view.reads == []


def test_positions_are_four_bytes_a_row():
    index = build_index(FakeView([5, 4, 3, 2, 1]), sort=[SortKey(1)])
    assert index.positions.itemsize == 4 and index.nbytes == 20


def test_the_sort_is_stable_and_puts_nulls_then_absent_cells_last():
    view = FakeView([2, None, 1, 2, 1, None], second=[0, 0])
    index = build_index(view, sort=[SortKey("x")])
    assert positions(index) == [2, 4, 0, 3, 1, 5, 6, 7]


def test_descending_keeps_equal_rows_in_order_and_missing_values_last():
    view = FakeView([2, None, 1, 2, 1, None], second=[0])
    index = build_index(view, sort=[SortKey("x", descending=True)])
    assert positions(index) == [0, 3, 2, 4, 1, 5, 6]


@pytest.mark.parametrize("descending", [False, True])
def test_a_sort_in_many_steps_equals_one_stable_sort(descending):
    import random

    rng = random.Random(11)
    values = [None if rng.random() < 0.05 else rng.randrange(40) for _ in range(5000)]
    index = build_index(FakeView(values), sort=[SortKey(1, descending=descending)], piece=300, run=100)
    valued = [i for i, v in enumerate(values) if v is not None]
    expected = sorted(valued, key=values.__getitem__, reverse=descending)
    expected += [i for i, v in enumerate(values) if v is None]
    assert positions(index) == expected


def test_a_sort_in_many_steps_of_text_and_of_one_repeated_value():
    import random

    rng = random.Random(5)
    words = [rng.choice(["b", "a", "c", "ab", ""]) for _ in range(2000)]
    view = FakeView([0] * 2000)
    view.names = words
    assert positions(build_index(view, sort=[SortKey("name")], run=50)) == sorted(range(2000), key=words.__getitem__)
    assert positions(build_index(view, sort=[SortKey("x")], run=50)) == list(range(2000))


def test_several_keys_sort_by_the_first_then_the_next():
    view = FakeView([1, 2, 1, 2])
    view.names = ["b", "a", "a", "b"]
    index = build_index(view, sort=[SortKey("x"), SortKey("name", descending=True)])
    assert positions(index) == [0, 2, 3, 1]


def test_a_filter_sees_absent_cells_as_absent_not_null():
    view = FakeView([1, None, 3], second=[9, 9])
    seen = []
    keep_missing = build_index(view, filters=[RowFilter("x", lambda v: seen.append(v) or v is None)])
    assert positions(keep_missing) == [1]
    assert seen.count(ABSENT) == 2 and seen.count(None) == 1
    keep_absent = build_index(view, filters=[RowFilter("x", lambda v: v is ABSENT)])
    assert positions(keep_absent) == [3, 4]


def test_filter_then_sort():
    view = FakeView([5, 1, 4, 2, 3])
    index = build_index(view, sort=[SortKey(1, descending=True)], filters=[RowFilter(1, lambda v: v is not None and v > 1)])
    assert positions(index) == [0, 2, 4, 3]
    assert index.source_rows == 5 and len(index) == 4


def test_numbers_and_text_in_one_column_never_compare_with_each_other():
    view = FakeView([3, "b", 1, "a"])
    index = build_index(view, sort=[SortKey(1)])
    assert positions(index) == [2, 0, 3, 1]


def test_the_view_is_read_in_bounded_pieces():
    view = FakeView(list(range(1000, 0, -1)))
    build_index(view, sort=[SortKey(1)], piece=100)
    reads = [r for r in view.reads if r[0] == 1]
    assert len(reads) == 10 and all(b - a <= 100 for _, a, b in reads)


def test_a_cancel_is_answered_between_pieces():
    token = CancelToken()
    count = {"n": 0}

    def on_read():
        count["n"] += 1
        if count["n"] == 3:
            token.cancel()

    view = FakeView(list(range(1000)), on_read=on_read)
    with pytest.raises(IndexCancelled):
        build_index(view, sort=[SortKey(1)], cancel=token, piece=100)
    assert count["n"] == 3  # nothing more was read once cancelled


def test_a_cancel_is_answered_between_sort_runs():
    token = CancelToken()

    class Key(int):
        calls = 0

        def __lt__(self, other):
            Key.calls += 1
            if Key.calls == 50:
                token.cancel()
            return int(self) < int(other)

    view = FakeView([Key(v) for v in range(1000, 0, -1)])
    with pytest.raises(IndexCancelled):
        build_index(view, sort=[SortKey(1)], cancel=token, piece=1000, run=100)


def test_a_build_on_a_worker_thread_can_be_cancelled_from_another():
    started, go = threading.Event(), threading.Event()

    def on_read():
        started.set()
        go.wait(5)

    token = CancelToken()
    view = FakeView(list(range(500)), on_read=on_read)
    out = {}

    def work():
        try:
            out["index"] = build_index(view, sort=[SortKey(1)], cancel=token, piece=100)
        except IndexCancelled:
            out["cancelled"] = True

    t = threading.Thread(target=work)
    t.start()
    assert started.wait(5)
    token.cancel()
    go.set()
    t.join(5)
    assert out == {"cancelled": True}


def test_row_index_bounds():
    index = RowIndex.identity(3)
    assert list(index.sources(-5, 10)) == [0, 1, 2] and index.sources(2, 1) == ()
    with pytest.raises(IndexError):
        index.source(3)


def test_read_column_marks_absent_cells():
    view = FakeView([1, None], second=[7])
    assert read_column(view, "x") == [1, None, ABSENT]
    assert read_column(view, "product") == ["acs/acs5"] * 3


def test_over_a_real_result_sort_by_a_measure():
    case = county_case()
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        result = engine.start(case.query).result(timeout=10)
        view = result.view()
        name = case.query.targets[0].measures.names[0]
        index = build_index(view, sort=[SortKey(name, descending=True)])
        values = [view.column(name, typed=True)[i] for i in positions(index)]
        assert values == sorted(values, reverse=True) and len(values) == view.n_rows
        result.close()
    finally:
        engine.close(timeout=5)


# --------------------------------------------------------------------------
# What a sort and a filter hold, and what is refused before anything is held
# --------------------------------------------------------------------------


class OneByOne:
    """Stands in for ``range`` in the module: walking many of its numbers
    fails at once, so code that lists every row fails instead of filling
    memory."""

    def __init__(self, *_bounds):
        pass

    def __iter__(self):
        for k in range(100_000):
            yield k
        raise AssertionError("every row of the table is being listed")


class Untouched:
    """A made-up view of any number of rows that only counts what is asked."""

    columns = (Column(index=0, name="product", role="context"),)

    def __init__(self, n_rows):
        self.n_rows = n_rows
        self.asked = []

    def column(self, *args, **kwargs):
        self.asked.append("column")
        raise AssertionError("the view was read")

    def column_sources(self, which):
        return ((0, None),)

    def order(self, keys, *, rows=None, cancel=None, progress=None):
        import tracemalloc
        from array import array

        self.asked.append(("order", rows, tracemalloc.get_traced_memory()[0]))
        return array("I", [2, 0, 1])


def test_an_unfiltered_sort_by_the_view_lists_no_rows_first(monkeypatch):
    import tracemalloc

    from cendat_gui import rowindex

    monkeypatch.setattr(rowindex, "range", OneByOne, raising=False)
    view = Untouched(40_000_000)
    tracemalloc.start()
    try:
        index = build_index(view, sort=[SortKey(0)])
    finally:
        tracemalloc.stop()
    ((_, rows, held),) = view.asked
    assert rows is None and held < 100_000  # bytes, whatever the number of rows
    assert positions(index) == [2, 0, 1]


def test_a_sort_cancelled_before_it_starts_does_not_reach_the_view():
    view, token = Untouched(1_000), CancelToken()
    token.cancel()
    with pytest.raises(IndexCancelled):
        build_index(view, sort=[SortKey(0)], cancel=token)
    assert view.asked == []


def test_the_views_own_order_has_no_limit():
    index = build_index(Untouched(2**40))
    assert index.is_identity and len(index) == 2**40 and index.source(2**40 - 1) == 2**40 - 1


def test_a_sort_or_a_filter_of_too_many_rows_is_refused_before_anything_is_read():
    from cendat_gui.rowindex import MAX_ROWS, SORT_MAX_ROWS, IndexTooLarge

    view = Untouched(SORT_MAX_ROWS + 1)
    with pytest.raises(IndexTooLarge, match="has 85,000,001 rows, and the app can sort at most 85,000,000"):
        build_index(view, sort=[SortKey(0)])
    huge = Untouched(MAX_ROWS + 1)
    with pytest.raises(IndexTooLarge, match="can filter at most 4,294,967,295"):
        build_index(huge, filters=[RowFilter(0, bool)])
    assert view.asked == huge.asked == []
    build_index(Untouched(SORT_MAX_ROWS), sort=[SortKey(0)])  # at the limit it is done


def test_a_second_filter_reads_only_the_pieces_the_first_kept_rows_in():
    view = FakeView(list(range(1000)))
    index = build_index(view, piece=100, filters=[RowFilter(1, lambda v: v in (250, 251, 777)),
                                                  RowFilter("name", lambda v: v != "n251")])
    assert positions(index) == [250, 777] and index.nbytes == 8
    assert [r for r in view.reads if r[0] == 2] == [(2, 200, 300), (2, 700, 800)]
