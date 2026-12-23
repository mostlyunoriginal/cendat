"""The key: a cancelled check keeps nothing, only the system's own keychain
is used, a late store never removes a newer key, and the field is masked.
Held at gates; no system keychain is touched (the platform is forced where
it would be)."""

import threading
import time

import pytest

from cendat.engine import CancelToken, Credential
from cendat.testing import TEST_KEY

from cendat_gui import keychain as keychain_module
from cendat_gui.keychain import ACCOUNT, SERVICE, Keychain, KeychainTimedOut, native_backend_name
from cendat_gui.store.key import NONE, CredentialProvider

BOUND = 10.0
OTHER = "Q7w" * 10 + "Zz"  # a second well-formed key


class GatedBackend:
    """An in-memory keyring backend whose set_password of chosen values
    holds until the test releases it."""

    priority = 1

    def __init__(self):
        self.store = {}
        self.held = {}  # value -> (entered, release)
        self.lock = threading.Lock()
        self.history = []  # every value written, in order
        self.late = {}  # value -> the thread whose held write of it went on
        self.readers = []  # the thread of every read, in order

    def hold(self, value):
        entered, release = threading.Event(), threading.Event()
        self.held[value] = (entered, release)
        return entered, release

    def set_password(self, service, username, password):
        gate = self.held.get(password)
        if gate is not None:
            gate[0].set()
            assert gate[1].wait(BOUND)
            self.late[password] = threading.current_thread()
        with self.lock:
            self.store[(service, username)] = password
            self.history.append(password)

    def get_password(self, service, username):
        with self.lock:
            self.readers.append(threading.current_thread())
            return self.store.get((service, username))

    def delete_password(self, service, username):
        from keyring.errors import PasswordDeleteError

        with self.lock:
            if self.store.pop((service, username), None) is None:
                raise PasswordDeleteError("not found")


class GatedCheck:
    def __init__(self, accept=True):
        self.entered, self.release = threading.Event(), threading.Event()
        self.accept = accept

    def __call__(self, credential):
        self.entered.set()
        assert self.release.wait(BOUND)
        return self.accept


def wait_for(predicate, timeout=BOUND):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


# --------------------------------------------------------------------------
# A cancelled check keeps nothing
# --------------------------------------------------------------------------


def test_cancel_before_the_check_answers():
    backend, check = GatedBackend(), GatedCheck()
    provider = CredentialProvider(check, backend=backend)
    try:
        token = CancelToken()
        future = provider.set_key(TEST_KEY, remember=True, cancel=token)
        assert check.entered.wait(BOUND)
        token.cancel()
        check.release.set()
        outcome = future.result(BOUND)
    finally:
        provider.close()
    assert outcome.kind == "cancelled"
    assert backend.store == {}
    assert provider.credential is None and provider.where == NONE and provider.credentials() == ()


def test_cancel_after_the_check_and_before_the_store_lands():
    backend = GatedBackend()
    entered, release = backend.hold(TEST_KEY)
    provider = CredentialProvider(lambda c: True, backend=backend, time_limit=BOUND)
    try:
        token = CancelToken()
        future = provider.set_key(TEST_KEY, remember=True, cancel=token)
        assert entered.wait(BOUND)  # checked; the store is under way
        token.cancel()
        release.set()
        outcome = future.result(BOUND)
    finally:
        provider.close()
    assert outcome.kind == "cancelled"
    assert backend.store == {}  # the store landed and was undone
    assert provider.credential is None and provider.credentials() == ()


def test_a_cancelled_replacement_puts_the_earlier_key_back():
    backend = GatedBackend()
    provider = CredentialProvider(lambda c: True, backend=backend, time_limit=BOUND)
    try:
        assert provider.set_key(TEST_KEY).result(BOUND).kind == "stored"
        entered, release = backend.hold(OTHER)
        token = CancelToken()
        future = provider.set_key(OTHER, cancel=token)
        assert entered.wait(BOUND)
        token.cancel()
        release.set()
        assert future.result(BOUND).kind == "cancelled"
    finally:
        provider.close()
    assert backend.store == {(SERVICE, ACCOUNT): TEST_KEY}
    assert provider.credential.same_as(Credential(TEST_KEY))


# --------------------------------------------------------------------------
# Only the system's own keychain
# --------------------------------------------------------------------------


