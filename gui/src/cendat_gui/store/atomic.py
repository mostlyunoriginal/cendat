"""Writing a file, or replacing a folder, so that a crash at any step leaves
the old version or the new one, whole, never a mixture. No Qt imports.

**A file** (:func:`write_file`) is written to a temporary name beside it
(``.NAME.tmp-TOKEN``), flushed and synced to disk, closed, and then moved
over the old one in one step (``os.replace``); on POSIX the folder is then
synced so the move itself survives a power cut. A crash before the move
leaves the old file and a stray temporary one; :func:`recover` deletes the
stray at the next start.

**A folder** (:func:`replace_folder`) is built under a temporary name
(``.NAME.tmp-TOKEN``) by a ``fill`` function, synced, and renamed to
``.NAME.new-TOKEN`` once complete: a ``.new-`` folder is always whole. Then
the old folder, if any, is renamed aside (``.NAME.old-TOKEN``), the new one
renamed into place, and only then is the old one deleted. A failure puts
the old one back. A crash leaves at most one of each, and :func:`recover`
finishes the job at the next start:

* ``.tmp-`` folders are incomplete and are deleted;
* if the folder itself is missing, a ``.new-`` one is put in its place (it
  is complete), else an ``.old-`` one is put back;
* what is left (a ``.new-`` beside a folder that is there, or an ``.old-``
  that was being deleted) is deleted.

So after :func:`recover` the folder is the old version or the new one, and
no temporary sibling remains. (An engine archive saved through ``fill``
makes its own temporary siblings, ``..NAME.tmp-TOKEN.tmp-TOKEN``; they are
recognised and deleted too.)

**Windows.** A file that another program holds open cannot be replaced or
renamed there (a sharing violation, ``PermissionError``). Every move is
tried again a few times with a short pause (:data:`BUSY_TRIES`,
:data:`BUSY_PAUSE`); if it still fails, the temporary copy is deleted and
:class:`FileBusy` says which file is open elsewhere, the old version
untouched.

Every step goes through an :class:`Ops` object, the one place that touches
the file system, so a test can inject a failure (``OSError``, say a full
disk) or a crash (every later step failing too) at each step.
"""

from __future__ import annotations

import errno
import os
import re
import secrets
import shutil
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from .jsonfile import StoreError

BUSY_TRIES = 8
BUSY_PAUSE = 0.05
_WINDOWS = sys.platform.startswith("win")


class FileBusy(StoreError):
    """A file or folder could not be replaced because another program has it
    open; the old version is unchanged."""


class Ops:
    """Every file-system step of a write. A test subclass may fail any of
    them; the step's name is the method's."""

    def open_new(self, path: Path) -> BinaryIO:
        return open(path, "xb")

    def write(self, handle: BinaryIO, data: bytes) -> None:
        handle.write(data)

    def sync(self, handle: BinaryIO) -> None:
        handle.flush()
        os.fsync(handle.fileno())

    def close(self, handle: BinaryIO) -> None:
        handle.close()

    def replace(self, source: Path, target: Path) -> None:
        os.replace(source, target)

    def rename(self, source: Path, target: Path) -> None:
        os.rename(source, target)

    def mkdir(self, path: Path) -> None:
        os.mkdir(path)

    def sync_dir(self, path: Path) -> None:
        """Make a folder's entries durable (POSIX); Windows has no such call
        for a folder."""
        if _WINDOWS:
            return
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def remove(self, path: Path) -> None:
        os.unlink(path)

    def remove_tree(self, path: Path) -> None:
        _remove_tree(path)

    def pause(self, seconds: float) -> None:
        time.sleep(seconds)


