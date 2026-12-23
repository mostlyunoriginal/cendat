"""Reading and writing the app's own JSON files. No Qt imports.

Every file the app reads back may have been damaged, edited by hand, left
half-written by another program or written by a newer version of the app,
so it is read as a file from a stranger:

* it must be a plain file, and its size is checked before anything is
  parsed (the read itself is bounded too, so a file that grows while it is
  read cannot exceed the limit);
* the JSON is strict: no ``NaN`` or ``Infinity``, no member given twice,
  UTF-8 only, and a document nested more deeply than the engine's bound
  (:data:`cendat.contracts.MAX_JSON_DEPTH`) is refused before it is parsed,
  with the same error on every build of Python, not a crash;
* the top level is an object with an integer ``schema``; a newer schema is
  refused with a message that says to update the app, an older one that
  cannot be read is refused with a message that says what to do;
* members are read by :class:`Fields`, which checks types and ranges and
  ignores members it does not know (a newer app may add some).

Every problem is a :class:`StoreError` whose message a user can act on;
nothing here lets a parser's exception escape.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cendat.contracts import nested_too_deep

_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # a FIFO must not block the open


class StoreError(Exception):
    """A file of the app's could not be read or written.

    ``message`` is meant for the user and never holds a key; ``path`` is
    the file or folder concerned (or None); ``code`` tells the cases apart
    for code: ``missing``, ``damaged``, ``too_large``, ``newer_schema``,
    ``old_schema``, ``key``, ``busy``, ``write``, ``locked``."""

    def __init__(self, message: str, *, path: Any = None, code: str = "damaged") -> None:
        super().__init__(message)
        self.message = message
        self.path = None if path is None else str(path)
        self.code = code


def _what(what: str, path: Any) -> str:
    return f"{what} ({Path(path).name})" if path is not None else what


def read_bytes(path: Any, *, limit: int, what: str) -> bytes | None:
    """The bytes of the plain file at ``path`` (at most ``limit``), or None
    when there is no file. Anything else is a :class:`StoreError`."""
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | _O_BINARY | _O_NONBLOCK)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise StoreError(f"The {_what(what, path)} could not be opened ({type(exc).__name__}).", path=path) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise StoreError(f"The {_what(what, path)} is not a plain file.", path=path)
        if info.st_size > limit:
            raise StoreError(
                f"The {_what(what, path)} is larger than the app ever writes ({info.st_size:,} bytes; at most {limit:,}). "
                "It may have been replaced by another file; move it away and the app will start without it.",
                path=path,
                code="too_large",
            )
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, min(1 << 20, limit + 1 - size))
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise StoreError(f"The {_what(what, path)} grew past {limit:,} bytes while it was read.", path=path, code="too_large")
            chunks.append(chunk)
    except OSError as exc:
        raise StoreError(f"The {_what(what, path)} could not be read ({type(exc).__name__}).", path=path) from None
    finally:
        os.close(fd)
    return b"".join(chunks)


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _pairs(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"the member {key!r} is given twice")
        out[key] = value
    return out


def parse(data: bytes, *, what: str, path: Any = None) -> dict:
    """``data`` as a strict JSON object (see the module docstring)."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise StoreError(f"The {_what(what, path)} is not UTF-8 text; it is damaged.", path=path) from None
    if text.startswith("\ufeff"):
        text = text[1:]
    if nested_too_deep(text):  # decided before parsing, so alike on every build of Python
        raise StoreError(f"The {_what(what, path)} is nested too deeply; it is damaged.", path=path)
    try:
        document = json.loads(text, parse_constant=_no_constant, object_pairs_hook=_pairs)
    except RecursionError:  # a guard: text within the bound does not recurse this far
        raise StoreError(f"The {_what(what, path)} is nested too deeply; it is damaged.", path=path) from None
    except ValueError as exc:
        reason = str(exc).splitlines()[0][:120] if str(exc) else type(exc).__name__
        raise StoreError(f"The {_what(what, path)} is not valid JSON ({reason}); it is damaged or was cut short.", path=path) from None
    if not isinstance(document, dict):
        raise StoreError(f"The {_what(what, path)} is not a JSON object; it is damaged.", path=path)
    return document


def read_document(path: Any, *, limit: int, what: str) -> dict | None:
    """The JSON object in the file at ``path``, or None when there is none."""
    data = read_bytes(path, limit=limit, what=what)
    if data is None:
        return None
    return parse(data, what=what, path=path)


