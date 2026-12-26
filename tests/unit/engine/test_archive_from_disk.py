"""A saved result whose rows are read from its file: chosen by the caller or by
the size of the whole archive; the same in every answer as one read into
memory; a file changed or cut short after it was checked is an error and never
other rows; and the files are closed when the last result that reads them is.
"""

import os
import threading
from datetime import datetime, timezone

import pytest

from cendat.contracts import OrderKey, QueryError, QueryFileError, RunStateError
from cendat.engine import archive as A
from cendat.engine import load_result
from cendat.engine import store as S
from cendat.testing import Fatal, ReferenceEngine, Retryable, Scenario, county_case, large_case

WHEN = datetime(2027, 1, 2, tzinfo=timezone.utc)
STATES = {s: [f"{c:03d}" for c in range(1, 40, 2)] for s in ("01", "10", "44")}


@pytest.fixture
def cold(monkeypatch):
    """Nothing read of a file is kept once it was used: each read asks the
    file again."""
    monkeypatch.setattr(S.CACHE, "limit", 0)


@pytest.fixture
def saved(key, tmp_path):
    """A saved result, in blocks of at most twenty rows or a little more."""
    case = county_case(STATES)
    engine = ReferenceEngine(Scenario(case), key)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(S, "SEGMENT_ROWS", 20)
            result = engine.start(case.query).result(timeout=10)
        A.save_result(result, tmp_path / "a", created_at=WHEN)
        result.close()
    finally:
        engine.close()
    return tmp_path / "a"


