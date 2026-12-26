"""When the disk is full, a file cannot be cut or closed, or gives back other
bytes: what was kept stays whole, the volume is used again or set aside, and one
error says what happened."""

import errno
import os

import pytest

from cendat.contracts import CendatError
from cendat.engine import blocks as K
from cendat.engine import store as S
from cendat.engine.blockcache import BlockCache
from cendat.engine.fileops import THIS_SYSTEM
from cendat.engine.storage import RowStorage, StorageFailed

from .storage_kit import SYSTEMS, cells_of, columns_of, few_files, full, read, system


@pytest.fixture(params=SYSTEMS)
def ops(request):
    with system(request.param) as ops:
        yield ops


@pytest.fixture
def storage(ops, tmp_path):
    made = RowStorage(tmp_path / "rows", ops=ops, cache=BlockCache(0))
    yield made
    ops.fail_cut = ops.fail_write = ops.fail_volume = None
    made.close()
    assert made.closed and made.open_files == 0


def write(loan, k, n=200):
    return loan.write(columns_of(k, n), n)


def large(k):
    """A block of three writes at least."""
    return [S.TextColumn.encode([chr(65 + k % 26) * 300_000]) for _ in range(3)]


# --------------------------------------------------------------------------
# No room
# --------------------------------------------------------------------------


@pytest.mark.parametrize("half", [0, 1, 5000], ids=["none of it", "one byte", "a part"])
def test_a_disk_that_is_full_at_any_write_loses_nothing_that_was_kept(storage, ops, half):
    """Every write of a run of blocks fails in turn, some of its bytes written
    or none. What was kept reads back, the end is where it was, and the volume
    takes the next block over what was left there."""
    with storage.lend() as loan:
        kept = [(0, write(loan, 0))]
        assert loan.commit()
        for nth in range(1, 9):
            before = ops.writes
            ops.fail_write = (before + nth, full(), half)
            start = storage.bytes_kept
            written = []
            with pytest.raises(StorageFailed) as info:
                for k in range(10):
                    written.append(loan.write(large(nth), 1))
            assert info.value.codes == ("engine.temporary_storage",) and info.value.issues[0].retryable
            assert 0 <= info.value.written < info.value.wanted and "full" in str(info.value)
            assert storage.bytes_above == sum(b.layout.length for b in written)
            assert all(read(b) == [[chr(65 + nth) * 300_000]] * 3 for b in written)  # whole blocks are
            ops.fail_write = None
            loan.discard()
            assert storage.bytes_kept == start and storage.bytes_above == 0 == storage.spoiled
            block = write(loan, nth)
            assert block.offset == start and loan.commit()
            kept.append((nth, block))
            assert [read(b) for _, b in kept] == [cells_of(k) for k, _ in kept]


def test_a_block_after_one_that_failed_goes_where_it_would_have_been(storage, ops):
    """Without a discard between them, and though what was half written could
    not be cut away."""
    with storage.lend() as loan:
        first = write(loan, 1)
        for cut in (None, full()):
            ops.fail_write, ops.fail_cut = (ops.writes + 2, full(), 77), cut
            with pytest.raises(StorageFailed) as info:
                loan.write(large(1), 1)
            assert info.value.written >= 77 and info.value.wanted > info.value.written
            ops.fail_write = ops.fail_cut = None
        second = write(loan, 2)
        assert second.offset == first.offset + first.layout.length and storage.spoiled == 0
        loan.commit()
        assert read(first) == cells_of(1) and read(second) == cells_of(2)


@pytest.mark.parametrize("error, words", [
    (OSError(errno.ENOSPC, "x"), "full"), (OSError(getattr(errno, "EDQUOT", errno.ENOSPC), "x"), "full"),
    (OSError(errno.EIO, "secret/path"), "could not be written"), (PermissionError(errno.EACCES, "secret/path"), "could not be written"),
], ids=["no room", "no quota", "an error of the disk", "no right"])
def test_a_write_that_fails_says_why_and_names_no_path(storage, ops, tmp_path, error, words):
    """Failures are kept in saved results, and a path holds a user's name."""
    with storage.lend() as loan:
        ops.fail_write = (1, error, 0)
        with pytest.raises(StorageFailed) as info:
            write(loan, 1)
        assert isinstance(info.value, CendatError) and words in str(info.value)
        assert "secret" not in repr(info.value.issues) and tmp_path.name not in repr(info.value.issues)
        assert "Free some space" in str(info.value) or "another folder" in str(info.value)


def test_a_write_the_system_makes_nothing_of_is_a_failure(storage, ops, monkeypatch):
    with storage.lend() as loan:
        monkeypatch.setattr(ops, "write_at", lambda *a: 0)
        with pytest.raises(StorageFailed) as info:
            write(loan, 1)
        assert info.value.written == 0 < info.value.wanted