def _remove_tree(path: Path) -> None:
    """Delete a folder and everything in it, read-only files included (on
    Windows ``rmtree`` stops at a read-only file); a link is removed, never
    followed."""

    def retry(func: Any, name: Any, _info: Any) -> None:
        try:
            os.chmod(name, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        func(name)

    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:  # pragma: no cover - the 3.11 spelling
        shutil.rmtree(path, onerror=retry)


DEFAULT_OPS = Ops()


def _token() -> str:
    return secrets.token_hex(4)


def is_busy(exc: BaseException) -> bool:
    """A sharing violation: on Windows a ``PermissionError`` from a move is
    one (the file or a file in the folder is open elsewhere). Elsewhere a
    permission error is not transient and is not retried, unless marked
    (tests mark one to exercise the Windows path on any system)."""
    return isinstance(exc, PermissionError) and (_WINDOWS or getattr(exc, "sharing_violation", False))


def _move(ops: Ops, step: Callable[[Path, Path], None], source: Path, target: Path, what: str, busy_tries: int,
          shown: Path | None = None) -> None:
    """``step(source, target)``, tried again while it is refused as busy;
    still busy, :class:`FileBusy` naming ``shown`` (the target by default)."""
    shown = shown or target
    for attempt in range(busy_tries):
        try:
            step(source, target)
            return
        except PermissionError as exc:
            if not is_busy(exc):
                raise
            if attempt + 1 >= busy_tries:
                raise FileBusy(
                    f"The {what} ({shown.name}) is open in another program, so it could not be replaced. "
                    "Close that program and try again; the previous version is unchanged.",
                    path=shown,
                    code="busy",
                ) from None
            ops.pause(BUSY_PAUSE)


def _quietly(func: Callable[[], Any]) -> None:
    """A clean-up step that must not hide the error being raised (and that
    a crashed process never gets to run)."""
    try:
        func()
    except Exception:  # noqa: BLE001, S110
        pass


def reason(exc: BaseException) -> str:
    """A short, plain reason for a failed write."""
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
        return "the disk is full"
    if isinstance(exc, PermissionError):
        return "permission denied"
    return type(exc).__name__


def _as_store_error(exc: BaseException, what: str, target: Path) -> BaseException:
    if isinstance(exc, StoreError) or not isinstance(exc, OSError):
        return exc
    return StoreError(
        f"The {what} ({target.name}) could not be written ({reason(exc)}); the previous version is unchanged.",
        path=target,
        code="write",
    )


def write_file(path: Any, data: bytes, *, what: str = "file", ops: Ops | None = None, busy_tries: int = BUSY_TRIES) -> None:
    """Write ``data`` to ``path`` atomically (see the module docstring). A
    failure is :class:`StoreError` (``code="write"``, or ``"busy"``) and
    leaves the old file, with no temporary file left behind."""
    ops = ops or DEFAULT_OPS
    target = Path(path)
    tmp = target.parent / f".{target.name}.tmp-{_token()}"
    handle = None
    made = False
    moved = False
    try:
        handle = ops.open_new(tmp)
        made = True
        ops.write(handle, bytes(data))
        ops.sync(handle)
        ops.close(handle)
        handle = None
        _move(ops, ops.replace, tmp, target, what, busy_tries)
        moved = True
        ops.sync_dir(target.parent)
    except BaseException as exc:
        if handle is not None:
            _quietly(lambda: ops.close(handle))
        if made and not moved:
            _quietly(lambda: ops.remove(tmp))
        if moved and isinstance(exc, OSError):
            return  # only the folder's sync failed: the new file is in place
        error = _as_store_error(exc, what, target)
        if error is exc:
            raise
        raise error from None


def replace_folder(path: Any, fill: Callable[[Path], None], *, what: str = "folder", ops: Ops | None = None,
                   busy_tries: int = BUSY_TRIES) -> None:
    """Make ``path`` the folder ``fill`` builds, replacing any folder there
    only once the new one is complete (see the module docstring).

    ``fill(tmp)`` is given a path that does not exist yet and must create
    the folder there (``Ops.mkdir`` and :func:`write_file`, or an engine
    archive's ``save``) and sync its files. A failure is
    :class:`StoreError` (an ``OSError`` from any step) and leaves the old
    folder in place; any other error from ``fill`` is raised as it is,
    after the temporary folder is removed."""
    ops = ops or DEFAULT_OPS
    target = Path(path)
    token = _token()
    tmp = target.parent / f".{target.name}.tmp-{token}"
    new = target.parent / f".{target.name}.new-{token}"
    old = target.parent / f".{target.name}.old-{token}"
    stage = "build"
    try:
        fill(tmp)
        _sync_tree(ops, tmp)
        _move(ops, ops.rename, tmp, new, what, busy_tries, target)
        stage = "new"
        ops.sync_dir(target.parent)
        if os.path.lexists(target):
            _move(ops, ops.rename, target, old, what, busy_tries, target)
            stage = "aside"
        try:
            _move(ops, ops.rename, new, target, what, busy_tries)
        except BaseException:
            if stage == "aside":
                _quietly(lambda: ops.rename(old, target))
            raise
        stage = "done"
        ops.sync_dir(target.parent)
    except BaseException as exc:
        if stage == "build":
            _quietly(lambda: ops.remove_tree(tmp) if os.path.lexists(tmp) else None)
        elif stage in ("new", "aside"):
            _quietly(lambda: ops.remove_tree(new) if os.path.lexists(new) else None)
        if not (stage == "done" and isinstance(exc, OSError)):
            error = _as_store_error(exc, what, target)
            if error is exc:
                raise
            raise error from None
        # Only the final sync failed: the new folder is in place.
    _quietly(lambda: ops.remove_tree(old) if os.path.lexists(old) else None)


def remove_folder(path: Any, *, ops: Ops | None = None) -> None:
    """Delete a folder so that a crash midway leaves either the folder whole
    or nothing under its name: it is renamed aside first (an ``.old-``
    sibling, which :func:`recover` deletes), then deleted."""
    ops = ops or DEFAULT_OPS
    target = Path(path)
    if not os.path.lexists(target):
        return
    old = target.parent / f".{target.name}.old-{_token()}"
    try:
        _move(ops, ops.rename, target, old, "folder", BUSY_TRIES, target)
    except OSError as exc:
        raise StoreError(f"The folder {target.name} could not be deleted ({reason(exc)}).", path=target, code="write") from None
    _quietly(lambda: ops.remove_tree(old))


def _sync_tree(ops: Ops, folder: Path) -> None:
    """Sync every folder of a tree just built (its files were synced as
    they were written)."""
    if _WINDOWS or not os.path.isdir(folder):
        return
    for here, dirs, _files in os.walk(folder):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(here, d))]
        ops.sync_dir(Path(here))


