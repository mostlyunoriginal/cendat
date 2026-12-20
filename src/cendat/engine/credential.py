"""The API key, the redaction of text against it, and the token that cancels
a run or a blocking call.

A :class:`Credential` holds the key. It accepts 16 to 128 ASCII letters and
digits and refuses anything else when it is made, because a short or unusual
value would make ordinary replies look like echoes of it. It prevents
*accidental* disclosure: its ``repr`` and ``str`` are redacted; it cannot be
pickled, copied, re-initialised or turned into JSON; and no attribute, slot,
state hook or the default object protocol hands out the value. Only
:meth:`Credential.reveal`, which the transport calls when it builds a
request, returns it. It is not a boundary against code running in the same
process, which can always call ``reveal()``; an injected transport is inside
the trusted boundary.

A :class:`Redactor` holds the credentials in use and rewrites text against
all of them before the library logs or stores it.

A :class:`CancelToken` is a flag that any thread may set once. Waiting code
blocks on it with :meth:`CancelToken.wait`; code that waits on something else
registers a callback with :meth:`CancelToken.on_cancel`.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import re
import threading
import weakref
from typing import Any, Callable, Optional

from cendat.contracts import CredentialError, Issue

_KEY_RE = re.compile(r"[A-Za-z0-9]{16,128}")
REDACTED = "[redacted]"


class _Secret:
    """What a credential holds, kept outside the credential object itself."""

    __slots__ = ("key", "pattern")

    def __init__(self, key: str) -> None:
        self.key = key
        self.pattern = _pattern(key)


# The values live here, keyed by the credential object, so that nothing
# reachable from the object (slots, state, reduction) carries them.
_SECRETS: "weakref.WeakKeyDictionary[Credential, _Secret]" = weakref.WeakKeyDictionary()
_SECRETS_LOCK = threading.Lock()


def _pattern(key: str) -> "re.Pattern[str]":
    """A pattern matching ``key`` in any letter case, each character written
    plainly, percent-encoded (either hex case) or as a JSON ``\\u00XX``
    escape, in any mix. Its cost is linear in the text searched (at most the
    key's length of steps per position)."""
    parts = []
    for ch in key:
        forms = {ch.lower(), ch.upper()}
        alternatives = [re.escape(ch)]
        for c in sorted(forms):
            alternatives.append(f"%{ord(c):02x}")
            alternatives.append(f"\\\\u00{ord(c):02x}")
        parts.append("(?:" + "|".join(alternatives) + ")")
    return re.compile("".join(parts), re.IGNORECASE)


def _text_of(data: Any) -> Optional[str]:
    if isinstance(data, str):
        return data
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data).decode("latin-1")
    return None


class Credential:
    """An API key: 16 to 128 ASCII letters and digits.

    Anything else raises :class:`~cendat.contracts.CredentialError` with the
    code ``credential.invalid`` at once; the message never repeats the value.

    It prevents accidental disclosure (printing, logging, pickling, copying,
    serialising, attribute traversal); it is not a boundary against code in
    the same process. Equality is identity: two credentials holding the same
    key are told apart by :meth:`same_as`, which compares values in constant
    time without revealing them.
    """

    __slots__ = ("__weakref__",)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("Credential cannot be subclassed")

    def __init__(self, key: str) -> None:
        if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None:
            raise CredentialError(
                Issue(
                    code="credential.invalid",
                    message="An API key is 16 to 128 letters and digits.",
                    field="key",
                )
            )
        with _SECRETS_LOCK:
            if self in _SECRETS:
                raise TypeError("a Credential cannot be re-initialised")
            _SECRETS[self] = _Secret(key)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("a Credential is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a Credential is immutable")

    def __repr__(self) -> str:
        return f"Credential({REDACTED})"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

    def __reduce__(self) -> Any:
        raise TypeError("a Credential cannot be pickled")

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a Credential cannot be pickled")

    def __copy__(self) -> Any:
        raise TypeError("a Credential cannot be copied")

    def __deepcopy__(self, memo: Any) -> Any:
        raise TypeError("a Credential cannot be copied")

    def __getstate__(self) -> Any:
        raise TypeError("a Credential cannot be pickled")

    def __setstate__(self, state: Any) -> None:
        raise TypeError("a Credential cannot be unpickled")

    def __eq__(self, other: object) -> bool:
        return self is other

    def __hash__(self) -> int:
        return id(self)

    def _secret(self) -> _Secret:
        secret = _SECRETS.get(self)
        if secret is None:
            raise TypeError("this Credential was never initialised")
        return secret

    def reveal(self) -> str:
        """The key itself. For the transport only, when it builds a request."""
        return self._secret().key

    @property
    def length(self) -> int:
        """How many characters the key has: what a planner needs to size a
        URL (:class:`~cendat.contracts.planning.PlanningInputs`), never the
        key."""
        return len(self._secret().key)

    def same_as(self, other: Any) -> bool:
        """Whether ``other`` is a credential holding the same key. The values
        are compared in constant time and never returned."""
        if not isinstance(other, Credential):
            return False
        return hmac.compare_digest(self._secret().key.encode("ascii"), other._secret().key.encode("ascii"))

    def fingerprint(self, salt: bytes) -> bytes:
        """A keyed digest of the key (HMAC-SHA256 under ``salt``): lets an
        engine recognise the same key later without keeping it. Compare
        fingerprints with :func:`hmac.compare_digest`."""
        if not isinstance(salt, (bytes, bytearray)) or len(salt) < 16:
            raise ValueError("a fingerprint salt is at least 16 bytes")
        return hmac.new(bytes(salt), self._secret().key.encode("ascii"), hashlib.sha256).digest()

    def occurs_in(self, data: Any) -> bool:
        """Whether the key appears in ``data`` (text or bytes) in any letter
        case, plainly, percent-encoded (every byte or some, either hex case)
        or as JSON ``\\u`` escapes, in any mix."""
        text = _text_of(data)
        if text is None:
            return False
        return self._secret().pattern.search(text) is not None

    def redact(self, text: Any) -> Any:
        """``text`` with every occurrence of the key, in every form
        :meth:`occurs_in` finds, replaced by ``[redacted]``. Anything that is
        not text is returned unchanged."""
        if not isinstance(text, str):
            return text
        return self._secret().pattern.sub(REDACTED, text)