class FileBackend:
    """A keyring backend that keeps keys in a plain file: what a keyring
    configuration from outside the app could name."""

    priority = 10
    path = None

    def set_password(self, service, username, password):
        FileBackend.path.write_text(password, encoding="utf-8")

    def get_password(self, service, username):
        return FileBackend.path.read_text(encoding="utf-8") if FileBackend.path.exists() else None

    def delete_password(self, service, username):
        FileBackend.path.unlink()


def test_the_native_backend_is_chosen_by_class_per_system():
    assert native_backend_name("darwin") == "keyring.backends.macOS.Keyring"
    assert native_backend_name("win32") == "keyring.backends.Windows.WinVaultKeyring"
    assert native_backend_name("linux") is None


def test_a_keyring_configured_from_outside_is_never_used(tmp_path, monkeypatch):
    import keyring.core

    FileBackend.path = tmp_path / "keys.txt"
    config = tmp_path / "config"
    (config / "python_keyring").mkdir(parents=True)
    (config / "python_keyring" / "keyringrc.cfg").write_text(
        "[backend]\ndefault-keyring=tests.test_key_safety.FileBackend\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "tests.test_key_safety.FileBackend")
    # Whatever keyring would hand out is the file backend: if the app asked
    # keyring to choose, the key would land in the file.
    monkeypatch.setattr(keyring.core, "_keyring_backend", FileBackend())
    # A system with no supported keychain (and never the real one in a test).
    monkeypatch.setattr(keychain_module, "_platform", lambda: "linux")
    provider = CredentialProvider(lambda c: True)
    try:
        outcome = provider.set_key(TEST_KEY, remember=True).result(BOUND)
    finally:
        provider.close()
    assert outcome.kind == "keychain_unavailable" and outcome.session_only
    assert not FileBackend.path.exists()
    assert Keychain().status().usable is False


# --------------------------------------------------------------------------
# A late store never removes a newer key
# --------------------------------------------------------------------------


def test_a_late_store_does_not_remove_a_newer_key():
    backend = GatedBackend()
    entered, release = backend.hold("A" * 32)
    kc = Keychain(backend=backend, time_limit=0.3)
    with pytest.raises(KeychainTimedOut):
        kc.store("A" * 32)  # times out: the caller is told it was not saved
    assert entered.is_set()
    kc.store("B" * 32)  # a newer key, stored in time
    assert backend.get_password(SERVICE, ACCOUNT) == "B" * 32
    release.set()  # A's call lands now, overwriting B, and is reconciled
    assert wait_for(lambda: backend.history[-2:] == ["A" * 32, "B" * 32])  # A landed; B was put back
    assert backend.get_password(SERVICE, ACCOUNT) == "B" * 32


def test_a_late_store_with_nothing_newer_is_removed_only_if_still_there():
    backend = GatedBackend()
    entered, release = backend.hold("A" * 32)
    kc = Keychain(backend=backend, time_limit=0.3)
    with pytest.raises(KeychainTimedOut):
        kc.store("A" * 32)
    release.set()
    assert wait_for(lambda: backend.get_password(SERVICE, ACCOUNT) is None)


def test_a_late_store_after_the_same_key_was_stored_again_keeps_it():
    backend = GatedBackend()
    entered, release = backend.hold("A" * 32)
    kc = Keychain(backend=backend, time_limit=0.3)
    with pytest.raises(KeychainTimedOut):
        kc.store("A" * 32)
    backend.held.clear()  # the second store of the same value is not held
    kc.store("A" * 32)
    release.set()
    assert wait_for(lambda: len(backend.history) == 2)  # the late write landed
    # Its reconciling has read the keychain (on the late write's own thread,
    # inside the reconciling lock) and let the lock go: it is over.
    late = backend.late["A" * 32]
    assert wait_for(lambda: late in backend.readers and not kc._reconcile_lock.locked())
    assert backend.get_password(SERVICE, ACCOUNT) == "A" * 32  # the newer store of the same key is kept


def test_a_store_that_timed_out_says_it_may_or_may_not_be_saved():
    backend = GatedBackend()
    entered, release = backend.hold(TEST_KEY)
    provider = CredentialProvider(lambda c: True, backend=backend, time_limit=0.3)
    try:
        outcome = provider.set_key(TEST_KEY).result(BOUND)
    finally:
        release.set()
        provider.close()
    assert outcome.kind == "keychain_timeout" and outcome.session_only
    assert "may or may not have been saved" in outcome.message
