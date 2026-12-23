"""JSON helpers: canonical form, digests, strict loading, and a checked reader.

Documents read back with ``from_json`` are untrusted. :func:`load_document`
accepts JSON text, bytes or an already-parsed mapping and rejects duplicate
object keys, non-finite numbers, non-UTF-8 bytes, nesting deeper than
:data:`MAX_DEPTH` (checked before the parser is asked, so the refusal does
not depend on the interpreter's stack) and anything over a size limit.
:class:`Reader` then walks the parsed value, collecting every structural
problem as an :class:`~.errors.Issue` before :class:`~.errors.QueryFileError`
is raised once.
"""

from __future__ import annotations

import array
import bisect
import hashlib
import itertools
import json
import math
import re
from collections.abc import Mapping
from typing import Any, Callable, Optional

from . import errors as E
from .ids import ALL

#: Marks a value the reader could not decode. Never escapes this package.
BAD: Any = type("_Bad", (), {"__repr__": lambda self: "BAD", "__slots__": ()})()


def canonical_json(value: Any) -> str:
    """Keys sorted, no insignificant whitespace, non-ASCII kept as is."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def digest_of(value: Any) -> str:
    """``"sha256:"`` and the hexadecimal SHA-256 of the canonical JSON, UTF-8."""
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def code_to_json(value: Any) -> Any:
    return "*" if value is ALL else value


def codes_to_json(value: Any) -> Any:
    """A tuple of codes as a list; ``ALL`` as ``"*"``."""
    return "*" if value is ALL else list(value)


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------


def _file_error(message: str, code: str = E.FILE_MALFORMED, path: tuple = (), value: Any = None) -> E.QueryFileError:
    return E.QueryFileError(
        E.Issue(
            code=code,
            message=message,
            field="file",
            path=path,
            value=None if value is None else E.describe_value(value),
        )
    )


def _no_duplicates(pairs: list) -> dict:
    seen: dict = {}
    for key, value in pairs:
        if key in seen:
            raise _file_error("A JSON object names the same field twice.", value=key)
        seen[key] = value
    return seen


def _no_constant(name: str) -> Any:
    raise _file_error("JSON numbers must be finite.", value=name)


def _finite_float(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise _file_error("JSON numbers must be finite.", value=text)
    return number


#: How deeply a document given to :func:`load_document` may nest: the
#: number of levels of containers below the top-level one, the same for
#: JSON text and for a mapping.
MAX_DEPTH = 500
#: The longest whole number a mapping may hold: about 4,000 digits, below
#: the length at which Python refuses to read one from JSON text.
MAX_INT_BITS = 13_000
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")
_SURROGATE = re.compile("[\ud800-\udfff]")


# Everything but quotes and brackets goes; then brackets become signed
# bytes, an opener 1 and a closer -1.
_NOT_STRUCTURE = bytes(b for b in range(256) if b not in b'"[]{}')
_BRACKET_TABLE = bytes.maketrans(b"[{]}", b"\x01\x01\xff\xff")
_PAIR = b"\x01\xff"
#: How many times, at most, innermost pairs are struck out before the
#: brackets that remain are counted one by one; an honest document is
#: settled by then.
_PAIR_PASSES = 16


def too_deep(text: str, max_depth: int = MAX_DEPTH) -> bool:
    """Whether JSON text nests containers more than ``max_depth`` levels
    below the top-level one, counting ``[`` and ``{`` outside strings.

    The scan needs no stack and works with the string and bytes methods,
    which run in C (a file at a query file's size limit takes some tens of
    milliseconds at most), so it can be asked before the parser, whose own
    limit depends on the interpreter's build and the thread's stack. Escapes are
    honoured: in a string every backslash begins an escape, so pairs of
    backslashes and then escaped quotes are struck out, after which the
    quotes left alternate in and out of strings. Brackets inside a string,
    terminated or not, never count; a closer with no opener lowers the
    count, which the parser refuses anyway.
    """
    bound = max_depth + 1  # the top-level container is level zero
    if text.count("[") + text.count("{") <= bound:
        return False
    if "\\" in text:
        text = text.replace("\\\\", "").replace('\\"', "")
    marks = text.encode("utf-8", "surrogatepass").translate(None, _NOT_STRUCTURE)
    # Two quotes side by side enclose nothing that counts, or end one string
    # and begin the next; striking them out leaves every bracket on the side
    # of the quotes it was on. Most strings hold no bracket and go here.
    marks = marks.replace(b'""', b"")
    if b'"' in marks:  # what is left alternates out of and into strings
        marks = b"".join(marks.split(b'"')[::2])  # an unterminated string's tail is odd too
    brackets = marks.translate(_BRACKET_TABLE)
    if brackets.count(1) <= bound:
        return False
    # Striking out an adjacent opener and closer leaves every other running
    # count as it was, and the opener struck out was one deeper than what
    # stood before it. So after ``passes`` rounds the depth lies between the
    # deepest count left (the top level's zero included) and that plus
    # ``passes``; only when the bound falls in between is every bracket of
    # the original counted.
    reduced, passes = brackets, 0
    while passes < _PAIR_PASSES and _PAIR in reduced:
        shorter = reduced.replace(_PAIR, b"")
        reduced, passes, settled = shorter, passes + 1, len(shorter) * 8 > len(reduced) * 7
        if settled:  # little was struck out: more rounds would cost more than counting
            break
    left = max(itertools.accumulate(array.array("b", reduced), initial=0))
    if left > bound:
        return True
    if left + passes <= bound:
        return False
    return max(itertools.accumulate(array.array("b", brackets))) > bound


_CONTROL = re.compile("[\x00-\x1f]")
_SHORT_ESCAPES = frozenset("\b\f\n\r\t")


def _text_bytes(value: str) -> int:
    """The UTF-8 bytes of ``value`` (text that can be written as UTF-8)
    written as a JSON string as :func:`canonical_json` writes it, quotes
    and escapes included, without writing it."""
    size = (len(value) if value.isascii() else len(value.encode("utf-8"))) + 2
    size += value.count('"') + value.count("\\")
    for ch in _CONTROL.findall(value):
        size += 1 if ch in _SHORT_ESCAPES else 5  # \n, or \u0001
    return size


def _copy_mapping(data: Mapping, limit_bytes: int, what: str) -> dict:
    """A plain copy of a mapping of plain JSON values, measured as it is
    walked: the size counted is exactly the UTF-8 bytes of its compact JSON
    text (:func:`canonical_json`), and the walk stops as soon as it passes
    ``limit_bytes``, so a large mapping is refused without being
    serialised first."""
    size = 0

    def grow(n: int) -> None:
        nonlocal size
        size += n
        if size > limit_bytes:
            raise _file_error(f"The {what} is larger than {limit_bytes:,} bytes.", code=E.QUERY_TOO_LARGE)

    def text(value: str) -> str:
        grow(len(value) + 2)  # a lower bound, counted before the exact size
        if not E.is_utf8_text(value):
            raise _file_error(f"The {what} holds text that is not valid Unicode.")
        grow(_text_bytes(value) - len(value) - 2)
        return value

    def plain(value: Any) -> str:
        return f"The {what} holds a value that is not plain, finite JSON."

    def scalar(value: Any) -> Any:
        if value is None or isinstance(value, bool):
            grow(5 if value is False else 4)
            return value
        if isinstance(value, str):
            return text(value)
        if isinstance(value, int):
            if value.bit_length() > MAX_INT_BITS:  # JSON text this long is refused too
                raise _file_error(f"The {what} holds a whole number too long to read.")
            value = int(value)
            grow(len(str(value)))
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise _file_error("JSON numbers must be finite.", value=repr(value))
            value = float(value)
            grow(len(repr(value)))
            return value
        raise _file_error(plain(value), value=type(value).__name__)

    root: dict = {}
    # (source, destination, depth): each container is copied without recursion.
    stack: list = [(data, root, 0)]
    while stack:
        source, out, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise _file_error(f"The {what} is nested more deeply than a {what} can be (at most {MAX_DEPTH} levels).")
        if isinstance(out, dict):
            grow(2)  # the braces
            for n, (key, value) in enumerate(source.items()):
                if not isinstance(key, str):
                    raise _file_error(plain(key), value=type(key).__name__)
                text(key)
                grow(2 if n else 1)  # the colon, and the comma before every pair but the first
                out[key] = _place(value, stack, depth, scalar)
        else:
            grow(2)  # the brackets
            for n, value in enumerate(source):
                if n:
                    grow(1)  # the comma
                out.append(_place(value, stack, depth, scalar))
    return root


def _place(value: Any, stack: list, depth: int, scalar: Callable) -> Any:
    if isinstance(value, Mapping):
        out: Any = {}
    elif isinstance(value, (list, tuple)):
        out = []
    else:
        return scalar(value)
    stack.append((value, out, depth + 1))
    return out


def _lone_surrogates(value: Any) -> bool:
    """Whether a parsed JSON value holds a string with a lone surrogate."""
    stack = [value]
    while stack:
        v = stack.pop()
        if isinstance(v, str):
            if _SURROGATE.search(v) and not E.is_utf8_text(v):
                return True
        elif isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, list):
            stack.extend(v)
    return False


def load_document(data: Any, *, limit_bytes: int, what: str) -> dict:
    """Parse untrusted JSON (text, bytes, or a mapping) into a ``dict``.

    Raises :class:`~.errors.QueryFileError` for anything that is not a single
    well-formed JSON object within ``limit_bytes``, or that holds text which
    is not valid Unicode (an escaped lone surrogate). A mapping is copied
    and measured as it is walked, never serialised first.
    """
    if isinstance(data, Mapping):
        return _copy_mapping(data, limit_bytes, what)
    if isinstance(data, (bytes, bytearray, memoryview)):
        size = data.nbytes if isinstance(data, memoryview) else len(data)
        if size > limit_bytes:
            raise _file_error(
                f"The {what} is larger than {limit_bytes:,} bytes.", code=E.QUERY_TOO_LARGE
            )
        if isinstance(data, memoryview):
            data = data.tobytes()  # any layout: non-contiguous and multi-dimensional views too
        try:
            data = str(data, "utf-8")
        except UnicodeDecodeError:
            raise _file_error(f"The {what} is not UTF-8 text.") from None
    if not isinstance(data, str):
        raise _file_error(f"A {what} is JSON text, bytes or a mapping.", value=type(data).__name__)
    if len(data) > limit_bytes or (not data.isascii() and len(data.encode("utf-8", "surrogatepass")) > limit_bytes):
        raise _file_error(
            f"The {what} is larger than {limit_bytes:,} bytes.", code=E.QUERY_TOO_LARGE
        )
    if not E.is_utf8_text(data):
        raise _file_error(f"The {what} holds text that is not valid Unicode.")
    if too_deep(data):
        raise _file_error(f"The {what} is nested more deeply than a {what} can be (at most {MAX_DEPTH} levels).")
    try:
        value = json.loads(
            data,
            object_pairs_hook=_no_duplicates,
            parse_constant=_no_constant,
            parse_float=_finite_float,
        )
    except E.QueryFileError:
        raise
    except RecursionError:  # a guard: text within the bound does not recurse this far
        raise _file_error(f"The {what} is nested more deeply than a {what} can be (at most {MAX_DEPTH} levels).") from None
    except ValueError as exc:
        raise _file_error(f"The {what} is not well-formed JSON.", value=str(exc)) from None
    if not isinstance(value, dict):
        raise _file_error(f"A {what} is a JSON object.")
    if _SURROGATE_ESCAPE.search(data) and _lone_surrogates(value):
        raise _file_error(f"The {what} holds text that is not valid Unicode.")
    return value


def check_schema(
    document: dict,
    *,
    current: int,
    migrations: Mapping,
    what: str,
) -> dict:
    """Check ``document["schema"]`` and migrate an older one, step by step,
    with the function registered for each version."""
    schema = document.get("schema", BAD)
    if schema is BAD:
        raise _file_error(f"The {what} has no schema number.", code=E.FILE_MISSING_FIELD, path=("schema",))
    if not isinstance(schema, int) or isinstance(schema, bool) or schema < 1:
        raise _file_error(f"The {what}'s schema is a positive whole number.", path=("schema",), value=schema)
    if schema > current:
        raise _file_error(
            f"The {what} was written by a newer version of cendat (schema {schema}; "
            f"this version reads up to {current}).",
            code=E.FILE_NEWER_SCHEMA,
            path=("schema",),
            value=schema,
        )
    while schema < current:
        step: Optional[Callable] = migrations.get(schema)
        if step is None:
            raise _file_error(f"No migration from {what} schema {schema}.", path=("schema",), value=schema)
        document = step(document)
        schema = document["schema"]
    return document


# --------------------------------------------------------------------------
# Reader
# --------------------------------------------------------------------------


class Reader:
    """Walks an untrusted, parsed JSON value and collects every problem.

    Each ``read`` method returns the decoded value, or :data:`BAD` after
    recording an issue. :meth:`build` calls a constructor unless one of its
    arguments is ``BAD``, and turns the constructor's own errors into issues
    whose paths are prefixed with where the value was found.
    """

    def __init__(self) -> None:
        self.problems = E.Problems("file")

    def fail(self, path: tuple, message: str, code: str = E.FILE_MALFORMED, value: Any = None) -> Any:
        self.problems.add(code, message, path=path, value=value)
        return BAD

    def obj(self, value: Any, path: tuple, required: tuple, optional: tuple = ()) -> Any:
        if not isinstance(value, dict):
            return self.fail(path, "Expected a JSON object.", value=type(value).__name__)
        ok = True
        for key in value:
            if key not in required and key not in optional:
                shown = E.quoted(key)
                self.fail(path + (key,), f"Unknown field {shown}.", E.FILE_UNKNOWN_FIELD, key)
                ok = False
        for key in required:
            if key not in value:
                self.fail(path + (key,), f"Missing field {E.quoted(key)}.", E.FILE_MISSING_FIELD, key)
                ok = False
        return value if ok else BAD

    def text(self, value: Any, path: tuple, nullable: bool = False) -> Any:
        if value is None and nullable:
            return None
        if not isinstance(value, str):
            return self.fail(path, "Expected text.", value=value)
        return value

    def integer(self, value: Any, path: tuple, nullable: bool = False) -> Any:
        if value is None and nullable:
            return None
        if not isinstance(value, int) or isinstance(value, bool):
            return self.fail(path, "Expected a whole number.", value=value)
        return value

    def number(self, value: Any, path: tuple, nullable: bool = False) -> Any:
        if value is None and nullable:
            return None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return self.fail(path, "Expected a number.", value=value)
        try:
            return float(value)
        except OverflowError:
            return self.fail(path, "Expected a finite number.", value=value)

    def boolean(self, value: Any, path: tuple) -> Any:
        if not isinstance(value, bool):
            return self.fail(path, "Expected true or false.", value=value)
        return value

    def array(self, value: Any, path: tuple, item: Callable[[Any, tuple], Any], nullable: bool = False) -> Any:
        if value is None and nullable:
            return None
        if not isinstance(value, list):
            return self.fail(path, "Expected a JSON array.", value=type(value).__name__)
        out = [item(v, path + (i,)) for i, v in enumerate(value)]
        return BAD if any(v is BAD for v in out) else tuple(out)

    def code_or_all(self, value: Any, path: tuple) -> Any:
        if value == "*":
            return ALL
        return self.text(value, path)

    def codes_or_all(self, value: Any, path: tuple) -> Any:
        if value == "*":
            return ALL
        return self.array(value, path, self.text)

    def build(self, where: tuple, ctor: Callable, /, **kwargs: Any) -> Any:
        if any(v is BAD for v in kwargs.values()):
            return BAD
        try:
            return ctor(**kwargs)
        except E.CendatError as exc:
            self.problems.extend(exc.issues, prefix=where)
        except (TypeError, ValueError) as exc:
            self.fail(where, f"Invalid value: {E.clipped(exc)}")
        return BAD

    def finish(self, value: Any) -> Any:
        if self.problems or value is BAD:
            if not self.problems:  # pragma: no cover - defensive
                self.fail((), "The document could not be read.")
            raise E.QueryFileError(self.problems.issues)
        return value


# --------------------------------------------------------------------------
# Frozen JSON
# --------------------------------------------------------------------------


class FrozenMap(Mapping):
    """An immutable, hashable mapping with string keys, stored as pairs sorted
    by key. Lookups use binary search."""

    __slots__ = ("_keys", "_values")

    def __init__(self, pairs: Any = ()) -> None:
        if isinstance(pairs, Mapping):
            pairs = pairs.items()
        items = sorted(pairs, key=lambda kv: kv[0])
        keys = tuple(k for k, _ in items)
        if len(set(keys)) != len(keys):
            raise ValueError("FrozenMap: duplicate keys")
        object.__setattr__(self, "_keys", keys)
        object.__setattr__(self, "_values", tuple(v for _, v in items))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("FrozenMap is immutable")

    def __getitem__(self, key: Any) -> Any:
        i = bisect.bisect_left(self._keys, key) if isinstance(key, str) else len(self._keys)
        if i < len(self._keys) and self._keys[i] == key:
            return self._values[i]
        raise KeyError(key)

    def __iter__(self):
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __hash__(self) -> int:
        return hash((self._keys, self._values))

    def __repr__(self) -> str:
        inner = ", ".join(f"{k!r}: {v!r}" for k, v in zip(self._keys, self._values))
        return "FrozenMap({" + inner + "})"

    @property
    def pairs(self) -> tuple:
        return tuple(zip(self._keys, self._values))


def freeze_json(value: Any, _depth: int = 0) -> Any:
    """A parsed JSON value with every object made a :class:`FrozenMap` and
    every array a tuple. Rejects anything that is not plain, finite JSON."""
    if _depth > 200:
        raise ValueError("JSON nested too deeply")
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JSON numbers must be finite")
        return value
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json(v, _depth + 1) for v in value)
    if isinstance(value, Mapping):
        if not all(isinstance(k, str) for k in value):
            raise ValueError("JSON object keys are text")
        return FrozenMap((k, freeze_json(v, _depth + 1)) for k, v in value.items())
    raise ValueError(f"not a JSON value: {type(value).__name__}")


def thaw_json(value: Any) -> Any:
    """The plain ``dict`` / ``list`` form of a frozen JSON value."""
    if isinstance(value, FrozenMap):
        return {k: thaw_json(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw_json(v) for v in value]
    return value