class Redactor:
    """The credentials in use, and text redacted against every one of them.

    :meth:`hold` adds a credential and returns the function that removes it
    again (holds are counted, so the same credential may be held by several
    runs). Safe to use from any thread.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: dict = {}  # id(credential) -> [credential, count]

    def hold(self, credential: Optional[Credential]) -> Callable[[], None]:
        if credential is None:
            return lambda: None
        if not isinstance(credential, Credential):
            raise TypeError("a Redactor holds Credential values")
        with self._lock:
            entry = self._held.setdefault(id(credential), [credential, 0])
            entry[1] += 1
        done = []

        def release() -> None:
            if done:
                return
            done.append(True)
            with self._lock:
                entry = self._held.get(id(credential))
                if entry is not None and entry[0] is credential:
                    entry[1] -= 1
                    if entry[1] <= 0:
                        del self._held[id(credential)]

        return release

    def clear(self) -> None:
        """Forget every credential."""
        with self._lock:
            self._held.clear()

    @property
    def count(self) -> int:
        """How many distinct credential objects are held."""
        with self._lock:
            return len(self._held)

    def _credentials(self) -> list:
        with self._lock:
            return [entry[0] for entry in self._held.values()]

    def redact(self, text: Any) -> Any:
        """``text`` redacted against every credential held."""
        if not isinstance(text, str):
            return text
        for credential in self._credentials():
            text = credential.redact(text)
        return text

    def occurs_in(self, data: Any) -> bool:
        return any(c.occurs_in(data) for c in self._credentials())

    def redact_issue(self, issue: Issue) -> Issue:
        """``issue`` with its message and value redacted."""
        message = self.redact(issue.message)
        value = self.redact(issue.value)
        if message == issue.message and value == issue.value:
            return issue
        return dataclasses.replace(issue, message=message, value=value)


class CancelToken:
    """A one-way flag: :meth:`cancel` sets it; :attr:`cancelled` reads it.

    Safe to use from any thread. The flag is set before any callback runs.
    Callbacks registered with :meth:`on_cancel` run once, on the thread that
    cancels (or at once, if the token is already cancelled), outside any
    lock. A callback that raises never stops the others or the cancellation:
    an ``Exception`` is ignored, and any other ``BaseException`` is raised
    again once every callback has run.
    """

    __slots__ = ("_event", "_lock", "_callbacks")

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._callbacks: list = []

    def __repr__(self) -> str:
        return f"CancelToken(cancelled={self.cancelled})"

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def cancel(self) -> None:
        """Set the flag, then run the callbacks. Safe to repeat."""
        self.cancel_deferred()()

    def cancel_deferred(self) -> Callable[[], None]:
        """Set the flag at once and return a function that runs the
        callbacks that were registered (once). For a caller that must not
        wait on callbacks, such as an engine that is closing."""
        with self._lock:
            if self._event.is_set():
                return lambda: None
            self._event.set()
            callbacks, self._callbacks = self._callbacks, []

        def run() -> None:
            taken = []
            while True:  # list.pop is atomic: each callback runs once, whoever calls
                try:
                    taken.append(callbacks.pop(0))
                except IndexError:
                    break
            _run_callbacks(taken)

        return run

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Block until cancelled or ``timeout`` seconds pass. Returns whether
        the token is cancelled."""
        return self._event.wait(timeout)

    def on_cancel(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Run ``callback`` when the token is cancelled. Returns a function that
        unregisters it."""
        with self._lock:
            if not self._event.is_set():
                self._callbacks.append(callback)

                def remove() -> None:
                    with self._lock:
                        try:
                            self._callbacks.remove(callback)
                        except ValueError:
                            pass

                return remove
        _run_callbacks([callback])
        return lambda: None


def _run_callbacks(callbacks: list) -> None:
    pending: Optional[BaseException] = None
    for callback in callbacks:
        try:
            callback()
        except Exception:  # noqa: BLE001 - a callback can never break cancellation
            pass
        except BaseException as exc:  # noqa: BLE001 - raised again after the rest have run
            if pending is None:
                pending = exc
    if pending is not None:
        raise pending
