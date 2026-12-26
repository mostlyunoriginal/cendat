"""Closing tries every file and every holder, whatever one of them raises; the
first error is the one raised; what is still open is said to be; and a load that
failed says why it did, not what failed as it was cleaned up."""

import errno
import gc
import os
import sys

import pytest

from cendat.contracts import OperationCancelled, QueryFileError, RunStateError
from cendat.engine import CancelToken, load_result
from cendat.engine import archive as A
from cendat.engine import blocks as K
from cendat.engine import store as S
from cendat.testing import ReferenceEngine, Scenario, large_case


class File:
    """Stands in for a file that is read from. ``fails``: how many times
    closing it fails, the file staying open."""

    def __init__(self, name, fails=0):
        self.name, self.fails, self.tried, self.is_open = name, fails, 0, True

    def close(self):
        self.tried += 1
        if self.fails:
            self.fails -= 1
            raise OSError(f"{self.name} could not be closed")
        self.is_open = False


@pytest.mark.parametrize("failing", [("a",), ("b",), ("c",), ("a", "c"), ("a", "b", "c")], ids="-".join)
@pytest.mark.parametrize("how", ["release", "close"])
def test_every_file_is_closed_whichever_fails(failing, how):
    held = [File(name, fails=name in failing) for name in "abc"]
    files = A.ArchiveFiles()
    for f in held:
        files.hold(f)
    files.acquire()
    assert not files.closed and files.open_files == 3
    with pytest.raises(OSError, match=f"{failing[0]} could not be closed"):
        getattr(files, how)()
    assert [f.tried for f in held] == [1, 1, 1]
    assert files.open_files == len(failing) == sum(f.is_open for f in held) and not files.closed
    with pytest.raises(RunStateError):
        files.acquire()  # nobody is to read from them any more, closed or not
    files.close()  # those that are open, tried again
    assert [f.tried for f in held] == [1 + (f.name in failing) for f in held]
    assert files.closed and files.open_files == 0
    files.close()
    assert sum(f.tried for f in held) == 3 + len(failing)


@pytest.fixture
def folder(key, tmp_path):
    """Three data files."""
    case = large_case(6, n_measures=1, vintages=(2021, 2022, 2023), counties=1)
    engine = ReferenceEngine(Scenario(case), key)
    try:
        with engine.start(case.query).result(timeout=10) as result:
            result.save(tmp_path / "a")
    finally:
        engine.close()
    return tmp_path / "a"


@pytest.mark.parametrize("how", ["close", "a read ends", "a lease ends"])
def test_every_holder_is_let_go_whichever_fails(folder, how):
    released = []

    class Holder:
        def __init__(self, name, fails=False):
            self.name, self.fails = name, fails

        def release(self):
            released.append(self.name)
            if self.fails:
                raise OSError(f"{self.name} failed")

    result = load_result(folder, from_disk=True)
    (files,) = result.holders
    result._holders = [Holder("first", True), files, Holder("second", True), Holder("third")]
    with pytest.raises(OSError, match="first failed"):
        if how == "close":
            result.close()
        elif how == "a read ends":
            with result._reading():
                result.close()
        else:
            lease = S.lease_result(result)
            result.close()
            lease.release()
    assert released == ["first", "second", "third"] and files.closed and result.retained_bytes == 0
    result.close()
    assert len(released) == 3


def is_open(fd):
    try:
        os.fstat(fd)
    except OSError as exc:
        assert exc.errno == errno.EBADF
        return False
    return True


@pytest.mark.parametrize("at", [0, 1, 2])
def test_a_file_the_system_closed_with_an_error_is_closed(folder, monkeypatch, at):
    """``close`` gives the descriptor up even as it fails: it is never closed
    a second time, when it may be another file's."""
    result = load_result(folder, from_disk=True)
    (files,) = result.holders
    fds = [source._fd for source in files._sources]
    real, closed = os.close, []

    def close(fd):
        closed.append(fd)
        real(fd)
        if fd == fds[at]:
            raise OSError(errno.EIO, "a write was lost")

    monkeypatch.setattr(os, "close", close)
    with pytest.raises(OSError, match="a write was lost"):
        result.close()
    assert not any(map(is_open, fds)) and files.closed and files.open_files == 0
    result.close()
    del result, files
    gc.collect()
    assert [closed.count(fd) for fd in fds] == [1, 1, 1]


