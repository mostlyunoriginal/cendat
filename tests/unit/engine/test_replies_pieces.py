"""A large reply body is decoded in pieces (:mod:`cendat.engine.jsonpieces`)
and comes to exactly the reply one ``bytes.decode`` and one ``json.loads``
give: the same document, or the same refusal, on both sides of the size
where the pieces begin."""

import json
import math

import pytest

from cendat.engine import jsonpieces, replies
from cendat.engine.jsonpieces import PIECEWISE_BYTES, TEXT_SLICE, decode_utf8
from cendat.engine.replies import body_kind, decode_reply

#: Text that takes a body past the size where the pieces begin.
PAD = "x" * (PIECEWISE_BYTES + 1024)


def _reference(body: bytes) -> tuple:
    """``(kind, parsed)`` of a body that does not begin a JSON array, as one
    ``bytes.decode`` and one ``json.loads`` read it."""
    try:
        text = body.decode("utf-8")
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
        parsed = json.loads(text, parse_float=replies._finite, parse_constant=replies._constant)
    except (ValueError, RecursionError):
        return "other", None
    if not replies._holdable(parsed):
        return "other", parsed
    if isinstance(parsed, dict):
        return ("error_object" if "error" in parsed else "document"), parsed
    return "other", parsed


def _deep(depth: int) -> str:
    return "[" * depth + "]" * depth


#: The value of a document's ``case`` member, written as JSON text.
CASES = {
    "plain": '{"label": "Total", "n": 3, "f": 1.5, "t": true, "z": null}',
    "nan": "NaN",
    "infinity": "[1, Infinity]",
    "minus_infinity": '{"a": -Infinity}',
    "not_finite_float": "1e400",
    "duplicate_keys": '{"a": 1, "b": 2, "a": {"c": 3}}',
    "very_large_integer": "1" + "0" * 5000,
    "large_integer": "123456789012345678901234567890",
    "depth_at_the_check": _deep(198),
    "depth_past_the_check": _deep(199),
    "depth_past_the_interpreter": _deep(200_000),
    "lone_surrogate": '"\\ud800"',
    "surrogate_pair": '"\\ud83d\\ude00"',
    "non_ascii_keys": '{"\u00e9t\u00e9": 1, "\u4e2d\u6587": {"\u00c5": "\u00f8"}}',
    "escaped_non_ascii_key": '{"\\u00e9t\\u00e9": "x"}',
}


def _bodies(case: str, large: bool) -> dict:
    """Bodies around ``case``: whole, cut short, with trailing data, with
    an error member, and as the case alone."""
    pad = f'"pad": "{PAD}", ' if large else ""
    # A body that begins a JSON array is read as a table, never as a document.
    bare = {} if CASES[case].startswith("[") else {"bare": (CASES[case] + (" " * (len(PAD) + 10) if large else "")).encode()}
    whole = '{' + pad + '"case": ' + CASES[case] + '}'
    return {
        "whole": whole.encode(),
        "cut": whole[:-1].encode(),
        "trailing": (whole + " x").encode(),
        "trailing_space": (whole + " \n\t\r").encode(),
        "error": ('{' + pad + '"error": ' + CASES[case] + '}').encode(),
        **bare,
    }


@pytest.mark.parametrize("large", [False, True], ids=["small", "large"])
@pytest.mark.parametrize("case", sorted(CASES))
def test_a_body_comes_to_what_one_decode_and_one_json_loads_give(case, large):
    for name, body in _bodies(case, large).items():
        assert (len(body) > PIECEWISE_BYTES) == large or name == "bare"
        expected = _reference(body)
        got = body_kind(body)
        assert got[0] == expected[0], (name, got[0], expected[0])
        if expected[1] is not None:
            assert got[1] == expected[1] and json.dumps(got[1]) == json.dumps(expected[1]), name


def test_a_large_body_is_never_given_to_json_loads_and_a_small_one_is(monkeypatch):
    calls = []
    real_loads = json.loads

    def watched(text, **kw):
        calls.append(len(text))
        return real_loads(text, **kw)

    monkeypatch.setattr(replies.json, "loads", watched)
    large = ('{"pad": "' + PAD + '", "variables": {"A": {"label": "x"}}}').encode()
    assert body_kind(large)[0] == "document" and calls == []
    assert body_kind(b'{"variables": {}}')[0] == "document" and calls == [len('{"variables": {}}')]
    reply = decode_reply(status=200, body=large, expects="document")
    assert reply.outcome == "document" and reply.document["variables"]["A"]["label"] == "x" and len(calls) == 1


def test_a_large_body_that_is_not_utf8_is_other_as_before():
    body = ('{"pad": "' + PAD + '"}').encode()
    for bad in (body[:-10] + b"\xff" + body[-9:], body[:-2] + b"\xe2\x82"):
        assert body_kind(bad)[0] == _reference(bad)[0] == "other"
    assert decode_reply(status=200, body=body[:100] + b"\xc3\x28" + body[100:], expects="document").outcome != "document"


@pytest.mark.parametrize("slice_bytes", [1, 2, 3, 4, 5, 7])
def test_text_decoded_in_slices_is_what_one_decode_gives(monkeypatch, slice_bytes):
    monkeypatch.setattr(jsonpieces, "PIECEWISE_BYTES", 0)
    monkeypatch.setattr(jsonpieces, "TEXT_SLICE", slice_bytes)
    samples = [
        "plain ascii".encode(),
        "\u00e9t\u00e9 \u4e2d\u6587 \U0001f600 end".encode(),  # two-, three- and four-byte characters across every edge
        b"ab\xff cd",  # an invalid byte
        b"ab\xe2\x82",  # cut short at the end
        b"ab\xe2\x82 cd",  # a character missing its last byte
        b"\xed\xa0\x80",  # an encoded surrogate, which UTF-8 refuses
        b"\xc0\x80",  # an overlong form
        b"\xf4\x90\x80\x80",  # past the last code point
        b"",
    ]
    for body in samples:
        for given in (body, bytearray(body)):
            try:
                expected = bytes(given).decode("utf-8")
            except UnicodeDecodeError:
                with pytest.raises(UnicodeDecodeError):
                    decode_utf8(given)
                continue
            assert decode_utf8(given) == expected


def test_a_character_across_a_real_slice_edge_and_an_invalid_one_at_it():
    head = b"a" * (TEXT_SLICE - 1)
    tail = b"b" * (PIECEWISE_BYTES + 10)
    across = head + "\u20ac".encode() + tail  # three bytes, the first in the first slice
    assert decode_utf8(across) == across.decode("utf-8") and len(across) > PIECEWISE_BYTES
    invalid = head + b"\xe2\x82(" + tail
    with pytest.raises(UnicodeDecodeError):
        invalid.decode("utf-8")
    with pytest.raises(UnicodeDecodeError):
        decode_utf8(invalid)
    assert replies._text(invalid) is None and replies._text(across) == across.decode("utf-8")


def test_the_threshold_and_slice_are_sizes_in_bytes():
    assert PIECEWISE_BYTES == 512 * 1024 and TEXT_SLICE == 1024 * 1024
    assert math.isclose(len(PAD) / PIECEWISE_BYTES, 1.0, rel_tol=0.01)
