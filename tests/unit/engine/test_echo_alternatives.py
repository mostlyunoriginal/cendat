"""The echo check considers every decoding, never one destructive sequence,
and nothing built from a key outlives the key.

Recognition looks at a text as it is and at every text reached by undoing
one encoding at a time (percent-encoding, HTML character references, JSON
escapes), at most three times, without replacing a candidate by its decoded
form; in each it looks for the key with every character written plainly or
as one escape, in any mix. A neighbour that forms an escape with the first
characters of a plain key (``100%`` before a key that begins with two hex
digits) therefore no longer hides it.

Generated inputs are seeded and bounded: ``CENDAT_ECHO_SEED`` sets the seed
and ``CENDAT_ECHO_CASES`` how many representations are built."""

import gc
import html
import json
import os
import random
import re
import string
import weakref
from pathlib import Path

import pytest

from cendat.engine import Credential
from cendat.engine import credential as K
from cendat.engine.credential import Redactor, reply_echoes

SEED = int(os.environ.get("CENDAT_ECHO_SEED", "20261220"))
CASES = int(os.environ.get("CENDAT_ECHO_CASES", "250"))
RECORDED = Path(__file__).parents[1] / "fixtures" / "recorded"
#: A made-up key that begins with hexadecimal digits.
HEX_KEY = "abcd1234ef567890abcd1234ef567890abcd1234"


# --------------------------------------------------------------------------
# Encoders: one character, and a whole layer
# --------------------------------------------------------------------------


def _hex(rng, value, width):
    text = f"{value:0{width}x}"
    return text.upper() if rng.random() < 0.5 else text


def char_form(rng, ch, form):
    o = ord(ch)
    if form == "plain":
        return ch
    if form == "percent":
        return "%" + _hex(rng, o, 2)
    if form == "html-decimal":
        return f"&#{'0' * rng.randrange(3)}{o};"
    if form == "html-hex":
        return f"&#{rng.choice('xX')}{_hex(rng, o, 1)};"
    if form == "json":
        return "\\u" + _hex(rng, o, 4)
    raise AssertionError(form)


CHAR_FORMS = ("plain", "percent", "html-decimal", "html-hex", "json")
WHOLE = ("percent", "html-decimal", "html-hex", "json")
NEIGHBOURS = ("", "%", "%4", "&", "&#", "\\", "\\u00", "a", "7", "100%")


def mixed(rng, key):
    """The key, each character written plainly or as one escape, chosen
    independently, in a random letter case."""
    return "".join(char_form(rng, ch.upper() if rng.random() < 0.3 else ch, rng.choice(CHAR_FORMS)) for ch in key)


def whole(rng, text, form):
    """One more layer: every character of ``text`` encoded the same way."""
    return "".join(char_form(rng, ch, form) for ch in text)


def made_up_key(rng):
    alphabet = rng.choice([string.hexdigits[:16], string.ascii_letters + string.digits, "0123456789abcdef"])
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(32, 40)))


def representations(seed=SEED, cases=CASES, *, inside=None):
    """``(key, text, layers)``: a made-up key, a representation of it
    (a mixed layer under up to two whole layers, in any order), with
    hostile neighbours before and after. With ``inside`` True only those
    inside the stated boundary, with False only those outside it."""
    rng = random.Random(seed)
    made = 0
    while made < cases:
        key = made_up_key(rng)
        text = mixed(rng, key)
        layers = [rng.choice(WHOLE) for _ in range(rng.randint(0, 2))]
        for form in layers:
            text = whole(rng, text, form)
        before, after = rng.choice(NEIGHBOURS), rng.choice(NEIGHBOURS)
        if inside is not None and inside_boundary(before, layers) is not inside:
            continue
        made += 1
        yield key, before + text + after, layers


def inside_boundary(before, layers):
    """The one exception the boundary states: a backslash just before an
    outer layer of JSON escapes escapes that layer's first backslash, so the
    text no longer says what the layer encoded (a JSON decoder reads an
    escaped backslash and the letter ``u``)."""
    return not (before.endswith("\\") and layers and layers[-1] == "json")


