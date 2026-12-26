"""Rows kept on disk while a run and its results need them: scratch, never
something a user saved. Internal to engines, and not used by the engine yet.

**A volume** is one file of blocks (:mod:`cendat.engine.blocks`, the very form
rows have in memory), one after another::

    0                    mark                      end            reach
    | blocks that were kept | blocks of whoever has it | half a write |

It is appended to at its *end*, by one reply at a time. Keeping moves the *mark*
up to the end; discarding cuts the file back to the mark. So nothing that was
kept is ever written over, there are no holes and there is no list of free
places. A write that fails leaves the end where it was, and the next goes over
what it left.

**A storage** (:class:`RowStorage`) is the volumes of one run, for as long as
anybody holds it: the run, its result, a retry's result, each reply that has
something lent. It is made for a run and not for an engine, so two runs of one
engine can keep their rows in different places, and a run's place does not change
under it.

**A loan** (:class:`Loan`) is one reply's use of a volume, which it gets at its
first write. It ends once: by :meth:`Loan.give_back`, called by the thread that
writes when it has really returned. Until then the volume is lent, whoever has
given the reply up meanwhile: :meth:`Loan.cancel` only marks it, and from then on
nothing of it is kept.

**Errors.** Everything that goes wrong with the disk is one class,
:class:`StorageFailed`: no room, a folder that cannot be used, no more files to
open, bytes that are not what was written. It names no path, for failures are kept
in saved results and a path holds the user's name. A volume that cannot be cut
back is not lent again (:attr:`RowStorage.spoiled`), whether or not anybody heard
the error; what it kept is read as before.

**Where.** :func:`default_folder`, or the one that is given. In it each process
has a folder of its own, made at the first write and not before, with a file
``lock`` that it holds locked while it lives. Whoever makes one removes those of
processes that are gone: those whose lock it can take. Process numbers are never
looked at, and only what has the names given here is touched.

**A process that forks**: the child reads what it was born with and writes
nothing into it; it has a folder of its own as soon as it needs one, and removes
nothing of its parent's.

**Locks.** A storage's own lock and the one of the folders are held for a few
steps and never around a call on a file. A file's position is moved under its
source's lock, so on Windows, where reading moves it too, whoever reads a volume
waits for the one call that is writing to it. Every call on a file is made with the caller's turn of the permit
aside."""

from __future__ import annotations

import atexit
import errno
import functools
import gc
import os
import re
import secrets
import sys
import threading
import weakref
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from cendat.contracts import CendatError, Issue, OperationCancelled, RunStateError

from . import store as _store
from .blocks import BlockDamaged, BlockLayout, FileSource, SealedBlock, write_block
from .fileops import NO_FILES, NO_ROOM, THIS_SYSTEM, FileOps
from .permit import aside, crossing

#: The most files a storage has open, unless it is told another number: a run
#: has one for each reply that holds rows on disk at one time, and one for each
#: part that waits to be joined.
MOST_FILES = 64
#: How much is handed to the system at once, where the pieces are smaller.
WRITE_BYTES = 256 * 1024
#: How much is read at once when what was written is searched.
FIND_BYTES = 1024 * 1024
_FOLDER = re.compile(r"p-[0-9a-f]{16}")
_VOLUME = re.compile(r"v-[0-9a-f]+")
_LOCK = "lock"


# --------------------------------------------------------------------------
# What goes wrong
# --------------------------------------------------------------------------


class _NotPrivate(Exception):
    """What was made in the root can be read by others."""


class StorageFailed(CendatError):
    """The disk did not do what was asked of it. ``wanted`` and ``written``: of
    a write, how many bytes had been asked for when it failed, and how many of
    those are in the file. Its code is ``engine.temporary_storage``, or
    ``file.unavailable`` when no more files can be opened."""

    def __init__(self, issues: Any, wanted: int = 0, written: int = 0) -> None:
        super().__init__(issues)
        self.wanted = wanted
        self.written = written


