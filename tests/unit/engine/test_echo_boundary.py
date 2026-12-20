"""The check of a reply for a key: one function, a stated boundary, every key
the engine holds, every kind of reply.

The boundary: the key in any letter case, in the raw body (UTF-8, or UTF-16
with a byte-order mark; NUL bytes ignored), in every text of the parsed
reply (mapping keys included) and in the headers, plainly or under up to
three layers of any mix of percent-encoding, HTML character references and
JSON string escapes. Anything else is not detected, and the tests below say
so for a few forms."""

import base64
import dataclasses
import html
import json
import urllib.parse

import pytest

from cendat.contracts import RunState
from cendat.engine import Credential
from cendat.engine.credential import ECHO_ROUNDS, Redactor, reply_echoes
from cendat.testing import (
    TEST_KEY,
    Features,
    Gate,
    ReferenceEngine,
    Rows,
    Scenario,
    Stall,
    county_case,
    tract_case,
)

OTHER_KEY = "fedcba9876543210fedcba9876543210"
HEADER = ("B01001_001E", "B01001_002E", "NAME", "GEO_ID", "state", "county")


@pytest.fixture
def make(key):
    engines = []

    def build(*cases, **kw):
        e = ReferenceEngine(Scenario(*cases), kw.pop("credential", key), **kw)
        engines.append(e)
        return e

    yield build
    for e in engines:
        e.close()


def percent(text):
    return "".join(f"%{ord(ch):02X}" for ch in text)


def html_decimal(text):
    return "".join(f"&#{ord(ch)};" for ch in text)


def html_hex(text):
    return "".join(f"&#x{ord(ch):x};" for ch in text)


def json_escape(text):
    return "".join(f"\\u{ord(ch):04x}" for ch in text)


def nested(encode, layers, key=TEST_KEY):
    text = key
    for _ in range(layers):
        text = encode(text)
    return text


ENCODINGS = {
    "percent": percent,
    "percent-quote": lambda t: urllib.parse.quote(t, safe=""),
    "percent-lower": lambda t: "".join(f"%{ord(ch):02x}" for ch in t),
    "html-decimal": html_decimal,
    "html-hex": html_hex,
    "html-escape": lambda t: html.escape(t),
    "json": json_escape,
    "json-string": lambda t: json.dumps(t)[1:-1],
}


def found(text):
    return reply_echoes([Credential(TEST_KEY)], parsed=["x", f"before {text} after"])


# --------------------------------------------------------------------------
# Inside the boundary
# --------------------------------------------------------------------------


@pytest.mark.parametrize("layers", [1, 2, 3])
@pytest.mark.parametrize("encoding", ["percent", "percent-lower", "html-decimal", "html-hex", "json"])
def test_each_listed_form_is_found_at_one_two_and_three_layers(encoding, layers):
    text = nested(ENCODINGS[encoding], layers)
    assert found(text)
    assert found(nested(ENCODINGS[encoding], layers, TEST_KEY.upper())) and found(nested(ENCODINGS[encoding], layers, TEST_KEY.swapcase()))
    assert reply_echoes([Credential(TEST_KEY)], body=f'[["{text}"]]'.encode("utf-8"))


@pytest.mark.parametrize(
    "steps",
    [("percent", "html-decimal"), ("html-hex", "percent"), ("json", "percent", "html-decimal"),
     ("percent", "json", "html-hex"), ("percent-quote", "percent-quote", "json")],
)
def test_mixed_layers_up_to_three_are_found(steps):
    text = TEST_KEY
    for step in steps:
        text = ENCODINGS[step](text)
    assert found(text)


def test_the_key_is_found_in_any_case_and_partly_encoded():
    assert found(TEST_KEY.upper()) and found(TEST_KEY.swapcase())
    half = TEST_KEY[:10] + percent(TEST_KEY[10:20]) + html_decimal(TEST_KEY[20:])
    assert found(half)
    assert found(f"https://api.census.gov/data/2023/acs/acs5?get=NAME&key={TEST_KEY}")