def everything(result):
    """Every cell, as text and typed, a page and a column at a time."""
    out = []
    for s in result.sets:
        n = s.n_rows
        out.append((s.page(0, n).rows, s.page(n // 3, n // 2, typed=True).rows, [s.column(j) for j in range(len(s.columns))],
                    [s.column(j, typed=True) for j in range(len(s.columns))], [s.geoid(i) for i in range(n)]))
    return out


def files_of(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def open_files(result):
    (files,) = result.holders
    return files.open_files


# --------------------------------------------------------------------------
# Which it is
# --------------------------------------------------------------------------


def test_the_choice_is_made_by_the_data_files_of_the_whole_archive(key, tmp_path, monkeypatch):
    case = large_case(200, n_measures=3, vintages=(2022, 2023), counties=4)
    engine = ReferenceEngine(Scenario(case), key)
    try:
        engine.start(case.query).result(timeout=10).save(tmp_path / "two")
    finally:
        engine.close()
    sizes = [p.stat().st_size for p in (tmp_path / "two" / "sets").iterdir()]
    assert len(sizes) == 2
    for limit, expected in ((sum(sizes), 0), (sum(sizes) - 1, 2)):  # neither file passes the second limit alone
        monkeypatch.setattr(A, "LOAD_BYTES", limit)
        with load_result(tmp_path / "two") as result:
            assert open_files(result) == expected
        for from_disk in (False, True):  # what the caller says goes before
            with load_result(tmp_path / "two", from_disk=from_disk) as result:
                assert open_files(result) == 2 * from_disk
    monkeypatch.undo()
    assert A.LOAD_BYTES == 64 * 1024 * 1024


@pytest.mark.parametrize("value", [0, 1, "yes"])
def test_only_true_false_or_none_is_a_choice(saved, value):
    with pytest.raises(QueryError) as info:
        load_result(saved, from_disk=value)
    assert info.value.codes == ("query.bad_value",) and "from_disk" in str(info.value)


# --------------------------------------------------------------------------
# The same result
# --------------------------------------------------------------------------


def test_every_answer_is_that_of_a_result_in_memory(saved, tmp_path, cold):
    with load_result(saved, from_disk=False) as held, load_result(saved, from_disk=True) as read:
        assert open_files(held) == 0 and open_files(read) == 1
        assert len({id(p.segment) for p in read[0].pieces}) > 2
        assert everything(read) == everything(held)
        assert read.retained_bytes == held.retained_bytes and read.estimate_archive_bytes() == held.estimate_archive_bytes()
        keys = [OrderKey(column="B01001_001E", descending=True), "county"]
        assert read.view().order(keys) == held.view().order(keys)
        for name, result in (("held", held), ("read", read)):
            result.to_csv(tmp_path / f"{name}.csv")
            A.save_result(result, tmp_path / name, created_at=WHEN)
        assert (tmp_path / "held.csv").read_bytes() == (tmp_path / "read.csv").read_bytes()
        assert list(read.to_records()) == list(held.to_records())
    assert files_of(tmp_path / "held") == files_of(tmp_path / "read") == files_of(saved)


@pytest.mark.parametrize("limit", [0, 4096, 1 << 20])
def test_threads_read_one_file_and_results_close_while_others_read(saved, monkeypatch, limit):
    """Six threads, each opening the archive, reading it whole and closing
    it while they all read one more result of the same file."""
    monkeypatch.setattr(S.CACHE, "limit", limit)
    with load_result(saved, from_disk=True) as shared:
        expected = everything(shared)
        start = threading.Barrier(6)
        outcomes = []

        def reader():
            try:
                start.wait(10)
                for _ in range(4):
                    with load_result(saved, from_disk=True) as own:
                        outcomes.append(everything(shared) == expected and everything(own) == expected)
            except Exception as exc:  # noqa: BLE001 - every outcome is looked at below
                outcomes.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=reader) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert not any(t.is_alive() for t in threads)
    assert outcomes == [True] * 24


# --------------------------------------------------------------------------
# A file that changes
# --------------------------------------------------------------------------


def damaged(call):
    with pytest.raises(QueryFileError) as info:
        call()
    assert info.value.codes == ("file.damaged",), info.value
    return str(info.value)


def _rewritten(path, change):
    """The same file with other bytes: it is written through, not replaced."""
    data = change(bytearray(path.read_bytes()))
    with open(path, "r+b") as f:
        f.write(data)
        f.truncate(len(data))


def test_a_byte_changed_after_the_check_is_an_error_and_never_other_rows(saved, cold):
    path = saved / "sets" / "0000.bin"
    original = path.read_bytes()
    with load_result(saved, from_disk=False) as held:
        expected = held[0].page(0, held[0].n_rows).rows
    refused = 0
    for at in range(8, len(original) - A.TRAILER_BYTES, 97):
        with load_result(saved, from_disk=True) as result:
            _rewritten(path, lambda d: d[:at] + bytes([d[at] ^ 0x20]) + d[at + 1:])
            try:
                assert result[0].page(0, result[0].n_rows).rows == expected  # a byte no cell is made of
            except QueryFileError as exc:
                assert exc.codes == ("file.damaged",) and "changed or cut short" in str(exc)
                refused += 1
            _rewritten(path, lambda d: original)
            assert result[0].page(0, result[0].n_rows).rows == expected  # the result itself was not hurt
    assert refused > 10


@pytest.mark.parametrize("change", [lambda d: d[:len(d) // 4], lambda d: d[:0], lambda d: bytearray(b"\xff" * len(d))],
                         ids=["cut short", "emptied", "overwritten"])
def test_every_way_of_reading_a_file_that_is_gone_is_the_same_error(saved, tmp_path, cold, change):
    result = load_result(saved, from_disk=True)
    try:
        s = result[0]
        n = s.n_rows
        _rewritten(saved / "sets" / "0000.bin", change)
        damaged(lambda: s.page(n - 5, n))
        damaged(lambda: s.page(n - 5, n, typed=True))
        damaged(lambda: s.column("NAME"))
        damaged(lambda: s.column("B01001_001E", typed=True))
        damaged(lambda: s.geoid(n - 1))
        damaged(lambda: result.view().order(["county"]))
        damaged(lambda: list(result.to_records()))
        damaged(lambda: result.to_csv(tmp_path / "out.csv"))
        damaged(lambda: result.save(tmp_path / "again"))
        assert sorted(os.listdir(tmp_path)) == ["a"]  # nothing half written is left
    finally:
        result.close()


def test_what_is_still_held_is_given_and_what_is_read_again_is_checked(saved, monkeypatch):
    """A file cut short: the rows read before come from the cache, right and
    without a look at the file; once they are let go, the same page is an error."""
    reads = []
    read = A.FileSource.read
    with load_result(saved, from_disk=True) as result:
        expected = result[0].page(0, 5)
        _rewritten(saved / "sets" / "0000.bin", lambda d: d[:0])
        monkeypatch.setattr(A.FileSource, "read", lambda self, *a: reads.append(a) or read(self, *a))
        assert result[0].page(0, 5) == expected and reads == []
        S.CACHE.let_go({p.segment.sealed_block.token for p in result[0].pieces})
        damaged(lambda: result[0].page(0, 5))
        assert len(reads) == 1


def test_a_result_in_memory_does_not_depend_on_its_file(saved, cold):
    with load_result(saved, from_disk=False) as result:
        expected = everything(result)
        _rewritten(saved / "sets" / "0000.bin", lambda d: d[:0])
        assert everything(result) == expected


# --------------------------------------------------------------------------
# Whose the file is
# --------------------------------------------------------------------------


def test_the_file_is_closed_with_the_result_and_the_folder_can_go(saved):
    result = load_result(saved, from_disk=True)
    (files,) = result.holders
    assert files.open_files == 1 and not files.closed
    segment = result[0].pieces[0].segment
    result[0].page(0, 5)
    mine = {p.segment.sealed_block.token for p in result[0].pieces}
    assert [k for k in S.CACHE._idle if k[0] in mine]
    result.close()
    result.close()
    assert files.closed and files.open_files == 0
    with pytest.raises(RunStateError):
        result[0].page(0, 1)
    assert not [k for k in [*S.CACHE._idle, *S.CACHE._pinned] if k[0] in mine]
    with pytest.raises(QueryFileError, match="could not be read"):  # not another file that has its number now
        segment.cells(0)
    os.rename(saved, saved.parent / "moved")  # which an open file prevents on Windows


def test_a_load_that_fails_leaves_no_file_open(saved, monkeypatch):
    made = []
    init = A.FileSource.__init__

    def counted(self, *a, **kw):
        init(self, *a, **kw)
        made.append(self)

    monkeypatch.setattr(A.FileSource, "__init__", counted)
    monkeypatch.setattr(A, "_stored_problem", lambda *a: "made up")
    for from_disk in (False, True):
        damaged(lambda: load_result(saved, from_disk=from_disk))
    _rewritten(saved / "sets" / "0000.bin", lambda d: d[:-1] + b"\x00")
    damaged(lambda: load_result(saved, from_disk=True))
    assert len(made) == 6 and all(source._fd == -1 for source in made)  # the ledger's and the data file's, each time


def test_a_retry_reads_its_parents_rows_after_the_parent_was_closed(key, tmp_path):
    case = county_case(STATES)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    engine = ReferenceEngine(Scenario(case), key)
    try:
        engine.start(case.query).result(timeout=10).save(tmp_path / "a")
        parent = load_result(tmp_path / "a", from_disk=True)
        (files,) = parent.holders
        assert not parent.complete and files.open_files == 1
        run = engine.retry(parent)
        parent.close()
        child = run.result(timeout=10)
        assert parent.closed and child.complete and not files.closed  # its rows of two states are the parent's
        fresh = engine.start(case.query).result(timeout=10)
        assert child[0].page(0, 60).rows == fresh[0].page(0, 60).rows
        fresh.close()
        child.close()
        assert files.closed and files.open_files == 0
    finally:
        engine.close()


def test_an_archive_without_rows_holds_no_file(key, tmp_path):
    case = county_case({"10": ["001"]})
    case.on("data", Fatal())
    engine = ReferenceEngine(Scenario(case), key)
    try:
        engine.start(case.query).result(timeout=10).save(tmp_path / "a")
    finally:
        engine.close()
    with load_result(tmp_path / "a", from_disk=True) as result:
        assert result[0].n_rows == 0 and all(h.open_files == 0 for h in result.holders)
