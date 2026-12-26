"""The calls on files that rows kept on disk rest on, one rule of the platform
at a time: on the system the tests run on, whichever it is, and on the stand-in
for Windows the other tests use. What a rule says is in the failure's words."""

import errno
import os
import types

import pytest

from cendat.engine import fileops
from cendat.engine.fileops import NO_FILES, NO_ROOM, THIS_SYSTEM, FileOps

from .storage_kit import AsWindows, expect

WINDOWS = os.name == "nt"


class Told:
    """The byte locks of Windows' C library, for the lines that call it."""

    LK_NBLCK = 2

    def __init__(self, error=None):
        self.calls, self.error = [], error

    def locking(self, fd, mode, n):
        self.calls.append((mode, n))
        if self.error is not None:
            raise self.error


@pytest.fixture(params=["this system", "the stand-in", "the lines for Windows"])
def ops(request, monkeypatch):
    if request.param == "the lines for Windows" and not WINDOWS:
        monkeypatch.setattr(fileops, "WINDOWS", True)
        monkeypatch.setattr(os, "O_TEMPORARY", 0, raising=False)
        return FileOps()
    return AsWindows() if request.param == "the stand-in" else THIS_SYSTEM


@pytest.fixture
def volume(ops, tmp_path):
    """``(descriptor, its path, how it is closed)``; closed at the end."""
    path = tmp_path / "v-1"
    fd, after = ops.make_volume(path)
    state = [True]

    def close():
        if state[0]:
            state[0] = False
            os.close(fd)
            if after is not None:
                after()

    yield fd, path, close
    close()


def test_a_volume_is_new_and_goes_as_it_closes(ops, volume, tmp_path):
    fd, path, close = volume
    named = path.exists()
    if ops is THIS_SYSTEM:
        expect(named is WINDOWS, "a volume was made", "it has a name while it is open on Windows, and none elsewhere")
    if named:
        with pytest.raises(FileExistsError):
            ops.make_volume(path)
    close()
    if not isinstance(ops, AsWindows) and not WINDOWS and named:
        os.unlink(path)  # deleted by the system there, by nobody here
    expect(not path.exists(), "a volume was closed", "its file is gone")


def test_what_is_written_at_a_place_is_read_there(ops, volume):
    fd, _, _ = volume
    expect(ops.write_at(fd, b"abcdef\r\n\x1a\n", 0) == 10, "writing ten bytes at 0", "all are written, as they are")
    expect(ops.write_at(fd, memoryview(b"XY"), 2) == 2, "writing two bytes over others", "two are written")
    expect(ops.write_at(fd, b"end", 100) == 3, "writing past the end", "three bytes are written there")
    os.lseek(fd, 0, os.SEEK_SET)
    found = os.read(fd, 200)
    expect(found == b"abXYef\r\n\x1a\n" + bytes(90) + b"end", f"reading {found!r} back", "nothing is translated, and the gap is zeros")


def test_an_open_volume_can_be_cut_and_written_again(ops, volume):
    fd, _, _ = volume
    ops.write_at(fd, b"x" * 100_000, 0)
    ops.cut(fd, 70_000)
    expect(os.fstat(fd).st_size == 70_000, "cutting an open file back", "it ends where it was cut")
    ops.write_at(fd, b"yy", 70_000)
    os.lseek(fd, 69_999, os.SEEK_SET)
    expect(os.read(fd, 10) == b"xyy", "writing at the end after a cut", "the bytes follow each other")
    ops.cut(fd, 0)
    expect(os.fstat(fd).st_size == 0, "cutting an open file to nothing", "it is empty")


def test_a_lock_is_had_by_one_and_goes_with_its_file(tmp_path):
    ops, path = THIS_SYSTEM, tmp_path / "lock"
    one = ops.open_lock(path, new=True)
    try:
        with pytest.raises(FileExistsError):
            ops.open_lock(path, new=True)
        two = ops.open_lock(path, new=False)
        try:
            expect(ops.try_lock(one) is True, "locking a file nobody has locked", "it is locked")
            expect(ops.try_lock(two) is False, "locking a file through another handle while it is locked", "it is refused, not waited for")
            expect(ops.is_at(one, path), "looking at a lock that is there", "it is the file that is open")
        finally:
            ops.close(two)
    finally:
        ops.close(one)
    three = ops.open_lock(path, new=False)
    try:
        expect(ops.try_lock(three) is True, "locking a file whose holder has closed it", "it is free")
    finally:
        ops.close(three)
    ops.remove(path)
    expect(not path.exists(), "removing a file nobody has open", "it is gone")


def test_removing_a_lock_that_is_open(tmp_path):
    """Both answers are relied on: which files of a dead process are removed
    before and which after its lock is let go of."""
    ops, path = THIS_SYSTEM, tmp_path / "lock"
    fd = ops.open_lock(path, new=True)
    try:
        if WINDOWS:
            with pytest.raises(PermissionError):
                ops.remove(path)
            expect(path.exists(), "removing an open file on Windows", "it is refused and the file stays")
        else:
            ops.remove(path)
            expect(not path.exists() and not ops.is_at(fd, path), "removing an open file", "its name is gone, and that can be told")
    finally:
        ops.close(fd)


@pytest.mark.parametrize("error, says", [(None, True), (OSError(errno.EACCES, "x"), False), (OSError(errno.EDEADLK, "x"), False),
                                         (OSError(errno.EINVAL, "x"), None)], ids=["free", "held", "held, waited for", "no locks"])
def test_what_windows_says_of_a_lock(monkeypatch, tmp_path, error, says):
    told = Told(error)
    monkeypatch.setattr(fileops, "WINDOWS", True)
    monkeypatch.setitem(__import__("sys").modules, "msvcrt", types.SimpleNamespace(locking=told.locking, LK_NBLCK=told.LK_NBLCK))
    assert THIS_SYSTEM.try_lock(0) is says and told.calls == [(told.LK_NBLCK, 1)]
    (tmp_path / "open to all").mkdir()
    os.chmod(tmp_path / "open to all", 0o777)
    assert THIS_SYSTEM.is_private(tmp_path / "open to all") is True and THIS_SYSTEM.is_at(0, tmp_path) is True


@pytest.mark.skipif(WINDOWS, reason="there is no flock")
def test_a_folder_without_locks_says_so(monkeypatch):
    import fcntl

    def flock(fd, how):
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr(fcntl, "flock", flock)
    assert THIS_SYSTEM.try_lock(0) is None


@pytest.mark.skipif(WINDOWS, reason="a volume has its name until it is closed there")
def test_a_volume_that_cannot_lose_its_name_is_closed(monkeypatch, tmp_path):
    opened = []
    real = os.open

    def unlink(path):
        raise PermissionError(errno.EPERM, "x")

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", lambda *a, **kw: opened.append(real(*a, **kw)) or opened[-1])
        patch.setattr(os, "unlink", unlink)
        with pytest.raises(PermissionError):
            THIS_SYSTEM.make_volume(tmp_path / "v-1")
    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_only_a_real_folder_is_listed(tmp_path):
    (tmp_path / "file").write_bytes(b"")
    (tmp_path / "folder").mkdir()
    assert THIS_SYSTEM.names(tmp_path / "folder") == [] and sorted(THIS_SYSTEM.names(tmp_path)) == ["file", "folder"]
    with pytest.raises(OSError):
        THIS_SYSTEM.names(tmp_path / "file")


def test_the_errors_of_room_and_of_files_are_told_apart():
    assert errno.ENOSPC in NO_ROOM and errno.EMFILE in NO_FILES and not NO_ROOM & NO_FILES
