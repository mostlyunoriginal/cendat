"""Opening a query file that came from outside. No Qt here.

A path to open arrives from the user's file dialog, from the command line,
or from a second launch (:mod:`cendat_gui.handover`). Before anything is
read, :func:`local_file` refuses what is not a plain file on this machine:

* network and device paths (``\\\\server\\share``, ``\\\\?\\…``, ``\\\\.\\…``, and
  the same with forward slashes), before the path is touched at all, so no
  network share is contacted;
* anything that, once resolved, is not a regular file: a folder, a device,
  a FIFO (looked at with ``stat``, which does not open it).

Then :func:`open_query` reads it with the store's loader, as a file from
someone else (:func:`cendat_gui.store.querydoc.load_query_file`): nothing in
it runs. Every refusal is a :class:`~cendat_gui.store.StoreError` with the
ordinary "could not open" message.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

from .store import StoreError
from .store.querydoc import QueryDocument, load_query_file


def _name(path: str) -> str:
    return os.path.basename(path.replace("\\", "/").rstrip("/")) or path


def _refuse(path: str, why: str) -> StoreError:
    return StoreError(f"Could not open {_name(path)}: {why}", path=None, code="missing")


def _network_or_device(path: str) -> bool:
    return path.startswith(("\\\\", "//")) or path.startswith(("\\/", "/\\"))


def local_file(path: Any) -> Path:
    """``path`` resolved, if it is a regular file on this machine; else
    :class:`StoreError`."""
    if not isinstance(path, (str, os.PathLike)):
        raise _refuse(str(path), "it is not a file path.")
    text = os.fspath(path)
    if not text or "\0" in text:
        raise _refuse(text, "it is not a file path.")
    if _network_or_device(text):
        raise _refuse(text, "network and device paths are not opened.")
    try:
        resolved = Path(text).resolve(strict=True)
    except (OSError, RuntimeError):
        raise _refuse(text, "there is no such file.") from None
    if _network_or_device(str(resolved)):
        raise _refuse(text, "network and device paths are not opened.")
    try:
        mode = os.stat(resolved).st_mode
    except OSError:
        raise _refuse(text, "there is no such file.") from None
    if not stat.S_ISREG(mode):
        raise _refuse(text, "it is not a file.")
    return resolved


def open_query(path: Any) -> QueryDocument:
    """The query file at ``path``, checked as above and read by the store's
    loader; :class:`StoreError` with a message for the user otherwise."""
    resolved = local_file(path)
    try:
        return load_query_file(resolved)
    except StoreError as exc:
        raise _refuse(os.fspath(path), exc.message) from None
