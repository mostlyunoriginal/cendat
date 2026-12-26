"""The calls on files that keeping rows on disk rests on
(:mod:`cendat.engine.storage`), as one small table: everything in which the
systems differ is here. Internal to engines.

========================  ===========================  ===========================
..                        Linux, macOS                 Windows
========================  ===========================  ===========================
a volume                  loses its name as soon as    is deleted by the system as
                          it is made                   its handle closes, also
                                                       when the process is killed
who may read it           folder 0700, files 0600,     whoever the folder's own
                          looked at afterwards         rules let; a user's own
                                                       folder names nobody else
told alive                ``flock``, dropped with the  a byte locked, dropped the
                          process                      same way
removing an open file     allowed                      refused: nothing here does
                                                       it
cutting an open file      allowed                      allowed
========================  ===========================  ===========================

No call takes a lock or looks at a permit: that is their caller's."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import Any, Optional

WINDOWS = os.name == "nt"
#: The errors that mean there is no room: on the disk, or in the user's share.
NO_ROOM = frozenset({errno.ENOSPC, errno.EFBIG, getattr(errno, "EDQUOT", errno.ENOSPC)})
#: The errors that mean this process, or the system, has no more files to open.
NO_FILES = frozenset({errno.EMFILE, errno.ENFILE})

_NEW = os.O_RDWR | os.O_CREAT | os.O_EXCL
_PRIVATE = getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)


class FileOps:
    """What this system does. A test puts another in its place."""

    def make_folder(self, path: Path) -> None:
        os.mkdir(path, 0o700)

    def make_volume(self, path: Path) -> tuple:
        """``(descriptor, what to call once it is closed, or None)`` of a new
        file for this process alone, gone when it closes."""
        if WINDOWS:
            return os.open(path, _NEW | _PRIVATE | os.O_TEMPORARY, 0o600), None  # type: ignore[attr-defined]
        fd = os.open(path, _NEW | _PRIVATE, 0o600)
        try:
            os.unlink(path)
        except BaseException:
            os.close(fd)
            raise
        return fd, None

    def is_private(self, of: Any) -> bool:
        """Whether nobody but this user may read ``of`` (a path or a
        descriptor), as far as the system says: Windows' modes say nothing."""
        if WINDOWS:
            return True
        info = os.stat(of)
        return info.st_uid == os.geteuid() and not stat.S_IMODE(info.st_mode) & 0o077

    def open_lock(self, path: Path, *, new: bool) -> int:
        return os.open(path, (_NEW if new else os.O_RDWR) | _PRIVATE, 0o600)

    def try_lock(self, fd: int) -> Optional[bool]:
        """Take the lock of an open file, for as long as it is open. False:
        another has it. None: here it cannot be told."""
        try:
            if WINDOWS:
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            return False if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK) else None
        return True

    def is_at(self, fd: int, path: Path) -> bool:
        """Whether ``path`` still is the file ``fd`` has open. On Windows it is:
        an open file cannot be removed."""
        if WINDOWS:
            return True
        try:
            return os.path.samestat(os.fstat(fd), os.stat(path))
        except OSError:
            return False

    def write_at(self, fd: int, data: Any, offset: int) -> int:
        """Write some of ``data`` at ``offset``; how much. The caller holds the
        lock that the file's position is moved under."""
        if WINDOWS:
            os.lseek(fd, offset, os.SEEK_SET)
            return os.write(fd, data)
        return os.pwrite(fd, data, offset)

    def cut(self, fd: int, length: int) -> None:
        os.ftruncate(fd, length)

    def close(self, fd: int) -> None:
        os.close(fd)

    def remove(self, path: Path) -> None:
        os.unlink(path)

    def remove_folder(self, path: Path) -> None:
        """An empty one."""
        os.rmdir(path)

    def names(self, path: Path) -> list:
        """What is in a folder that is one, and not a link to one."""
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a folder")
        return os.listdir(path)


THIS_SYSTEM = FileOps()
