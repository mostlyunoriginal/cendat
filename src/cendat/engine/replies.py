"""From an HTTP response to a :class:`~cendat.contracts.Reply`: the one
decoder every transport uses.

:func:`decode_reply` is a pure function of what a send observed (the
status, the headers and the body bytes, or the error that stopped it),
what the request expected (a table or a document) and the credentials to
look for. It finds what the body is, looks for every credential in it with
:func:`cendat.engine.credential.reply_echoes`, recognizes the API's
invalid-key answer, and decides the outcome with
:func:`cendat.contracts.transport.classify`, so a production transport and
a test transport turn the same bytes into the same reply.

**What a body is found to be** (:func:`body_kind`), in this order:

* no body at all: nothing (only HTTP 204 is empty);
* text that begins with ``<``, after white space: an HTML page;
* text that begins with ``error``, ignoring case: the API's error text
  (``error: unknown variable 'X'``);
* JSON: a table when it is a list whose first item is a non-empty list of
  text (the header) and whose every other item is a list as long, of text
  or null, no row (the header included) longer than
  :data:`MAX_ROW_BYTES` in the body; the API's error object when it is a mapping with an ``error``
  member (the data API's, and TIGERweb's, which comes with HTTP 200); a
  document when it is any other mapping; anything else is ``other``;
* anything else is ``other``: text that is not UTF-8, JSON that does not
  parse, and JSON a reply cannot hold: a number that is not finite
  (``NaN``, ``Infinity``, ``1e400``) or has more digits than the
  interpreter converts, nesting deeper than :data:`MAX_REPLY_DEPTH`, or a
  text (a cell, a column name, a mapping key, any string) that is not
  Unicode text (a lone surrogate written as ``\\ud800``).

A body that is ``other`` where a table or a document was expected is a
``malformed_reply`` (:func:`~cendat.contracts.transport.classify`). In answer to
a request for a table (data, or a listing of codes) a JSON object longer than
:data:`SMALL_BODY` is ``other`` too, for it is not read: on HTTP 200 such an
``error`` object is ``malformed_reply``, and the request is sent again.

**One reader, whichever way a reply comes** (:class:`Receiver`): a table's reply
is judged by the same code, on the same bytes to the same verdict, when it is
here whole and when it is read as it arrives, wherever its pieces were cut.

**The invalid-key answer** (:func:`is_invalid_key`): a redirect whose
``Location`` has a path that ends in the API's missing-key or invalid-key
page (``/missing_key.html``, ``/invalid_key.html``), a response with the
API's key-error header set to ``1`` (``X-DataWebAPI-KeyError: 1``), or that
page itself (an HTML page titled "Missing Key" or "Invalid Key"). The first
two, the API's refusal (:func:`is_key_refusal`), are recognised before the
reply is searched for a key, because the refusal repeats the key it refuses
(:func:`decode_reply`). Measured against the live service on 2026-12-21:
the refusal of an unknown key is HTTP 302 with ``X-DataWebAPI-KeyError: 1``
and a ``Location`` whose path ends in ``/invalid_key.html``. A header with
any other value, and a ``Location`` that only mentions a key page in its
query, its fragment or another part of its path, are not the refusal.

**The wait asked for** (:func:`retry_after`): ``Retry-After`` in seconds is
digits with an optional decimal part (``7``, ``1.5``), nothing else; as an
HTTP date it is the seconds from the response's ``Date`` (or, without one,
from the time :func:`decode_reply` is given, or the system's) to that date,
at least 0. Either way it is at most
:data:`~cendat.contracts.transport.MAX_RETRY_WAIT`, a number too large to
hold included. This is the one place a date becomes seconds: a transport
gives :func:`decode_reply` its clock's time and nothing else.

**The boundary service's size refusal** (:func:`is_size_refusal`): an HTML
page titled "Request Rejected" with HTTP 200 (measured on 2026-12-22: 188
bytes, sent in place of any reply above about 33.6 MB). It is recognised by
its title, not its length, and only for a request that may be divided
(``divisible``): such a reply is ``too_long`` with kind
``reply_too_large``, so the request is divided and never sent again
unchanged. To any other request it is an HTML page on HTTP 200, as before.

Failure reasons are newly written here; nothing of the body or the URL is
repeated in them. This module is internal to engines.
"""

from __future__ import annotations

import codecs
import email.utils
import functools
import json
import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Optional
from urllib.parse import urlsplit

from cendat.contracts import FailureInfo, Reply, ReplyTable
from cendat.contracts.transport import MAX_RETRY_WAIT, SendFacts, classify

from .backend import (
    BATCH_BYTES,
    MAX_ROW_BYTES,
    NOT_ROWS,
    PYTHON,
    ROW_RE,
    ROWS_RE,
    SURROGATE,
    WS,
    Backend,
    KeyForms,
    NotRows,
    parse,
)
from .credential import _KEY_FORM_BYTES, _KEY_FORM_RUN, _has_run, _overlap, _search, ECHO_WINDOW, reply_echoes
from .jsonpieces import PIECEWISE_BYTES, decode_document, decode_utf8
from .permit import step

__all__ = ["HEADER", "KEY_ERROR_HEADER", "MAX_REPLY_DEPTH", "MAX_ROW_BYTES", "Receiver", "RowReader", "SMALL_BODY", "body_kind", "decode_reply", "header_value", "is_invalid_key",
           "is_key_refusal", "is_size_refusal", "reply_bytes", "retry_after", "table_batches"]