def test_an_error_of_the_columns_is_theirs(storage):
    """Not the disk's: it comes out as it was, and the volume is as before."""
    def columns():
        yield columns_of(1)[0]
        raise KeyError("no such column")

    with storage.lend() as loan:
        with pytest.raises(KeyError):
            loan.write(columns(), 200)
        assert storage.bytes_above == 0
        assert read(write(loan, 2)) == cells_of(2)


# --------------------------------------------------------------------------
# A volume that cannot be cut back
# --------------------------------------------------------------------------


def test_a_volume_that_cannot_be_cut_is_remembered_and_not_lent_again(storage, ops):
    """Nobody may hear the error: the end of a send's thread is where it can
    come. What it kept is read all the same."""
    loan = storage.lend()
    kept = write(loan, 1)
    assert loan.commit()
    write(loan, 2)
    ops.fail_cut = OSError(errno.EIO, "x")
    with pytest.raises(StorageFailed):
        loan.give_back()
    loan.give_back()  # it is back, once
    assert storage.spoiled == 1 and storage.open_files == 1 and storage.bytes_above == 0
    ops.fail_cut = None
    with storage.lend() as other:
        block = write(other, 3)
        assert block.source is not kept.source and other.commit()
    assert ops.volumes == 2 and read(kept) == cells_of(1) and read(block) == cells_of(3)
    storage.close()
    assert storage.closed and storage.open_files == 0


def test_an_error_that_is_not_the_disks_spoils_a_volume_too(storage, ops):
    """A cut that was interrupted: whether it was made is not known."""
    loan = storage.lend()
    write(loan, 1)
    ops.fail_cut = MemoryError("x")
    with pytest.raises(MemoryError):
        loan.give_back()
    assert storage.spoiled == 1 and storage._lent == 0


def test_a_loan_whose_discard_failed_does_not_write_on(storage, ops):
    loan = storage.lend()
    write(loan, 1)
    ops.fail_cut = OSError(errno.EIO, "x")
    with pytest.raises(StorageFailed):
        loan.discard()
    with pytest.raises(StorageFailed):
        write(loan, 2)
    assert loan.commit() is True and storage.bytes_kept == 0  # there is nothing to keep
    ops.fail_cut = None
    loan.give_back()
    assert storage.spoiled == 1


# --------------------------------------------------------------------------
# No more files
# --------------------------------------------------------------------------


def test_a_storage_opens_no_more_files_than_it_says(ops, tmp_path):
    with RowStorage(tmp_path / "rows", ops=ops, most_files=3) as storage:
        loans = [storage.lend() for _ in range(4)]
        for k, loan in enumerate(loans[:3]):  # exactly the most
            assert read(write(loan, k)) == cells_of(k)
        assert storage.open_files == 3
        with pytest.raises(StorageFailed) as info:
            write(loans[3], 3)
        assert info.value.codes == ("file.unavailable",) and info.value.issues[0].retryable
        assert ops.volumes == storage.open_files == 3
        loans[0].give_back()
        assert read(write(loans[3], 3)) == cells_of(3)  # it can have that one
        with storage.lend() as fifth, pytest.raises(StorageFailed):  # and there is none again
            write(fifth, 5)
        for loan in loans:
            loan.give_back()
        again = [storage.lend() for _ in range(3)]
        for k, loan in enumerate(again):
            assert read(write(loan, k)) == cells_of(k)
        assert ops.volumes == storage.open_files == 3
        for loan in again:
            loan.give_back()


def test_a_volume_that_cannot_be_cut_counts_among_the_most(ops, tmp_path):
    """It is open: there is one fewer to lend."""
    with RowStorage(tmp_path / "rows", ops=ops, most_files=1) as storage:
        loan = storage.lend()
        write(loan, 1)
        ops.fail_cut = OSError(errno.EIO, "x")
        with pytest.raises(StorageFailed):
            loan.give_back()
        ops.fail_cut = None
        with storage.lend() as other, pytest.raises(StorageFailed) as info:
            write(other, 2)
        assert info.value.codes == ("file.unavailable",)


@pytest.mark.skipif(os.name == "nt", reason="the limit on open files is set by a POSIX call")
def test_the_systems_own_limit_is_met_in_the_same_words(ops, tmp_path):
    """Not a file more than there are, and none lost: one is for the lock."""
    with RowStorage(tmp_path / "rows", ops=ops) as storage:
        loans = [storage.lend() for _ in range(6)]
        with few_files(6):
            for k, loan in enumerate(loans[:5]):
                assert read(write(loan, k)) == cells_of(k)
            with pytest.raises(StorageFailed) as info:
                write(loans[5], 5)
            assert info.value.codes == ("file.unavailable",) and storage.open_files == 5
            loans[0].give_back()
            assert read(write(loans[5], 5)) == cells_of(5)
        for loan in loans:
            loan.give_back()


@pytest.mark.parametrize("number", [errno.EMFILE, errno.ENFILE])
def test_a_system_that_opens_no_more_files_is_not_a_damaged_disk(storage, ops, number):
    loan = storage.lend()
    ops.fail_volume = OSError(number, "Too many open files")
    with pytest.raises(StorageFailed) as info:
        write(loan, 1)
    assert info.value.codes == ("file.unavailable",) and "close" in str(info.value)
    assert storage.open_files == 0
    ops.fail_volume = None
    assert read(write(loan, 1)) == cells_of(1)  # the place it was to have is free
    loan.give_back()


