"""Export keys are unique by construction, and an iterator of records stops
at the first record it has not handed out once its result is closed."""

import csv
import os

import pytest

from cendat.contracts import Column, RunStateError
from cendat.contracts.convert import column_keys
from cendat.engine.export import PAGE_ROWS
from cendat.engine.store import Segment, StoredSet

from .test_store import TARGET, make_set, result_of


def colliding_set():
    """Columns ``X`` (first occurrence), ``X`` (second) and a real ``X__2``."""
    cols = (
        Column(index=0, name="X"),
        Column(index=1, name="X", occurrence=2),
        Column(index=2, name="X__2"),
        Column(index=3, name="state", role="geography"),
        Column(index=4, name="county", role="geography"),
    )
    seg = Segment.from_rows([("a", "b", "c", "10", "001")], range(5), partition="p000001", work="w000001")
    return StoredSet(target=TARGET, columns=cols, segments=[seg])


def test_real_names_win_and_repeats_take_the_next_free_key():
    assert column_keys([("X", 1), ("X", 2), ("X__2", 1)]) == ("X", "X__2_", "X__2")
    assert column_keys([("X__2", 1), ("X", 1), ("X", 2), ("X__2_", 1)]) == ("X__2", "X", "X__2__", "X__2_")
    assert column_keys(["A", "A", "A"]) == ("A", "A__2", "A__3")
    assert column_keys([("A", 1), ("A", 3), ("A__3", 1), ("A__3_", 1)]) == ("A", "A__3__", "A__3", "A__3_")
    assert column_keys([]) == ()


def test_keys_are_always_distinct():
    import itertools

    names = ["X", "X__2", "X__2_", "X__3"]
    for combo in itertools.product(names, repeat=4):
        seen = {}
        pairs = []
        for n in combo:
            seen[n] = seen.get(n, 0) + 1
            pairs.append((n, seen[n]))
        keys = column_keys(pairs)
        assert len(set(keys)) == len(keys)
        for (n, o), k in zip(pairs, keys):
            if o == 1:
                assert k == n


def test_records_keep_every_value_of_colliding_columns():
    r = result_of([colliding_set()])
    (record,) = list(r.to_records(context=False))
    assert record == {"X": "a", "X__2_": "b", "X__2": "c", "state": "10", "county": "001"}


def test_csv_headings_are_distinct_and_match_the_records(tmp_path):
    r = result_of([colliding_set()])
    r.to_csv(tmp_path / "out.csv", context=False)
    with open(tmp_path / "out.csv", encoding="utf-8", newline="") as f:
        heading, row = list(csv.reader(f))
    assert heading == ["X", "X__2_", "X__2", "state", "county"] and len(set(heading)) == len(heading)
    assert row == ["a", "b", "c", "10", "001"]


def test_context_columns_and_data_columns_keep_distinct_keys():
    r = result_of([colliding_set()])
    (record,) = list(r.to_records())
    assert list(record)[:4] == ["product", "vintage", "sumlev", "desc"] and len(record) == 9


def test_a_records_iterator_closed_part_way_stops_at_the_next_record():
    r = result_of([make_set()])
    rows = r.to_records()
    first = next(rows)  # the whole first page is now read from storage
    assert first["POP"] == 100
    r.close()
    with pytest.raises(RunStateError) as info:
        next(rows)
    assert info.value.codes == ("run.bad_state",)
    assert first["POP"] == 100  # what was handed out stays valid
    assert PAGE_ROWS > make_set().n_rows  # the next record was already buffered


def test_a_csv_export_sees_a_close_between_rows(tmp_path, monkeypatch):
    r = result_of([make_set()])
    from cendat.engine import export

    real = export._rows

    def closing(view, indices, typed, cancel=None, owner=None):
        for n, row in enumerate(real(view, indices, typed, cancel, owner)):
            yield row
            if n == 1:
                r.close()

    monkeypatch.setattr(export, "_rows", closing)
    (tmp_path / "out.csv").write_text("before", encoding="utf-8")
    with pytest.raises(RunStateError):
        r.to_csv(tmp_path / "out.csv")
    assert (tmp_path / "out.csv").read_text(encoding="utf-8") == "before" and os.listdir(tmp_path) == ["out.csv"]
