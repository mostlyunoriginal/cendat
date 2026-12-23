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
  executed. Every problem is a :class:`~.errors.QueryFileError` whose
  code says which kind of refusal it is (:data:`~.errors.QUERY_FILE_CODES`,
  listed in :class:`~.errors.QueryFileError`): ``file.not_found``,
  ``file.damaged`` (unreadable, or not a plain file), ``query.too_large``,
  ``file.not_json`` (not a JSON document), ``file.not_a_query`` (JSON, but
  not a query), or the reader's own codes (``file.newer_schema``,
  ``file.unknown_field``, ``file.missing_field``, ``file.malformed``).
* :func:`query_text` gives exactly the bytes :func:`save_query` writes,
  without writing them.
* **A front end's own member.** A query file may carry one optional
  top-level member ``app``: a JSON object of at most :data:`MAX_APP_BYTES`
  as compact UTF-8, which the library never interprets and preserves
  exactly. ``save_query(query, path, app=...)`` writes it;
  ``load_query(path, with_app=True)`` returns ``(query, app)`` (``app`` is
  None when the file has none); without ``with_app`` the query alone is
  returned, as before, and an ``app`` member is ignored. **Nothing in
  ``app`` is searched for a key**: the caller is responsible for what it
  puts there. The file may then be larger than a query alone by the size
  of ``app`` (:data:`APP_ALLOWANCE` more).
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
from ._json import MAX_DEPTH, load_document, too_deep
from .convert import not_available
from .query import MAX_JSON_BYTES, Query

#: The top-level member of a query file that belongs to a front end, and
#: the most it may hold, as compact UTF-8 JSON.
APP_MEMBER = "app"
MAX_APP_BYTES = 64 * 1024
#: What a query file may hold beyond a query: the largest ``app`` member,
#: compact, and what joins it to the query's object (``,"app":``). The
#: writer's largest file, a compact query of :data:`~.query.MAX_JSON_BYTES`
#: with the largest ``app``, is exactly the reader's limit.
APP_ALLOWANCE = MAX_APP_BYTES + len(',"' + APP_MEMBER + '":')


def _file_limit() -> int:
    """The largest query file: a query with the largest ``app`` member."""
    return MAX_JSON_BYTES + APP_ALLOWANCE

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


def _app_value(app: Any) -> dict:
    """``app`` checked: a JSON object that reads back equal to itself (text
    keys, finite numbers, lists not tuples), of at most
    :data:`MAX_APP_BYTES` as compact UTF-8 JSON."""
    if not isinstance(app, dict):
        raise E.QueryError(E.Issue(code=E.QUERY_BAD_VALUE, field="file", path=("app",), message="app is a JSON object (a dict).",
                                   value=E.describe_value(type(app).__name__)))
    try:
        data = json.dumps(app, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError, UnicodeError):
        data = None
    if data is not None and len(data) > MAX_APP_BYTES:
        raise E.QueryError(E.Issue(code=E.QUERY_TOO_LARGE, field="file", path=("app",), message=f"app holds at most {MAX_APP_BYTES:,} bytes of JSON.",
                                   value=str(len(data))))
    try:
        same = data is not None and load_document(data, limit_bytes=MAX_APP_BYTES, what="app") == app
    except E.QueryError:
        same = False
    if not same:
        raise E.QueryError(E.Issue(code=E.QUERY_BAD_VALUE, field="file", path=("app",),
                                   message="app is JSON that reads back as it was given: text keys, finite numbers, lists, "
                                           "text, true, false and null."))
    return app