def test_files_that_were_dropped_are_collected_before_one_is_refused(ops, tmp_path, monkeypatch):
    calls = []
    real = ops.make_volume

    def make(path):
        calls.append(path)
        if len(calls) == 1:
            raise OSError(errno.EMFILE, "x")
        return real(path)

    monkeypatch.setattr(ops, "make_volume", make)
    with RowStorage(tmp_path / "rows", ops=ops) as storage, storage.lend() as loan:
        assert read(write(loan, 1)) == cells_of(1) and len(calls) == 2


# --------------------------------------------------------------------------
# Other bytes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["a byte changed", "cut short", "an error of the disk"])
def test_rows_that_read_back_wrong_are_the_storages_failure(storage, ops, monkeypatch, how):
    """Never other cells, and never a user's file that is damaged."""
    with storage.lend() as loan:
        block, other = write(loan, 1), write(loan, 2)
        loan.commit()
        segment = S.Segment.of_block(block)
        fd = block.source._fd
        with block.source.lock:
            if how == "a byte changed":
                THIS_SYSTEM.write_at(fd, b"\xff", block.offset + 40)
            elif how == "cut short":
                os.ftruncate(fd, 30)
        if how == "an error of the disk":
            def fail(self, offset, length):
                raise OSError(errno.EIO, "x")

            monkeypatch.setattr(K.FileSource, "_some", fail)
        for reads in (lambda: read(block), lambda: block.column(0), lambda: block.copy(len),
                      lambda: list(block.pieces([0], budget=100)), lambda: segment.cells(0)):
            with pytest.raises(StorageFailed) as info:
                reads()
            assert info.value.codes == ("engine.temporary_storage",) and not isinstance(info.value, (ValueError, OSError))
            assert "read back" in str(info.value)
        if how == "a byte changed":
            assert read(other) == cells_of(2)


# --------------------------------------------------------------------------
# Closing
# --------------------------------------------------------------------------


@pytest.mark.parametrize("failing", [(0,), (1,), (2,), (0, 2)], ids=str)
def test_closing_tries_every_file_and_says_what_is_open(ops, tmp_path, monkeypatch, failing):
    storage = RowStorage(tmp_path / "rows", ops=ops)
    storage.acquire()
    loans = [storage.lend() for _ in range(3)]
    for k, loan in enumerate(loans):
        write(loan, k)
        loan.commit()
    for loan in loans:
        loan.give_back()
    sources = [v.source for v in storage._volumes]
    fds = [s._fd for s in sources]
    real, tried = K.FileSource.close, []

    def close(self):
        tried.append(sources.index(self))
        if sources.index(self) in failing:
            raise MemoryError(f"file {sources.index(self)}")
        real(self)

    with monkeypatch.context() as patch:
        patch.setattr(K.FileSource, "close", close)
        with pytest.raises(MemoryError, match=f"file {failing[0]}"):
            storage.release()
    assert sorted(tried) == [0, 1, 2] and storage.open_files == len(failing) and not storage.closed
    assert [_is_open(fd) for fd in fds] == [k in failing for k in range(3)]
    storage.close()
    assert storage.closed and storage.open_files == 0 and not any(map(_is_open, fds))
    assert list((tmp_path / "rows").iterdir()) == []


def _is_open(fd):
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


@pytest.mark.parametrize("where", ["the cut", "the hold"])
def test_a_loan_is_given_back_once_whatever_fails_around_it(storage, ops, monkeypatch, where):
    storage.acquire()
    loan = storage.lend()
    write(loan, 1)
    with monkeypatch.context() as patch:
        if where == "the cut":
            ops.fail_cut = OSError(errno.EIO, "x")
        else:
            real = K.FileSource.close
            patch.setattr(K.FileSource, "close", lambda self: real(self) or _raise(OSError("closing")))
            storage.release()  # the loan's is the last hold now
        with pytest.raises((StorageFailed, OSError)):
            loan.give_back()
        ops.fail_cut = None
        for _ in range(3):
            loan.give_back()
    if where == "the cut":
        assert not storage.closed and storage._holds == 1
        storage.release()
    assert storage.closed and storage._holds == 0


def _raise(exc):
    raise exc


# --------------------------------------------------------------------------
# A folder that cannot be used
# --------------------------------------------------------------------------


def test_a_folder_that_cannot_be_made_is_said_in_words(ops, tmp_path):
    (tmp_path / "a file").write_bytes(b"")
    with RowStorage(tmp_path / "a file" / "rows", ops=ops) as storage, storage.lend() as loan:
        with pytest.raises(StorageFailed) as info:
            write(loan, 1)
        assert info.value.codes == ("engine.temporary_storage",) and "another folder" in str(info.value)
        assert tmp_path.name not in repr(info.value.issues) and storage.open_files == 0