#: The header the API sets, to ``1``, on its answer to a missing or invalid
#: key.
KEY_ERROR_HEADER = "x-datawebapi-keyerror"
#: The last part of the path of the API's missing-key and invalid-key pages.
_KEY_PAGES = ("missing_key.html", "invalid_key.html")
_KEY_TITLE = re.compile(r"<title>\s*(missing|invalid)\s+key\s*</title>", re.IGNORECASE)
#: How much of an HTML page is read to recognize the invalid-key page.
_TITLE_WINDOW = 4096
_REJECTED_TITLE = re.compile(r"<title>\s*request\s+rejected\s*</title>", re.IGNORECASE)


def _header_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("latin-1")
    return str(value)


def _headers(headers: Any) -> tuple:
    """``headers`` read once into a tuple of ``(name, value)`` text pairs
    (bytes read as Latin-1). None is no headers; a mapping gives its items;
    any other iterable is read item by item, and an item that is not a pair
    is skipped. Anything that is not iterable, and text or bytes (a header
    block is not pairs), raises ``TypeError``: a programming error."""
    if headers is None:
        return ()
    if isinstance(headers, (str, bytes, bytearray)):
        raise TypeError("headers are a mapping or (name, value) pairs, not text")
    if isinstance(headers, Mapping) or callable(getattr(headers, "items", None)):
        items = headers.items()
    else:
        items = headers
    try:
        iterator = iter(items)
    except TypeError:
        raise TypeError("headers are a mapping or (name, value) pairs") from None
    out = []
    for item in iterator:
        if isinstance(item, (str, bytes, bytearray)):
            continue
        try:
            name, value = item
        except (TypeError, ValueError):
            continue
        out.append((_header_text(name), _header_text(value)))
    return tuple(out)


def header_value(headers: Any, name: str) -> Optional[str]:
    """The value of the header ``name`` (any letter case), or None.
    ``headers`` as :func:`decode_reply` takes them."""
    wanted = name.lower()
    for key, value in headers if _is_pairs(headers) else _headers(headers):
        if key.lower() == wanted:
            return value
    return None


def _is_pairs(headers: Any) -> bool:
    """Whether ``headers`` is already what :func:`_headers` makes."""
    return isinstance(headers, tuple) and all(
        isinstance(p, tuple) and len(p) == 2 and isinstance(p[0], str) and isinstance(p[1], str) for p in headers)


def _text(body: bytes) -> Optional[str]:
    """The body as UTF-8 text, or None; a large body is decoded in slices
    (:func:`~cendat.engine.jsonpieces.decode_utf8`), with the same text and
    the same refusals."""
    try:
        return decode_utf8(body)
    except UnicodeDecodeError:
        return None


#: The deepest nesting a reply's JSON may have: what a
#: :class:`~cendat.contracts.Reply` document can hold
#: (:func:`cendat.contracts._json.freeze_json`).
MAX_REPLY_DEPTH = 200
_SURROGATE = SURROGATE


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("a JSON number in a reply is finite")
    return number


