"""The one decoder from an HTTP response to a reply: the recorded live
replies decode to the outcome each recording implies, and every status,
header and body gives a reply, never an exception."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from cendat.contracts import Reply
from cendat.engine import Credential
from cendat.engine.replies import body_kind, decode_reply, header_value, is_invalid_key, is_key_refusal
from cendat.testing import TEST_KEY

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "recorded"
KEY = Credential(TEST_KEY)


def _recordings():
    return sorted(RECORDED.glob("*.json"))


def _body(recording) -> bytes:
    body = recording["body"]
    return body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")


def _expects(url: str) -> str:
    data = url.startswith("https://api.census.gov/data/") and not url.endswith((".json", ".html"))
    return "table" if data else "document"


def _implied(recording) -> str:
    """The outcome a recording implies, read from the recording itself."""
    status, body = recording["status"], recording["body"]
    headers = {k.lower(): v for k, v in (recording.get("headers") or {}).items()}
    if "x-datawebapi-keyerror" in headers or (isinstance(body, str) and "<title>Missing Key</title>" in body):
        return "key_refused"
    if status == 204:
        return "empty"
    if isinstance(body, list):
        return "table"
    if isinstance(body, dict):
        return "document"
    raise AssertionError(f"no outcome implied by {recording['url']}")


@pytest.mark.parametrize("path", _recordings(), ids=lambda p: p.stem)
def test_each_recorded_reply_decodes_to_the_outcome_it_implies(path):
    recording = json.loads(path.read_text(encoding="utf-8"))
    reply = decode_reply(status=recording["status"], headers=recording.get("headers") or {}, body=_body(recording),
                         expects=_expects(recording["url"]), credentials=(KEY,))
    assert reply.outcome == _implied(recording), recording["url"]
    if reply.outcome == "table":
        assert list(reply.table.header) == recording["body"][0] and len(reply.table.rows) == len(recording["body"]) - 1
    if reply.outcome == "document":
        assert reply.document is not None
    if reply.outcome == "key_refused":
        assert reply.failure.kind == "invalid_key"
    assert reply.bytes == len(_body(recording))


def test_there_are_recordings_of_every_kind():
    kinds = {_implied(json.loads(p.read_text(encoding="utf-8"))) for p in _recordings()}
    assert kinds == {"table", "document", "key_refused"}


@pytest.mark.parametrize(
    "status, headers, body, expects, outcome, kind",
    [
        (204, {}, b"", "table", "empty", None),
        (200, {}, b'[["NAME","state"]]', "table", "table", None),
        (200, {}, b'[["NAME","state"],["Delaware","10"]]', "table", "table", None),
        (200, {}, b'[["NAME","state"],["Delaware",10]]', "table", "retryable", "malformed_reply"),
        (200, {}, b'[["NAME"],["a","b"]]', "table", "retryable", "malformed_reply"),
        (200, {}, b'{"error":"bad"}', "table", "final", "error_object"),
        (200, {}, b'{"error":{"code":400}}', "document", "final", "error_object"),
        (200, {}, b'{"features":[]}', "document", "document", None),
        (200, {}, b'{"features":[]}', "table", "retryable", "malformed_reply"),
        (200, {}, b'[["a"]]', "document", "retryable", "malformed_reply"),
        (200, {}, b"<html><body>busy</body></html>", "table", "retryable", "malformed_reply"),
        (200, {}, b"\xff\xfe\x00not text", "table", "retryable", "malformed_reply"),
        (200, {}, b"not json", "table", "retryable", "malformed_reply"),
        (400, {}, b"error: unknown variable 'X'", "table", "final", "error_object"),
        (404, {}, b"error: unknown/unsupported dataset", "table", "final", "error_object"),
        (400, {}, b"<html>Bad Request</html>", "table", "final", "unexpected_status"),
        (503, {"Retry-After": "7"}, b"", "table", "retryable", "server_error"),
        (520, {}, b"", "table", "retryable", "server_error"),
        (302, {"Location": "https://api.census.gov/data/invalid_key.html", "x-datawebapi-keyerror": "1"}, b"", "table",
         "key_refused", "invalid_key"),
        (302, {"Location": "https://elsewhere.example/"}, b"", "table", "final", "redirect"),
        (200, {}, b"<html><head><title>Invalid Key</title></head></html>", "table", "key_refused", "invalid_key"),
        (418, {}, b"", "table", "final", "unexpected_status"),
    ],
)
def test_a_response_decodes_by_the_one_table_of_outcomes(status, headers, body, expects, outcome, kind):
    reply = decode_reply(status=status, headers=headers, body=body, expects=expects)
    assert isinstance(reply, Reply) and reply.outcome == outcome
    assert (reply.failure.kind if reply.failure else None) == kind
    if status == 503:
        assert reply.retry_after == 7.0


def test_an_over_long_batched_request_is_too_long_and_a_short_one_is_not():
    page = b"<html><body>Bad Request</body></html>"
    assert decode_reply(status=400, body=page, url_bytes=9094, batched=True).outcome == "too_long"
    assert decode_reply(status=400, body=page, url_bytes=9094, batched=False).outcome == "final"
    assert decode_reply(status=414, body=b"", url_bytes=100, batched=True).outcome == "too_long"
    assert decode_reply(status=520, body=b"", url_bytes=22576, batched=True).failure.kind == "server_error"


def test_errors_before_a_reply_are_classified():
    assert decode_reply(error="timeout").failure.kind == "connection_error"
    assert decode_reply(error="connection").outcome == "retryable"
    too_large = decode_reply(error="too_large", body=b"[" * 10)
    assert too_large.outcome == "final" and too_large.failure.kind == "reply_too_large" and too_large.bytes == 10


@pytest.mark.parametrize("body, headers", [
    (f'[["NAME"],["Echo {TEST_KEY}"]]'.encode(), {}),
    (f'[["NAME"],["Echo {TEST_KEY.upper()}"]]'.encode(), {}),
    ('[["NAME"],["Echo 0123456789abcdef%30123456789abcdef"]]'.encode(), {}),
    (b'[["NAME"],["fine"]]', {"X-Debug": f"key={TEST_KEY}"}),
    (f"error: unknown variable '{TEST_KEY}'".encode(), {}),
])
def test_a_reply_that_repeats_a_held_key_is_refused_before_anything_else(body, headers):
    reply = decode_reply(status=200 if body.startswith(b"[") else 400, headers=headers, body=body, credentials=(KEY,))
    assert reply.outcome == "final" and reply.failure.kind == "credential_echo"
    assert TEST_KEY not in reply.failure.reason
    assert decode_reply(status=200, body=b'[["NAME"],["fine"]]', credentials=(KEY,)).outcome == "table"


def test_helpers_read_headers_and_bodies():
    assert header_value({"Retry-After": "3"}, "retry-after") == "3" and header_value([("a", "b")], "c") is None
    assert body_kind(b"") == (None, None) and body_kind(b"  ")[0] is None and body_kind(b"[1]")[0] == "other"
    assert is_invalid_key(302, {"Location": "/data/missing_key.html"}, b"") and not is_invalid_key(302, {}, b"")


def test_no_input_makes_the_decoder_raise():
    rng = random.Random(7)
    pieces = [b"[", b"]", b"{", b"}", b'"error"', b":", b",", b"null", b"1e999", b"<", b"error", b"\xff", b'"x"', b" "]
    for _ in range(2000):
        body = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        status = rng.choice([200, 204, 302, 400, 404, 414, 429, 500, 503, 520, 999, 100])
        headers = rng.choice([{}, {"Retry-After": "abc"}, {"Retry-After": "-1"}, {"Location": "x"}, [("bad",)]])
        reply = decode_reply(status=status, headers=headers, body=body, expects=rng.choice(["table", "document"]),
                             url_bytes=rng.randint(0, 5000), batched=rng.random() < 0.5)
        assert isinstance(reply, Reply)


# The refused key, the URL too long and the wait asked for, as measured ---------------


def test_the_key_error_header_is_the_refused_key_only_with_the_value_one():
    table = b'[["NAME","state"],["Alabama","01"]]'
    for value, outcome in (("1", "key_refused"), (" 1 ", "key_refused"), ("0", "table"), ("", "table"), ("yes", "table"),
                           ("10", "table")):
        reply = decode_reply(status=200, headers={"X-DataWebAPI-KeyError": value}, body=table, expects="table")
        assert reply.outcome == outcome, value


@pytest.mark.parametrize("location, refused", [
    ("https://api.census.gov/data/invalid_key.html", True),
    ("https://api.census.gov/data/missing_key.html", True),
    ("/data/invalid_key.html", True),
    ("https://api.census.gov/data/INVALID_KEY.html?x=1", True),
    ("https://example.org/page?why=invalid_key", False),
    ("https://example.org/page#missing_key.html", False),
    ("https://example.org/invalid_key.html.evil/next", False),
    ("https://example.org/data/not_invalid_key.html", False),
    ("https://example.org/invalid_key", False),
    ("https://[invalid_key.html", False),
])
def test_the_redirect_to_the_key_page_is_recognised_by_the_path_of_its_location(location, refused):
    reply = decode_reply(status=302, headers={"Location": location}, body=b"", expects="table")
    assert (reply.outcome == "key_refused") is refused, reply
    assert is_key_refusal(302, {"Location": location}) is refused and not is_key_refusal(200, {"Location": location})
    if not refused:
        assert reply.failure.kind == "redirect"


@pytest.mark.parametrize("status, body, too_long", [
    (400, b"<html><body>Bad Request</body></html>", True),
    (520, b"<html>origin error</html>", True),
    (520, b"", True),
    (414, b"", True),
    (400, b'{"error": "unknown variable"}', False),
    (400, b"error: unknown variable 'X'", False),
    (400, b"", False),
    (400, b"something else", False),
])
def test_too_long_is_what_the_classification_table_says(status, body, too_long):
    reply = decode_reply(status=status, body=body, expects="table", url_bytes=7830, batched=True)
    assert (reply.outcome == "too_long") is too_long, reply


@pytest.mark.parametrize("text, wait", [
    ("7", 7.0), (" 7 ", 7.0), ("1.5", 1.5), ("0", 0.0), ("120", 120.0), ("121", 120.0), ("9" * 310, 120.0),
    ("1e2", None), ("1_1", None), ("-1", None), ("+5", None), ("nan", None), ("inf", None), ("1.", None), (".5", None),
    ("0x10", None), ("５", None), ("", None), ("soon", None),
])
def test_retry_after_in_seconds_is_digits_with_an_optional_decimal_part(text, wait):
    reply = decode_reply(status=503, headers={"Retry-After": text}, body=b"", expects="table")
    assert reply.retry_after == wait, text


def test_retry_after_as_a_date_is_read_against_the_date_header_or_the_time_given():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    base = datetime(2031, 5, 6, 7, 8, 9, tzinfo=timezone.utc)
    when = format_datetime(base + timedelta(seconds=45), usegmt=True)
    dated = {"Retry-After": when, "Date": format_datetime(base, usegmt=True)}
    assert decode_reply(status=503, headers=dated, body=b"").retry_after == 45.0
    assert decode_reply(status=503, headers={"Retry-After": when}, body=b"", now=base).retry_after == 45.0
    naive = base.replace(tzinfo=None)  # a time without a zone is read as UTC
    assert decode_reply(status=503, headers={"Retry-After": when}, body=b"", now=naive).retry_after == 45.0
    later = base + timedelta(seconds=100)
    assert decode_reply(status=503, headers={"Retry-After": when}, body=b"", now=later).retry_after == 0.0
    far = format_datetime(base + timedelta(days=3), usegmt=True)
    assert decode_reply(status=429, headers={"Retry-After": far}, body=b"", now=base).retry_after == 120.0


def test_retry_after_as_a_date_without_a_time_given_is_read_against_the_system_time():
    """Dates no system time of this package's life can pass, or reach."""
    far = "Fri, 31 Dec 9999 23:59:59 GMT"
    past = "Mon, 01 Jan 1990 00:00:00 GMT"
    assert decode_reply(status=503, headers={"Retry-After": far}, body=b"").retry_after == 120.0
    assert decode_reply(status=503, headers={"Retry-After": past}, body=b"").retry_after == 0.0
