"""Credential and CancelToken."""

import copy
import json
import pickle
import threading

import pytest

from cendat.contracts import CredentialError
from cendat.engine import CancelToken, Credential
from cendat.engine.clock import Clock, VirtualClock

KEY = "AbCdEf0123456789AbCdEf0123456789"


@pytest.mark.parametrize("key", ["a" * 32, "Z9" * 64, KEY, "0123456789abcdef" * 2 + "01234567"])
def test_a_credential_accepts_32_to_128_letters_and_digits(key):
    assert Credential(key).reveal() == key


@pytest.mark.parametrize(
    "key",
    ["", "a" * 15, "a" * 16, "a" * 31, "1400000us44001000100", "a" * 129, "abc def ghi jklmnop" * 2, "abcdefghijklmnop!" * 2,
     "abcdefghijklmnöp" * 2, "abcdefghijklmnop" * 2 + "\n", None, 12345678901234567, b"abcdefghijklmnop" * 2],
)
def test_anything_else_is_refused_at_once_without_repeating_it(key):
    with pytest.raises(CredentialError) as info:
        Credential(key)
    assert info.value.codes == ("credential.invalid",)
    assert info.value.issues[0].field == "key"
    assert info.value.issues[0].value is None
    if isinstance(key, str) and key:
        assert key not in str(info.value)


def test_repr_str_and_format_are_redacted():
    c = Credential(KEY)
    for text in (repr(c), str(c), f"{c}", f"{c!r}", f"{c:>40}", "%s" % c):
        assert KEY not in text
        assert "redacted" in text


def test_a_credential_cannot_be_pickled_copied_or_turned_into_json():
    c = Credential(KEY)
    with pytest.raises(TypeError):
        pickle.dumps(c)
    with pytest.raises(TypeError):
        copy.copy(c)
    with pytest.raises(TypeError):
        copy.deepcopy(c)
    with pytest.raises(TypeError):
        json.dumps(c)
    with pytest.raises(TypeError):
        c.__getstate__()
    with pytest.raises(TypeError):
        c.__reduce__()
    with pytest.raises(TypeError):
        pickle.dumps({"nested": [c]})


def test_a_credential_is_immutable_and_has_no_dict():
    c = Credential(KEY)
    with pytest.raises(AttributeError):
        c.key = "x"
    with pytest.raises(AttributeError):
        del c._Credential__key
    with pytest.raises(TypeError):
        vars(c)
    assert not hasattr(c, "__dict__")


def test_equality_is_identity_so_comparing_never_reveals():
    a, b = Credential(KEY), Credential(KEY)
    assert a == a and a != b
    assert len({a, b}) == 2


def test_occurs_in_finds_the_key_in_any_case_plain_or_encoded():
    c = Credential(KEY)
    assert c.occurs_in(f"x={KEY.lower()}&y")
    assert c.occurs_in(KEY.upper().encode())
    assert c.occurs_in(bytearray(KEY.encode()))
    assert not c.occurs_in("nothing here")
    assert not c.occurs_in(b"nothing")
    assert not c.occurs_in(12)


def test_redact_removes_every_occurrence():
    c = Credential(KEY)
    text = f"a {KEY} b {KEY.lower()} c"
    out = c.redact(text)
    assert KEY.lower() not in out.lower()
    assert out.count("[redacted]") == 2
    assert c.redact(None) is None


def test_a_cancel_token_is_a_one_way_flag():
    t = CancelToken()
    assert not t.cancelled and "False" in repr(t)
    assert not t.wait(0)
    t.cancel()
    t.cancel()
    assert t.cancelled and t.wait(0)


def test_callbacks_run_once_on_cancel_and_at_once_when_already_cancelled():
    t = CancelToken()
    calls = []
    remove = t.on_cancel(lambda: calls.append("a"))
    t.on_cancel(lambda: 1 / 0)  # a failing callback never breaks cancellation
    gone = t.on_cancel(lambda: calls.append("never"))
    gone()
    gone()
    t.cancel()
    t.cancel()
    assert calls == ["a"]
    t.on_cancel(lambda: calls.append("late"))
    t.on_cancel(lambda: 1 / 0)
    assert calls == ["a", "late"]
    remove()


