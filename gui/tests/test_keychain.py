import time

import pytest
from keyring.backends import fail

from cendat_gui.keychain import (
    SERVICE,
    Keychain,
    KeychainError,
    KeychainTimedOut,
    KeychainUnavailable,
    backend_status,
    mask,
)

from .conftest import wait_until


def test_round_trip(memory_keychain):
    keychain, backend = memory_keychain
    keychain.store("s3cret-value")
    assert backend.store == {(SERVICE, "census-api-key"): "s3cret-value"}
    assert keychain.read() == "s3cret-value"
    assert keychain.delete() is True
    assert keychain.read() is None
    assert keychain.delete() is False


def test_store_rejects_empty(memory_keychain):
    keychain, _ = memory_keychain
    with pytest.raises(ValueError):
        keychain.store("")


def test_mask_never_shows_characters():
    shown = mask("QZXJWKV")
    assert "7 characters" in shown
    assert not any(ch in shown for ch in "QZXJWKV")
    assert mask(None) == "(nothing stored)"


def test_fail_backend_is_reported_unavailable():
    status = backend_status(fail.Keyring())
    assert not status.usable
    keychain = Keychain(backend=fail.Keyring())
    with pytest.raises(KeychainUnavailable):
        keychain.store("x")
    with pytest.raises(KeychainUnavailable):
        keychain.read()


def test_backend_errors_are_wrapped_without_the_secret(memory_keychain):
    keychain, backend = memory_keychain

    def boom(service, username, password):
        raise RuntimeError(f"refused {password}")

    backend.set_password = boom
    with pytest.raises(KeychainError) as info:
        keychain.store("topsecret")
    assert "topsecret" not in str(info.value)
    assert "***" in str(info.value)


def test_a_blocked_store_times_out_and_a_late_store_is_undone(blocking_keychain):
    keychain, backend = blocking_keychain
    t0 = time.monotonic()
    with pytest.raises(KeychainTimedOut):
        keychain.store("late-value")
    assert time.monotonic() - t0 < 1.0
    backend.gate.set()  # the keychain answers after the caller gave up
    assert wait_until(lambda: backend.store == {}, 3)


def test_a_blocked_read_and_delete_time_out(blocking_keychain):
    keychain, backend = blocking_keychain
    backend.store[(SERVICE, "census-api-key")] = "kept"
    for call in (keychain.read, keychain.delete):
        t0 = time.monotonic()
        with pytest.raises(KeychainTimedOut):
            call()
        assert time.monotonic() - t0 < 1.0
    backend.gate.set()


def test_a_blocked_status_reports_timed_out():
    import threading

    gate = threading.Event()

    class SlowPriority:
        @property
        def priority(self):
            gate.wait(30)
            return 1

        def set_password(self, *a):
            pass

        def get_password(self, *a):
            return None

        def delete_password(self, *a):
            pass

    keychain = Keychain(backend=SlowPriority(), time_limit=0.3)
    try:
        status = keychain.status()
        assert status.timed_out and not status.usable
        with pytest.raises(KeychainTimedOut):
            keychain.read()
    finally:
        gate.set()


def test_a_backend_whose_priority_cannot_be_read_is_not_usable():
    class Broken:
        @property
        def priority(self):
            raise RuntimeError("no session bus")

        def set_password(self, *a):
            raise AssertionError("never called")

        get_password = delete_password = set_password

    status = backend_status(Broken())
    assert not status.usable and "could not be queried (RuntimeError)" in status.reason
    with pytest.raises(KeychainUnavailable):
        Keychain(backend=Broken()).store("x")
