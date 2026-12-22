"""One process owns the session and the library. No Qt imports.

:class:`InstanceLock` takes an exclusive, non-blocking lock on a file in the
data directory (``instance.lock``): ``fcntl.flock`` on macOS and Linux, a
one-byte ``msvcrt.locking`` on Windows. Both are held by the open file, so
the operating system releases the lock when the process ends, however it
ends (a crash or a kill included): a lock file left behind never blocks a
later start. A second process that tries finds out at once that another
holds it (:meth:`InstanceLock.acquire` returns False; :func:`held_elsewhere`
asks without keeping the lock). On macOS and Linux the owner's process id
is written in the file for a person to read; nothing relies on it.

Handing a file to the first process is not done here.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from .jsonfile import StoreError

_WINDOWS = sys.platform.startswith("win")
if _WINDOWS:  # pragma: no cover - exercised on Windows
    import msvcrt
else:
    import fcntl


def _try_lock(fd: int) -> bool:
    if _WINDOWS:  # pragma: no cover - exercised on Windows
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    except OSError as exc:
        import errno

        if exc.errno in (errno.EAGAIN, errno.EACCES):
            return False
        raise


def _unlock(fd: int) -> None:
    if _WINDOWS:  # pragma: no cover - exercised on Windows
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class InstanceLock:
    def __init__(self, path: Any) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, *, write_pid: bool = True) -> bool:
        """True if this process now owns the lock (or already did); False if
        another process holds it. A file that cannot be opened at all is
        :class:`StoreError`."""
        if self._fd is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0), 0o600)
        except OSError as exc:
            raise StoreError(f"The app's lock file could not be opened ({type(exc).__name__}).", path=self.path,
                             code="locked") from None
        try:
            if not _try_lock(fd):
                os.close(fd)
                return False
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        if write_pid:
            self._write_pid()
        return True

    def _write_pid(self) -> None:
        # Informational only, and only where the lock does not cover the
        # bytes (on Windows a locked byte cannot be read by anyone else).
        if self._fd is None or _WINDOWS:
            return
        text = f"{os.getpid()}\n".encode()
        try:
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.write(self._fd, text)
            os.ftruncate(self._fd, len(text))
        except OSError:
            pass

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    def __enter__(self) -> InstanceLock:
        if not self.acquire():
            raise StoreError("Another copy of the app is running and owns the session and the library.",
                             path=self.path, code="locked")
        return self

    def __exit__(self, *exc: Any) -> None:
        self.release()


def held_elsewhere(path: Any) -> bool:
    """Whether another process (or another lock object in this one) holds
    the lock at ``path``. Takes and releases the lock when it is free."""
    probe = InstanceLock(path)
    try:
        return not probe.acquire(write_pid=False)
    finally:
        probe.release()
