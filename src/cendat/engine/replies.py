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
``malformed_reply`` (:func:`~cendat.contracts.transport.classify`).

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

import email.utils
import json
import math
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Optional
from urllib.parse import urlsplit

from cendat.contracts import FailureInfo, Reply, ReplyTable
from cendat.contracts.plan import REPLY_BATCH_ROWS
from cendat.contracts.transport import MAX_RETRY_WAIT, SendFacts, classify

from .credential import reply_echoes
from .jsonpieces import PIECEWISE_BYTES, decode_document, decode_utf8
from .permit import step

__all__ = ["KEY_ERROR_HEADER", "MAX_REPLY_DEPTH", "MAX_ROW_BYTES", "body_kind", "decode_reply", "header_value", "is_invalid_key",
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
_SURROGATE = re.compile("[\ud800-\udfff]")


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

#: The most bytes one row of a table (its header included) may take in the
#: body, from its ``[`` to its ``]``. A longer row is not parsed: the body
#: is not a table (``malformed_reply``). The widest rows the service writes
#: are a few kilobytes.
MAX_ROW_BYTES = 1024 * 1024
#: How many body bytes one batch of rows is cut from, at most (a row longer
#: than this is a batch of its own, up to :data:`MAX_ROW_BYTES`).
_BATCH_BYTES = 64 * 1024
_WS = rb"[ \t\n\r]*+"
#: A JSON string as bytes: what lies between its quotes is checked by the
#: JSON parser (escapes, control characters) and as UTF-8.
_STRING = rb'"[^"\\]*+(?:\\.[^"\\]*+)*+"'
_CELL = rb"(?:" + _STRING + rb"|null)"
#: One row: text and null cells only, so nothing nested, no number and no
#: other value is ever handed to the parser.
_ROW = rb"\[" + _WS + rb"(?:" + _CELL + _WS + rb"(?:," + _WS + _CELL + _WS + rb")*+)?\]"
_ROW_RE = re.compile(_ROW)
_ROWS_RE = re.compile(_ROW + rb"(?:" + _WS + rb"," + _WS + _ROW + rb"){0,%d}" % (REPLY_BATCH_ROWS - 1))
_WS_RE = re.compile(_WS)
_OPEN, _CLOSE, _COMMA = ord("["), ord("]"), ord(",")


class _NotTable(Exception):
    """The body is not a table (raised and caught inside this module)."""


def _skip(body: Any, pos: int) -> int:
    return _WS_RE.match(body, pos).end()


def _starts_array(body: Any) -> bool:
    """Whether a body's first byte after JSON white space is ``[``."""
    pos = _skip(body, 0)
    return pos < len(body) and body[pos] == _OPEN


def _parse(body: Any, start: int, stop: int) -> list:
    """The rows of ``body[start:stop]`` (one or more rows and the commas
    between them, as the row patterns found them), parsed by the standard
    library: lists of text or None. Strict UTF-8, strict JSON (no control
    character in a string, every escape valid), and no text that is not
    Unicode (a lone surrogate). Raises :class:`_NotTable`."""
    try:
        text = bytes(body[start:stop]).decode("utf-8")
        rows = json.loads("[" + text + "]")
    except ValueError:
        raise _NotTable() from None
    if "\\u" in text:
        for row in rows:
            for cell in row:
                if cell is not None and _SURROGATE.search(cell) is not None:
                    raise _NotTable()
    return rows


def _header(body: Any) -> tuple:
    """``(header, position after it)`` of a body that begins a table.
    Raises :class:`_NotTable`."""
    pos = _skip(body, 0)
    if pos >= len(body) or body[pos] != _OPEN:
        raise _NotTable()
    pos = _skip(body, pos + 1)
    found = _ROW_RE.match(body, pos, min(len(body), pos + MAX_ROW_BYTES))
    if found is None:
        raise _NotTable()
    (header,) = _parse(body, pos, found.end())
    if not header or not all(isinstance(h, str) for h in header):
        raise _NotTable()
    return tuple(header), found.end()


def _row_lists(body: Any, pos: int, width: int) -> Iterator[list]:
    """The rows after the header, as lists of lists, a batch at a time (at
    most :data:`~cendat.contracts.plan.REPLY_BATCH_ROWS` rows, cut from at
    most :data:`_BATCH_BYTES` of body, or one row of up to
    :data:`MAX_ROW_BYTES`), each row as long as the header; then the end of
    the outer array and nothing but white space after it. Nothing of a
    batch is built before its bytes are found to be rows within the bound.
    Raises :class:`_NotTable`."""
    n = len(body)
    pos = _skip(body, pos)
    while True:
        if pos >= n:
            raise _NotTable()
        if body[pos] == _CLOSE:
            if _skip(body, pos + 1) != n:
                raise _NotTable()
            return
        if body[pos] != _COMMA:
            raise _NotTable()
        pos = _skip(body, pos + 1)
        found = _ROWS_RE.match(body, pos, min(n, pos + _BATCH_BYTES))
        if found is None:
            found = _ROW_RE.match(body, pos, min(n, pos + MAX_ROW_BYTES))
            if found is None:
                raise _NotTable()
        rows = _parse(body, pos, found.end())
        for row in rows:
            if len(row) != width:
                raise _NotTable()
        yield rows
        pos = _skip(body, found.end())


def table_batches(body: Any) -> Iterator[tuple]:
    """The rows of a table's body, a batch at a time: tuples of rows, each
    a tuple of text or None. The reader of a
    :class:`~cendat.contracts.ReplyTable` backed by its body
    (:meth:`~cendat.contracts.ReplyTable.from_body`), for a body
    :func:`decode_reply` found to be a table; a body that is not one raises
    ``ValueError``."""
    try:
        header, pos = _header(body)
        for rows in _row_lists(body, pos, len(header)):
            yield tuple(map(tuple, rows))
    except _NotTable:
        raise ValueError("the body is not the table it was found to be") from None


def _join_body(table: ReplyTable) -> Any:
    """Only this decoder's checked bodies support addressing a row by byte.
    An injected table may have an entirely different reader and format."""
    return table._body if table._read is table_batches else None


def _row_spans(body: Any) -> Iterator[tuple]:
    """Byte ranges of the rows of a checked table, skipping its header.
    Match whole rows so brackets in strings and escaped quotes are data."""
    rows = _ROW_RE.finditer(body)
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
    stop = _ROW_RE.match(body, offset).end()
    return _parse(body, offset, stop)[0]


def _read_table(body: Any, echo: Any = None) -> Optional[ReplyTable]:
    """The table a body holds, checked whole a batch at a time and backed by
    the body (see :func:`body_kind`), or None when it is not a table.
    ``echo`` (when given) is called with the header and with each batch, as
    parsed, and returns whether it found a key; the first found is the
    answer: ``(table or None, found)``."""
    found = False
    try:
        header, pos = _header(body)
        if echo is not None:
            found = echo([list(header)])
        n = 0
        for rows in _row_lists(body, pos, len(header)):
            n += len(rows)
            if echo is not None and not found:
                found = echo(rows)
            step()
    except _NotTable:
        return None, found
    return ReplyTable.from_body(header=header, n_rows=n, body=body, read=table_batches), found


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
    verdict = classify(facts)
    common = {"bytes": len(body), "seconds": seconds}
    if verdict.outcome == "table":
        return Reply(outcome="table", status=status, table=table, **common)
    if verdict.outcome == "document":
        return Reply(outcome="document", status=status, document=parsed, **common)
    if verdict.outcome == "empty":
        return Reply(outcome="empty", status=204, **common)
    reason = _SIZE_REFUSED if facts.size_refused else _reason(verdict.kind, status)
    return Reply(outcome=verdict.outcome, status=status, failure=FailureInfo(kind=verdict.kind, reason=reason,
                                                                              retryable=verdict.retryable),
                 retry_after=verdict.retry_after if verdict.retryable else None, **common)


def reply_bytes(header: Any, rows: Any) -> int:
    """The bytes of a table reply's body: its JSON (a header row, then the
    rows), UTF-8. What the engine counts for rows it makes itself (a join of
    column chunks)."""
    return len(json.dumps([list(header)] + [list(r) for r in rows], separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
