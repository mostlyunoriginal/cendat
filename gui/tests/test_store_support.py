"""Helpers shared by the store's tests (no tests here): a file system that
fails at a chosen step, the fabricated key, and small engine results."""

from __future__ import annotations

import errno
import os
from pathlib import Path

from cendat.engine import Credential
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, county_case

from cendat_gui.store.atomic import Ops
from cendat_gui.store.guard import KeyGuard

STEPS = ("open_new", "write", "sync", "close", "replace", "rename", "mkdir", "sync_dir", "remove", "remove_tree")


class Crash(BaseException):
    """The process died at this step: nothing after it runs."""


class FaultOps(Ops):
    """Ops that fail at the ``fail_at``-th step (counted from 1).

    ``mode="oserror"``: that step raises ``OSError`` (a full disk) and the
    rest go on as normal, so the code's own clean-up runs. ``mode="crash"``:
    that step and every later one raise :class:`Crash`, as if the process
    had died there. ``busy``: how many times ``replace``/``rename`` report
    a sharing violation first (as Windows does for a file open elsewhere)."""

    def __init__(self, fail_at: int | None = None, mode: str = "oserror", busy: int = 0, only: tuple = ()) -> None:
        self.fail_at = fail_at
        self.mode = mode
        self.busy = busy
        self.only = only
        self.calls: list[str] = []
        self.dead = False
        self.handles: list = []
        self.pauses = 0

    def _step(self, name: str) -> None:
        if self.dead:
            raise Crash(name)
        if self.only and name not in self.only:
            return
        self.calls.append(name)
        if self.fail_at is not None and len(self.calls) == self.fail_at:
            if self.mode == "crash":
                self.dead = True
                raise Crash(name)
            raise OSError(errno.ENOSPC, "No space left on device")

    def open_new(self, path):
        self._step("open_new")
        handle = super().open_new(path)
        self.handles.append(handle)
        return handle

    def write(self, handle, data):
        self._step("write")
        super().write(handle, data)

    def sync(self, handle):
        self._step("sync")
        super().sync(handle)

    def close(self, handle):
        self._step("close")
        super().close(handle)

    def _busy(self) -> None:
        if self.busy > 0:
            self.busy -= 1
            exc = PermissionError(errno.EACCES, "The process cannot access the file because it is being used")
            exc.sharing_violation = True
            raise exc

    def replace(self, source, target):
        self._step("replace")
        self._busy()
        super().replace(source, target)

    def rename(self, source, target):
        self._step("rename")
        self._busy()
        super().rename(source, target)

    def mkdir(self, path):
        self._step("mkdir")
        super().mkdir(path)

    def sync_dir(self, path):
        self._step("sync_dir")
        super().sync_dir(path)

    def remove(self, path):
        self._step("remove")
        super().remove(path)

    def remove_tree(self, path):
        self._step("remove_tree")
        super().remove_tree(path)

    def pause(self, seconds):
        self.pauses += 1

    def die(self) -> None:
        """What the operating system does when the process ends: its open
        files are closed (so they can be deleted on Windows too)."""
        for handle in self.handles:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass


def key_guard() -> tuple[KeyGuard, Credential]:
    credential = Credential(TEST_KEY)
    return KeyGuard(lambda: (credential,)), credential


def make_result(states: dict | None = None):
    """A complete result of a small county query, made by the engine over
    a scenario (no network). Returns ``(result, engine)``; close both."""
    case = county_case(states or {"10": ["001", "003"], "44": ["001", "003"]})
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    result = engine.start(case.query).result()
    return result, engine


def tree(path: Path) -> dict:
    """``{relative path: bytes}`` of every file under ``path``."""
    out = {}
    for here, _dirs, files in os.walk(path):
        for name in files:
            full = Path(here) / name
            out[full.relative_to(path).as_posix()] = full.read_bytes()
    return out


def hidden(folder: Path) -> list[str]:
    return sorted(n for n in os.listdir(folder) if n.startswith("."))
