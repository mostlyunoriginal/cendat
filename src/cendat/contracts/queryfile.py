"""Saving a query to a file, reading it back, and the Python that rebuilds
and runs it.

* :func:`save_query` writes the query's JSON (:meth:`~.query.Query.to_json`,
  UTF-8, indented) to a temporary file beside ``path`` and moves it into
  place when complete. An existing file is refused with ``file.exists``
  unless ``overwrite=True``.
* :func:`load_query` reads a query file as untrusted input: it must be a
  plain file (not a folder or a device), at most
  :data:`~.query.MAX_JSON_BYTES`, read through one handle with a bounded
  read, then checked by :meth:`~.query.Query.from_json` (unknown and
  missing fields, a newer schema, wrong types, sizes). Nothing in it is
  executed. Every problem is a :class:`~.errors.QueryFileError`:
  ``file.not_found``, ``file.damaged`` (unreadable, or not a plain file),
  ``query.too_large``, or the reader's own codes.
* :func:`query_to_python` is declared: the script that rebuilds the query
  with literals and runs it, reading the key from ``CENSUS_API_KEY``. It
  arrives with its own work package and raises ``convert.not_available``
  until then.
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

from . import errors as E
from .convert import not_available
from .query import MAX_JSON_BYTES, Query

_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


def _file_error(code: str, message: str, path: Any) -> E.QueryFileError:
    return E.QueryFileError(E.Issue(code=code, message=message, field="file", value=E.describe_value(str(path))))


def save_query(query: Query, path: Any, *, overwrite: bool = False) -> None:
    """Write ``query`` to ``path`` as JSON, atomically."""
    if not isinstance(query, Query):
        raise TypeError("save_query() takes a Query")
    target = Path(os.fspath(path)).absolute()
    if not target.parent.is_dir():
        raise _file_error(E.FILE_NOT_FOUND, "The folder to save the query in does not exist.", target.parent)
    if os.path.lexists(target):
        if not overwrite:
            raise _file_error(E.FILE_EXISTS, "The file already exists; pass overwrite=True to replace it.", target)
        if not os.path.isfile(target) or os.path.islink(target):
            raise _file_error(E.FILE_EXISTS, "Only a file can be replaced; this path holds something else.", target)
    text = json.dumps(query.to_json(), indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    tmp = target.parent / f".{target.name}.tmp-{secrets.token_hex(4)}"
    try:
        with open(tmp, "x", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise _file_error(E.FILE_DAMAGED, f"The query could not be written ({type(exc).__name__}).", target) from None
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_query(path: Any) -> Query:
    """Read a query file as untrusted input (see the module docstring)."""
    target = Path(os.fspath(path))
    try:
        fd = os.open(target, os.O_RDONLY | _O_BINARY | _O_NONBLOCK)
    except FileNotFoundError:
        raise _file_error(E.FILE_NOT_FOUND, "There is no query file at this path.", target) from None
    except OSError as exc:
        raise _file_error(E.FILE_DAMAGED, f"The query file could not be opened ({type(exc).__name__}).", target) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _file_error(E.FILE_DAMAGED, "A query file is a plain file.", target)
        if info.st_size > MAX_JSON_BYTES:
            raise E.QueryFileError(
                E.Issue(code=E.QUERY_TOO_LARGE, message=f"A query file is at most {MAX_JSON_BYTES:,} bytes.", field="file",
                        value=str(info.st_size))
            )
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_JSON_BYTES:
                raise E.QueryFileError(
                    E.Issue(code=E.QUERY_TOO_LARGE, message=f"A query file is at most {MAX_JSON_BYTES:,} bytes.", field="file")
                )
            chunks.append(chunk)
    except OSError as exc:
        raise _file_error(E.FILE_DAMAGED, f"The query file could not be read ({type(exc).__name__}).", target) from None
    finally:
        os.close(fd)
    return Query.from_json(b"".join(chunks))


def query_to_python(query: Query) -> str:
    """The Python script that rebuilds ``query`` and runs it (declared)."""
    if not isinstance(query, Query):
        raise TypeError("query_to_python() takes a Query")
    raise not_available("Generating Python for a query")
