"""The whole-body decoder of a reply, kept as the reference for the engine's
own (:func:`cendat.engine.replies.decode_reply`), which reads a table a row
at a time. Test kit only; the engine never uses it.

:func:`whole_body_kind` is what a body is found to be when it is parsed
whole by the standard library's JSON parser and then judged: a table when
it is a list whose first item is a non-empty list of text and whose every
other item is a list as long, of text or null; the API's error object; a
document; anything else, or anything that does not parse, ``other``
(see :mod:`cendat.engine.replies` for the whole rule). :func:`decode_whole`
is the :class:`~cendat.contracts.Reply` a send comes to by that judge, its
table a :class:`~cendat.contracts.ReplyTable` of rows, every other rule
(the refused key first, the search for a held key, the outcome by status)
the engine's own.

A test gives both decoders the same bodies and requires the same outcome
and, for a table, the same header and rows. The one difference by design:
the engine refuses a table with a row longer than
:data:`cendat.engine.replies.MAX_ROW_BYTES` in the body, which this decoder
accepts.
"""

from __future__ import annotations

import json
import math
from typing import Any, Iterable, Optional

from cendat.contracts import FailureInfo, Reply, ReplyTable
from cendat.contracts.transport import SendFacts, classify
from cendat.engine import replies as R
from cendat.engine.credential import reply_echoes

__all__ = ["decode_whole", "whole_body_kind"]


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


def _holdable(value: Any) -> bool:
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > R.MAX_REPLY_DEPTH:
            return False
        if isinstance(item, str):
            if R._SURROGATE.search(item) is not None:
                return False
        elif isinstance(item, list):
            stack.extend((v, depth + 1) for v in item)
        elif isinstance(item, dict):
            for k, v in item.items():
                if R._SURROGATE.search(k) is not None:
                    return False
                stack.append((v, depth + 1))
    return True


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError("a JSON number in a reply is finite")
    return number


def _constant(name: str) -> Any:
    raise ValueError("NaN and Infinity are not JSON")


def whole_body_kind(body: bytes) -> tuple:
    """``(kind, parsed)``: what a body is found to be, parsed whole, and its
    parsed JSON (None unless it parsed). Never raises for any bytes."""
    if not body:
        return None, None
    try:
        text = bytes(body).decode("utf-8")
    except UnicodeDecodeError:
        return "other", None
    head = text.lstrip()
    if not head:
        return None, None
    if head.startswith("<"):
        return "html", None
    if head[:5].lower() == "error":
        return "error_text", None
    try:
        parsed = json.loads(text, parse_float=_finite, parse_constant=_constant)
    except (ValueError, RecursionError):
        return "other", None
    if not _holdable(parsed):
        return "other", parsed
    if isinstance(parsed, list):
        return ("table" if _is_table(parsed) else "other"), parsed
    if isinstance(parsed, dict):
        return ("error_object" if "error" in parsed else "document"), parsed
    return "other", parsed


def decode_whole(*, status: int, headers: Any = (), body: bytes = b"", expects: str = "table", credentials: Iterable = (),
                 url_bytes: int = 0, batched: bool = False, now: Optional[Any] = None) -> Reply:
    """The :class:`~cendat.contracts.Reply` a response comes to when its
    body is parsed whole (arguments as for
    :func:`~cendat.engine.replies.decode_reply`, a complete response only)."""
    pairs = R._headers(headers)
    keys = tuple(credentials or ())
    kind, parsed = whole_body_kind(body)
    if status == 204:
        kind = None
    refused = R.is_key_refusal(status, pairs)
    echoed = not refused and bool(keys) and reply_echoes(keys, body=body, parsed=parsed, headers=pairs)
    verdict = classify(SendFacts(status=status, body=kind, expects=expects,
                                 invalid_key=refused or R.is_invalid_key(status, pairs, body), echoed_key=echoed,
                                 url_bytes=url_bytes, batched=batched, retry_after=R.retry_after(pairs, now)))
    common = {"bytes": len(body), "seconds": 0.0}
    if verdict.outcome == "table":
        table = ReplyTable(header=tuple(parsed[0]), rows=tuple(tuple(r) for r in parsed[1:]))
        return Reply(outcome="table", status=status, table=table, **common)
    if verdict.outcome == "document":
        return Reply(outcome="document", status=status, document=parsed, **common)
    if verdict.outcome == "empty":
        return Reply(outcome="empty", status=204, **common)
    return Reply(outcome=verdict.outcome, status=status,
                 failure=FailureInfo(kind=verdict.kind, reason=R._reason(verdict.kind, status), retryable=verdict.retryable),
                 retry_after=verdict.retry_after if verdict.retryable else None, **common)
