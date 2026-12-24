"""Decoding a large reply body in pieces, so that no single step holds the
interpreter for long. Internal to engines.

A JSON document of the metadata service runs to 16 MB (a variable list of
the 2020 Census, or of the 1-year ACS: 13.7 MB). Read with one
``bytes.decode`` and one ``json.loads``, it holds the interpreter for 60 to
95 ms, during which no other thread runs (a window's thread included). Each
step here is short, the interpreter can switch between them, and each is a
step of the engine's permit (:mod:`cendat.engine.permit`):

* :func:`decode_utf8`: the body's bytes as text, decoded a slice of
  :data:`TEXT_SLICE` bytes at a time by an incremental UTF-8 decoder when
  the body is larger than :data:`PIECEWISE_BYTES`; it accepts and refuses
  exactly the bytes one ``bytes.decode("utf-8")`` does, and gives the same
  text.
* :func:`decode_document`: what ``json.loads`` gives for a text, decoded a
  member at a time: the document and every container directly in it are
  walked here, and each of their members is decoded by the standard
  library's scanner in one step (an entry of a variable list: 1.2 MB, the
  largest measured, takes about 7 ms).

:data:`PIECEWISE_BYTES` is where the pieces begin: below it the single
calls are used as they are. When measured (December 2026, on documents
made of real variable-list entries), ``json.loads`` took 1.5 ms for 512 KiB
and 4.2 ms for 1 MiB, and ``bytes.decode`` well under a millisecond for
either.
"""

from __future__ import annotations

import codecs
import json
import re
from json.decoder import JSONDecodeError, scanstring
from typing import Any, Callable

from .permit import step

__all__ = ["PIECEWISE_BYTES", "PIECE_DEPTH", "TEXT_SLICE", "decode_document", "decode_utf8"]

#: The size of a body, in bytes, above which it is decoded in pieces.
PIECEWISE_BYTES = 512 * 1024
#: The bytes one step of :func:`decode_utf8` decodes.
TEXT_SLICE = 1024 * 1024
#: Containers this near the top of a document are decoded a member at a
#: time; deeper ones in one step each. Two: the document, and its large
#: member (``variables`` of a variable list, ``dataset`` of the product
#: list), whose entries are each decoded whole.
PIECE_DEPTH = 2

_WHITESPACE = re.compile(r"[ \t\n\r]*")


def decode_utf8(body: Any) -> str:
    """``body`` (bytes or a ``bytearray``) as text: what
    ``body.decode("utf-8")`` gives, raising ``UnicodeDecodeError`` exactly
    when it raises it. A body larger than :data:`PIECEWISE_BYTES` is
    decoded :data:`TEXT_SLICE` bytes at a time (a character cut by a slice's
    edge is completed by the next slice)."""
    if len(body) <= PIECEWISE_BYTES:
        return body.decode("utf-8")
    view = memoryview(body)
    decoder = codecs.getincrementaldecoder("utf-8")()
    total = len(view)
    parts = []
    for start in range(0, total, TEXT_SLICE):
        end = start + TEXT_SLICE
        parts.append(decoder.decode(view[start:end], end >= total))
        step()
    return "".join(parts)


def _scanner(parse_float: Any, parse_constant: Any) -> Callable[[str, int], tuple]:
    """The standard library's scanner of one JSON value at an index, with
    the decoder's options (the C scanner when the interpreter has it)."""
    return json.JSONDecoder(parse_float=parse_float, parse_constant=parse_constant).scan_once


