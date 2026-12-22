"""Store a secret in the system keychain through ``keyring``. No Qt imports.

Secrets never appear in return values other than ``read``, in exception
messages raised here, or in ``mask`` output.

No call here can block its caller for longer than the keychain's time limit.
A system keychain may wait for a prompt nobody can answer (on macOS, an
unlock or "allow access" dialog when there is no user session to show it in).
Every backend call therefore runs through ``limits.call_with_limit``: after
``time_limit`` seconds the caller gets ``KeychainTimedOut`` and the call is
abandoned. A store that completes after its caller gave up is deleted again,
best effort, so a value the user was told was not saved does not linger.
"""

from __future__ import annotations

from dataclasses import dataclass

import keyring
import keyring.errors
from keyring.backend import KeyringBackend

from .limits import TimedOut, call_with_limit

SERVICE = "cendat-gui"
ACCOUNT = "census-api-key"
DOT = "\u2022"
TIME_LIMIT = 15.0


class KeychainUnavailable(Exception):
    """No usable keychain backend on this system."""


class KeychainError(Exception):
    """The keychain backend refused or failed an operation."""


class KeychainTimedOut(Exception):
    """The keychain did not answer within the time limit."""


@dataclass(frozen=True)
class BackendStatus:
    name: str
    usable: bool
    reason: str | None = None
    timed_out: bool = False


def backend_status(backend: KeyringBackend | None = None) -> BackendStatus:
    try:
        backend = backend or keyring.get_keyring()
    except Exception as exc:  # noqa: BLE001 - discovery itself can fail
        return BackendStatus("none", False, f"{type(exc).__name__}: {exc}")
    name = f"{type(backend).__module__}.{type(backend).__name__}"
    try:
        priority = float(backend.priority)
    except Exception as exc:  # noqa: BLE001 - a backend that cannot say is not one to use
        return BackendStatus(name, False, f"the keychain backend could not be queried ({type(exc).__name__})")
    if priority <= 0:
        return BackendStatus(name, False, "no system keychain backend was found")
    return BackendStatus(name, True)


def mask(secret: str | None) -> str:
    """Dots plus the length; never any character of the secret."""
    if not secret:
        return "(nothing stored)"
    return f"{DOT * 8} ({len(secret)} characters)"


class Keychain:
    def __init__(
        self,
        backend: KeyringBackend | None = None,
        service: str = SERVICE,
        time_limit: float = TIME_LIMIT,
    ) -> None:
        self._backend = backend
        self.service = service
        self.time_limit = time_limit

    def _call(self, func, *, on_late_result=None):
        try:
            return call_with_limit(func, self.time_limit, name="cendat-keychain", on_late_result=on_late_result)
        except TimedOut:
            raise KeychainTimedOut(f"the keychain did not answer within {self.time_limit:g} s") from None

    def _discover(self) -> KeyringBackend:
        if self._backend is None:
            self._backend = keyring.get_keyring()
        return self._backend

    def status(self) -> BackendStatus:
        try:
            return self._call(lambda: backend_status(self._discover()))
        except KeychainTimedOut as exc:
            return BackendStatus("unknown", False, str(exc), timed_out=True)
        except Exception as exc:  # noqa: BLE001
            return BackendStatus("none", False, f"{type(exc).__name__}: {exc}")

    def _require(self) -> KeyringBackend:
        status = self.status()
        if status.timed_out:
            raise KeychainTimedOut(status.reason)
        if not status.usable:
            raise KeychainUnavailable(status.reason or "no usable keychain")
        return self._discover()

    def store(self, secret: str, account: str = ACCOUNT) -> None:
        if not secret:
            raise ValueError("nothing to store")
        backend = self._require()
        service = self.service

        def undo(_result) -> None:
            backend.delete_password(service, account)

        try:
            self._call(lambda: backend.set_password(service, account, secret), on_late_result=undo)
        except KeychainTimedOut:
            raise
        except Exception as exc:
            raise _wrap(exc, secret) from None

    def read(self, account: str = ACCOUNT) -> str | None:
        backend = self._require()
        try:
            return self._call(lambda: backend.get_password(self.service, account))
        except KeychainTimedOut:
            raise
        except Exception as exc:
            raise _wrap(exc) from None

    def delete(self, account: str = ACCOUNT) -> bool:
        """Delete the entry; False if there was none."""
        backend = self._require()
        try:
            self._call(lambda: backend.delete_password(self.service, account))
        except KeychainTimedOut:
            raise
        except keyring.errors.PasswordDeleteError:
            return False
        except Exception as exc:
            raise _wrap(exc) from None
        return True


def _wrap(exc: Exception, secret: str | None = None) -> Exception:
    message = str(exc)
    if secret:
        message = message.replace(secret, "***")
    kind = KeychainUnavailable if isinstance(exc, keyring.errors.NoKeyringError) else KeychainError
    return kind(f"{type(exc).__name__}: {message}")