_ELSEWHERE = "Free some space, or choose another folder for cendat's storage, then try again."


def _failed(message: str, *, code: str = "engine.temporary_storage", wanted: int = 0, written: int = 0) -> StorageFailed:
    return StorageFailed(Issue(code=code, message=message, retryable=True), wanted, written)


def _no_files() -> StorageFailed:
    return _failed("Too many files are open for another one. Rows of large results are kept in files: close results that are no longer "
                   "needed, make fewer requests at once, or raise the limit on open files of this process.", code="file.unavailable")


def _not_written(exc: Optional[OSError], wanted: int, written: int) -> StorageFailed:
    if exc is None or exc.errno in NO_ROOM:
        text = "The disk that holds the rows of large results is full. " + _ELSEWHERE
    else:
        text = f"Rows could not be written to cendat's storage folder ({type(exc).__name__}). " + _ELSEWHERE
    return _failed(text, wanted=wanted, written=written)


def _not_private(chosen: bool) -> StorageFailed:
    which = "The folder that was chosen for cendat's storage" if chosen else "Your cache folder, where cendat keeps rows on disk,"
    what = "Choose a folder on a disk that keeps file permissions" + (", or leave the setting out." if chosen else " for cendat's storage.")
    return _failed(f"{which} cannot be kept to you alone: its disk does not keep file permissions, so other users of this computer could "
                   f"read the rows, which are not encrypted. {what}")


def _unreadable(_exc: BlockDamaged) -> StorageFailed:
    """What every reader of a block of a volume is given when its bytes are not
    the ones that were written (:attr:`~cendat.engine.blocks.FileSource.refuse`)."""
    return _failed("Rows read back from cendat's storage on disk are not the ones that were written. Run the query again; if it "
                   "happens again, choose another folder for the storage.")


def _given_up() -> OperationCancelled:
    return OperationCancelled(Issue(code="operation.cancelled", message="The reply was given up while its rows were written to disk."))


# --------------------------------------------------------------------------
# A process's folder
# --------------------------------------------------------------------------


def default_folder(system: str = sys.platform) -> Path:
    """The folder of the user's own caches on this system, and ours in it."""
    if system == "win32":
        base = os.environ.get("LOCALAPPDATA")
        cache = Path(base) if base else Path.home() / "AppData" / "Local"
    elif system == "darwin":
        cache = Path.home() / "Library" / "Caches"
    else:
        base = os.environ.get("XDG_CACHE_HOME")
        cache = Path(base) if base and os.path.isabs(base) else Path.home() / ".cache"
    return cache / "cendat" / "rows"


class _Place:
    """The folder of this process under one root, and its lock."""

    __slots__ = ("ops", "key", "path", "fd", "count", "pid")

    def __init__(self, ops: FileOps, root: Path, path: Path, fd: int) -> None:
        self.ops, self.key, self.path, self.fd = ops, (ops, os.fspath(root)), path, fd
        self.count = 1  # the storages that use it
        self.pid = os.getpid()


_places: dict = {}
_places_lock = threading.Lock()
#: Places whose storage was collected without having been closed. Appended to
#: when an object is collected, at any point of any thread's work, so without
#: a lock; let go of by whoever takes or gives up a place next.
_dropped: deque = deque()


def _make_place(ops: FileOps, root: Path) -> _Place:
    """A new folder under ``root``, locked. Called outside every lock."""
    os.makedirs(root, mode=0o700, exist_ok=True)
    for _ in range(100):
        path = root / f"p-{secrets.token_hex(8)}"
        ops.make_folder(path)
        try:
            if not ops.is_private(path):
                raise _NotPrivate
            fd = ops.open_lock(path / _LOCK, new=True)
        except (OSError, _NotPrivate):
            if _quietly(ops.remove_folder, path):
                raise
            continue  # it is gone: another process took it for one that was left behind, for it was not locked yet
        if ops.try_lock(fd) is not False and ops.is_at(fd, path / _LOCK):
            return _Place(ops, root, path, fd)
        ops.close(fd)
        _clear_dead(ops, path)
    raise _failed("cendat's storage folder could not be locked. " + _ELSEWHERE)  # pragma: no cover - a hundred times taken away


