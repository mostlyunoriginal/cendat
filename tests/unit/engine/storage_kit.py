"""What the tests of the storage share: a stand-in that refuses what Windows
refuses, a system whose calls fail or wait where a test says, and columns to
write."""

import contextlib
import errno
import gc
import os
import sys
import threading

from cendat.engine import blocks as K
from cendat.engine import store as S
from cendat.engine.fileops import _PRIVATE, THIS_SYSTEM, FileOps

WAIT = 30
SYSTEMS = ["this system", "as Windows", "with holes"]


def expect(ok, operation, expected):
    """One rule of the platform: a failure says which, and where."""
    assert ok, f"on {sys.platform} (Python {sys.version.split()[0]}): {operation}: expected that {expected}"


@contextlib.contextmanager
def holes(count=120):
    """The numbers of this process's open files, with free ones among those
    that are taken: a new file then gets a lower number than others have."""
    held = []
    try:
        for _ in range(count):
            held.append(os.open(os.devnull, os.O_RDONLY))
        for fd in held[::2]:
            os.close(fd)
        del held[::2]
        yield
    finally:
        for fd in held:
            os.close(fd)


@contextlib.contextmanager
def few_files(n):
    """Exactly ``n`` more files can be opened. The limit is on their numbers
    and a new one gets the lowest that is free, so it is put just above the last
    of ``n``, below which none is free."""
    import resource

    gc.collect()  # what is dropped already would give files back later
    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    opened = []
    try:
        try:
            for _ in range(n):
                opened.append(os.open(os.devnull, os.O_RDONLY))
            resource.setrlimit(resource.RLIMIT_NOFILE, (max(opened) + 1, before[1]))
        finally:
            for fd in opened:
                os.close(fd)
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, before)


@contextlib.contextmanager
def system(name):
    """The file operations a test runs on, one of :data:`SYSTEMS`."""
    if name == "as Windows":
        real, K._pread = K._pread, None
        try:
            yield Watched(AsWindows())
        finally:
            K._pread = real
    elif name == "with holes":
        with holes():
            yield Watched(THIS_SYSTEM)
    else:
        yield Watched(THIS_SYSTEM)


class AsWindows(FileOps):
    """The rules of Windows, kept on another system: a file that is open
    cannot be removed, nor the folder it is in; a volume keeps its name while it
    is open and is deleted as its handle closes; reading and writing move one
    position."""

    def __init__(self):
        self.open = {}
        self._lock = threading.Lock()

    def make_volume(self, path):
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | _PRIVATE, 0o600)
        path = os.fspath(path)
        with self._lock:
            self.open[fd] = path

        def deleted():
            self.open.pop(fd, None)
            os.unlink(path)

        return fd, deleted

    def is_private(self, of):
        return True  # modes say nothing there

    def open_lock(self, path, *, new):
        fd = super().open_lock(path, new=new)
        with self._lock:
            self.open[fd] = os.fspath(path)
        return fd

    def close(self, fd):
        with self._lock:
            self.open.pop(fd, None)
        super().close(fd)

    def write_at(self, fd, data, offset):
        os.lseek(fd, offset, os.SEEK_SET)
        return os.write(fd, data)

    def remove(self, path):
        with self._lock:
            if os.fspath(path) in self.open.values():
                raise PermissionError(errno.EACCES, "the file is open")
        super().remove(path)

    def remove_folder(self, path):
        with self._lock:
            if any(os.path.dirname(p) == os.fspath(path) for p in self.open.values()):
                raise PermissionError(errno.EACCES, "a file in it is open")
        super().remove_folder(path)


class Watched:
    """``ops`` with every write and cut counted, and failing or waiting where a
    test says."""

    def __init__(self, ops):
        self._ops = ops
        self.writes = self.cuts = self.volumes = 0
        self.bytes = 0
        self.fail_write = None  # (which write, the error, how many of its bytes are written first)
        self.fail_cut = None  # an error, for as long as it is set
        self.fail_volume = None
        self.gate = None  # (which write, entered, go)

    def __getattr__(self, name):
        return getattr(self._ops, name)

    def make_volume(self, path):
        if self.fail_volume is not None:
            raise self.fail_volume
        self.volumes += 1
        return self._ops.make_volume(path)

    def write_at(self, fd, data, offset):
        self.writes += 1
        if self.gate is not None and self.writes == self.gate[0]:
            self.gate[1].set()
            assert self.gate[2].wait(WAIT)
        if self.fail_write is not None:
            n, error, first = self.fail_write
            if self.writes == n and first:
                self.fail_write = (n + 1, error, 0)
                done = self._ops.write_at(fd, data[:first], offset)
                self.bytes += done
                return done
            if self.writes >= n:
                raise error
        done = self._ops.write_at(fd, data, offset)
        self.bytes += done
        return done

    def cut(self, fd, length):
        self.cuts += 1
        if self.fail_cut is not None:
            raise self.fail_cut
        self._ops.cut(fd, length)


def full():
    return OSError(errno.ENOSPC, "No space left on device")


def cells_of(k, n=200):
    """Four columns, one of each form and one with nulls; no two ``k`` alike."""
    return [[str(k * 1_000_000 + i) for i in range(n)], [f"place {k} {i} é" for i in range(n)],
            [f"v{(i + k) % 5}" for i in range(n)], [None if (i + k) % 3 else f"{k}.{i}" for i in range(n)]]


def columns_of(k, n=200):
    return [S.encode_column(c) for c in cells_of(k, n)]


def read(block):
    with block.reading(range(block.width)) as columns:
        return [c.cells(0, block.n_rows) for c in columns]
