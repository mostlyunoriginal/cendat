import threading
import time

import pytest
from cendat.testing import TEST_KEY
from keyring.backends import fail
from keyring.errors import KeyringError

from cendat_gui.keychain import ACCOUNT, SERVICE
from cendat_gui.store.key import KEYCHAIN, NONE, SESSION, CredentialProvider

from .conftest import _memory_keyring_class, wait_until

WAIT = 10  # a bound that fails the test, never a pause it relies on
OTHER_KEY = "fedcba9876543210fedcba9876543210"


class Checker:
    """The one checking request: records what it was asked, answers as told."""

    def __init__(self, answer=True):
        self.answer = answer
        self.calls = 0
        self.gate = threading.Event()
        self.gate.set()

    def __call__(self, credential):
        self.calls += 1
        self.gate.wait(30)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def _provider(backend=None, check=None, **kw):
    backend = backend if backend is not None else _memory_keyring_class()()
    return CredentialProvider(check or Checker(), backend=backend, **kw), backend


@pytest.fixture
def made():
    providers = []

    def make(*args, **kw):
        provider, backend = _provider(*args, **kw)
        providers.append((provider, backend))
        return provider, backend

    yield make
    for provider, backend in providers:
        if hasattr(backend, "gate"):
            backend.gate.set()
        provider.close()


def test_store_after_a_check_then_load_replace_and_delete(made):
    check = Checker()
    provider, backend = made(check=check)
    outcome = provider.set_key(f"  {TEST_KEY}\n").result(WAIT)
    assert outcome.kind == "stored" and outcome.where == KEYCHAIN and check.calls == 1
    assert backend.store == {(SERVICE, ACCOUNT): TEST_KEY}
    first = provider.credential
    assert first.reveal() == TEST_KEY

    again, _ = made(backend=backend)
    assert again.load().result(WAIT).kind == "loaded" and again.credential.reveal() == TEST_KEY

    outcome = provider.set_key(OTHER_KEY).result(WAIT)
    assert outcome.kind == "stored" and backend.store[(SERVICE, ACCOUNT)] == OTHER_KEY
    assert provider.credential.reveal() == OTHER_KEY
    assert first.reveal() == TEST_KEY  # a run that started with the old key keeps it
    assert len(provider.credentials()) == 2  # both are looked for in what is written

    outcome = provider.delete().result(WAIT)
    assert outcome.kind == "deleted" and provider.credential is None and provider.where == NONE
    assert backend.store == {}
    for o in (outcome,):
        assert TEST_KEY not in o.message and OTHER_KEY not in o.message


def test_a_refused_or_unchecked_key_is_not_stored(made):
    for answer, kind in ((False, "refused"), (ConnectionError(f"failed for {TEST_KEY}"), "check_failed")):
        provider, backend = made(check=Checker(answer))
        outcome = provider.set_key(TEST_KEY).result(WAIT)
        assert outcome.kind == kind and not outcome.ok
        assert TEST_KEY not in outcome.message
        assert backend.store == {} and provider.credential is None


def test_a_malformed_key_is_refused_before_any_check(made):
    check = Checker()
    provider, backend = made(check=check)
    for text in ("", "short", TEST_KEY + "!", None):
        assert provider.set_key(text).result(WAIT).kind == "invalid"
    assert check.calls == 0 and backend.store == {}


def test_session_only_by_choice(made):
    provider, backend = made()
    outcome = provider.set_key(TEST_KEY, remember=False).result(WAIT)
    assert outcome.kind == "session" and outcome.where == SESSION
    assert backend.store == {} and provider.credential.reveal() == TEST_KEY
    assert provider.load().result(WAIT).kind == "session"


def test_no_key_is_read_from_the_environment(made, monkeypatch):
    monkeypatch.setenv("CENSUS_API_KEY", TEST_KEY)
    provider, _ = made()
    outcome = provider.load().result(WAIT)
    assert outcome.kind == "none" and provider.credential is None


def _denying():
    backend = _memory_keyring_class()()

    def deny(*args):
        raise KeyringError("access denied by the user")

    backend.set_password = deny
    backend.get_password = deny
    backend.delete_password = deny
    return backend


@pytest.mark.parametrize(("backend", "kind"), [(fail.Keyring, "keychain_unavailable"), (_denying, "keychain_denied")])
def test_keychain_absent_or_denied_offers_session_only_and_never_a_file(made, tmp_path, monkeypatch, backend, kind):
    monkeypatch.chdir(tmp_path)
    provider, _ = made(backend=backend())
    outcome = provider.set_key(TEST_KEY).result(WAIT)
    assert outcome.kind == kind and outcome.session_only and provider.credential is None
    assert "session only" in outcome.message
    kept = provider.keep_for_session()
    assert kept.kind == "session" and provider.credential.reveal() == TEST_KEY and provider.where == SESSION
    assert provider.load().result(WAIT).kind == "session"
    assert list(tmp_path.iterdir()) == []  # nothing written anywhere it could have gone
    assert provider.keep_for_session().kind == "none"  # the pending key was used once


