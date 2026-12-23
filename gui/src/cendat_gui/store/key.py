"""The Census API key: :class:`CredentialProvider`, the only code that
touches the stored key. No Qt imports.

* **Store** in the system keychain (through :mod:`cendat_gui.keychain`)
  under one service name, and only after one checking request accepted it.
  The request is a callable given to the provider (``check(credential) ->
  bool``), so nothing here goes to the network.
* **Replace** is a store over the old one; it takes effect for what asks
  for :attr:`CredentialProvider.credential` afterwards (a run that started
  keeps the :class:`~cendat.engine.Credential` it was given).
* **Delete** removes it from the keychain and from memory.
* **Keychain unavailable, access denied, or not answering** is said plainly
  (:class:`KeyOutcome`), with "this session only" offered
  (:meth:`CredentialProvider.keep_for_session`): the key is then held in
  memory and gone at exit. There is **never** a fallback to a file.
* **No key is read from the environment** (``CENSUS_API_KEY`` is the
  generated script's, not the app's).

**Threads.** Every operation runs on the provider's one worker thread and
returns a :class:`concurrent.futures.Future` at once, so the window's
thread never waits on a keychain. Each keychain call has the keychain's
time limit (:class:`~cendat_gui.keychain.Keychain` abandons a call that
does not answer). A keychain that never answers does not cost a thread per
try: while an abandoned call is still outstanding, later operations do not
call the keychain again and answer at once that it is not responding. The
checking request is guarded the same way. The worker and abandoned calls
are daemon threads, so none keeps the app from exiting.

The key never appears in a message, an outcome or an exception raised
here.
"""

from __future__ import annotations

import inspect
import queue
import threading
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any

from cendat.contracts import CredentialError
from cendat.engine import Credential

from ..keychain import TIME_LIMIT, Keychain, KeychainError, KeychainTimedOut, KeychainUnavailable, native_backend
from ..limits import TimedOut, call_with_limit

CHECK_TIME_LIMIT = 60.0

# Where the key is now.
NONE = "none"
KEYCHAIN = "keychain"
SESSION = "session"


@dataclass(frozen=True)
class KeyOutcome:
    """What an operation did, in words for the user.

    ``kind``: ``loaded``, ``none``, ``stored``, ``session``, ``deleted``,
    ``refused`` (the API refused the key), ``invalid`` (not a key's
    shape), ``check_failed`` (the check could not be made),
    ``keychain_unavailable``, ``keychain_denied``, ``keychain_timeout``,
    ``keychain_busy`` (an earlier call is still unanswered).
    ``where`` is where the key is now (``none``, ``keychain``,
    ``session``). ``session_only`` is True when "use for this session
    only" is the way on (:meth:`CredentialProvider.keep_for_session`)."""

    kind: str
    message: str
    where: str
    session_only: bool = False

    @property
    def ok(self) -> bool:
        return self.kind in ("loaded", "none", "stored", "session", "deleted")


class _Tracked:
    """The keychain backend, with the calls into it that have not returned
    counted. Not a ``KeyringBackend`` subclass: those register themselves
    with ``keyring``. The real backend is found lazily, inside the first
    call (looking it up can block too)."""

    def __init__(self, backend: Any = None, discover: Callable[[], Any] | None = None) -> None:
        self._backend = backend
        self._discover = discover
        self._lock = threading.Lock()
        self._in_flight = 0

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def _call(self, func: Callable[[Any], Any]) -> Any:
        with self._lock:
            self._in_flight += 1
        try:
            if self._backend is None:
                if self._discover is None:
                    # The system's own keychain only, made by class: never
                    # the backend ``keyring`` would pick from its settings.
                    self._backend = native_backend()
                else:
                    self._backend = self._discover()
            return func(self._backend)
        finally:
            with self._lock:
                self._in_flight -= 1

    @property
    def priority(self) -> Any:
        return self._call(lambda b: b.priority)

    def set_password(self, service: str, username: str, password: str) -> None:
        self._call(lambda b: b.set_password(service, username, password))

    def get_password(self, service: str, username: str) -> Any:
        return self._call(lambda b: b.get_password(service, username))

    def delete_password(self, service: str, username: str) -> None:
        self._call(lambda b: b.delete_password(service, username))


_STOP = object()


def _takes_cancel(check: Callable[..., Any]) -> bool:
    """Whether ``check`` takes a ``cancel`` keyword, by its signature."""
    try:
        parameters = inspect.signature(check).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "cancel" and p.kind in (p.KEYWORD_ONLY, p.POSITIONAL_OR_KEYWORD) for p in parameters) or any(
        p.kind == p.VAR_KEYWORD for p in parameters)