def _sibling_re(name: str) -> re.Pattern:
    return re.compile(r"(\.+)" + re.escape(name) + r"\.(tmp|new|old)-[0-9a-f]+((?:\.(?:tmp|old)-[0-9a-f]+)*)")


def strays(path: Any) -> list[Path]:
    """The temporary siblings of ``path`` that a write may have left."""
    target = Path(path)
    pattern = _sibling_re(target.name)
    try:
        names = sorted(os.listdir(target.parent))
    except OSError:
        return []
    return [target.parent / n for n in names if pattern.fullmatch(n)]


def recover(path: Any, *, ops: Ops | None = None) -> list[str]:
    """Finish or undo whatever a crash interrupted at ``path`` (see the
    module docstring) and delete every temporary sibling. Returns what was
    done, for a log. A stray that cannot be deleted is left (it is tried
    again at the next start); a folder that cannot be moved back into place
    is :class:`StoreError`."""
    ops = ops or DEFAULT_OPS
    target = Path(path)
    pattern = _sibling_re(target.name)
    done: list[str] = []
    found: dict[str, list[Path]] = {"tmp": [], "new": [], "old": []}
    for stray in strays(target):
        match = pattern.fullmatch(stray.name)
        nested = len(match.group(1)) > 1 or bool(match.group(3))  # an engine's own temporary sibling
        found["tmp" if nested else match.group(2)].append(stray)
    if not os.path.lexists(target):
        for kind in ("new", "old"):  # a complete new version, else the old one back
            if found[kind]:
                chosen = max(found[kind], key=_mtime)
                try:
                    ops.rename(chosen, target)
                except OSError as exc:
                    raise StoreError(
                        f"{target.name} could not be put back in place after an interruption ({reason(exc)}).",
                        path=target,
                        code="write",
                    ) from None
                found[kind].remove(chosen)
                done.append(f"restored {kind}")
                break
    for kind in ("tmp", "new", "old"):
        for stray in found[kind]:
            try:
                if os.path.isdir(stray) and not os.path.islink(stray):
                    ops.remove_tree(stray)
                else:
                    ops.remove(stray)
                done.append(f"removed {kind}")
            except OSError:
                pass
    return done


def _mtime(path: Path) -> float:
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return 0.0
