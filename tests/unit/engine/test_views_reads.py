"""Reads a front end needs at scale: rows by position, bulk identifiers,
pages built from checked storage without a second check, and exports of
chosen rows."""

import csv
import random
from array import array

import pytest

from cendat.contracts import MAX_POSITIONS, IncompleteResultError, Page, PositionPage, QueryError
from cendat.engine.store import Segment, StoredSet

from .test_store import COLUMNS, TARGET, make_set, other_set, result_of


def random_rows(n, seed=3, state="10"):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        pop = None if rng.random() < 0.1 else str(rng.randrange(-50, 5000))
        rate = None if rng.random() < 0.1 else f"{rng.randrange(0, 999)}.{rng.randrange(10)}"
        name = None if rng.random() < 0.05 else rng.choice(["Ána", "b", "Zed", "", "ab", "Ñu", "c"]) + str(rng.randrange(30))
        out.append((pop, rate, name, f"0500000US{state}{i:05d}", f"C{i}", state, f"{i % 50:03d}"))
    return out


def big_set(n=3000, parts=7, seed=3):
    rows = random_rows(n, seed)
    step = -(-n // parts)
    segs = [Segment.from_rows(rows[a:a + step], range(7), partition=f"p{k + 1:06d}", work=f"w{k + 1:06d}")
            for k, a in enumerate(range(0, n, step))]
    return StoredSet(target=TARGET, columns=COLUMNS, segments=segs)


# --------------------------------------------------------------------------
# Rows by position
# --------------------------------------------------------------------------


@pytest.mark.parametrize("typed", [False, True])
def test_a_set_takes_rows_at_positions_in_the_order_asked(typed):
    r = result_of([big_set()])
    s = r[0]
    rng = random.Random(1)
    positions = [rng.randrange(s.n_rows) for _ in range(200)] + [5, 5, 0, s.n_rows - 1]
    taken = s.take(positions, typed=typed)
    assert isinstance(taken, PositionPage) and len(taken) == len(positions)
    assert taken.positions == tuple(positions) and taken.columns == COLUMNS
    assert taken.rows == tuple(s.page(p, p + 1, typed=typed).rows[0] for p in positions)
    assert taken.present == (None,) * len(COLUMNS)
    some = s.take(array("I", positions[:9]), columns=["GEO_ID", 0, 2], typed=typed)
    assert some.rows == tuple(s.page(p, p + 1, columns=[3, 0, 2], typed=typed).rows[0] for p in positions[:9])
    assert s.take([]).rows == () and s.take(range(3)).positions == (0, 1, 2)
    r.close()


@pytest.mark.parametrize("typed", [False, True])
def test_a_view_takes_rows_across_its_sets_and_says_which_cells_are_absent(typed):
    r = result_of([make_set(), other_set()])
    v = r.view()
    positions = [8, 0, 6, 3, 8, 7]
    taken = v.take(positions, typed=typed)
    assert taken.rows == tuple(v.page(p, p + 1, typed=typed).rows[0] for p in positions)
    for k, column in enumerate(v.columns):
        lacking = any(own is None for _, own in v.column_sources(k)) and column.role != "context"
        if lacking:
            assert taken.present[k] == tuple(v.present(k, p, p + 1)[0] for p in positions)
        else:
            assert taken.present[k] is None
    extra = v.take(positions, columns=["EXTRA", "vintage"], typed=typed)
    assert extra.present[0] == (True, False, False, False, True, True) and extra.present[1] is None
    r.close()


def test_a_read_by_position_is_bounded_and_checks_every_position():
    r = result_of([make_set()])
    s, v = r[0], r.view()

    def endless():
        k = 0
        while True:
            k += 1
            if k > MAX_POSITIONS + 10:  # a wrong reader fails here instead of filling memory
                raise AssertionError("read past the ceiling")
            yield 0

    for read in (s.take, v.take, s.geoids_at, v.row_ids_at):
        with pytest.raises(QueryError) as info:
            read(endless())
        assert info.value.codes == ("query.too_large",)
        for bad in ([0, 7], [-1], [1.0], [True], "01", None, 3):
            with pytest.raises(QueryError) as info:
                read(bad)
            assert info.value.codes == ("query.bad_value",)
    for read in (s.geoids, v.row_ids):
        with pytest.raises(QueryError) as info:
            read(-1)
        assert info.value.codes == ("query.bad_value",)
    r.close()


def test_the_range_forms_refuse_more_than_the_ceiling(monkeypatch):
    from cendat.engine import store

    monkeypatch.setattr(store, "MAX_POSITIONS", 4)
    r = result_of([make_set()])
    for read in (r[0].geoids, r.view().row_ids):
        assert len(read(0, 4)) == 4
        with pytest.raises(QueryError) as info:
            read(0, 5)
        assert info.value.codes == ("query.too_large",)
    r.close()


# --------------------------------------------------------------------------
# Identifiers in bulk
# --------------------------------------------------------------------------


def test_bulk_identifiers_are_exactly_the_per_row_ones():
    r = result_of([big_set(), other_set()])
    s, v = r[0], r.view()
    assert s.geoids() == tuple(s.geoid(i) for i in range(s.n_rows))
    assert s.geoids(10, 20) == tuple(s.geoid(i) for i in range(10, 20)) and s.geoids(s.n_rows + 5) == ()
    some = [7, 2999, 0, 7, 1500]
    assert s.geoids_at(some) == tuple(s.geoid(i) for i in some)
    assert r[1].geoids() == (None, None) and r[1].geoids_at([1, 0]) == (None, None)
    assert v.row_ids() == tuple(v.row_id(i) for i in range(v.n_rows))
    assert v.row_ids(2998, 3001) == ((0, 2998), (0, 2999), (1, 0))
    assert v.row_ids_at([3001, 4, 3001]) == ((1, 1), (0, 4), (1, 1))
    r.close()


# --------------------------------------------------------------------------
# Pages the store builds are not checked again
# --------------------------------------------------------------------------


def test_pages_the_store_builds_skip_the_cell_check_and_a_callers_page_keeps_it(monkeypatch):
    calls = []
    original = Page.__post_init__
    monkeypatch.setattr(Page, "__post_init__", lambda self: calls.append(1) or original(self))
    r = result_of([make_set(), other_set()])
    page = r[0].page(0, 7)
    stacked = r.view().page(0, 9, typed=True)
    batches = list(r.view().batches(4))
    assert calls == []
    assert page == Page(start=0, stop=7, columns=page.columns, rows=page.rows) and len(calls) == 1
    assert stacked.rows == r.view().page(0, 9, typed=True).rows and len(batches) == 3
    with pytest.raises(ValueError, match="a cell is text, a number or None"):
        Page(start=0, stop=1, columns=page.columns[:1], rows=((True,),))
    r.close()


def test_a_position_page_a_caller_builds_is_checked():
    column = COLUMNS[0]
    ok = PositionPage(positions=(3,), columns=(column,), rows=(("1",),), present=(None,))
    assert len(ok) == 1
    for bad in (dict(positions=(-1,)), dict(rows=(("1",), ("2",))), dict(rows=((True,),)), dict(present=((1,),)),
                dict(present=())):
        values = dict(positions=(3,), columns=(column,), rows=(("1",),), present=(None,))
        values.update(bad)
        with pytest.raises(ValueError):
            PositionPage(**values)


# --------------------------------------------------------------------------
# Exports of chosen rows
# --------------------------------------------------------------------------


def test_records_and_csv_of_chosen_rows_follow_the_rows_given(tmp_path):
    r = result_of([make_set(), other_set()])
    v = r.view()
    chosen = [8, 0, 3, 3]
    every = list(v.to_records())
    assert list(v.to_records(rows=chosen)) == [every[i] for i in chosen]
    assert list(v.to_records(rows=array("Q", chosen), typed=False, context=False)) == [
        list(v.to_records(typed=False, context=False))[i] for i in chosen]
    path = tmp_path / "out.csv"
    info = v.to_csv(path, rows=range(2, 5), spreadsheet_safe=True)
    with open(path, newline="", encoding="utf-8") as f:
        lines = list(csv.reader(f))
    v.to_csv(tmp_path / "all.csv", spreadsheet_safe=True)
    with open(tmp_path / "all.csv", newline="", encoding="utf-8") as f:
        whole = list(csv.reader(f))
    assert info.rows == 3 and lines == [whole[0]] + whole[3:6]
    r.close()


def test_chosen_rows_are_checked_before_anything_is_written(tmp_path):
    r = result_of([make_set()])
    v = r.view()
    path = tmp_path / "out.csv"
    path.write_bytes(b"old")
    for bad in ([0, 99], [0, "1"], iter([0, 1]), {0: 1}):
        with pytest.raises(QueryError) as info:
            v.to_csv(path, rows=bad)
        assert info.value.codes == ("query.bad_value",)
        with pytest.raises(QueryError):
            v.to_records(rows=bad)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.csv"] and path.read_bytes() == b"old"
    r.close()


def test_chosen_rows_of_an_incomplete_result_follow_the_same_rule(tmp_path):
    r = result_of([make_set()], complete=False)
    v = r.view()
    with pytest.raises(IncompleteResultError):
        v.to_csv(tmp_path / "x.csv", rows=[0])
    with pytest.raises(IncompleteResultError):
        v.to_records(rows=[0])
    assert v.to_csv(tmp_path / "x.csv", rows=[1, 0], allow_incomplete=True).rows == 2
    r.close()


def test_an_export_of_chosen_rows_is_cancelled_between_pages(tmp_path, monkeypatch):
    from cendat.contracts import OperationCancelled
    from cendat.engine import CancelToken, export

    monkeypatch.setattr(export, "PAGE_ROWS", 2)
    r = result_of([big_set(50)])
    v = r.view()
    token = CancelToken()
    path = tmp_path / "out.csv"
    original = v.take
    calls = []

    def take(*args, **kwargs):
        calls.append(1)
        if len(calls) == 3:
            token.cancel()
        return original(*args, **kwargs)

    monkeypatch.setattr(v, "take", take)
    with pytest.raises(OperationCancelled):
        v.to_csv(path, rows=list(range(40, 0, -1)), cancel=token)
    assert list(tmp_path.iterdir()) == [] and len(calls) == 3
    r.close()


# --------------------------------------------------------------------------
# Each encoding read at positions
# --------------------------------------------------------------------------


@pytest.mark.parametrize("cells", [
    ["01", None, "01", "02"] * 40,  # a dictionary
    [str(i * 7) for i in range(300)] + [None],  # integers
    [f"Cañón {i}" if i % 3 else None for i in range(300)],  # text, not ASCII
    [f"place {i}" if i % 5 else None for i in range(300)],  # text, ASCII
])
def test_every_encoding_reads_the_same_cells_at_positions(cells):
    from cendat.engine.store import encode_column

    column = encode_column(cells)
    rows = [len(cells) - 1, 0, 7, 7, 3]
    assert column.at(rows) == [cells[r] for r in rows]
    assert [column.one(r) for r in rows] == [cells[r] for r in rows]
    assert column.cells(2, 40) == cells[2:40] and column.cells(0, 3) == cells[0:3]


def test_an_open_segment_reads_at_positions_too():
    from cendat.engine.store import Segment, StagedRows

    rows = random_rows(40)
    staged = StagedRows(7, range(7), bounded=False)
    for a in range(0, 40, 9):
        staged.write(staged.prepare(rows[a:a + 9]))
    (segment,) = staged.segments
    assert not segment.sealed and isinstance(segment, Segment)
    column = segment.columns[2]
    picks = [39, 0, 17, 9, 9]
    assert column.at(picks) == [rows[r][2] for r in picks] and column.one(17) == rows[17][2]


def test_the_engine_offers_the_new_values():
    import cendat.engine as engine
    from cendat.contracts import OrderKey

    assert engine.OrderKey is OrderKey and engine.PositionPage is PositionPage
    assert {"OrderKey", "PositionPage"} <= set(engine.__all__)


def test_a_single_key_and_int_subclasses_are_accepted():
    import enum

    class Row(enum.IntEnum):
        FIRST = 0
        SECOND = 1

    r = result_of([make_set()])
    v = r.view()
    assert v.take([Row.SECOND, Row.FIRST]).positions == (1, 0)
    assert list(v.order("POP")) == list(v.order(["POP"]))
    assert repr(__import__("cendat.engine.store", fromlist=["_ABSENT"])._ABSENT) == "ABSENT"
    r.close()