def test_load_with_the_keychain_absent_says_so(made):
    provider, _ = made(backend=fail.Keyring())
    outcome = provider.load().result(WAIT)
    assert outcome.kind == "keychain_unavailable" and provider.credential is None


def test_an_invalid_stored_value_is_reported(made):
    backend = _memory_keyring_class()()
    backend.store[(SERVICE, ACCOUNT)] = "not a key"
    provider, _ = made(backend=backend)
    assert provider.load().result(WAIT).kind == "invalid"


def _keychain_threads():
    return [t for t in threading.enumerate() if t.name == "cendat-keychain" and t.is_alive()]


def test_a_keychain_that_never_answers_neither_hangs_nor_leaks_a_thread_per_try(made):
    backend = _memory_keyring_class()()
    backend.gate.clear()  # every keychain call blocks until the test opens it
    before = len(_keychain_threads())
    provider, _ = made(backend=backend, time_limit=0.2)
    caller = threading.current_thread()
    seen = []
    t0 = time.monotonic()
    outcome = provider.load().result(WAIT)
    assert outcome.kind == "keychain_timeout"
    for _ in range(20):
        future = provider.set_key(TEST_KEY)
        future.add_done_callback(lambda f: seen.append(threading.current_thread()))
        outcome = future.result(WAIT)
        assert outcome.kind == "keychain_busy" and outcome.session_only
    assert time.monotonic() - t0 < WAIT
    assert len(_keychain_threads()) - before <= 1  # one abandoned call, not one per try
    assert caller not in seen  # the work ran on the provider's thread
    assert provider.keep_for_session().kind == "session"
    # the keychain answers at last: later calls reach it again
    backend.gate.set()
    assert wait_until(lambda: len(_keychain_threads()) <= before, WAIT)
    outcome = provider.set_key(OTHER_KEY).result(WAIT)
    assert outcome.kind == "stored" and backend.store[(SERVICE, ACCOUNT)] == OTHER_KEY


def test_a_store_that_times_out_is_undone_when_it_finally_lands(made):
    backend = _memory_keyring_class()()
    provider, _ = made(backend=backend, time_limit=0.2)
    backend.gate.clear()
    outcome = provider.set_key(TEST_KEY).result(WAIT)
    assert outcome.kind == "keychain_timeout" and outcome.session_only
    backend.gate.set()
    assert wait_until(lambda: backend.store == {}, WAIT)


def test_a_check_that_never_answers_is_abandoned_and_not_repeated(made):
    check = Checker()
    check.gate.clear()
    provider, backend = made(check=check, check_time_limit=0.2)
    assert provider.set_key(TEST_KEY).result(WAIT).kind == "check_failed"
    second = provider.set_key(TEST_KEY).result(WAIT)
    assert second.kind == "check_failed" and "has not finished" in second.message
    assert check.calls == 1 and backend.store == {}
    check.gate.set()
    assert wait_until(lambda: provider.set_key(TEST_KEY).result(WAIT).kind == "stored", WAIT)


def test_the_callers_thread_is_never_blocked(made):
    backend = _memory_keyring_class()()
    backend.gate.clear()
    provider, _ = made(backend=backend, time_limit=5)
    t0 = time.monotonic()
    future = provider.load()
    assert time.monotonic() - t0 < 2 and not future.done()
    backend.gate.set()
    assert future.result(WAIT).kind == "none"


def test_the_provider_feeds_the_key_guard(made, tmp_path):
    from cendat_gui.store.guard import KeyGuard
    from cendat_gui.store.jsonfile import StoreError

    provider, _ = made()
    guard = KeyGuard(provider.credentials)
    guard.check({"note": TEST_KEY}, "recipe")  # nothing held yet
    provider.set_key(TEST_KEY, remember=False).result(WAIT)
    with pytest.raises(StoreError):
        guard.check({"note": TEST_KEY}, "recipe")


def test_a_keychain_that_cannot_say_whether_it_is_usable_is_unavailable(made):
    class Broken:
        @property
        def priority(self):
            raise RuntimeError("no session bus")

    provider, _ = made(backend=Broken())
    outcome = provider.set_key(TEST_KEY).result(WAIT)
    assert outcome.kind == "keychain_unavailable" and outcome.session_only
