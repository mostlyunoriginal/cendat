"""Store a secret in the system keychain through ``keyring``. No Qt imports.

Secrets never appear in return values other than ``read``, in exception
messages raised here, or in ``mask`` output.

**Only the system's own keychain.** ``keyring`` picks a backend from
outside the app (a configuration file, ``PYTHON_KEYRING_BACKEND``, another
installed package), and some backends are plain files. The app never asks
it to choose: :func:`native_backend` makes the native backend by class (the
macOS Keychain on macOS, the Windows Credential Manager on Windows). On any
other system, or when that class cannot be made, there is no keychain, and
the app offers "this session only" instead.

**One reconciliation point for late stores.** A store whose call outlives
its time limit is abandoned; when it lands later, :meth:`Keychain._reconcile`
decides what must be stored, under one lock: if nothing was asked of the
keychain since, the late value is removed (the caller was told it was not
saved), but only if it is still what is stored; if a newer store or delete
succeeded meanwhile, that newer outcome is put back if the late write
overwrote it. Nothing is deleted unconditionally.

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

import importlib
import logging
import sys
import threading
from typing import Any

import keyring.errors
from keyring.backend import KeyringBackend

from .limits import TimedOut, call_with_limit

SERVICE = "cendat-gui"
ACCOUNT = "census-api-key"
DOT = "\u2022"
TIME_LIMIT = 15.0
#: The native backend of each system the app supports, by class.
NATIVE = {
    "darwin": ("keyring.backends.macOS", "Keyring"),
    "win32": ("keyring.backends.Windows", "WinVaultKeyring"),
}

log = logging.getLogger("cendat_gui.keychain")


def _platform() -> str:
    return sys.platform


def native_backend_name(platform: str | None = None) -> str | None:
    """The qualified class name of the native backend for ``platform``, or
    None where the app has no keychain."""
    entry = NATIVE.get(_platform() if platform is None else platform)
    return None if entry is None else f"{entry[0]}.{entry[1]}"


def native_backend(platform: str | None = None) -> KeyringBackend:
    """The system's own keychain backend, made by class; never one ``keyring``
    would choose from its configuration. :class:`KeychainUnavailable`
    otherwise."""
    platform = _platform() if platform is None else platform
    entry = NATIVE.get(platform)
    if entry is None:
        raise KeychainUnavailable("the app keeps keys only in the macOS Keychain or the Windows Credential Manager")
    try:
        backend = getattr(importlib.import_module(entry[0]), entry[1])()
        if float(backend.priority) <= 0:
            raise RuntimeError("not usable here")
    except Exception as exc:  # noqa: BLE001 - any failure: no keychain
        raise KeychainUnavailable(f"the system keychain could not be opened ({type(exc).__name__})") from None
    return backend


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
        backend = backend or native_backend()
    except KeychainUnavailable as exc:
        return BackendStatus("none", False, str(exc))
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
        # The reconciliation point: which store or delete is the newest, and
        # what it left (per account) once it succeeded.
        self._gen_lock = threading.Lock()
        self._generation = 0
        self._desired: dict = {}  # account -> secret, or None after a delete
        self._reconcile_lock = threading.Lock()

    def _call(self, func, *, on_late_result=None):
        try:
            return call_with_limit(func, self.time_limit, name="cendat-keychain", on_late_result=on_late_result)
        except TimedOut:
            raise KeychainTimedOut(f"the keychain did not answer within {self.time_limit:g} s") from None

    def _discover(self) -> KeyringBackend:
        if self._backend is None:
            self._backend = native_backend()
        return self._backend

    def _next(self) -> int:
        with self._gen_lock:
            self._generation += 1
            return self._generation

    def _settled(self, generation: int, account: str, value: Any) -> None:
        """A store or delete of ``generation`` succeeded in time."""
        with self._gen_lock:
            if self._generation == generation:
                self._desired[account] = value

    def _reconcile(self, backend: Any, account: str, written: str, generation: int) -> None:
        """A store abandoned at its time limit has landed (on its own late
        thread). See the module docstring."""
        with self._reconcile_lock:
            try:
                current = backend.get_password(self.service, account)
                with self._gen_lock:
                    newest = self._generation
                    known = account in self._desired
                    desired = self._desired.get(account)
                if newest == generation:
                    if current == written:
                        backend.delete_password(self.service, account)
                elif known and current != desired:
                    if desired is None:
                        backend.delete_password(self.service, account)
                    else:
                        backend.set_password(self.service, account, desired)
            except Exception:  # noqa: BLE001 - nobody is waiting; never with the key
                log.warning("a late keychain write could not be reconciled")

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
        generation = self._next()

        def late(_result) -> None:
            self._reconcile(backend, account, secret, generation)

        try:
            self._call(lambda: backend.set_password(service, account, secret), on_late_result=late)
        except KeychainTimedOut:
            raise
        except Exception as exc:
            raise _wrap(exc, secret) from None
        self._settled(generation, account, secret)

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
        generation = self._next()
        try:
            self._call(lambda: backend.delete_password(self.service, account))
        except KeychainTimedOut:
            raise
        except keyring.errors.PasswordDeleteError:
            self._settled(generation, account, None)
            return False
        except Exception as exc:
            raise _wrap(exc) from None
        self._settled(generation, account, None)
        return True


def _wrap(exc: Exception, secret: str | None = None) -> Exception:
    message = str(exc)
    if secret:
        message = message.replace(secret, "***")
    kind = KeychainUnavailable if isinstance(exc, keyring.errors.NoKeyringError) else KeychainError
    return kind(f"{type(exc).__name__}: {message}")