def _shared_keys(value: Any, memo: dict) -> Any:
    """``value`` (decoded by one call of the scanner) with every mapping key
    replaced by the one text of that key the whole document uses: the
    scanner shares keys within one call only, and a variable list repeats
    the same few keys (``label``, ``concept``, ``group``) in every entry,
    so without this each entry would hold copies of its own (12 MiB of a
    13.7 MB list). Equal values, in the same order; a mapping is rebuilt
    only when one of its keys was not the shared one."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            changed = False
            for key, inner in item.items():
                if isinstance(inner, (dict, list)):
                    stack.append(inner)
                if memo.setdefault(key, key) is not key:
                    changed = True
            if changed:
                pairs = [(memo[k], v) for k, v in item.items()]
                item.clear()
                item.update(pairs)
        elif isinstance(item, list):
            stack.extend(v for v in item if isinstance(v, (dict, list)))
    return value


def decode_document(text: str, *, parse_float: Any = None, parse_constant: Any = None) -> Any:
    """What ``json.loads(text, parse_float=..., parse_constant=...)``
    gives, decoded a member at a time (see the module docstring), so the
    interpreter is never held for longer than the largest member at
    :data:`PIECE_DEPTH` takes. Raises ``ValueError``
    (``json.JSONDecodeError``) for every text ``json.loads`` refuses, and
    what the scanner raises (``RecursionError``, or what ``parse_float``
    and ``parse_constant`` raise) as it raises it. A mapping that names one
    key twice keeps the last value, at the first one's place, as
    ``json.loads`` does. Nothing of ``text`` is copied: the scanner reads it
    in place; and the keys every entry repeats are shared across the
    document, as one ``json.loads`` shares them (:func:`_shared_keys`)."""
    if not isinstance(text, str):
        raise TypeError("decode_document() decodes text")
    scan = _scanner(parse_float, parse_constant)
    skip = _WHITESPACE.match

    memo: dict = {}

    def one(pos: int) -> tuple:
        try:
            found, end = scan(text, pos)
        except StopIteration as stop:
            raise JSONDecodeError("Expecting value", text, stop.value) from None
        if isinstance(found, (dict, list)):
            found = _shared_keys(found, memo)
        step()
        return found, end

    def value(pos: int, depth: int) -> tuple:
        if depth < PIECE_DEPTH:
            opening = text[pos:pos + 1]
            if opening == "{":
                return mapping(pos + 1, depth)
            if opening == "[":
                return sequence(pos + 1, depth)
        return one(pos)

    def mapping(pos: int, depth: int) -> tuple:
        out: dict = {}
        pos = skip(text, pos).end()
        if text[pos:pos + 1] == "}":
            return out, pos + 1
        while True:
            if text[pos:pos + 1] != '"':
                raise JSONDecodeError("Expecting property name enclosed in double quotes", text, pos)
            key, pos = scanstring(text, pos + 1, True)
            key = memo.setdefault(key, key)
            pos = skip(text, pos).end()
            if text[pos:pos + 1] != ":":
                raise JSONDecodeError("Expecting ':' delimiter", text, pos)
            pos = skip(text, pos + 1).end()
            out[key], pos = value(pos, depth + 1)
            pos = skip(text, pos).end()
            mark = text[pos:pos + 1]
            if mark == "}":
                return out, pos + 1
            if mark != ",":
                raise JSONDecodeError("Expecting ',' delimiter", text, pos)
            pos = skip(text, pos + 1).end()

    def sequence(pos: int, depth: int) -> tuple:
        out: list = []
        pos = skip(text, pos).end()
        if text[pos:pos + 1] == "]":
            return out, pos + 1
        while True:
            item, pos = value(pos, depth + 1)
            out.append(item)
            pos = skip(text, pos).end()
            mark = text[pos:pos + 1]
            if mark == "]":
                return out, pos + 1
            if mark != ",":
                raise JSONDecodeError("Expecting ',' delimiter", text, pos)
            pos = skip(text, pos + 1).end()

    try:
        found, end = value(skip(text, 0).end(), 0)
        end = skip(text, end).end()
        if end != len(text):
            raise JSONDecodeError("Extra data", text, end)
        return found
    finally:
        # The inner functions name each other: rebinding their names breaks
        # that cycle, so the text and the scanner are freed now, not at the
        # cyclic collector's next pass.
        one = value = mapping = sequence = None  # noqa: F841 - the closures' cells