def test_the_raw_body_is_read_as_utf8_and_as_utf16_with_a_byte_order_mark():
    key = [Credential(TEST_KEY)]
    text = f'[["NAME"],["{TEST_KEY}"]]'
    assert reply_echoes(key, body=text.encode("utf-8"))
    assert reply_echoes(key, body=b"\xef\xbb\xbf" + text.encode("utf-8"))
    assert reply_echoes(key, body=text.encode("utf-16"))  # with its byte-order mark
    assert reply_echoes(key, body=b"\xff\xfe" + text.encode("utf-16-le"))
    assert reply_echoes(key, body=b"\xfe\xff" + text.encode("utf-16-be"))
    # Without a mark, the NUL bytes of UTF-16 text in the ASCII range are
    # ignored, so the key is found too.
    assert reply_echoes(key, body=text.encode("utf-16-le"))
    assert reply_echoes(key, body=text.encode("utf-16-be"))
    assert reply_echoes(key, body=percent(TEST_KEY).encode("utf-16"))
    assert reply_echoes(key, body=bytearray(text.encode("utf-8"))) and reply_echoes(key, body=text)
    assert not reply_echoes(key, body=b'[["NAME"],["Kent County"]]')
    assert not reply_echoes(key, body=b"\xff\xfe\x00\xd8garbage")  # undecodable bytes never raise


def test_every_text_of_the_parsed_reply_is_read_mapping_keys_included():
    key = [Credential(TEST_KEY)]
    assert reply_echoes(key, parsed={"features": [{"properties": {TEST_KEY: 1}}]})
    assert reply_echoes(key, parsed={"a": ({"b": [None, 1, 2.5, True, nested(percent, 2)]},)})
    assert reply_echoes(key, parsed=[[["deep", [[[[TEST_KEY.upper()]]]]]]])
    assert not reply_echoes(key, parsed={"a": [1, None, "Kent County"], "b": {"c": "001"}})


def test_header_names_and_values_are_read():
    key = [Credential(TEST_KEY)]
    assert reply_echoes(key, headers={"Location": f"https://x/?key={nested(percent, 2)}"})
    assert reply_echoes(key, headers=[("X-Echo", TEST_KEY.encode("ascii"))])
    assert reply_echoes(key, headers={TEST_KEY: "1"})
    assert not reply_echoes(key, headers={"Content-Type": "application/json"})


def test_every_credential_given_is_looked_for_and_none_given_finds_nothing():
    keys = [Credential(TEST_KEY), Credential(OTHER_KEY)]
    assert reply_echoes(keys, parsed=[OTHER_KEY]) and reply_echoes(keys, parsed=[TEST_KEY])
    assert not reply_echoes([], parsed=[TEST_KEY]) and not reply_echoes([None], parsed=[TEST_KEY])
    assert not reply_echoes([Credential(OTHER_KEY)], parsed=[TEST_KEY])
    with pytest.raises(TypeError):
        reply_echoes([TEST_KEY], parsed=[TEST_KEY])


def test_a_redactor_checks_every_credential_it_holds():
    r = Redactor()
    release = r.hold(Credential(TEST_KEY))
    r.hold(Credential(OTHER_KEY))
    assert len(r.credentials()) == 2 and r.echoed(parsed=[OTHER_KEY]) and r.echoed(body=TEST_KEY.encode())
    release()
    assert not r.echoed(parsed=[TEST_KEY]) and r.echoed(parsed=[OTHER_KEY])


# --------------------------------------------------------------------------
# Outside the boundary: not detected, and documented as such
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        base64.b64encode(TEST_KEY.encode()).decode(),
        nested(percent, ECHO_ROUNDS + 1),
        TEST_KEY[::-1],
        " ".join(TEST_KEY),
    ],
    ids=["base64", "four-layers", "reversed", "interleaved"],
)
def test_a_form_outside_the_list_is_not_detected(text):
    assert not found(text)
    assert "not detected" in reply_echoes.__doc__ and "base64" in reply_echoes.__doc__


def test_a_key_split_across_two_texts_is_not_detected():
    assert not reply_echoes([Credential(TEST_KEY)], parsed=[TEST_KEY[:16], TEST_KEY[16:]])


# --------------------------------------------------------------------------
# The engine: every kind of reply, every key it holds
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "echo",
    [nested(percent, 2), html_decimal(TEST_KEY), nested(html_hex, 3), nested(percent, 3), json_escape(json_escape(TEST_KEY))],
    ids=["percent-twice", "html-references", "html-hex-three-times", "percent-three-times", "json-twice"],
)
def test_a_data_reply_that_repeats_the_key_under_layers_is_refused(make, echo):
    case = county_case({"10": ["001", "003"]})
    case.on("data", Rows(HEADER, (("1", echo, "C1", "0500000US10001", "10", "001"), ("2", "3", "C3", "0500000US10003", "10", "003"))))
    result = make(case).start(case.query).result(timeout=30)
    assert [f["kind"] for f in result.failures] == ["credential_echo"] and not result.complete
    assert result[0].n_rows == 0
    assert echo not in json.dumps(list(result.to_records(allow_incomplete=True)))


