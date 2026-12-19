"""Credential and CancelToken."""

import copy
import json
import pickle
import threading

import pytest

from cendat.contracts import CredentialError
from cendat.engine import CancelToken, Clock, Credential, VirtualClock

KEY = "AbCdEf0123456789AbCdEf0123456789"


@pytest.mark.parametrize("key", ["a" * 16, "Z9" * 64, KEY])
def test_a_credential_accepts_16_to_128_letters_and_digits(key):
    assert Credential(key).reveal() == key


@pytest.mark.parametrize(
    "key",
    ["", "a" * 15, "a" * 129, "abc def ghi jklmnop", "abcdefghijklmnop!", "abcdefghijklmnöp", "abcdefghijklmnop\n", None, 12345678901234567, b"abcdefghijklmnop"],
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