# --------------------------------------------------------------------------
# A percent sign, the key's first characters plainly, the rest as references
# --------------------------------------------------------------------------


def _percent_plain_references_cell(key=HEX_KEY):
    return "100%" + key[:4] + "".join(f"&#{ord(ch)};" for ch in key[4:])


def test_the_percent_plain_references_cell_is_one_html_unescape_from_the_key():
    assert HEX_KEY in html.unescape(_percent_plain_references_cell())


def test_the_percent_plain_references_cell_is_found_in_a_parsed_table():
    assert reply_echoes([Credential(HEX_KEY)], parsed=[["NAME"], [_percent_plain_references_cell()]])


def test_the_percent_plain_references_cell_is_found_in_a_raw_body():
    body = json.dumps([["NAME"], [_percent_plain_references_cell()]]).encode("utf-8")
    assert reply_echoes([Credential(HEX_KEY)], body=body)
    assert reply_echoes([Credential(HEX_KEY)], body=_percent_plain_references_cell().encode("utf-16"))


@pytest.mark.parametrize("prefix", ["%", "100%", "%4", "&#", "&#x", "\\u", "\\u0", "\\u00"])
def test_a_neighbour_that_eats_the_first_characters_of_a_plain_key_never_hides_it(prefix):
    """Each prefix forms an escape with the key's first characters; the
    rest of the key is written in a form only a decoder recovers."""
    for rest in (lambda t: "".join(f"&#{ord(ch)};" for ch in t), lambda t: "".join(f"%{ord(ch):02X}" for ch in t),
                 lambda t: "".join(f"\\u{ord(ch):04x}" for ch in t)):
        text = prefix + HEX_KEY[:6] + rest(HEX_KEY[6:])
        assert reply_echoes([Credential(HEX_KEY)], parsed=["x", text]), text


# --------------------------------------------------------------------------
# Every representation inside the boundary
# --------------------------------------------------------------------------


def test_every_generated_representation_is_found_in_parsed_text_and_raw_body():
    missed = []
    total = 0
    for key, text, layers in representations(inside=True):
        total += 1
        cred = [Credential(key)]
        found = (reply_echoes(cred, parsed=[["NAME"], [text]]), reply_echoes(cred, body=text.encode("utf-8")),
                 reply_echoes(cred, body=text.encode("utf-16")))
        if not all(found):
            missed.append((key, text[:80], layers, found))
    assert total == CASES
    assert not missed, f"{len(missed)} of {total} missed, first: {missed[:3]}"


def test_the_stated_exception_is_found_once_the_backslash_is_gone():
    """The cases the exception covers: each is found without the stray
    backslash before it, and the exception is stated in the docstring."""
    checked = 0
    for key, text, _ in representations(seed=SEED + 3, cases=20, inside=False):
        assert text.startswith("\\")
        assert reply_echoes([Credential(key)], parsed=[text[1:]])
        checked += 1
    assert checked == 20
    assert "backslash" in reply_echoes.__doc__


def test_generated_representations_with_a_near_miss_key_are_not_found():
    """The same representations, checked against a key one character
    different: never found (the recognition does not over-reach)."""
    flagged = []
    for key, text, _ in representations(seed=SEED + 1, cases=min(CASES, 80)):
        last = key[-1]
        other = key[:-1] + ("0" if last.lower() != "0" else "1")
        if reply_echoes([Credential(other)], parsed=[text]):
            flagged.append(text[:80])
    assert not flagged, flagged[:3]


def test_four_whole_layers_are_outside_the_boundary():
    """A layer more than the stated three is not promised; for a key in a
    window it is the docstring's list that holds, not the reach."""
    rng = random.Random(SEED)
    text = HEX_KEY
    for _ in range(4):
        text = whole(rng, text, "percent")
    assert not reply_echoes([Credential(HEX_KEY)], parsed=[text])
    assert "three" in reply_echoes.__doc__ and "not detected" in reply_echoes.__doc__