def test_a_lookup_reply_that_repeats_the_key_under_layers_is_refused(make):
    case = tract_case("44", {"001": 2})
    case.on("lookup", Rows(("NAME", "state", "county"), ((html_decimal(TEST_KEY), "44", "001"),)))
    result = make(case).start(case.query).result(timeout=30)
    (lookup,) = [w for w in result.coverage.work if w.work.kind == "lookup"]
    assert lookup.state == "failed" and lookup.failure.kind == "credential_echo"


def test_a_confirmation_reply_that_repeats_the_key_is_refused(make):
    case = county_case({"10": ["001", "003"]}, codes={"10": ["001", "003"]})
    case.on("data", Rows(HEADER, (("1", "2", "C1", "0500000US10001", "10", "001"),)))
    case.on("confirm", Rows(HEADER, (("1", nested(percent, 2), "C3", "0500000US10003", "10", "003"),)))
    result = make(case).start(case.query).result(timeout=30)
    (confirm,) = [w for w in result.coverage.work if w.work.kind == "confirm"]
    assert confirm.state == "failed" and confirm.failure.kind == "credential_echo"


def test_a_boundary_reply_that_repeats_the_key_under_layers_is_refused(make):
    case = county_case({"10": ["001"]}, geometry=True)
    good = case.features[0]["0500000US10001"]
    case.on("geometry", Features(((good.geoid, good.geojson), (nested(percent, 2), good.geojson))))
    result = make(case).start(case.query).result(timeout=30)
    (geo,) = [w for w in result.coverage.work if w.work.kind.startswith("geometry")]
    assert geo.state == "failed" and geo.failure.kind == "credential_echo"
    assert result[0].geometry.n_features == 0


def test_metadata_that_repeats_the_key_is_refused_and_nothing_of_it_is_kept(make):
    case = county_case({"10": ["001"]})
    columns = list(case.columns[0])
    columns[0] = dataclasses.replace(columns[0], label="Total " + html_decimal(TEST_KEY))
    case.columns = (tuple(columns),)
    run = make(case).start(case.query)
    assert run.wait(30) and run.state == RunState.FAILED
    with pytest.raises(Exception) as info:
        run.result(timeout=5)
    assert "metadata.unavailable" in [i.code for i in info.value.issues]
    assert TEST_KEY not in str(info.value)


def test_a_reply_that_repeats_a_key_set_while_the_run_was_stalled_is_refused(make):
    """The first run's reply repeats the key the engine was given while the
    run waited: every key the engine holds is checked, not only the run's."""
    gate = Gate()
    case = county_case({"10": ["001", "003"]})
    case.on("data", Stall(gate, Rows(HEADER, (("1", OTHER_KEY, "C1", "0500000US10001", "10", "001"),
                                              ("2", "3", "C3", "0500000US10003", "10", "003")))))
    e = make(case)
    run = e.start(case.query)
    assert gate.wait_entered(10)
    e.set_credential(Credential(OTHER_KEY))
    gate.release()
    result = run.result(timeout=30)
    assert [f["kind"] for f in result.failures] == ["credential_echo"]
    assert OTHER_KEY not in json.dumps(list(result.to_records(allow_incomplete=True)))


def test_a_reply_that_repeats_the_key_of_another_live_run_is_refused(make):
    """A second run, with a new key, gets a reply that repeats the first
    run's key while the first run is still alive."""
    gate = Gate()
    held = county_case({"10": ["001"]}, name="held")
    held.on("data", Stall(gate))
    echoing = county_case({"44": ["001"]}, name="echoing")
    echoing.on("data", Rows(HEADER, (("1", TEST_KEY, "C1", "0500000US44001", "44", "001"),)))
    e = ReferenceEngine(Scenario(held, echoing), Credential(TEST_KEY))
    try:
        first = e.start(held.query)
        assert gate.wait_entered(10)
        e.set_credential(Credential(OTHER_KEY))
        second = e.start(echoing.query).result(timeout=30)
        assert [f["kind"] for f in second.failures] == ["credential_echo"]
        gate.release()
        assert first.result(timeout=30).complete
    finally:
        gate.release()
        e.close()


