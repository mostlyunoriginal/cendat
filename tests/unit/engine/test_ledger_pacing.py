"""A load reads the saved ledger and checks the rows with steps of its own:
a cancel is seen within a bounded number of ledger records or rows, and a
check run outside a save or a load reads as before."""

import pytest

from cendat.contracts import OperationCancelled
from cendat.engine import CancelToken, Credential, load_result
from cendat.engine import archive as A
from cendat.engine import ledger as L
from cendat.engine import store
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, large_case

#: Partitions of the large ledger: one work record and one partition record
#: each, so about twice as many records.
COUNTIES = 2000
#: The most ledger records read between two looks at the cancel token.
STEP = 1024


@pytest.fixture(scope="module")
def many_records(tmp_path_factory):
    """An archive whose ledger holds many thousand records."""
    case = large_case(COUNTIES, n_measures=1, counties=COUNTIES)
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        result = engine.start(case.query).result(timeout=600)
        folder = tmp_path_factory.mktemp("ledger") / "a"
        result.save(folder)
        result.close()
    finally:
        engine.close()
    return folder


@pytest.fixture(scope="module")
def many_rows(tmp_path_factory):
    """An archive of two leaves of 10,000 rows each."""
    case = large_case(20_000, n_measures=1, counties=2)
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        result = engine.start(case.query).result(timeout=600)
        folder = tmp_path_factory.mktemp("rows") / "a"
        result.save(folder)
        result.close()
    finally:
        engine.close()
    return folder


class _After:
    """A cancel token that reads as cancelled once ``ready()`` is true."""

    def __init__(self, ready):
        self.ready = ready

    @property
    def cancelled(self):
        return self.ready()


def test_reading_a_long_ledger_is_cancellable_between_records(many_records, monkeypatch):
    read = []
    for kind in ("partition", "work"):
        reader, path = A._LEDGER_READERS[kind]

        def counted(*args, _reader=reader):
            read.append(1)
            return _reader(*args)

        monkeypatch.setitem(A._LEDGER_READERS, kind, (counted, path))
    load_result(many_records).close()
    total = len(read)
    assert total >= 2 * COUNTIES > 3 * STEP
    read.clear()
    at = 2 * STEP
    with pytest.raises(OperationCancelled) as info:
        load_result(many_records, cancel=_After(lambda: len(read) >= at))
    assert info.value.codes == ("operation.cancelled",)
    assert at <= len(read) <= at + STEP < total  # stopped while reading the ledger, within one step
    assert A.LEDGER_STEP <= STEP


def test_the_row_checks_of_a_load_step_every_few_thousand_rows(many_rows, monkeypatch):
    """Cancelled once the checks of rows have begun, the load stops within
    one step's rows, inside a leaf of 10,000 rows."""
    seen = []
    original = L._rows_of

    def rows_of(segments, columns):
        for row in original(segments, columns):
            seen.append(1)
            yield row

    monkeypatch.setattr(L, "_rows_of", rows_of)
    with pytest.raises(OperationCancelled):
        load_result(many_rows, cancel=_After(lambda: len(seen) >= 10))
    assert 10 <= len(seen) <= 10 + store.PACE_ROWS < 10_000


def test_outside_a_save_or_a_load_the_checks_read_without_a_pacer():
    assert store.current_pacer() is None

    class Piece:
        def __init__(self, cells):
            self.columns = cells

        def cells(self, j):
            return self.columns[j]

    pieces = [Piece([["a", "b"], ["1", "2"]]), Piece([["c"], ["3"]])]
    assert list(L._rows_of(pieces, [0, 1])) == [("a", "1"), ("b", "2"), ("c", "3")]
    assert list(L._cells_of(pieces, 1)) == ["1", "2", "3"]
    assert list(L._rows_of(pieces, [])) == []
    pacer = store.Pacer(CancelToken())
    pacer.row_weight = 1.0
    with pacer.installed():
        assert list(L._rows_of(pieces, [0, 1])) == [("a", "1"), ("b", "2"), ("c", "3")]
        assert list(L._cells_of(pieces, 0)) == ["a", "b", "c"]
    assert pacer.done == 2 * 3 + 3  # each column of each row read, counted once