# --------------------------------------------------------------------------
# Controls: ordinary text with the trigger characters, no key
# --------------------------------------------------------------------------


def _recorded_bodies():
    for path in sorted(RECORDED.glob("*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        yield path.name, record["body"]


def _codes(rng, n):
    """Codes 32 to 40 characters long that are not the key."""
    out = []
    for _ in range(n):
        alphabet = rng.choice([string.hexdigits[:16], string.ascii_letters + string.digits])
        out.append("".join(rng.choice(alphabet) for _ in range(rng.randint(32, 40))))
    return out


def test_recorded_replies_and_ordinary_text_with_triggers_are_not_flagged():
    rng = random.Random(SEED)
    keys = [Credential(k) for k in _codes(rng, 4)]
    for name, body in _recorded_bodies():
        raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
        parsed = None if isinstance(body, str) else body
        assert not reply_echoes(keys, body=raw, parsed=parsed), name
    texts = []
    for code in _codes(random.Random(SEED + 2), 60):
        texts += [f"100% of {code}", f"{code}&amp;more", f"a\\u0041 {code} %41&#65;\\", f"%{code}", f"&#{code}", f"\\u00{code}",
                  "".join(f"%{ord(ch):02X}" for ch in code), "".join(f"&#{ord(ch)};" for ch in code)]
    assert not reply_echoes(keys, parsed=texts)
    assert not reply_echoes(keys, body=json.dumps(texts).encode("utf-8"))


# --------------------------------------------------------------------------
# Decoders never raise, and the HTML one agrees with html.unescape
# --------------------------------------------------------------------------


def test_a_reference_with_thousands_of_leading_zeroes_or_digits_never_raises():
    key = [Credential(HEX_KEY)]
    for ref in ("&#" + "0" * 4400 + "65;", "&#" + "9" * 5000 + ";", "&#x" + "0" * 5000 + "41;", "&#" + "1" * 5000):
        assert reply_echoes(key, parsed=[ref]) is False
        assert reply_echoes(key, body=ref.encode()) is False
    padded = "".join("&#" + "0" * 4400 + f"{ord(ch)};" for ch in HEX_KEY[:2]) + HEX_KEY[2:]
    assert reply_echoes(key, parsed=[padded])


def test_malformed_and_partial_escapes_never_raise_and_leave_the_text():
    key = [Credential(HEX_KEY)]
    for text in ("%", "%4", "%zz", "%e2%82", "\\u12", "\\uZZZZ", "\\", "&#", "&#x", "&#;", "&#xZ;", "\\ud800", "%ed%a0%80"):
        assert reply_echoes(key, parsed=[text]) is False
        assert reply_echoes(key, body=text.encode("utf-8", "surrogatepass")) is False


def test_the_html_decoder_agrees_with_html_unescape_where_that_can_answer():
    rng = random.Random(SEED)
    pieces = ["&#65;", "&#x41;", "&#0065", "&amp;", "&amp", "&lt;", "&notit;", "&#;", "&#x;", "&#55296;", "&#1114112;",
              "&#0;", "&#128;", "&#x110000;", "a", "%", "&", "#", ";", "1", "x", " "]
    for _ in range(2000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        assert K._html_decode(text) == html.unescape(text), text


# --------------------------------------------------------------------------
# Bounds: how many candidates, and the cost of a reply without triggers
# --------------------------------------------------------------------------


def test_at_most_forty_candidates_and_none_without_a_trigger(monkeypatch):
    seen = []
    real = K._matches

    def spy(text, secrets, **kw):
        seen.append(len(text))
        return real(text, secrets, **kw)

    monkeypatch.setattr(K, "_matches", spy)
    key = [Credential(HEX_KEY)]
    assert not reply_echoes(key, parsed=["plain words, no escape at all " * 10])
    assert seen == []  # no run of key characters as long as a key: nothing to look at
    assert not reply_echoes(key, parsed=["x" * 300 + " plain words"])
    assert seen == [300]  # one long run, no decoder has anything to undo in it
    seen.clear()
    dense = "%2525%2541&amp;amp;&#38;#37;\\\\u0025\\u0026" * 20
    assert not reply_echoes(key, parsed=[dense])
    assert 1 < len(seen) <= 1 + 3 + 9 + 27


# --------------------------------------------------------------------------
# Nothing derived from a key outlives its last holder
# --------------------------------------------------------------------------


def _key_patterns(key):
    """Compiled patterns, in the regular-expression caches and among the
    objects the collector tracks, built from ``key``: their source names the
    percent-encoded form of each of its first twelve characters, in order
    (``%61``, or ``%(?:41|61)`` for both letter cases).
    (Patterns are recognised by their source, never run: other tests leave
    deliberately slow patterns alive.)"""
    candidates = list(getattr(re, "_cache", {}).values()) + list(getattr(re, "_cache2", {}).values())
    candidates += [o for o in gc.get_objects() if isinstance(o, re.Pattern)]
    # "%61" or "%(?:41|61)": the percent form of each character, in order
    marks = [re.compile(r"%(?:\(\?:)?(?:[0-9a-f]{2}\|)*" + f"{ord(ch.lower()):02x}") for ch in key[:12]]
    out = []
    for p in candidates:
        source = getattr(p, "pattern", None)
        if not isinstance(source, str):
            continue
        at, lowered = 0, source.lower()
        for mark in marks:
            found = mark.search(lowered, at)
            if found is None:
                break
            at = found.end()
        else:
            out.append(source[:60])
    return out


def test_once_a_credential_is_released_and_collected_nothing_built_from_its_key_remains():
    rng = random.Random(SEED)
    key = "".join(rng.choice("0123456789abcdef") for _ in range(40))
    gc.collect()
    before = len(K._SECRETS)
    cred = Credential(key)
    r = Redactor()
    release = r.hold(cred)
    assert r.redact(f"x {key} y") == "x [redacted] y"
    assert r.redact("&#" + ";&#".join(str(ord(ch)) for ch in key) + ";") == "[redacted]"
    assert reply_echoes([cred], parsed=[key], body=key.encode(), headers={"x": key})
    assert cred.occurs_in(key)
    assert len(K._SECRETS) == before + 1 and len(_key_patterns(key)) >= 1  # the live one is seen
    release()
    gone = weakref.ref(cred)
    del cred, release, r
    gc.collect()
    assert gone() is None
    assert len(K._SECRETS) <= before
    assert not any(secret.key == key for secret in list(K._SECRETS.values()))
    assert _key_patterns(key) == []


def test_named_references_beside_a_very_long_one_are_read_as_html_reads_them():
    long_ref = "&#" + "0" * 700 + "65;"
    text = f"&amp;{long_ref}&lt&notit;&#x41;"
    assert K._html_decode(text) == html.unescape("&amp;&#65;&lt&notit;&#x41;")


def test_only_runs_of_key_characters_as_long_as_a_key_are_examined(monkeypatch):
    """A form of the key is made of letters, digits and escape characters
    only, so text broken by anything else (spaces, quotes, commas, letters
    outside ASCII) is never decoded; a key beside such text is still found."""
    seen = []
    real = K._search

    def spy(text, secrets):
        seen.append(text)
        return real(text, secrets)

    monkeypatch.setattr(K, "_search", spy)
    key = [Credential(HEX_KEY)]
    names = ", ".join(f'Do\\u00f1a Ana County {i} A&B \\"q\\" %20' for i in range(200))
    assert not reply_echoes(key, body=names.encode())
    assert seen == []
    dec = "".join(f"&#{ord(ch)};" for ch in HEX_KEY)
    assert reply_echoes(key, body=(names + " Do\u00f1a" + dec + ", more").encode("utf-8"))
    assert reply_echoes(key, parsed=["ñ" + dec + "ñ"])