def test_a_waiter_on_another_thread_wakes_when_cancelled():
    t = CancelToken()
    woke = []
    thread = threading.Thread(target=lambda: woke.append(t.wait(5)))
    thread.start()
    t.cancel()
    thread.join(5)
    assert woke == [True]


def test_the_real_clock_sleeps_and_is_cut_short_by_a_cancel():
    clock = Clock()
    assert clock.now().utcoffset().total_seconds() == 0
    t = CancelToken()
    assert clock.sleep(0.001) is False
    assert clock.sleep(0.001, t) is False
    assert clock.sleep(0, t) is False
    t.cancel()
    assert clock.sleep(10, t) is True
    assert clock.sleep(0, t) is True


def test_the_virtual_clock_moves_only_when_told_or_slept_on():
    clock = VirtualClock()
    start = clock.now()
    assert clock.monotonic() == 0.0
    assert clock.sleep(2.5) is False
    clock.advance(1)
    assert clock.monotonic() == 3.5 and clock.slept == [2.5]
    assert (clock.now() - start).total_seconds() == 3.5
    t = CancelToken()
    t.cancel()
    assert clock.sleep(5, t) is True and clock.monotonic() == 3.5


# --------------------------------------------------------------------------
# Encoded forms, redaction, and what the object protocol can reach
# --------------------------------------------------------------------------


def _percent(text, which=None, upper=True):
    """``text`` with the characters at positions ``which`` (all when None)
    percent-encoded."""
    out = []
    for i, ch in enumerate(text):
        if which is None or i in which:
            code = f"{ord(ch):02X}" if upper else f"{ord(ch):02x}"
            out.append("%" + code)
        else:
            out.append(ch)
    return "".join(out)


@pytest.mark.parametrize(
    "form",
    [
        _percent(KEY),
        _percent(KEY, upper=False),
        _percent(KEY.lower()),
        _percent(KEY.upper(), upper=False),
        _percent(KEY, which={0, 3, 7, 31}),
        _percent(KEY, which=set(range(0, 32, 2)), upper=False),
        "".join(f"\\u{ord(c):04x}" for c in KEY),
        "".join(f"\\u{ord(c):04X}" if i % 2 else c for i, c in enumerate(KEY)),
        KEY.swapcase(),
    ],
    ids=["all-upper-hex", "all-lower-hex", "lower-key", "upper-key-lower-hex", "some", "every-other", "json", "json-mixed", "swapcase"],
)
def test_the_key_is_found_and_redacted_in_every_encoded_form(form):
    c = Credential(KEY)
    text = f"before {form} after"
    assert c.occurs_in(text) and c.occurs_in(text.encode("ascii")) and c.occurs_in(memoryview(text.encode("ascii")))
    out = c.redact(text)
    assert out == "before [redacted] after"
    assert not c.occurs_in(out)


def test_a_near_miss_is_not_a_match_and_redaction_is_linear_on_large_text():
    from .helpers import GROWTH_LIMIT, growth

    c = Credential(KEY)
    near = KEY[:-1] + ("0" if KEY[-1] != "0" else "1")
    assert not c.occurs_in(near) and c.redact(near) == near
    big = (KEY[:-1] + "%") * 60_000 + KEY  # every position almost matches
    out = c.redact(big)
    assert out.endswith("[redacted]") and out.count("[redacted]") == 1

    def prepare(n):
        text = (KEY[:-1] + "%") * n + KEY
        return lambda: c.redact(text)

    ratio, small, large = growth(prepare)
    assert ratio < GROWTH_LIMIT, f"four times the text took {ratio:.1f} times as long ({small:.3f} s, {large:.3f} s)"