def test_an_error_as_a_dropped_file_is_closed_is_not_printed(folder, monkeypatch):
    """Nobody closed it, so there is nobody to tell."""
    result = load_result(folder, from_disk=True)
    (files,) = result.holders
    fds = [source._fd for source in files._sources]
    real = os.close

    def close(fd):
        real(fd)
        if fd in fds:
            raise OSError(errno.EIO, "a write was lost")

    told = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "close", close)
        patch.setattr(sys, "unraisablehook", lambda what: told.append(what.exc_value))
        del result, files
        gc.collect()
    assert not any(map(is_open, fds)) and told == []


def test_a_file_the_system_was_never_asked_to_close_is_open_and_says_so(folder, monkeypatch):
    result = load_result(folder, from_disk=True)
    (files,) = result.holders
    sources = list(files._sources)
    fds = [s._fd for s in sources]
    aside, calls = K.aside, []

    def failing():
        calls.append(1)
        if len(calls) == 2:
            raise MemoryError("before the file")
        return aside()

    with monkeypatch.context() as patch:
        patch.setattr(K, "aside", failing)
        with pytest.raises(MemoryError):
            result.close()
    assert [is_open(fd) for fd in fds] == [False, True, False] == [s.is_open for s in sources]
    assert files.open_files == 1 and not files.closed
    files.close()
    assert files.closed and not any(map(is_open, fds))


@pytest.fixture
def failing_cleanup(monkeypatch):
    """Every file closes, and says it could not; those the load made."""
    made = []
    init, close = A.FileSource.__init__, A.FileSource.close

    def counted(self, *a, **kw):
        init(self, *a, **kw)
        made.append(self)

    def failing(self):
        close(self)
        if len(made) > 1:  # the ledger's, read before the others, closes as it should
            raise OSError("the cleanup")

    monkeypatch.setattr(A.FileSource, "__init__", counted)
    monkeypatch.setattr(A.FileSource, "close", failing)
    return made


@pytest.mark.parametrize("where", ["a damaged file", "the last checks", "a cancel"])
def test_a_load_that_fails_says_why_even_if_its_cleanup_fails_too(folder, monkeypatch, failing_cleanup, where):
    kw = {}
    if where == "a damaged file":
        with open(folder / "sets" / "0002.bin", "r+b") as f:
            f.write(b"\0" * 40)
        wanted, words = QueryFileError, "signature"
    elif where == "the last checks":
        monkeypatch.setattr(A, "_stored_problem", lambda *a: "made up")
        wanted, words = QueryFileError, "made up"
    else:
        token = kw["cancel"] = CancelToken()
        derived = A._derived_problems
        monkeypatch.setattr(A, "_derived_problems", lambda *a: token.cancel() or derived(*a))
        wanted, words = OperationCancelled, ""
    with pytest.raises(wanted) as info:
        load_result(folder, from_disk=True, **kw)
    assert words in str(info.value) and "cleanup" not in str(info.value)
    assert len(failing_cleanup) == 4 and not any(source.is_open for source in failing_cleanup)


def test_a_file_read_into_memory_that_is_damaged_says_so_too(folder, failing_cleanup):
    with open(folder / "sets" / "0000.bin", "r+b") as f:
        f.write(b"\0" * 40)
    with pytest.raises(QueryFileError, match="signature"):
        load_result(folder, from_disk=False)


def test_a_damaged_ledger_is_said_to_be_whatever_closing_it_says(folder, monkeypatch):
    close = A.FileSource.close

    def failing(self):
        close(self)
        raise OSError("the cleanup")

    data = bytearray((folder / "ledger.jsonl").read_bytes())
    data[10] ^= 1
    (folder / "ledger.jsonl").write_bytes(bytes(data))
    monkeypatch.setattr(A.FileSource, "close", failing)
    with pytest.raises(QueryFileError, match="ledger's checksum"):
        load_result(folder)
