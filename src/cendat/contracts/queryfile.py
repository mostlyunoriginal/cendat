"""Saving a query to a file, reading it back, and the Python that rebuilds
and runs it.

* :func:`save_query` writes the query's JSON (:meth:`~.query.Query.to_json`,
  UTF-8) to a temporary file beside ``path`` and moves it into place when
  complete. An existing file is refused with ``file.exists`` unless
  ``overwrite=True``. **Every query it writes, :func:`load_query` reads
  back:** the JSON is indented for reading when that fits in
  :data:`~.query.MAX_JSON_BYTES`, and written compactly (as a query's size
  is measured, so it always fits) when it does not; the bytes are
  measured as they will be written, before anything is written.
* A path is text, bytes or a path object; one that cannot name a file (an
  embedded NUL character, the wrong type) is refused with
  :class:`~.errors.QueryFileError` (``file.not_found``), as a missing
  folder is.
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


def _not_a_query(what: str, value: Any) -> E.QueryError:
    return E.QueryError(E.Issue(code=E.QUERY_BAD_VALUE, message=f"{what} takes a Query.", value=E.describe_value(type(value).__name__)))


def _path(path: Any) -> Path:
    """``path`` as a :class:`~pathlib.Path`, or ``QueryFileError``
    (``file.not_found``) when it cannot name a file."""
    try:
        text = os.fsdecode(os.fspath(path))
    except (TypeError, ValueError, UnicodeError):
        raise E.QueryFileError(
            E.Issue(code=E.FILE_NOT_FOUND, message="A query file's path is text or a path.", field="file",
                    value=E.describe_value(type(path).__name__))
        ) from None
    if not text or "\0" in text:
        raise _file_error(E.FILE_NOT_FOUND, "This path cannot name a file.", text)
    return Path(text)


def query_text(query: Query) -> bytes:
    """The bytes :func:`save_query` writes for ``query``: indented JSON
    when it fits in :data:`~.query.MAX_JSON_BYTES`, else compact JSON
    (which always fits: a query's size is measured compactly)."""
    document = query.to_json()
    data = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if len(data) <= MAX_JSON_BYTES:
        return data
    data = json.dumps(document, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(data) > MAX_JSON_BYTES:  # pragma: no cover - a Query is never larger (check_json_size)
        raise E.QueryError(E.Issue(code=E.QUERY_TOO_LARGE, message=f"A query's JSON is at most {MAX_JSON_BYTES:,} bytes.",
                                   value=str(len(data))))
    return data


def save_query(query: Query, path: Any, *, overwrite: bool = False) -> None:
    """Write ``query`` to ``path`` as JSON, atomically (see the module
    docstring). Problems with the path are ``QueryFileError``; a failure
    to write is ``QueryFileError`` (``file.damaged``) and leaves ``path``
    as it was."""
    if not isinstance(query, Query):
        raise _not_a_query("save_query()", query)
    target = _path(path).absolute()
    if not target.parent.is_dir():
        raise _file_error(E.FILE_NOT_FOUND, "The folder to save the query in does not exist.", target.parent)
    if os.path.lexists(target):
        if not overwrite:
            raise _file_error(E.FILE_EXISTS, "The file already exists; pass overwrite=True to replace it.", target)
        if not os.path.isfile(target) or os.path.islink(target):
            raise _file_error(E.FILE_EXISTS, "Only a file can be replaced; this path holds something else.", target)
    data = query_text(query)
    tmp = target.parent / f".{target.name}.tmp-{secrets.token_hex(4)}"
    made = False  # the temporary file is removed on failure only once this call made it
    try:
        with open(tmp, "xb") as f:
            made = True
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        made = False
    except OSError as exc:
        _remove_made(tmp, made)
        raise _file_error(E.FILE_DAMAGED, f"The query could not be written ({type(exc).__name__}).", target) from None
    except BaseException:
        _remove_made(tmp, made)
        raise


def _remove_made(tmp: Any, made: bool) -> None:
    """Remove the temporary file a writer made; never a file it did not
    make (one already there under the same name)."""
    if made:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def load_query(path: Any) -> Query:
    """Read a query file as untrusted input (see the module docstring)."""
    target = _path(path)
    try:
        fd = os.open(target, os.O_RDONLY | _O_BINARY | _O_NONBLOCK)
    except FileNotFoundError:
        raise _file_error(E.FILE_NOT_FOUND, "There is no query file at this path.", target) from None
    except (OSError, ValueError) as exc:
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
        raise _not_a_query("query_to_python()", query)
    raise not_available("Generating Python for a query")