def test_a_credential_cannot_be_re_initialised_or_subclassed():
    c = Credential(KEY)
    with pytest.raises(TypeError):
        c.__init__("Z" * 40)
    assert c.reveal() == KEY
    with pytest.raises(CredentialError):
        c.__init__("short")
    assert c.reveal() == KEY
    with pytest.raises(TypeError):
        class Mine(Credential):  # noqa: F841
            pass
    blank = object.__new__(Credential)
    with pytest.raises(TypeError):
        blank.reveal()


def test_no_part_of_the_object_protocol_hands_out_the_value():
    c = Credential(KEY)
    state = object.__getstate__(c)
    assert KEY not in repr(state)
    for call in (lambda: c.__reduce_ex__(2), lambda: object.__reduce_ex__(c, 2), lambda: object.__reduce_ex__(c, 0),
                 lambda: copy.copy(c), lambda: c.__setstate__({}), lambda: vars(c)):
        try:
            got = call()
        except TypeError:
            continue
        assert KEY not in repr(got)
    for name in Credential.__slots__ + ("_Credential__key", "key", "_key", "__dict__"):
        try:
            got = getattr(c, name)
        except AttributeError:
            continue
        assert KEY not in repr(got)
    assert KEY not in repr(dir(c))
    assert KEY not in f"{c.__class__!r} {c!s} {c!r:>50}"


def test_same_as_compares_values_without_revealing_them():
    a, b, other = Credential(KEY), Credential(KEY), Credential(KEY.lower())
    assert a.same_as(b) and b.same_as(a) and a.same_as(a)
    assert not a.same_as(other) and not a.same_as(KEY) and not a.same_as(None)
    assert a != b  # equality stays identity


def test_a_fingerprint_recognises_the_same_key_without_holding_it():
    import hmac

    salt = b"s" * 32
    a, b, other = Credential(KEY), Credential(KEY), Credential(KEY.lower())
    assert hmac.compare_digest(a.fingerprint(salt), b.fingerprint(salt))
    assert not hmac.compare_digest(a.fingerprint(salt), other.fingerprint(salt))
    assert a.fingerprint(salt) != a.fingerprint(b"t" * 32)
    assert KEY.encode() not in a.fingerprint(salt)
    with pytest.raises(ValueError):
        a.fingerprint(b"short")


def test_a_redactor_redacts_against_every_credential_it_holds():
    from cendat.engine.credential import Redactor
    from cendat.contracts import Issue

    other_key = "Q" * 40
    r = Redactor()
    one, two = Credential(KEY), Credential(other_key)
    release_one = r.hold(one)
    release_one_again = r.hold(one)
    release_two = r.hold(two)
    assert r.hold(None)() is None and r.count == 2
    text = f"{KEY} and {_percent(other_key)}"
    assert r.redact(text) == "[redacted] and [redacted]" and r.occurs_in(text)
    issue = Issue(code="engine.internal", message=f"bad {KEY}", value=KEY)
    clean = r.redact_issue(issue)
    assert KEY not in clean.message and KEY not in clean.value
    plain = Issue(code="engine.internal", message="nothing secret")
    assert r.redact_issue(plain) is plain
    release_one()
    release_one()  # a release is used once
    assert r.count == 2
    release_one_again()
    release_two()
    assert r.count == 0 and r.redact(text) == text and r.redact(None) is None
    r.hold(one)
    r.clear()
    assert r.count == 0
    with pytest.raises(TypeError):
        r.hold(KEY)


def test_a_cancel_callback_that_raises_anything_never_stops_the_others_or_the_flag():
    t = CancelToken()
    calls = []

    def leave():
        raise SystemExit(3)

    t.on_cancel(leave)
    t.on_cancel(lambda: calls.append("after"))
    with pytest.raises(SystemExit):
        t.cancel()
    assert t.cancelled and calls == ["after"]


def test_cancel_deferred_sets_the_flag_before_any_callback_runs():
    t = CancelToken()
    seen = []
    t.on_cancel(lambda: seen.append(t.cancelled))
    run = t.cancel_deferred()
    assert t.cancelled and seen == []
    run()
    run()
    assert seen == [True]
    assert t.cancel_deferred()() is None