def _quietly(call: Callable, *args: Any) -> bool:
    """Whether a call on a file went well: for what is as well done later, or by
    somebody else."""
    try:
        call(*args)
    except OSError:
        return False
    return True


def _clear_dead(ops: FileOps, path: Path) -> None:
    """Remove a folder if the process that made it is gone. What is not ours in
    it stays, and the folder then too."""
    try:
        names = ops.names(path)
    except OSError:
        return
    if _LOCK in names:
        try:
            fd = ops.open_lock(path / _LOCK, new=False)
        except OSError:
            return
        if ops.try_lock(fd) is not True:
            ops.close(fd)
            return
        for name in names:
            if _VOLUME.fullmatch(name):
                _quietly(ops.remove, path / name)
        # Before the lock is let go of, or its maker could take it only to lose
        # it. Where an open file cannot be removed, that its maker has it open is
        # what keeps it.
        removed = _quietly(ops.remove, path / _LOCK)
        ops.close(fd)
        if not removed:
            _quietly(ops.remove, path / _LOCK)
    _quietly(ops.remove_folder, path)  # one without a lock goes if it is empty: its maker, if it lives, makes another


def _sweep(ops: FileOps, root: Path, own: str) -> None:
    for name in os.listdir(root):
        if name != own and _FOLDER.fullmatch(name):
            _clear_dead(ops, root / name)


def _clear_place(place: _Place) -> None:
    """This process's folder is not needed any more. In a forked child it is
    its parent's."""
    if place.pid != os.getpid() or place.fd < 0:
        return
    fd, place.fd = place.fd, -1
    _quietly(place.ops.close, fd)
    _quietly(place.ops.remove, place.path / _LOCK)
    _quietly(place.ops.remove_folder, place.path)


def _take_place(ops: FileOps, root: Path) -> _Place:
    """This process's folder under ``root``, made if there is none; to be given
    up by :func:`_give_up_place`. Called with the turn aside."""
    _settle()
    key = (ops, os.fspath(root))
    with _places_lock:
        place = _places.get(key)
        if place is not None:
            place.count += 1
            return place
    made = _make_place(ops, root)
    with _places_lock:
        place = _places.setdefault(key, made)
        if place is not made:
            place.count += 1
    if place is not made:
        _clear_place(made)
    else:
        _quietly(_sweep, ops, root, made.path.name)
    return place


def _give_up_place(place: _Place) -> None:
    with _places_lock:
        place.count -= 1
        last = not place.count
        if last and _places.get(place.key) is place:
            del _places[place.key]
    if last:
        _clear_place(place)


def _settle() -> None:
    while _dropped:
        try:
            place = _dropped.popleft()
        except IndexError:  # another thread had it
            return
        _give_up_place(place)


@atexit.register
def _at_exit() -> None:
    """The volumes go with the process; its folders are removed here, or, where
    a volume that is open keeps one, by the next process that starts."""
    _settle()
    for place in list(_places.values()):
        _clear_place(place)


def _in_a_forked_child() -> None:
    """The child has nothing under any root yet. The descriptors of its
    parent's locks are closed, or the lock would outlive the parent."""
    global _places_lock
    _places_lock = threading.Lock()  # another thread of the parent may have held it
    for place in list(_places.values()) + list(_dropped):
        _quietly(os.close, place.fd)
        place.fd = -1
    _places.clear()
    _dropped.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_in_a_forked_child)


# --------------------------------------------------------------------------
# A volume
# --------------------------------------------------------------------------


def _volume_gone(tokens: list, let_go: Callable[[Iterable], None], after: Optional[Callable[[], Any]]) -> None:
    """A volume's file has closed. It may have been collected: nothing here
    takes a lock."""
    let_go(tokens)
    if after is not None:
        after()


