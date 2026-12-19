import pytest
from keyring.backends import fail

from cendat_gui.keychain import (
    SERVICE,
    Keychain,
    KeychainError,
    KeychainUnavailable,
    backend_status,
    mask,
)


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