def _constant(name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON")


def _holdable(value: Any) -> bool:
    """Whether parsed JSON is something a reply can hold: nested at most
    :data:`MAX_REPLY_DEPTH` deep, and every text (mapping keys included)
    Unicode text. Read without recursion."""
    stack = [(value, 0)]
    seen = 0
    while stack:
        seen += 1
        if not seen % 4096:
            step()
        item, depth = stack.pop()
        if depth > MAX_REPLY_DEPTH:
            return False
        if isinstance(item, str):
            if _SURROGATE.search(item) is not None:
                return False
        elif isinstance(item, list):
            stack.extend((v, depth + 1) for v in item)
        elif isinstance(item, dict):
            for k, v in item.items():
                if _SURROGATE.search(k) is not None:
                    return False
                stack.append((v, depth + 1))
    return True


# --------------------------------------------------------------------------
# A table, a row at a time
# --------------------------------------------------------------------------

_BATCH_BYTES = BATCH_BYTES
_WS_RE = re.compile(WS)
_OPEN, _CLOSE, _COMMA = ord("["), ord("]"), ord(",")
_NotTable = NotRows


def _skip(body: Any, pos: int) -> int:
    return _WS_RE.match(body, pos).end()


def _starts_array(body: Any) -> bool:
    """Whether a body's first byte after JSON white space is ``[``."""
    pos = _skip(body, 0)
    return pos < len(body) and body[pos] == _OPEN


def _parse(body: Any, start: int, stop: int) -> list:
    """The rows of ``body[start:stop]`` (:func:`cendat.engine.backend.parse`)."""
    return parse(body, start, stop)[0]


#: What :meth:`RowReader.step` gives once the header is known.
HEADER: Any = object()


class RowReader:
    """A table's bytes in, as they come (:meth:`push`), and its rows out, a
    batch at a time (:meth:`step`): each step gives :data:`HEADER` (then
    :attr:`header` is there), a :class:`~cendat.engine.backend.Batch`, or None
    when nothing more can be read before more bytes come, or ever.

    After the last step (``final``, until None) :attr:`ok` says whether the
    bytes were one table, whole: a list whose first item is a non-empty list of
    text and whose every other item is a list as long, of text or null, and
    nothing after it but white space. ``refused``: they cannot be; then
    :attr:`rest` holds the bytes no row was read from, and what comes
    after is not kept.

    **What it gives does not depend on how the bytes were cut on their way
    here.** A batch is cut out of the 64 KiB after its first byte, so none is cut
    before those, or the end, are there.

    ``wanted``: when a step gave None, how many bytes must stand here before
    another can do more (0: any). It never exceeds
    :data:`~cendat.engine.backend.MAX_ROW_BYTES`: with that many a step always
    decides. ``body``: a table that is whole already, from its first ``[``,
    is read in place and not copied.

    ``most``: the longest row, or header, that may be held whole; ``over``: one was
    longer. Nothing is read after that. It is found in the table's own order, where
    the bytes up to it were read, and so for any cut: neither white space, nor
    rows that only came together, count."""

    __slots__ = ("backend", "keys", "buf", "pos", "header", "n_rows", "refused", "rest", "wanted", "last", "most", "over",
                 "_state", "_whole")

    def __init__(self, *, keys: Optional[KeyForms] = None, body: Any = None, backend: Optional[Backend] = None,
                 most: int = MAX_ROW_BYTES) -> None:
        self.most = most
        self.over = False
        self.backend = backend if backend is not None else PYTHON
        self.keys = keys
        self.buf: Any = bytearray() if body is None else body
        self._whole = body is not None
        self.pos = 0
        self.header: Optional[tuple] = None
        self.n_rows = 0
        self.refused = False
        self.rest: Any = b""
        self.wanted = 0
        self.last: Any = None  # the parsed text of the header, for the search
        self._state = "open"

    @property
    def held(self) -> int:
        """The bytes kept."""
        return 0 if self._whole else len(self.buf)

    @property
    def ok(self) -> bool:
        return self._state == "after" and not self.refused

    def push(self, piece: Any) -> None:
        if not self.refused:
            self.buf += piece

    def _refuse(self) -> None:
        self.refused = True
        # Of a body that is here whole, however long, a view: it is never copied.
        self.rest = memoryview(self.buf)[self.pos:] if self._whole else self.buf[self.pos:]
        self.buf, self.pos = b"", 0

    def step(self, final: bool = False) -> Any:
        """See the class docstring."""
        if self.refused or self.over:
            return None
        found = self._step(final)
        if found is None and final and not self.refused and not self.over and self._state != "after":
            self._refuse()  # it ends before the table does
        if self.pos and not self._whole and not self.refused:
            del self.buf[:self.pos]
            self.pos = 0
        return found

    def _too_long(self, body: Any, pos: int, stop: int, final: bool) -> bool:
        """Whether the header or batch that begins at ``pos`` holds a row longer
        than :attr:`most`. What is no row counts with all that follows it: it
        would be kept until the reply's end tells what it is."""
        if stop - pos <= self.most:
            return False
        first = ROW_RE.match(body, pos, min(stop, pos + MAX_ROW_BYTES))
        if (first.end() if first is not None else stop) - pos > self.most:
            return True
        if first is None or self._state == "header" or self.most >= BATCH_BYTES or not (final or stop - pos >= BATCH_BYTES):
            return False  # (a row longer than a batch is one of its own, and the rest of this is not all here)
        batch = ROWS_RE.match(body, pos, min(stop, pos + BATCH_BYTES))
        return any(row.end() - row.start() > self.most for row in ROW_RE.finditer(body, pos, batch.end()))

    def _step(self, final: bool) -> Any:
        body, small = self.buf, self.most < MAX_ROW_BYTES
        while True:
            if self.wanted and not final and len(body) - self.pos < self.wanted and not (small and len(body) - self.pos > self.most):
                return None
            self.wanted = 0
            self.pos = pos = _skip(body, self.pos)
            stop = len(body)
            if pos >= stop:
                return None
            state = self._state
            if small and state in ("rows", "header") and self._too_long(body, pos, stop, final):
                self.over = True
                return None
            if state == "rows":
                batch = self.backend.batch(body, pos, stop, len(self.header or ()), self.keys, final)
                if batch is None:
                    self.wanted = min(MAX_ROW_BYTES, max(BATCH_BYTES, 2 * (stop - pos)))
                    return None
                if batch is NOT_ROWS:
                    self._refuse()
                    return None
                if batch.suspects is None:
                    raise RuntimeError(f"the backend {self.backend.name} did not say where a key could stand")
                self.pos = pos + batch.used
                self.n_rows += batch.n_rows
                self._state = "mark"
                return batch
            if state == "header":
                row = ROW_RE.match(body, pos, min(stop, pos + MAX_ROW_BYTES))
                if row is None and not final and stop - pos < MAX_ROW_BYTES:
                    self.wanted = min(MAX_ROW_BYTES, max(1024, 2 * (stop - pos)))
                    return None
                try:
                    if row is None:
                        raise NotRows()
                    (header,) = _parse(body, pos, row.end())
                    if not header or not all(isinstance(h, str) for h in header):
                        raise NotRows()
                except NotRows:
                    self._refuse()
                    return None
                self.last = bytes(body[pos:row.end()])
                self.header, self.pos, self._state = tuple(header), row.end(), "mark"
                return HEADER
            mark = body[pos]
            if state == "open" and mark == _OPEN:
                self._state = "header"
            elif state == "mark" and mark == _COMMA:
                self._state = "rows"
            elif state == "mark" and mark == _CLOSE:
                self._state = "after"
            else:  # something else, or anything after the end
                self._refuse()
                return None
            self.pos = pos + 1


def _batches(reader: RowReader) -> Iterator[Any]:
    """The batches of a body that is whole; what is wrong with it raises
    :class:`~cendat.engine.backend.NotRows` where it is met."""
    while True:
        found = reader.step(True)
        if found is None:
            if not reader.ok:
                raise NotRows()
            return
        if found is not HEADER:
            yield found


def table_batches(body: Any) -> Iterator[tuple]:
    """The rows of a table's body, a batch at a time: tuples of rows, each
    a tuple of text or None. The reader of a
    :class:`~cendat.contracts.ReplyTable` backed by its body
    (:meth:`~cendat.contracts.ReplyTable.from_body`), for a body
    :func:`decode_reply` found to be a table; a body that is not one raises
    ``ValueError``."""
    try:
        for batch in _batches(RowReader(body=body)):
            yield tuple(map(tuple, batch.rows()))
    except NotRows:
        raise ValueError("the body is not the table it was found to be") from None


def _join_body(table: ReplyTable) -> Any:
    """Only this decoder's checked bodies support addressing a row by byte.
    An injected table may have an entirely different reader and format."""
    return table._body if table._read is table_batches else None


def _row_spans(body: Any) -> Iterator[tuple]:
    """Byte ranges of the rows of a checked table, skipping its header.
    Match whole rows so brackets in strings and escaped quotes are data."""
    rows = ROW_RE.finditer(body)
    next(rows)
    for found in rows:
        yield found.span()


def _indexed_rows(body: Any, count: int) -> Iterator[tuple]:
    """Read (offset, row) pairs in order, decoding at most ``count`` rows
    at once. A long run of whitespace between rows costs no decode buffer."""
    offsets: list = []
    last = 0
    for start, stop in _row_spans(body):
        if offsets and (len(offsets) == count or start - last > 4):
            yield from zip(offsets, _parse(body, offsets[0], last))
            offsets = []
        offsets.append(start)
        last = stop
    if offsets:
        yield from zip(offsets, _parse(body, offsets[0], last))


def _row_at(body: Any, offset: int) -> list:
    """Read exactly one row at an offset given by :func:`_indexed_rows`."""
    stop = ROW_RE.match(body, offset).end()
    return _parse(body, offset, stop)[0]


def _read_table(body: Any, echo: Any = None) -> tuple:
    """The table a body holds, checked whole a batch at a time and backed by
    the body (see :func:`body_kind`), or None when it is not a table.
    ``echo`` (when given) is called with the header and with each batch, as
    parsed, and returns whether it found a key; the first found is the
    answer: ``(table or None, found)``."""
    found = False
    reader = RowReader(body=body)
    try:
        while True:
            made = reader.step(True)
            if made is None:
                break
            if echo is not None and not found:
                found = echo([list(reader.header or ())] if made is HEADER else made.rows())
            if made is not HEADER:
                step()
    except NotRows:  # pragma: no cover - a reader refuses, and raises nothing
        return None, found
    if not reader.ok:
        return None, found
    return ReplyTable.from_body(header=reader.header, n_rows=reader.n_rows, body=body, read=table_batches), found


def _held(body: Any) -> Any:
    """What a table reply keeps of its body: the bytes themselves, or a
    read-only view of a ``bytearray`` (the transport hands over the buffer
    it read the body into; it is not copied)."""
    return body if isinstance(body, bytes) else memoryview(body).toreadonly()


def body_kind(body: bytes) -> tuple:
    """``(kind, parsed)``: what a body is found to be (see the module
    docstring) and what it was read into. ``kind`` is None for no body,
    else one of :data:`~cendat.contracts.transport.BODY_KINDS`. ``parsed``
    is, for a table, the :class:`~cendat.contracts.ReplyTable` backed by the
    body (:func:`_read_table`); for any other body that parsed as JSON (a
    document, an error object, a value a reply cannot hold) its parsed
    value; None otherwise. Never raises for any bytes.

    **A table is read a row at a time.** A body whose first byte after
    white space is ``[`` is read row by row: each row is found in the bytes
    (its cells text or null, nothing nested), held to
    :data:`MAX_ROW_BYTES`, and only then parsed by the standard library,
    a batch of rows at a time (a step of the permit after each,
    :mod:`cendat.engine.permit`); nothing of a row outlives its check. Such a
    body that is not a table is ``other`` and nothing (``parsed`` None):
    the general parser is never given it."""
    return _body_kind(body, None)[:2]


def _body_kind(body: Any, echo: Any) -> tuple:
    """:func:`body_kind`, and whether ``echo`` found a key in what was
    parsed of a table: ``(kind, parsed, found)``."""
    if not body:
        return None, None, False
    if _starts_array(body):
        table, found = _read_table(_held(body), echo)
        if table is not None:
            return "table", table, found
        return "other", None, found
    kind, parsed = _whole_kind(body)
    return kind, parsed, False


def _whole_kind(body: Any) -> tuple:
    """What a body that does not begin a JSON array is found to be, read
    whole: the decoder of documents. A body larger than
    :data:`~cendat.engine.jsonpieces.PIECEWISE_BYTES` is decoded a member at
    a time (:func:`~cendat.engine.jsonpieces.decode_document`), which gives
    what ``json.loads`` gives and refuses what it refuses, so that a large
    document never holds the interpreter in one step."""
    text = _text(body)
    if text is None:
        return "other", None
    head = text.lstrip()
    if not head:
        return None, None
    if head.startswith("<"):
        return "html", None
    if head[:5].lower() == "error":
        return "error_text", None
    try:
        # ValueError: not JSON, a number that is not finite, or an integer
        # longer than the interpreter converts; RecursionError: nesting
        # deeper than the parser goes.
        if len(body) > PIECEWISE_BYTES:
            parsed = decode_document(text, parse_float=_finite, parse_constant=_constant)
        else:
            parsed = json.loads(text, parse_float=_finite, parse_constant=_constant)
    except (ValueError, RecursionError):
        return "other", None
    if not _holdable(parsed):
        return "other", parsed
    if isinstance(parsed, dict):
        return ("error_object" if "error" in parsed else "document"), parsed
    return "other", parsed


def _is_key_page(location: str) -> bool:
    """Whether the path of a ``Location`` ends in the API's missing-key or
    invalid-key page (any letter case; its query and fragment are not read)."""
    try:
        path = urlsplit(location.strip()).path
    except ValueError:
        return False
    return path.rsplit("/", 1)[-1].lower() in _KEY_PAGES


def is_key_refusal(status: Optional[int], headers: Any) -> bool:
    """Whether a response is the API's own refusal of a key, recognised by
    its status and headers alone: the key-error header set to ``1``
    (``X-DataWebAPI-KeyError: 1``), or a redirect whose ``Location`` has a
    path that ends in the API's missing-key or invalid-key page. ``headers``
    as :func:`decode_reply` takes them."""
    if not _is_pairs(headers):
        headers = _headers(headers)
    if (header_value(headers, KEY_ERROR_HEADER) or "").strip() == "1":
        return True
    if status is not None and 300 <= status < 400:
        location = header_value(headers, "location")
        if location is not None and _is_key_page(location):
            return True
    return False


def is_invalid_key(status: Optional[int], headers: Any, body: bytes) -> bool:
    """Whether a response is the API's answer to a missing or invalid key
    (see the module docstring): its refusal (:func:`is_key_refusal`), or
    the key page itself. ``headers`` as :func:`decode_reply` takes them."""
    if not _is_pairs(headers):
        headers = _headers(headers)
    if is_key_refusal(status, headers):
        return True
    # Read tolerantly: the window's edge may cut a character in two.
    text = body[:_TITLE_WINDOW].decode("utf-8", "replace") if body else None
    return bool(text) and text.lstrip().startswith("<") and _KEY_TITLE.search(text) is not None


def is_size_refusal(status: Optional[int], body: Any) -> bool:
    """Whether a response is the boundary service's refusal of a reply too
    large: HTTP 200 and an HTML page whose title is "Request Rejected" (any
    letter case), read in the first bytes of the body. Never raises."""
    if status != 200 or not isinstance(body, (bytes, bytearray)) or not body:
        return False
    text = bytes(body[:_TITLE_WINDOW]).decode("utf-8", "replace")
    return text.lstrip().startswith("<") and _REJECTED_TITLE.search(text) is not None


_SECONDS = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _system_now() -> datetime:
    """The system's time, in UTC: the time a date is read against when none
    is given."""
    return datetime.now(timezone.utc)


def _utc(when: datetime) -> datetime:
    """``when`` with a time zone: one without is read as UTC."""
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _http_date(text: str) -> Optional[datetime]:
    try:
        when = email.utils.parsedate_to_datetime(text.strip())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:  # pragma: no cover - older interpreters returned None
        return None
    return _utc(when)


def retry_after(headers: Any, now: Optional[datetime] = None) -> Optional[float]:
    """The wait, in seconds, a response's ``Retry-After`` asks for (see the
    module docstring), or None when it has none that can be read. ``now``
    is the time a date is read against when the response has no ``Date``
    (the system's when None; read as UTC when it has no time zone).
    ``headers`` as :func:`decode_reply` takes them. Never raises for what a
    server sends."""
    value = header_value(headers if _is_pairs(headers) else _headers(headers), "retry-after")
    if value is None:
        return None
    text = value.strip()
    if _SECONDS.fullmatch(text):
        seconds = float(text)  # digits too many to hold are infinite: the longest wait
    else:
        when = _http_date(text)
        if when is None:
            return None
        base = _http_date(header_value(headers, "date") or "")
        if base is None:
            base = _utc(now if isinstance(now, datetime) else _system_now())
        try:
            seconds = (when - base).total_seconds()
        except OverflowError:  # pragma: no cover - two dates the interpreter holds are never that far apart
            seconds = math.inf
    if math.isnan(seconds):  # pragma: no cover - neither form can give it
        return None
    return min(MAX_RETRY_WAIT, max(0.0, seconds))


_REASONS = {
    "connection_error": "No complete reply arrived: the connection failed or timed out.",
    "certificate_unverified": ("No reply: the service's certificate could not be verified. cendat never turns certificate "
                               "verification off; the usual cause is a network that inspects encrypted traffic."),
    "reply_too_large": "The reply passed the ceiling on reply bytes.",
    "credential_echo": "The reply contained the API key; it was refused.",
    "invalid_key": "The API refused the key.",
    "redirect": "The service answered with a redirect, which is never followed.",
    "server_error": "The service reported a temporary failure.",
    "error_object": "The service answered with its error message.",
    "malformed_reply": "The reply is not the JSON the request expects.",
    "unexpected_status": "The service answered with an unexpected status.",
    "http_error": "The request was too long for the service.",
}
_SIZE_REFUSED = ("HTTP 200: The service refused the reply as too large (its \"Request Rejected\" page); the request is "
                 "divided, never sent again unchanged.")


#: The most of a body that is no table, in answer to a request for one, that is
#: collected to be read: the service's error messages are some hundred bytes.
SMALL_BODY = 1024 * 1024
#: What a key's form can go on with in the next piece: the characters of the
#: forms, and NUL (a body in UTF-16 has one beside each of them).
_FORM_BYTES = bytes(b for b in range(256) if _KEY_FORM_BYTES[b]) + b"\x00"


def _key_runs(shortest: int, text: str) -> list:
    if not _has_run(text, shortest):
        return []  # the common case, decided at the speed of a byte scan
    return [m.group() for m in _KEY_FORM_RUN.finditer(text) if m.end() - m.start() >= shortest]


class _KeySearch:
    """The search for the held keys in a table's reply, in its two halves: the
    batches' suspects (:attr:`forms`, :meth:`judge`), and the bytes that
    became no row, a piece at a time (:meth:`raw`). ``found``: a key was."""

    def __init__(self, credentials: Iterable) -> None:
        self.credentials = tuple(credentials)
        reply_echoes(self.credentials)  # refuses what is no credential
        self._secrets = [c._secret() for c in self.credentials if c is not None]
        self.found = False
        self._carry = b""
        self._first = True
        self._most = 0
        self.forms: Optional[KeyForms] = None
        if self._secrets:
            lengths = [len(s.key) for s in self._secrets]
            self._most = _overlap(max(lengths))
            self.forms = KeyForms(min(lengths), functools.partial(_key_runs, min(lengths)))

    def judge(self, suspects: Iterable) -> bool:
        """Whether a key stands in one of these runs."""
        self.found = self.found or any(_search(run, self._secrets) for run in suspects)
        return self.found

    def parsed(self, value: Any) -> bool:
        if self._secrets and not self.found:
            self.found = reply_echoes(self.credentials, parsed=value)
        return self.found

    def raw(self, piece: Any) -> bool:
        """The next piece of the bytes. What a key's form could have begun with
        at the end of the last one, the unbroken run of its characters there,
        is looked at with it: no other character is part of any form."""
        if not self._secrets or self.found:
            return self.found
        text = self._carry + bytes(piece)
        if self._first and len(text) >= 3:
            self._first = False
            text = text[3:] if text[:3] == b"\xef\xbb\xbf" else text
        self.found = reply_echoes(self.credentials, body=text)
        tail = text[-self._most:]
        self._carry = tail[len(tail.rstrip(_FORM_BYTES)):]
        return self.found


class Receiver:
    """One reply to a request for a table, read as its bytes come: what it is,
    the search for the held keys, and the verdict. The one implementation of
    both, whether the reply is read as it arrives (:meth:`push`,
    :meth:`step`, :meth:`finish`) or is here whole (``whole``, its body).

    ``pairs``: its headers (:func:`_headers`); ``credentials``: the keys held
    now. :meth:`step` gives what :meth:`RowReader.step` gives; a batch it gives
    was searched for the keys, both ways, and holds none: from the moment
    one is found it gives no batch any more. :attr:`keeps`: whether the rows
    can be anybody's (an HTTP 200 without a key so far).

    **What the bytes are** is decided from the first that is not white
    space, however many come before it. A table is read by the rows. Of
    anything else the first :data:`SMALL_BODY` bytes are collected, and read
    when the reply is over, as :func:`body_kind` reads them; of a longer one
    only an HTML page and the API's error text are recognised, by how they
    begin, and **a JSON object longer than that is not read**: on HTTP 200 it is
    ``malformed_reply``, whatever its members (the API's error objects are some
    hundred bytes). A reply is read to its end even when its first rows are bad:
    a key in what follows, or a connection that breaks, decides first."""

    def __init__(self, *, status: Any, pairs: tuple, credentials: Iterable = (), url_bytes: int = 0, batched: bool = False,
                 now: Optional[datetime] = None, divisible: bool = False, whole: Any = None, backend: Optional[Backend] = None,
                 most: int = MAX_ROW_BYTES) -> None:
        self.status, self.pairs = status, pairs
        self.url_bytes, self.batched, self.now, self.divisible = url_bytes, batched, now, divisible
        # The API's refusal of a key repeats the key it refuses: it is the
        # refused key, not an echo (:func:`decode_reply`).
        self.refused = is_key_refusal(status, pairs)
        self.keys = _KeySearch(() if self.refused else tuple(credentials or ()))
        self.bytes = 0
        self.rows = RowReader(keys=self.keys.forms, backend=backend, most=min(most, MAX_ROW_BYTES))
        self._whole = whole
        self._over = False
        self._array: Optional[bool] = None  # whether the bytes begin an array, once that is known
        self._head = bytearray()  # the first bytes, for a page's title; all of a small body that is no table
        self._text = codecs.getincrementaldecoder("utf-8")()
        self._is_text = True
        self._blank = True  # nothing but white space so far, as text
        self._lead = ""  # the first characters after it
        if whole is not None:
            self.bytes = len(whole)
            pos = _skip(whole, 0)
            self._array = pos < len(whole) and whole[pos] == _OPEN
            if self._array:
                self.rows = RowReader(keys=self.keys.forms, body=whole, backend=backend)

    @property
    def keeps(self) -> bool:
        return self.status == 200 and not self.keys.found

    @property
    def held(self) -> int:
        """The bytes kept that were not made into rows yet."""
        return self.rows.held

    def push(self, piece: Any) -> None:
        """The next bytes of the body. Reads no row."""
        if not piece:
            return
        self.bytes += len(piece)
        if self._array is None:
            pos = _skip(piece, 0)  # all that came before was white space
            if pos < len(piece):
                self._array = piece[pos] == _OPEN
                if self._array:
                    self._keep(piece)
                    self.rows.push(piece[pos:])
                    return
        elif self._array:
            if len(self._head) < _TITLE_WINDOW:
                self._keep(piece)
            if self.rows.refused:
                self.keys.raw(piece)
            else:
                self.rows.push(piece)
            return
        self.keys.raw(piece)
        self._keep(piece)
        self._read_text(piece, False)

    @property
    def over(self) -> bool:
        """Whether a row was longer than may be held (``most``)."""
        return self._over

    def _pass_over(self) -> None:
        """Read no more rows: one is too long to be held. What comes is
        counted and searched for the keys, and the reply, if nothing else is
        wrong with it, is a table for all that is known."""
        self.rows.refused = True
        rest, self.rows.buf = bytes(self.rows.buf), b""
        self.keys.raw(rest)
        self._over = True

    def _keep(self, piece: Any) -> None:
        room = (_TITLE_WINDOW if self._array else SMALL_BODY) - len(self._head)
        if room > 0:
            self._head += piece[:room]

    def _read_text(self, piece: Any, final: bool) -> None:
        if not self._is_text:
            return
        try:
            text = self._text.decode(piece, final)
        except UnicodeDecodeError:
            self._is_text = False
            return
        if self._blank:
            text = text.lstrip()
            self._blank = not text
        if len(self._lead) < 5:
            self._lead += text[:5]

    def step(self, final: bool = False) -> Any:
        """Read on: a bounded piece of work, for a turn of the permit. (Once a
        key was found nobody gets a batch any more, and what is here is read on
        only to learn whether it is a table: a batch after another, with a step
        after each.)"""
        if not self._array:
            return None
        while True:
            found = self.rows.step(final)
            if self.rows.over:
                if not self._over:
                    self._pass_over()
                return None
            if found is None:
                rest, self.rows.rest = self.rows.rest, b""
                for at in range(0, len(rest), ECHO_WINDOW):  # no row was read from these
                    self.keys.raw(rest[at:at + ECHO_WINDOW])
                    step()
            elif found is HEADER:
                self.keys.parsed([self.rows.last.decode("utf-8"), list(self.rows.header or ())])
            elif self.keys.judge(found.suspects):
                step()
                continue
            return found

    @property
    def lost(self) -> bool:
        """Whether nothing can come of it any more, whatever follows: it is not
        an HTTP 200, no array, or an array with an item that is no row or is too
        long to be held; or a key was found in it."""
        return self.never or self.rows.refused or self._over or self.keys.found

    @property
    def never(self) -> bool:
        """Whether nothing could from its beginning: it is not an HTTP 200, or
        no array."""
        return self.status != 200 or self._array is False

    def _kind(self) -> tuple:
        """What the body is found to be, and the value of a small document."""
        if self._array:
            return ("table" if self.rows.ok or self._over else "other"), None
        whole = self._whole
        if whole is None:
            self._read_text(b"", True)
            if self.bytes <= SMALL_BODY:
                return _whole_kind(bytes(self._head)) if self.bytes else (None, None)
            if not self._is_text:
                return "other", None
            lead = self._lead
        else:
            self.keys.raw(b"")
            if not self.keys.found and self.keys.credentials:
                self.keys.found = reply_echoes(self.keys.credentials, body=whole)
            if self.bytes <= SMALL_BODY:
                return _whole_kind(whole) if self.bytes else (None, None)
            for at in range(0, len(whole), ECHO_WINDOW):  # a window at a time: never copied whole
                self._read_text(memoryview(whole)[at:at + ECHO_WINDOW], False)
                step()
            self._read_text(b"", True)
            if not self._is_text:
                return "other", None
            lead = self._lead
        if not lead:
            return None, None
        return ("html" if lead.startswith("<") else "error_text" if lead[:5].lower() == "error" else "other"), None

    def finish(self, *, seconds: float = 0.0, credentials: Iterable = ()) -> Reply:
        """The reply, once every byte was given and every step made.
        ``credentials``: keys held now that were not when it began: they are
        looked for in the headers and in what was kept of a body that is no
        table (in the rows, which are not here, by who has them). A table's
        reply has its header, and its rows only when the body was whole here."""
        kind, parsed = self._kind()
        if self.status == 204:
            kind = None
        late = () if self.refused else tuple(credentials)
        echoed = not self.refused and (self.keys.found or self.keys.parsed(parsed) or bool(
            self.keys.credentials and reply_echoes(self.keys.credentials, headers=self.pairs)) or bool(
            late and reply_echoes(late, body=bytes(self._head), parsed=parsed, headers=self.pairs)))
        first = bytes((self._head if self._whole is None else self._whole)[:_TITLE_WINDOW])
        facts = SendFacts(
            status=self.status,
            body=kind,
            expects="table",
            invalid_key=self.refused or is_invalid_key(self.status, self.pairs, first),
            echoed_key=echoed,
            url_bytes=self.url_bytes,
            batched=self.batched,
            retry_after=retry_after(self.pairs, self.now),
            size_refused=self.divisible and kind == "html" and not self.refused and is_size_refusal(self.status, first),
        )
        table = None
        if kind == "table":
            if self._whole is None:
                table = ReplyTable(header=self.rows.header or ("",), rows=())
            else:
                table = ReplyTable.from_body(header=self.rows.header, n_rows=self.rows.n_rows, body=_held(self._whole),
                                             read=table_batches)
        return _reply(facts, table=table, document=None, nbytes=self.bytes, seconds=seconds)


def _reply(facts: SendFacts, *, table: Any, document: Any, nbytes: int, seconds: float) -> Reply:
    """The reply these facts come to
    (:func:`~cendat.contracts.transport.classify`)."""
    status = facts.status
    verdict = classify(facts)
    common: dict = {"bytes": nbytes, "seconds": seconds}
    if verdict.outcome == "table":
        return Reply(outcome="table", status=status, table=table, **common)
    if verdict.outcome == "document":
        return Reply(outcome="document", status=status, document=document, **common)
    if verdict.outcome == "empty":
        return Reply(outcome="empty", status=204, **common)
    reason = _SIZE_REFUSED if facts.size_refused else _reason(verdict.kind, status)
    return Reply(outcome=verdict.outcome, status=status, failure=FailureInfo(kind=verdict.kind, reason=reason,
                                                                              retryable=verdict.retryable),
                 retry_after=verdict.retry_after if verdict.retryable else None, **common)


def _reason(kind: str, status: Optional[int]) -> str:
    text = _REASONS.get(kind, "The send failed.")
    if status is None:
        return text
    # A caller may supply an integer too large even to convert to decimal.
    code = "<100" if status < 100 else ">999" if status > 999 else str(status)
    return f"HTTP {code}: {text}"


def decode_reply(
    *,
    status: Optional[int] = None,
    headers: Any = (),
    body: bytes = b"",
    expects: str = "table",
    credentials: Iterable = (),
    url_bytes: int = 0,
    batched: bool = False,
    seconds: float = 0.0,
    error: Optional[str] = None,
    now: Optional[datetime] = None,
    divisible: bool = False,
) -> Reply:
    """The :class:`~cendat.contracts.Reply` one send comes to.

    ``status``, ``headers`` (a mapping or ``(name, value)`` pairs) and
    ``body`` (bytes, as read) describe the response; ``error`` is set
    instead when no complete reply arrived (``connection``, ``timeout``,
    ``deadline``, ``certificate``, ``too_large``, as
    :class:`~cendat.contracts.transport.SendFacts` names them).
    ``expects`` is ``"table"`` or ``"document"``; ``credentials`` every
    credential to look for; ``url_bytes`` and ``batched`` describe the
    request, for recognizing a URL that was too long. ``now`` is the time a
    ``Retry-After`` date is read against when the response has no ``Date``
    (:func:`retry_after`): a transport gives its clock's time; None is the
    system's. ``divisible`` says the request is a boundary page that is
    divided when the service refuses its reply as too large
    (:func:`cendat.contracts.transport.divisible`): only then is the
    service's refusal page (:func:`is_size_refusal`) ``too_long``.

    **A request for a table** (``expects="table"``: data, and a listing of codes) is
    decided by a :class:`Receiver`, as a reply read as it arrives is: one
    verdict whichever way a body was read. In answer to one, a JSON object
    longer than :data:`SMALL_BODY` is not read (see there).

    ``body`` may be a ``bytearray``: it is never copied. A table reply
    keeps it, as a read-only view, for its rows are read from it again (a
    transport hands over the one buffer it read the body into, and does not
    change it afterwards); any other reply keeps nothing of it.

    **A table is backed by its body.** A table's body is checked whole, a
    row at a time (:func:`body_kind`), and the reply's
    :class:`~cendat.contracts.ReplyTable` holds the body, its header and
    its number of rows (:meth:`~cendat.contracts.ReplyTable.from_body`):
    its rows are parsed again, a batch at a time, by whoever reads them.
    Its rows are searched for a held key as each batch is parsed.

    **Never raises for what a server sends**: any status number, any
    headers and any body bytes give a :class:`~cendat.contracts.Reply`,
    and a body that cannot be used is a reported problem
    (``malformed_reply``, or what else applies; see :func:`body_kind`).
    The headers are read once, first, into a tuple of text pairs, so a
    one-shot iterator is read as a list is (an item that is not a pair is
    skipped).

    **The refused key comes first.** The API's own refusal of a key is
    recognised before the reply is searched for a key
    (:func:`is_key_refusal`: its key-error header, or a redirect to its
    missing-key or invalid-key page), and a reply so recognised is
    ``key_refused`` whether or not it repeats a key. The order matters
    because the refusal does repeat the key it refuses: measured against the
    live service on 2026-12-21, the answer to an unknown key is an HTTP 302
    to ``invalid_key.html`` with ``X-DataWebAPI-KeyError: 1``, no body, and
    ``Set-Cookie: originalReferer=`` followed by the request's own URL, the
    key included. Searched first, that reply would be refused as an echo,
    the user told that a reply repeated the key instead of that the key was
    refused, and the engine's rule that a refused key stops every further
    keyed send would never apply. Nothing of a refusal is kept: the reply
    holds its status and a reason written here, and no header, location or
    cookie of it. Every other reply that repeats a key held is
    ``credential_echo``: a redirect elsewhere, and the key page itself
    when it repeats a key (it is recognised by its body, which is searched
    first).

    **Programming errors raise at once**, before anything else is read:
    ``TypeError`` for headers that are not iterable (or are text or bytes),
    a body that is not bytes, or a status that is not a whole number (or
    None with ``error`` set); ``ValueError`` for an ``expects``, ``error``
    or ``url_bytes`` that :class:`~cendat.contracts.transport.SendFacts`
    refuses."""
    pairs = _headers(headers)
    if not isinstance(body, (bytes, bytearray)):
        raise TypeError("body is bytes")
    if error is None and (not isinstance(status, int) or isinstance(status, bool)):
        raise TypeError("status is the HTTP status, a whole number, unless error is set")
    seconds = float(seconds) if isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds >= 0 else 0.0
    keys = tuple(credentials or ())
    if error is not None:
        verdict = classify(SendFacts(error=error, expects=expects, url_bytes=url_bytes, batched=batched))
        return Reply(outcome=verdict.outcome, failure=verdict.failure(_reason(verdict.kind, None)), bytes=len(body),
                     seconds=seconds, retry_after=verdict.retry_after)
    if expects == "table":
        receiver = Receiver(status=status, pairs=pairs, credentials=keys, url_bytes=url_bytes, batched=batched, now=now,
                            divisible=bool(divisible), whole=body)
        while (made := receiver.step(True)) is not None:
            if made is not HEADER:
                step()
        return receiver.finish(seconds=seconds)
    # The API's refusal of a key repeats the key it refuses (in a cookie
    # holding the request's URL): it is the refused key, not an echo. See
    # "The refused key comes first" above.
    refused = is_key_refusal(status, pairs)
    search = not refused and bool(keys)
    # A table's rows are searched as each batch is parsed, and let go.
    echo = (lambda rows: reply_echoes(keys, parsed=rows)) if search else None
    kind, parsed, found = _body_kind(body, echo)
    if status == 204:
        kind = None
    table = parsed if isinstance(parsed, ReplyTable) else None
    echoed = search and (found or reply_echoes(keys, body=body, parsed=None if table is not None else parsed, headers=pairs))
    facts = SendFacts(
        status=status,
        body=kind,
        expects=expects,
        invalid_key=refused or is_invalid_key(status, pairs, body),
        echoed_key=echoed,
        url_bytes=url_bytes,
        batched=batched,
        retry_after=retry_after(pairs, now),
        size_refused=bool(divisible) and kind == "html" and not refused and is_size_refusal(status, body),
    )
    return _reply(facts, table=table, document=parsed, nbytes=len(body), seconds=seconds)


def reply_bytes(header: Any, rows: Any) -> int:
    """The bytes of a table reply's body: its JSON (a header row, then the
    rows), UTF-8. What the engine counts for rows it makes itself (a join of
    column chunks)."""
    return len(json.dumps([list(header)] + [list(r) for r in rows], separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