def check_schema(document: dict, *, current: int, what: str, path: Any = None, migrations: dict | None = None) -> dict:
    """``document`` at schema ``current``: an older schema with a migration
    in ``migrations`` (``{n: function(document) -> document of n + 1}``) is
    migrated; a newer one or an older one without a migration is refused."""
    schema = document.get("schema")
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise StoreError(f"The {_what(what, path)} has no schema number; it is damaged or is not one of the app's files.", path=path)
    if schema > current:
        raise StoreError(
            f"The {_what(what, path)} was written by a newer version of the app (format {schema}; this version reads "
            f"format {current}). Update the app to open it; this version leaves it as it is.",
            path=path,
            code="newer_schema",
        )
    migrations = migrations or {}
    while schema < current:
        step = migrations.get(schema)
        if step is None:
            raise StoreError(
                f"The {_what(what, path)} is in format {schema}, which this version of the app cannot read. "
                "Move it away and the app will start without it.",
                path=path,
                code="old_schema",
            )
        document = step(document)
        schema += 1
    return document


def encode(document: dict) -> bytes:
    """``document`` as the UTF-8 JSON the app writes (indented, one final
    newline, no NaN)."""
    return (json.dumps(document, indent=1, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def compact_size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))


def iso(moment: datetime) -> str:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("a time the app keeps has a time zone")
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


_MISSING = object()


class Fields:
    """Members of one JSON object read with their types and ranges checked.

    ``where`` names the object for messages ("tab 2 of the session file").
    A member that is not read is ignored. Each reader raises
    :class:`StoreError` naming the member and what it should be."""

    def __init__(self, value: Any, where: str, path: Any = None) -> None:
        if not isinstance(value, dict):
            raise StoreError(f"{where} is not a JSON object; the file is damaged.", path=path)
        self.value = value
        self.where = where
        self.path = path

    def fail(self, name: str, wanted: str) -> StoreError:
        return StoreError(f"In {self.where}, {name!r} should be {wanted}; the file is damaged.", path=self.path)

    def _get(self, name: str, default: Any) -> Any:
        value = self.value.get(name, _MISSING)
        if value is _MISSING:
            if default is _MISSING:
                raise StoreError(f"In {self.where}, {name!r} is missing; the file is damaged.", path=self.path)
            return default
        return value

    def text(self, name: str, *, max_chars: int, default: Any = _MISSING, allow_empty: bool = True,
             nullable: bool = False) -> Any:
        value = self._get(name, default)
        if value is None and (nullable or default is None):
            return None
        if not isinstance(value, str) or len(value) > max_chars or (not allow_empty and not value):
            raise self.fail(name, f"text of at most {max_chars:,} characters")
        return value

    def choice(self, name: str, choices: Iterable[str], *, default: Any = _MISSING) -> str:
        options = tuple(choices)
        value = self._get(name, default)
        if value not in options:
            raise self.fail(name, "one of " + ", ".join(repr(c) for c in options))
        return value

    def integer(self, name: str, *, low: int, high: int, default: Any = _MISSING, nullable: bool = False) -> Any:
        value = self._get(name, default)
        if value is None and nullable:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise self.fail(name, f"a whole number from {low:,} to {high:,}")
        return value

    def boolean(self, name: str, *, default: Any = _MISSING) -> bool:
        value = self._get(name, default)
        if not isinstance(value, bool):
            raise self.fail(name, "true or false")
        return value

    def time(self, name: str, *, default: Any = _MISSING, nullable: bool = False) -> Any:
        value = self._get(name, default)
        if value is None and (nullable or default is None):
            return None
        if not isinstance(value, str) or len(value) > 40:
            raise self.fail(name, "a date and time")
        try:
            moment = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        except ValueError:
            raise self.fail(name, "a date and time") from None
        if moment.tzinfo is None:
            raise self.fail(name, "a date and time with its time zone")
        return moment.astimezone(timezone.utc)

    def json_object(self, name: str, *, max_bytes: int, default: Any = _MISSING, nullable: bool = False) -> Any:
        """A JSON object the store keeps without reading it (a recipe, view
        state), at most ``max_bytes`` as compact UTF-8."""
        value = self._get(name, default)
        if value is None and (nullable or default is None):
            return None
        if not isinstance(value, dict):
            raise self.fail(name, "a JSON object")
        if compact_size(value) > max_bytes:
            raise self.fail(name, f"a JSON object of at most {max_bytes:,} bytes")
        return value

    def items(self, name: str, *, max_items: int, default: Any = _MISSING) -> list:
        value = self._get(name, default)
        if not isinstance(value, list):
            raise self.fail(name, "a list")
        if len(value) > max_items:
            raise self.fail(name, f"a list of at most {max_items:,} entries")
        return value

    def custom(self, name: str, check: Callable[[Any], Any], wanted: str, *, default: Any = _MISSING) -> Any:
        value = self._get(name, default)
        try:
            return check(value)
        except (TypeError, ValueError):
            raise self.fail(name, wanted) from None