class _Volume:
    """One file. ``mark``, ``end``, ``reach`` and ``tokens`` change under the
    storage's lock; the file is written and cut by whoever it is lent to."""

    __slots__ = ("ops", "source", "mark", "end", "reach", "tokens", "kept", "spoiled", "pid")

    def __init__(self, ops: FileOps, path: Path, let_go: Callable[[Iterable], None]) -> None:
        self.ops = ops
        self.mark = self.end = self.reach = 0
        self.tokens: list = []  # of its blocks, in the order they were written
        self.kept = 0  # how many of those blocks are below the mark
        self.spoiled = False
        self.pid = os.getpid()
        fd, after = ops.make_volume(path)
        self.source = FileSource(fd, owns=True, then=functools.partial(_volume_gone, self.tokens, let_go, after))
        self.source.refuse = _unreadable
        if not ops.is_private(fd):
            self.source.close()
            raise _NotPrivate

    def put(self, data: Any, offset: int, wanted: int, before: int) -> None:
        """All of ``data`` at ``offset``. ``wanted``, ``before``: of the block
        at work, the bytes asked for so far and those written before these."""
        view = memoryview(data)
        done = 0
        while done < len(view):
            failed = None
            try:
                with aside():
                    crossing("a file")
                    with self.source.lock:
                        n = self.ops.write_at(self.source._fd, view[done:], offset + done)
            except OSError as exc:
                n, failed = 0, exc
            if not n:
                raise _not_written(failed, wanted, before + done) from None
            done += n
            self.reach = max(self.reach, offset + done)

    def cut(self, length: int) -> None:
        """The file ends at ``length``; an ``OSError`` if it cannot."""
        with aside():
            crossing("a file")
            with self.source.lock:
                self.ops.cut(self.source._fd, length)
        self.reach = length


class _Out:
    """The sink of one block: small pieces are gathered, large ones written as
    they come."""

    __slots__ = ("volume", "start", "asked", "done", "small")

    def __init__(self, volume: _Volume) -> None:
        self.volume, self.start = volume, volume.end
        self.asked = self.done = 0
        self.small = bytearray()

    def write(self, piece: Any) -> None:
        view = memoryview(piece).cast("B")
        self.asked += len(view)
        if len(self.small) + len(view) <= WRITE_BYTES:
            self.small += view
            return
        self.flush()
        if len(view) >= WRITE_BYTES:
            self._put(view)
        else:
            self.small += view

    def flush(self) -> None:
        if self.small:
            data, self.small = self.small, bytearray()
            self._put(data)

    def _put(self, data: Any) -> None:
        self.volume.put(data, self.start + self.done, self.asked, self.done)
        self.done += len(data)


# --------------------------------------------------------------------------
# A loan
# --------------------------------------------------------------------------