def test_the_keys_checked_stay_bounded(make):
    """Once the runs that used a key have ended and the key is replaced, it
    is no longer held, and no longer looked for."""
    case = county_case({"10": ["001"]})
    later = county_case({"44": ["001"]}, name="later")
    later.on("data", Rows(HEADER, (("1", TEST_KEY, "C1", "0500000US44001", "44", "001"),)))
    e = ReferenceEngine(Scenario(case, later), Credential(TEST_KEY))
    try:
        run = e.start(case.query)
        run.result(timeout=30)
        assert run._core.dispatcher.join(5)
        e.set_credential(Credential(OTHER_KEY))
        assert e.redactor.count == 1
        result = e.start(later.query).result(timeout=30)
        assert result.complete
    finally:
        e.close()


# --------------------------------------------------------------------------
# Bounded memory: windows, and a key across their edges
# --------------------------------------------------------------------------


def _edges(length):
    """Where the windows of a scan of ``length`` characters begin and end."""
    from cendat.engine import credential as K

    overlap = K._overlap(len(TEST_KEY))
    return list(K._windows(length, K._window(overlap), overlap)), K._window(overlap)


@pytest.fixture
def small_windows(monkeypatch):
    """Windows as small as the overlap allows (four times it), so that a
    reply of a few hundred kilobytes already spans several."""
    from cendat.engine import credential as K

    monkeypatch.setattr(K, "ECHO_WINDOW", 0)


@pytest.mark.parametrize("layers", [0, 1, 2, 3])
@pytest.mark.parametrize("encoding", ["percent", "html-decimal", "html-hex", "json"])
def test_a_key_across_a_window_edge_is_found_plainly_and_under_each_layer(small_windows, encoding, layers):
    form = nested(ENCODINGS[encoding], layers)
    filler = "x" * 2_000
    _, window = _edges(1)
    windows, _ = _edges(3 * window)
    edge = windows[0][1]  # the end of the first window
    assert len(windows) > 1
    text = (filler * (edge // len(filler) + 1))[: edge - len(form) // 2] + form
    text += "y" * (3 * window - len(text))
    assert len(form) // 2 > 0 and text.index(form) < edge < text.index(form) + len(form)
    key = [Credential(TEST_KEY)]
    assert reply_echoes(key, body=text.encode("utf-8"))
    assert reply_echoes(key, body=text.encode("utf-16"))
    assert reply_echoes(key, body=text)
    assert reply_echoes(key, parsed=["short", text, "short"])
    assert not reply_echoes(key, body=text.replace(form, "-" * len(form)).encode("utf-8"))


def test_many_short_texts_are_read_a_window_at_a_time_and_a_key_in_the_last_is_found(small_windows):
    texts = [f"cell {k:07d}" for k in range(60_000)] + [nested(percent, 2)]
    assert reply_echoes([Credential(TEST_KEY)], parsed=[texts])
    assert not reply_echoes([Credential(TEST_KEY)], parsed=[texts[:-1]])


def _peak(kwargs) -> int:
    import tracemalloc

    tracemalloc.start()
    try:
        assert not reply_echoes([Credential(TEST_KEY)], **kwargs)
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _reply(shape, unit, size):
    text = unit * (size // len(unit))
    if shape == "body":
        return {"body": text.encode("ascii")}
    if shape == "one-long-text":
        return {"parsed": [text]}
    return {"parsed": [text[i:i + 200] for i in range(0, len(text), 200)]}


@pytest.mark.parametrize("shape", ["body", "one-long-text", "many-short-texts"])
@pytest.mark.parametrize(
    "unit, bound",
    [("plain words without any escape in them ", 4), ("a%41b&amp;c\\u0041d " * 4, 24)],
    ids=["plain", "dense-with-escapes"],
)
def test_the_check_builds_at_most_a_small_multiple_of_one_window(small_windows, shape, unit, bound):
    """No key, so the whole reply is read. The largest amount allocated at
    once is a small multiple of one window (larger for text dense with
    escapes, where each undo step builds a list of pieces of the window),
    and it does not grow when the reply grows threefold."""
    from cendat.engine import credential as K

    window = K._window(K._overlap(len(TEST_KEY)))
    small = _peak(_reply(shape, unit, 512 * 1024))
    large = _peak(_reply(shape, unit, 3 * 512 * 1024))  # 12 windows
    assert large < bound * window, f"peak {large:,} bytes for a window of {window:,}"
    assert large < small * 1.2 + window // 4, f"the peak grew with the reply: {small:,} then {large:,}"
