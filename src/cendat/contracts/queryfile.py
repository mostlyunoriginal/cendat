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
* :func:`query_to_python` writes the Python script that rebuilds the query
  and runs it (see its docstring). The query is in it as a literal of its
  JSON, written by :mod:`._pyliteral`; nothing in a query is ever written
  as code. The key is read from ``CENSUS_API_KEY`` when the script runs
  and is never in the script: a query holds none.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import stat
import sys
from pathlib import Path
from typing import Any

from . import errors as E
from ._json import MAX_DEPTH, load_document, too_deep
from ._pyliteral import python_literal
from .query import MAX_JSON_BYTES, QUERY_SCHEMA, Query
from .selection import selection_from_query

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


#: A version written in a script's header: what a release or a development
#: build of the package is called. Anything else is left out.
_PLAIN_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+!_-]{0,63}")

_SCRIPT_HEAD = (
    "# A cendat query, and the Python that runs it.",
    "# Written by {writer}.",
    "# The query is kept as the JSON of query schema {schema}, which",
    "# Query.from_json reads back exactly as it was saved.",
    "# The Census API key is read from the environment variable CENSUS_API_KEY",
    "# when the script runs; a key is never written here.",
)

_SCRIPT_IMPORTS = (
    "import os",
    "",
    "from cendat import CenDatHelper, Query",
)

_RUN_EDITABLE = (
    'with CenDatHelper.from_query(query, key=os.environ.get("CENSUS_API_KEY")) as helper:',
    "    result = helper.get_data()",
)

_RUN_ON_THE_ENGINE = (
    "# A helper's selection cannot ask for this query (for example, it asks two",
    "# levels of one product for different variables, or groups beside",
    "# variables), so the helper's engine runs it as it is. A result that lacks",
    "# anything raises IncompleteResultError, as get_data() does.",
    'with CenDatHelper(key=os.environ.get("CENSUS_API_KEY")) as helper:',
    "    result = helper.engine.start(query).result().raise_for_incomplete(geometry=True)",
)

_SCRIPT_TAIL = (
    "# Next, for example, every set of the result in one data frame:",
    "# frame = result.to_polars(concat=True)",
)


def _writer() -> str:
    """The package and its version, for a script's header. The contracts
    do not import the package root: its version is read from the root
    already loaded (a submodule is loaded only after its package), and left
    out when it is not plain text of a version's characters."""
    root = sys.modules.get(__name__.split(".")[0])
    version = getattr(root, "__version__", None)
    if isinstance(version, str) and _PLAIN_VERSION.fullmatch(version):
        return f"cendat {version}"
    return "cendat"


def _editable(query: Query) -> bool:
    """Whether a helper's selection can say ``query``: decided here, when
    the script is written, never by the script."""
    try:
        selection_from_query(query)
    except E.SelectionError as exc:
        if exc.codes == (E.SELECTION_NOT_EDITABLE,):
            return False
        raise  # pragma: no cover - selection_from_query raises nothing else for a Query
    return True


def query_to_python(query: Query) -> str:
    """The Python script that rebuilds ``query`` and runs it, as text.

    The script imports ``os`` and, from ``cendat``, ``CenDatHelper`` and
    ``Query``; rebuilds the query with ``Query.from_json`` from a literal of
    :meth:`~.query.Query.to_json` (so it has the query's digest); and runs
    it with the key ``os.environ.get("CENSUS_API_KEY")`` (None when the
    variable is not set), in a ``with`` block that closes the helper (the
    result outlives it). A query a helper's selection can say runs as
    ``CenDatHelper.from_query(query, key=...)`` and ``helper.get_data()``;
    any other (for example two levels of one product asked for different
    variables, or groups beside variables) on the helper's engine,
    ``helper.engine.start(query).result().raise_for_incomplete(geometry=True)``,
    so that a result lacking anything raises ``IncompleteResultError``, as
    ``get_data()`` does. Comments say what the script is, which version
    of ``cendat`` wrote it, where the key comes from, and the next step.

    Nothing in the query becomes code: the literal is written value by
    value (:mod:`._pyliteral`), one key a line, lists of codes wrapped,
    lines within 100 characters but for one long value. The same query
    gives the same text; it ends with one newline and uses ``"\\n"`` alone.
    Anything but a :class:`~.query.Query` is ``QueryError``."""
    if not isinstance(query, Query):
        raise _not_a_query("query_to_python()", query)
    lines = [line.format(writer=_writer(), schema=QUERY_SCHEMA) for line in _SCRIPT_HEAD]
    lines += ["", *_SCRIPT_IMPORTS, "", "query = Query.from_json("]
    lines += python_literal(query.to_json(), indent=1)
    lines += [")", ""]
    lines += _RUN_EDITABLE if _editable(query) else _RUN_ON_THE_ENGINE
    lines += ["", *_SCRIPT_TAIL]
    return "\n".join(lines) + "\n"