class Loan:
    """One reply's use of a volume (see the module). A ``with`` block gives it
    back. :meth:`write`, :meth:`copy` and :meth:`discard` are for the thread that
    has it; :meth:`commit` and :meth:`cancel` for whoever decides about it."""

    __slots__ = ("_storage", "_volume", "_busy", "_over", "_back")

    def __init__(self, storage: "RowStorage") -> None:
        self._storage = storage
        self._volume: Optional[_Volume] = None
        self._busy = False  # a write is under way
        self._over = False  # nothing more is written or kept
        self._back = False  # its thread is done with it

    def write(self, columns: Iterable, n_rows: int) -> SealedBlock:
        """The columns as a block at the end of the volume. They are walked
        once, and none is kept."""
        return self._append(lambda sink: write_block(columns, n_rows, sink))

    def copy(self, block: SealedBlock) -> SealedBlock:
        """A block as it is, at the end of the volume: the same bytes, and
        another block as far as any cache is concerned."""
        def put(sink: Callable[[Any], Any]) -> BlockLayout:
            block.copy(sink)
            return block.layout

        return self._append(put)

    def _append(self, put: Callable[[Callable[[Any], Any]], BlockLayout]) -> SealedBlock:
        storage = self._storage
        with storage._lock:
            self._check()
            self._busy = True
        try:
            if self._volume is None:
                self._volume = storage._volume_to_lend()
            block = storage._write(self._volume, put)
        finally:
            with storage._lock:
                self._busy = False
                back = self._back
            if back:
                self._end_quietly()  # it was given back meanwhile: now it is
            over = self._over or back
        if over:
            raise _given_up()
        return block

    def _check(self) -> None:
        """Called with the storage's lock held."""
        if self._back:
            raise RunStateError(Issue(code="run.bad_state", message="This part of the storage was given back."))
        if self._over:
            raise _given_up()

    def commit(self) -> bool:
        """Keep every block written so far. False, and nothing is kept, once
        the loan was cancelled or given back: nothing is kept late. No call on a
        file is made."""
        with self._storage._lock:
            if self._over or self._back:
                return False
            if self._volume is not None:
                self._volume.mark, self._volume.kept = self._volume.end, len(self._volume.tokens)
            return True

    def discard(self) -> None:
        """Let go of the blocks that were not kept: the file is cut back, and
        the loan may go on. While a write is under way this is
        :meth:`cancel`."""
        with self._storage._lock:
            if self._busy:
                self._over = True
                return
            if self._back:
                return
        if self._volume is not None:
            self._storage._cut_back(self._volume)

    def cancel(self) -> None:
        """Nothing more of it is kept or written. The volume stays lent: whoever
        writes to it may be waiting for the disk."""
        with self._storage._lock:
            self._over = True

    def give_back(self) -> None:
        """The thread that had it has returned: what was not kept is cut away,
        and the volume can be lent again. Counted once, whatever is raised. While
        a write is under way it takes effect when that ends."""
        with self._storage._lock:
            if self._back:
                return
            self._back = True
            if self._busy:
                return
        self._end()

    def _end(self) -> None:
        storage, volume = self._storage, self._volume
        try:
            if volume is not None:
                storage._cut_back(volume)
        finally:
            storage._take_back(volume)

    def _end_quietly(self) -> None:
        """:meth:`_end`, on the way out of a write that has its own ending: what
        fails is remembered by the storage."""
        try:
            self._end()
        except Exception:  # noqa: BLE001 - said above
            pass

    def __enter__(self) -> "Loan":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.give_back()


# --------------------------------------------------------------------------
# A run's storage
# --------------------------------------------------------------------------