class CredentialProvider:
    """See the module docstring. ``backend`` is the keyring backend (the
    system's when None; tests pass an in-memory one); ``check`` is the one
    request that checks a key (True accepted, False refused; an exception
    means it could not be made). A ``check`` whose signature takes a
    ``cancel`` keyword is given the dialog's cancel token, so that a
    cancelled dialog ends the request at once; one that does not is called
    with the key alone."""

    def __init__(self, check: Callable[[Credential], bool], *, backend: Any = None,
                 time_limit: float = TIME_LIMIT, check_time_limit: float = CHECK_TIME_LIMIT) -> None:
        self._check = check
        self._check_takes_cancel = _takes_cancel(check)
        self._check_time_limit = check_time_limit
        self._backend = _Tracked(backend)
        self._keychain = Keychain(backend=self._backend, time_limit=time_limit)
        self._lock = threading.Lock()
        self._credential: Credential | None = None
        self._where = NONE
        self._pending: Credential | None = None  # checked, not stored: offered for the session only
        self._seen: list[Credential] = []  # every key held in this process, for the key guard
        self._checks_in_flight = 0
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._worker = threading.Thread(target=self._work, name="cendat-key", daemon=True)
        self._worker.start()

    # ---------------------------------------------------------- state

    @property
    def credential(self) -> Credential | None:
        """The key to give a run started now, or None."""
        with self._lock:
            return self._credential

    @property
    def where(self) -> str:
        with self._lock:
            return self._where

    def credentials(self) -> tuple[Credential, ...]:
        """Every key held in this process (current, replaced, pending): what
        the app's files are checked against before they are written."""
        with self._lock:
            return tuple(self._seen)

    def _hold(self, credential: Credential) -> None:
        if not any(credential.same_as(c) for c in self._seen):
            self._seen.append(credential)

    # ---------------------------------------------------------- the worker

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is _STOP:
                return
            func, future = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(func())
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                future.set_exception(exc)

    def _submit(self, func: Callable[[], KeyOutcome]) -> Future:
        future: Future = Future()
        self._queue.put((func, future))
        return future

    def close(self) -> None:
        """Stop the worker after the operations already asked for."""
        self._queue.put(_STOP)

    # ---------------------------------------------------------- keychain calls

    def _keychain_call(self, func: Callable[[], Any]) -> tuple[Any, KeyOutcome | None]:
        """``func()`` against the keychain, or the outcome that says why not."""
        where = self.where
        # Keychain._call (through limits.call_with_limit) starts a thread per
        # call and abandons one that does not answer; that is left as it is.
        # The bound is here: while any abandoned call has not returned, the
        # keychain is not called again, so at most one call (status, then the
        # operation) is outstanding at a time.
        if self._backend.in_flight:
            return None, KeyOutcome(
                "keychain_busy",
                "The system keychain has not answered an earlier request. You can use the key for this session only, "
                "or try again later.",
                where,
                True,
            )
        try:
            return func(), None
        except KeychainTimedOut:
            return None, KeyOutcome(
                "keychain_timeout",
                "The system keychain did not answer (it may be waiting for a prompt). You can use the key for this "
                "session only.",
                where,
                True,
            )
        except KeychainUnavailable:
            return None, KeyOutcome(
                "keychain_unavailable",
                "There is no system keychain the app can use on this computer. You can use the key for this session only; "
                "it will not be saved to a file.",
                where,
                True,
            )
        except KeychainError:
            return None, KeyOutcome(
                "keychain_denied",
                "The system keychain refused access. You can use the key for this session only; it will not be saved "
                "to a file.",
                where,
                True,
            )

    # ---------------------------------------------------------- operations

    def load(self) -> Future:
        """Read the stored key at start. Never from the environment."""
        return self._submit(self._load)

    def _load(self) -> KeyOutcome:
        if self.where == SESSION:
            return KeyOutcome("session", "The key is held for this session only.", SESSION)
        value, problem = self._keychain_call(self._keychain.read)
        if problem is not None:
            return KeyOutcome(problem.kind, problem.message, self.where, False)
        if value is None:
            return KeyOutcome("none", "No key is stored. Browsing works without one; a run asks for it.", self.where)
        try:
            credential = Credential(value)
        except CredentialError:
            return KeyOutcome("invalid", "The key stored in the system keychain is not a valid key. Enter it again.", self.where)
        finally:
            value = None
        with self._lock:
            self._credential = credential
            self._where = KEYCHAIN
            self._hold(credential)
        return KeyOutcome("loaded", "A key is stored in the system keychain.", KEYCHAIN)

    def set_key(self, text: str, *, remember: bool = True, cancel: Any = None) -> Future:
        """Check a key entered by the user, then store it in the keychain
        (``remember``) or hold it for this session only. ``cancel`` (a
        :class:`~cendat.engine.CancelToken`) is the dialog's: once it is
        cancelled the operation keeps nothing (see :meth:`_set_key`)."""
        return self._submit(lambda: self._set_key(text, remember, cancel))

    @staticmethod
    def _cancelled(cancel: Any) -> bool:
        return cancel is not None and bool(cancel.cancelled)

    def _set_key(self, text: str, remember: bool, cancel: Any = None) -> KeyOutcome:
        """A cancel is a real outcome: a check that answers after its dialog
        was cancelled keeps nothing; a store that completes after it is
        undone (the key stored before, if any, is put back); the key is not
        held, not used and not offered for the session."""
        if self._cancelled(cancel):
            return self._cancel_outcome()
        try:
            credential = Credential(text.strip() if isinstance(text, str) else text)
        except CredentialError:
            return KeyOutcome("invalid", "That is not a Census API key: a key is 40 letters and digits.", self.where)
        refused = self._run_check(credential, cancel)
        if self._cancelled(cancel):
            return self._cancel_outcome()
        if refused is not None:
            return refused
        if not remember:
            with self._lock:
                self._hold(credential)
            return self._use(credential, SESSION)
        with self._lock:
            previous = self._credential if self._where == KEYCHAIN else None
        _, problem = self._keychain_call(lambda: self._keychain.store(credential.reveal()))
        if self._cancelled(cancel):
            if problem is None:
                self._undo_store(previous)
            return self._cancel_outcome()
        with self._lock:
            self._hold(credential)
        if problem is not None:
            with self._lock:
                self._pending = credential
            if problem.kind == "keychain_timeout":
                return KeyOutcome(
                    "keychain_timeout",
                    "The system keychain did not answer in time, so the key may or may not have been saved; check "
                    "Settings later. You can use the key for this session only.",
                    problem.where,
                    True,
                )
            return problem
        return self._use(credential, KEYCHAIN)

    def _undo_store(self, previous: Credential | None) -> None:
        """Take back a store the user cancelled: the key stored before is put
        back, or the entry removed."""
        if previous is not None:
            self._keychain_call(lambda: self._keychain.store(previous.reveal()))
        else:
            self._keychain_call(self._keychain.delete)

    def _cancel_outcome(self) -> KeyOutcome:
        return KeyOutcome("cancelled", "Cancelled: the key was not kept.", self.where)

    def _use(self, credential: Credential, where: str) -> KeyOutcome:
        with self._lock:
            self._credential = credential
            self._where = where
            self._pending = None
        if where == KEYCHAIN:
            return KeyOutcome("stored", "The key was checked and stored in the system keychain.", KEYCHAIN)
        return KeyOutcome("session", "The key was checked and will be used until the app closes; it is not saved.", SESSION)

    def _run_check(self, credential: Credential, cancel: Any = None) -> KeyOutcome | None:
        with self._lock:
            if self._checks_in_flight:
                return KeyOutcome("check_failed", "An earlier check of a key has not finished. Try again in a moment.", self._where)
            self._checks_in_flight += 1
        released = threading.Event()

        def release(*_: Any) -> None:
            if not released.is_set():
                released.set()
                with self._lock:
                    self._checks_in_flight -= 1

        def check() -> Any:
            try:
                if self._check_takes_cancel:
                    return self._check(credential, cancel=cancel)
                return self._check(credential)
            finally:
                release()

        try:
            accepted = call_with_limit(check, self._check_time_limit, name="cendat-key-check")
        except TimedOut:
            return KeyOutcome("check_failed", "The Census API did not answer the check of the key. Try again later.", self.where)
        except Exception as exc:  # noqa: BLE001 - any failure of the check: said plainly, never with the key
            return KeyOutcome("check_failed", f"The key could not be checked ({type(exc).__name__}). Try again later.", self.where)
        if accepted is not True:
            return KeyOutcome("refused", "The Census API refused this key. Check it and enter it again.", self.where)
        return None

    def keep_for_session(self) -> KeyOutcome:
        """Use the key that was checked but could not be stored, for this
        session only (held in memory; never written)."""
        with self._lock:
            credential = self._pending
        if credential is None:
            return KeyOutcome("none", "There is no checked key waiting to be used.", self.where)
        return self._use(credential, SESSION)

    def delete(self) -> Future:
        """Remove the key from the keychain and from memory."""
        return self._submit(self._delete)

    def _delete(self) -> KeyOutcome:
        with self._lock:
            self._credential = None
            self._pending = None
            self._where = NONE
        _, problem = self._keychain_call(self._keychain.delete)
        if problem is not None:
            return KeyOutcome(problem.kind, "The key is no longer used, but the system keychain could not be reached to "
                                            "remove it: " + problem.message.split(". ")[0] + ".", NONE)
        return KeyOutcome("deleted", "The key was removed.", NONE)
