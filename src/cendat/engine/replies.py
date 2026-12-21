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
  or null; the API's error object when it is a mapping with an ``error``
  member (the data API's, and TIGERweb's, which comes with HTTP 200); a
  document when it is any other mapping; anything else is ``other``;
* anything else, text that is not UTF-8 included: ``other``.

**The invalid-key answer** (:func:`is_invalid_key`): a redirect whose
``Location`` names the API's missing-key or invalid-key page, a response
with the API's key-error header (``x-datawebapi-keyerror``), or that page
itself (an HTML page titled "Missing Key" or "Invalid Key").

Failure reasons are newly written here; nothing of the body or the URL is
repeated in them. This module is internal to engines.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Iterable, Optional

from cendat.contracts import FailureInfo, Reply, ReplyTable
from cendat.contracts.transport import SendFacts, classify

from .credential import reply_echoes

__all__ = ["KEY_ERROR_HEADER", "body_kind", "decode_reply", "header_value", "is_invalid_key", "reply_bytes"]

#: The header the API sets on its answer to a missing or invalid key.
KEY_ERROR_HEADER = "x-datawebapi-keyerror"
_KEY_PAGES = ("missing_key", "invalid_key")
_KEY_TITLE = re.compile(r"<title>\s*(missing|invalid)\s+key\s*</title>", re.IGNORECASE)
#: How much of an HTML page is read to recognize the invalid-key page.
_TITLE_WINDOW = 4096


def _headers(headers: Any) -> tuple:
    if headers is None:
        return ()
    items = headers.items() if hasattr(headers, "items") else headers
    out = []
    for item in items:
        try:
            name, value = item
        except (TypeError, ValueError):
            continue
        out.append((str(name), str(value)))
    return tuple(out)


def header_value(headers: Any, name: str) -> Optional[str]:
    """The value of the header ``name`` (any letter case), or None."""
    wanted = name.lower()
    for key, value in _headers(headers):
        if key.lower() == wanted:
            return value
    return None


def _text(body: bytes) -> Optional[str]:
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _is_table(value: Any) -> bool:
    if not isinstance(value, list) or not value:
        return False
    header = value[0]
    if not isinstance(header, list) or not header or not all(isinstance(h, str) for h in header):
        return False
    width = len(header)
    for row in value[1:]:
        if not isinstance(row, list) or len(row) != width:
            return False
        if not all(c is None or isinstance(c, str) for c in row):
            return False
    return True


def body_kind(body: bytes) -> tuple:
    """``(kind, parsed)``: what a body is found to be (see the module
    docstring) and its parsed JSON (None unless it parsed). ``kind`` is
    None for no body, else one of
    :data:`~cendat.contracts.transport.BODY_KINDS`."""
    if not body:
        return None, None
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
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return "other", None
    if isinstance(parsed, list):
        return ("table" if _is_table(parsed) else "other"), parsed
    if isinstance(parsed, dict):
        return ("error_object" if "error" in parsed else "document"), parsed
    return "other", parsed


def is_invalid_key(status: Optional[int], headers: Any, body: bytes) -> bool:
    """Whether a response is the API's answer to a missing or invalid key
    (see the module docstring)."""
    if header_value(headers, KEY_ERROR_HEADER) is not None:
        return True
    if status is not None and 300 <= status < 400:
        location = (header_value(headers, "location") or "").lower()
        if any(page in location for page in _KEY_PAGES):
            return True
    text = _text(body[:_TITLE_WINDOW]) if body else None
    return bool(text) and text.lstrip().startswith("<") and _KEY_TITLE.search(text) is not None


def _retry_after(headers: Any) -> Optional[float]:
    value = header_value(headers, "retry-after")
    if value is None:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


_REASONS = {
    "connection_error": "No complete reply arrived: the connection failed or timed out.",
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


def _reason(kind: str, status: Optional[int]) -> str:
    text = _REASONS.get(kind, "The send failed.")
    return text if status is None else f"HTTP {status}: {text}"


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
) -> Reply:
    """The :class:`~cendat.contracts.Reply` one send comes to.

    ``status``, ``headers`` (a mapping or ``(name, value)`` pairs) and
    ``body`` (bytes, as read) describe the response; ``error`` is set
    instead when no complete reply arrived (``connection``, ``timeout``,
    ``deadline``, ``too_large``, as
    :class:`~cendat.contracts.transport.SendFacts` names them).
    ``expects`` is ``"table"`` or ``"document"``; ``credentials`` every
    credential to look for; ``url_bytes`` and ``batched`` describe the
    request, for recognizing a URL that was too long. Never raises for any
    status, headers or body."""
    if not isinstance(body, (bytes, bytearray)):
        raise TypeError("body is bytes")
    body = bytes(body)
    seconds = float(seconds) if isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds >= 0 else 0.0
    keys = tuple(credentials or ())
    if error is not None:
        verdict = classify(SendFacts(error=error, expects=expects, url_bytes=url_bytes, batched=batched))
        return Reply(outcome=verdict.outcome, failure=verdict.failure(_reason(verdict.kind, None)), bytes=len(body),
                     seconds=seconds, retry_after=verdict.retry_after)
    kind, parsed = body_kind(body)
    if status == 204:
        kind = None
    echoed = bool(keys) and reply_echoes(keys, body=body, parsed=parsed, headers=_headers(headers))
    facts = SendFacts(
        status=status,
        body=kind,
        expects=expects,
        invalid_key=is_invalid_key(status, headers, body),
        echoed_key=echoed,
        url_bytes=url_bytes,
        batched=batched,
        retry_after=_retry_after(headers),
    )
    verdict = classify(facts)
    common = {"bytes": len(body), "seconds": seconds}
    if verdict.outcome == "table":
        return Reply(outcome="table", status=status, table=ReplyTable(header=tuple(parsed[0]), rows=tuple(tuple(r) for r in parsed[1:])),
                     **common)
    if verdict.outcome == "document":
        return Reply(outcome="document", status=status, document=parsed, **common)
    if verdict.outcome == "empty":
        return Reply(outcome="empty", status=204, **common)
    return Reply(outcome=verdict.outcome, status=status, failure=FailureInfo(kind=verdict.kind, reason=_reason(verdict.kind, status),
                                                                              retryable=verdict.retryable),
                 retry_after=verdict.retry_after if verdict.retryable else None, **common)


def reply_bytes(header: Any, rows: Any) -> int:
    """The bytes of a table reply's body: its JSON (a header row, then the
    rows), UTF-8. What the engine counts for rows it makes itself (a join of
    column chunks, a reply less its carved-out rows)."""
    return len(json.dumps([list(header)] + [list(r) for r in rows], separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