class RowStorage:
    """The volumes of one run (see the module), under ``root`` (by default
    :func:`default_folder`). ``most_files``: how many are open at once; a write
    that would need another is refused, for waiting would be for somebody else's
    rows. Closed by the last :meth:`release`, by :meth:`close`, or, when it is
    dropped, once nothing reads from it."""

    def __init__(self, root: Any = None, *, ops: FileOps = THIS_SYSTEM, most_files: int = MOST_FILES, cache: Any = None) -> None:
        self.root = default_folder() if root is None else Path(root)
        self._chosen = root is not None
        self.most_files = most_files
        self._ops = ops
        self._cache = _store.CACHE if cache is None else cache
        self._lock = threading.Lock()
        self._volumes: list = []
        self._idle: list = []
        self._opening = 0
        self._place: Optional[_Place] = None
        self._forget_place: Any = None
        self._holds = 0  # loans are among them
        self._held = False  # whether anybody but a loan ever held it
        self._lent = 0
        self._over = False
        self._written = 0

    # -- who holds it --------------------------------------------------------

    def acquire(self) -> None:
        with self._lock:
            if self._over:
                raise RunStateError(Issue(code="run.bad_state", message="The storage of these rows has been closed."))
            self._holds += 1
            self._held = True

    def release(self) -> None:
        """One hold fewer; the last closes it."""
        with self._lock:
            self._holds -= 1
            last = self._holds <= 0
        if last:
            self.close()

    def close(self) -> None:
        """No more is lent, and every file is closed: now, or when the last loan
        is back. Every file is tried whatever one of them raises, then the first
        error is raised; what is open still is counted
        (:attr:`open_files`), and closing again tries it again."""
        with self._lock:
            self._over = True
            if self._lent or self._opening:
                return
            volumes = list(self._volumes)
        failed: Optional[BaseException] = None
        for volume in volumes:
            try:
                volume.source.close()
            except BaseException as exc:  # noqa: BLE001 - raised below, when every file was tried
                failed = failed or exc
        self._cache.sweep()
        with self._lock:
            self._volumes = [v for v in self._volumes if v.source.is_open]
            self._idle.clear()
            place, forget = (None, None) if self._volumes else (self._place, self._forget_place)
            if place is not None:
                self._place = self._forget_place = None
        if place is not None and forget.detach() is not None:
            with aside():
                crossing("a file")
                _give_up_place(place)
        if failed is not None:
            raise failed

    def __enter__(self) -> "RowStorage":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- what it takes -------------------------------------------------------

    @property
    def closed(self) -> bool:
        """Whether every file has been closed and none will be opened."""
        with self._lock:
            return self._over and not (self._lent or self._opening) and not any(v.source.is_open for v in self._volumes)

    @property
    def open_files(self) -> int:
        with self._lock:
            return sum(v.source.is_open for v in self._volumes)

    @property
    def spoiled(self) -> int:
        """How many volumes could not be cut back and are not lent again."""
        with self._lock:
            return sum(v.spoiled for v in self._volumes)

    @property
    def bytes_kept(self) -> int:
        """On disk, of blocks that were kept."""
        with self._lock:
            return sum(v.mark for v in self._volumes)

    @property
    def bytes_above(self) -> int:
        """On disk, of blocks that are not kept yet."""
        with self._lock:
            return sum(v.end - v.mark for v in self._volumes)

    @property
    def bytes_written(self) -> int:
        """Of every block ever written whole, discarded ones too."""
        with self._lock:
            return self._written

    @property
    def cached_bytes(self) -> int:
        """In memory, what the cache holds of its blocks."""
        with self._lock:
            tokens = {t for v in self._volumes for t in v.tokens}
        cache = self._cache
        cache.sweep()
        with cache._lock:
            return sum(entry.size for table in (cache._idle, cache._pinned) for key, entry in table.items() if key[0] in tokens)

    @property
    def folder(self) -> Optional[Path]:
        """This process's folder, once something was written."""
        place = self._place
        return None if place is None else place.path

    # -- lending -------------------------------------------------------------

    def lend(self) -> Loan:
        """A loan for one reply. It is a hold on the storage until it is given
        back, and has no file before its first write."""
        with self._lock:
            if self._over:
                raise RunStateError(Issue(code="run.bad_state", message="The storage of these rows has been closed."))
            self._holds += 1
            self._lent += 1
        return Loan(self)

    def _take_back(self, volume: Optional[_Volume]) -> None:
        """A loan has ended. If that was the last hold on a storage that others
        held before, or that was to be closed, it is closed."""
        with self._lock:
            if volume is not None and not volume.spoiled:
                self._idle.append(volume)
            self._lent -= 1
            self._holds -= 1
            last = (self._held and self._holds <= 0) or (self._over and not self._lent)
        if last:
            self.close()

    def _volume_to_lend(self) -> _Volume:
        with self._lock:
            if self._idle:
                return self._idle.pop()
            full = len(self._volumes) + self._opening >= self.most_files
            if not full:
                self._opening += 1
        if full:
            raise _no_files()
        volume = None
        try:
            with aside():
                crossing("a file")
                volume = self._open_volume()
        finally:
            with self._lock:
                self._opening -= 1
                if volume is not None:
                    self._volumes.append(volume)
        return volume

    def _open_volume(self) -> _Volume:
        """A new file, the folder made first if there is none. When no more
        files can be opened, those that were dropped are collected and it is
        tried once more."""
        def make() -> _Volume:
            return _Volume(self._ops, self._own_place().path / f"v-{secrets.token_hex(8)}", self._cache.let_go)

        try:
            try:
                return make()
            except OSError as exc:
                if exc.errno not in NO_FILES:
                    raise
                gc.collect()
                return make()
        except _NotPrivate:
            raise _not_private(self._chosen) from None
        except OSError as exc:
            raise (_no_files() if exc.errno in NO_FILES else _not_written(exc, 0, 0)) from None

    def _own_place(self) -> _Place:
        place = self._place
        if place is not None:
            if place.pid != os.getpid():
                raise OSError(errno.EIO, "another process's folder")
            return place
        taken = _take_place(self._ops, self.root)
        with self._lock:
            if self._place is None:
                self._place = taken
                self._forget_place = weakref.finalize(self, _dropped.append, taken)
                self._forget_place.atexit = False
                return taken
            place = self._place
        _give_up_place(taken)
        return place

    # -- writing and cutting -------------------------------------------------

    def _write(self, volume: _Volume, put: Callable[[Callable[[Any], Any]], BlockLayout]) -> SealedBlock:
        """One block at the volume's end. When anything fails the end is where
        it was, and what was written is cut away if it can be; if not, the next
        write goes over it."""
        if volume.spoiled or volume.pid != os.getpid():
            raise _not_written(OSError(errno.EIO, "not to be written to"), 0, 0)
        out = _Out(volume)
        try:
            layout = put(out.write)
            out.flush()
        except BaseException:
            if volume.reach > volume.end:
                _quietly(volume.cut, volume.end)
            raise
        block = SealedBlock.written(volume.source, out.start, layout, cache=self._cache)
        with self._lock:
            volume.tokens.append(block.token)
            volume.end = out.start + out.done
            self._written += out.done
        return block

    def _cut_back(self, volume: _Volume) -> None:
        """Forget what is above the mark. If the file cannot be cut, the volume
        is spoiled, and that is remembered before it is said."""
        with self._lock:
            gone = volume.tokens[volume.kept:]
            del volume.tokens[volume.kept:]
            volume.end = volume.mark
            cut = volume.reach > volume.mark and not volume.spoiled and volume.pid == os.getpid()
        if gone:
            self._cache.let_go(gone)
            self._cache.sweep()
        if not cut:
            return
        try:
            volume.cut(volume.mark)
        except BaseException as exc:
            with self._lock:
                volume.spoiled = True
            if isinstance(exc, OSError):
                raise _not_written(exc, 0, 0) from None
            raise

    # -- a search of what was written ----------------------------------------

    def find(self, test: Callable[[bytes], bool], longest: int, *, piece: int = FIND_BYTES, kept: bool = False) -> bool:
        """Whether ``test`` finds something in what was written and not kept yet
        (``kept``: in all there is), half-written bytes included. It is given the
        bytes of the files, ``piece`` at a time, each with the ``longest - 1``
        before it, so that nothing of that length is missed between two.

        Text is there as it was received, in UTF-8, a cell or a dictionary's
        value whole; numbers are not text. Two cells that follow each other have
        nothing between them, so ``test`` may find what neither holds alone."""
        with self._lock:
            volumes = list(self._volumes)
        for volume in volumes:
            at = 0 if kept else volume.mark
            before = b""
            while at < volume.reach:
                n = min(piece, volume.reach - at)
                try:
                    data = before + volume.source.read(at, n)
                except BlockDamaged as exc:
                    if at + n > volume.reach:
                        continue  # it was cut back meanwhile
                    raise _unreadable(exc) from None
                if test(data):
                    return True
                before = data[len(data) - longest + 1:] if longest > 1 else b""
                at += n
        return False
