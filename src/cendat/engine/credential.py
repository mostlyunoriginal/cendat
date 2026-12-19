"""The API key, and the token that cancels a run or a blocking call.

A :class:`Credential` holds the key. It accepts 16 to 128 ASCII letters and
digits and refuses anything else when it is made, because a short or unusual
value would make ordinary replies look like echoes of it. Its ``repr`` and
``str`` are redacted; it cannot be pickled, copied or turned into JSON; and
it hands its value only to :meth:`Credential.reveal`, which the transport
calls when it builds a request. An injected transport is inside the trusted
boundary.

A :class:`CancelToken` is a flag that any thread may set once. Waiting code
blocks on it with :meth:`CancelToken.wait`; code that waits on something else
registers a callback with :meth:`CancelToken.on_cancel`.
"""

from __future__ import annotations

import re
import threading
import urllib.parse
from typing import Any, Callable, Optional

from cendat.contracts import CredentialError, Issue

_KEY_RE = re.compile(r"[A-Za-z0-9]{16,128}")
REDACTED = "[redacted]"


class Credential:
    """An API key: 16 to 128 ASCII letters and digits.

    Anything else raises :class:`~cendat.contracts.CredentialError` with the
    code ``credential.invalid`` at once; the message never repeats the value.
    """

    __slots__ = ("__key",)

    def __init__(self, key: str) -> None:
        if not isinstance(key, str) or _KEY_RE.fullmatch(key) is None:
            raise CredentialError(
                Issue(
                    code="credential.invalid",
                    message="An API key is 16 to 128 letters and digits.",
                    field="key",
                )
            )
        object.__setattr__(self, "_Credential__key", key)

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

    def __eq__(self, other: object) -> bool:
        return self is other

    def __hash__(self) -> int:
        return id(self)

    def reveal(self) -> str:
        """The key itself. For the transport only, when it builds a request."""
        return self.__key

    def _forms(self) -> tuple:
        key = self.__key
        return tuple(dict.fromkeys((key, urllib.parse.quote(key, safe=""))))

    def occurs_in(self, data: Any) -> bool:
        """Whether the key appears in ``data`` (text or bytes), ignoring case,
        plain or percent-encoded."""
        if isinstance(data, (bytes, bytearray, memoryview)):
            haystack = bytes(data).lower()
            return any(form.lower().encode("ascii") in haystack for form in self._forms())
        if isinstance(data, str):
            haystack = data.lower()
            return any(form.lower() in haystack for form in self._forms())
        return False

    def redact(self, text: str) -> str:
        """``text`` with every occurrence of the key, in any case, plain or
        percent-encoded, replaced by ``[redacted]``."""
        if not isinstance(text, str):
            return text
        for form in self._forms():
            text = re.sub(re.escape(form), REDACTED, text, flags=re.IGNORECASE)
        return text


class CancelToken:
    """A one-way flag: :meth:`cancel` sets it; :attr:`cancelled` reads it.

    Safe to use from any thread. Callbacks registered with :meth:`on_cancel`
    run once, on the thread that cancels (or at once, if the token is
    already cancelled), outside any lock; an exception from one is ignored.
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
        """Set the flag. Returns at once; safe to repeat."""
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001 - a callback can never break cancellation
                pass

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
        try:
            callback()
        except Exception:  # noqa: BLE001
            pass
        return lambda: None