def query_text(query: Query, app: Any = None) -> bytes:
    """Exactly the bytes :func:`save_query` writes for ``query`` (and a
    front end's ``app`` member), which :func:`load_query` reads back:
    indented JSON when it fits in
    :data:`~.query.MAX_JSON_BYTES` (the ``app`` member's size added), else
    compact JSON (which always fits: a query's size is measured compactly)."""
    document = query.to_json()
    limit = MAX_JSON_BYTES
    if app is not None:
        document = {**document, APP_MEMBER: _app_value(app)}
        limit = _file_limit()
    data = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if len(data) <= limit:
        return data
    data = json.dumps(document, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(data) > limit:  # pragma: no cover - a Query is never larger (check_json_size)
        raise E.QueryError(E.Issue(code=E.QUERY_TOO_LARGE, message=f"A query's JSON is at most {MAX_JSON_BYTES:,} bytes.",
                                   value=str(len(data))))
    return data


def save_query(query: Query, path: Any, *, overwrite: bool = False, app: Any = None) -> None:
    """Write ``query`` to ``path`` as JSON, atomically (see the module
    docstring). Problems with the path are ``QueryFileError``; a failure
    to write is ``QueryFileError`` (``file.damaged``) and leaves ``path``
    as it was. ``app`` (a JSON object, see the module docstring) is
    written as the file's ``app`` member, never interpreted and never
    searched for a key; a value that is not one is ``QueryError``
    (``query.bad_value``, ``query.too_large``)."""
    if not isinstance(query, Query):
        raise _not_a_query("save_query()", query)
    if app is not None:
        _app_value(app)
    target = _path(path).absolute()
    if not target.parent.is_dir():
        raise _file_error(E.FILE_NOT_FOUND, "The folder to save the query in does not exist.", target.parent)
    if os.path.lexists(target):
        if not overwrite:
            raise _file_error(E.FILE_EXISTS, "The file already exists; pass overwrite=True to replace it.", target)
        if not os.path.isfile(target) or os.path.islink(target):
            raise _file_error(E.FILE_EXISTS, "Only a file can be replaced; this path holds something else.", target)
    data = query_text(query, app)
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


def load_query(path: Any, *, with_app: bool = False) -> Any:
    """Read a query file as untrusted input (see the module docstring): the
    query, or with ``with_app=True`` the pair ``(query, app)``, ``app`` the
    file's ``app`` member as written (None when it has none). The library
    never interprets ``app`` and searches nothing in it for a key."""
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
        if info.st_size > _file_limit():
            raise E.QueryFileError(
                E.Issue(code=E.QUERY_TOO_LARGE, message=f"A query file is at most {_file_limit():,} bytes.", field="file",
                        value=str(info.st_size))
            )
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            size += len(chunk)
            if size > _file_limit():
                raise E.QueryFileError(
                    E.Issue(code=E.QUERY_TOO_LARGE, message=f"A query file is at most {_file_limit():,} bytes.", field="file")
                )
            chunks.append(chunk)
    except OSError as exc:
        raise _file_error(E.FILE_DAMAGED, f"The query file could not be read ({type(exc).__name__}).", target) from None
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if b'"' + APP_MEMBER.encode() + b'"' not in data:
        # No app member: read as a query file always was, within a query's
        # own limit.
        if len(data) > MAX_JSON_BYTES:
            raise E.QueryFileError(
                E.Issue(code=E.QUERY_TOO_LARGE, message=f"A query file is at most {MAX_JSON_BYTES:,} bytes.", field="file",
                        value=str(len(data)))
            )
        _check_is_query_json(data, target)
        query = Query.from_json(data)
        return (query, None) if with_app else query
    _check_is_query_json(data, target)
    document = load_document(data, limit_bytes=_file_limit(), what="query file")
    app = document.pop(APP_MEMBER, None)
    if app is not None:
        if not isinstance(app, dict):
            raise E.QueryFileError(E.Issue(code=E.FILE_MALFORMED, field="file", path=(APP_MEMBER,),
                                           message="A query file's app member is a JSON object."))
        size = len(json.dumps(app, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if size > MAX_APP_BYTES:
            raise E.QueryFileError(E.Issue(code=E.QUERY_TOO_LARGE, field="file", path=(APP_MEMBER,),
                                           message=f"A query file's app member holds at most {MAX_APP_BYTES:,} bytes of JSON.", value=str(size)))
    query = Query.from_json(document)
    return (query, app) if with_app else query


#: The members every query document has; a JSON object with none of them is
#: some other document.
_QUERY_MEMBERS = ("targets", "scope", "options")


def _not_json_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _check_is_query_json(data: bytes, path: Any) -> None:
    """Refuse bytes that are not text (``file.not_json``), text nested more
    deeply than any stored document may be (``file.malformed``, decided
    before the parser is asked, so the code is the same on every build of
    the interpreter), text that is not one JSON document (``file.not_json``)
    and JSON that is not a query document (``file.not_a_query``), in that
    order; anything else is left to the query's own reader, which gives the
    other codes."""
    not_json = "The file is not a JSON document, so it is not a query file."
    too_deep_text = f"The file is nested more deeply than a query file can be (at most {MAX_DEPTH} levels)."
    try:
        text = str(data, "utf-8")
    except UnicodeDecodeError:
        raise _file_error(E.FILE_NOT_JSON, not_json, path) from None
    if too_deep(text):
        raise _file_error(E.FILE_MALFORMED, too_deep_text, path)
    try:
        value = json.loads(text, parse_constant=_not_json_constant)
    except RecursionError:  # a guard: text within the bound does not recurse this far
        raise _file_error(E.FILE_MALFORMED, too_deep_text, path) from None
    except ValueError:
        raise _file_error(E.FILE_NOT_JSON, not_json, path) from None
    if not isinstance(value, dict) or not any(name in value for name in _QUERY_MEMBERS):
        raise _file_error(E.FILE_NOT_A_QUERY, "The file holds JSON, but not a query.", path)


def query_to_python(query: Query) -> str:
    """The Python script that rebuilds ``query`` and runs it (declared)."""
    if not isinstance(query, Query):
        raise _not_a_query("query_to_python()", query)
    raise not_available("Generating Python for a query")
