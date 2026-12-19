"""Fetch the Census API dataset catalog over verified TLS. No Qt imports.

Cancellation is abandonment. ``FetchJob.run`` does the network I/O on a
daemon thread of its own and waits for whichever comes first: the download
finishing, ``cancel()``, or the time limit. On cancel or time-out it returns
at once (raising ``FetchCancelled`` / ``FetchTimedOut``) without waiting for a
blocked read. The abandoned thread is left to finish or to hit its read
timeout; whatever it produces is discarded, it never calls the progress
callback again, and it releases its connection when it ends. ``cancel()``
also tries to free the socket early, but nothing depends on that working.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import certifi
import requests

from . import __version__

CATALOG_URL = "https://api.census.gov/data.json"
CHUNK_SIZE = 64 * 1024
CONNECT_TIMEOUT = 10.0
# Bounds how long an abandoned download thread can stay blocked on one read.
READ_TIMEOUT = 15.0

# progress(bytes_received, total_bytes_or_None)
ProgressCallback = Callable[[int, "int | None"], None]


class FetchCancelled(Exception):
    """The job was cancelled before it finished."""


class FetchTimedOut(Exception):
    """The job ran past its overall time limit."""


class CatalogFormatError(ValueError):
    """The response was JSON but not a dataset catalog."""


@dataclass(frozen=True)
class FetchResult:
    dataset_count: int
    bytes_received: int
    seconds: float
    ca_bundle: str


def ca_bundle_path() -> str:
    """The certificate bundle used to verify TLS (certifi's, also when frozen)."""
    return certifi.where()


def count_datasets(document: object) -> int:
    if not isinstance(document, dict) or not isinstance(document.get("dataset"), list):
        raise CatalogFormatError("response has no 'dataset' list")
    return len(document["dataset"])


class _Abandoned(Exception):
    """Raised inside the download thread once the job no longer wants it."""


class FetchJob:
    """One cancellable download of the catalog. ``run`` may be called once."""

    def __init__(
        self,
        url: str = CATALOG_URL,
        *,
        time_limit: float | None = None,
        session: requests.Session | None = None,
        ca_bundle: str | None = None,
        chunk_size: int = CHUNK_SIZE,
        read_timeout: float = READ_TIMEOUT,
    ) -> None:
        self.url = url
        self.time_limit = time_limit
        self.ca_bundle = ca_bundle or ca_bundle_path()
        self._session = session
        self._chunk_size = chunk_size
        self._read_timeout = read_timeout
        self._cancel = threading.Event()
        self._wake = threading.Event()
        # Guards everything the download thread shares with the job. Reentrant,
        # so a progress callback may call cancel().
        self._lock = threading.RLock()
        self._closed = False  # set once run() has decided; the thread is then ignored
        self._started = False
        self._outcome: tuple[str, object] | None = None
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        """Ask the job to stop. Safe from any thread, more than once."""
        self._cancel.set()
        self._wake.set()
        with self._lock:
            sock = self._socket
        if sock is not None:
            _free_socket(sock)

    def run(self, progress: ProgressCallback | None = None) -> FetchResult:
        with self._lock:
            if self._started:
                raise RuntimeError("a FetchJob runs once; make a new one")
            self._started = True
        if self._cancel.is_set():
            self._close()
            raise FetchCancelled("cancelled")

        started = time.monotonic()
        thread = threading.Thread(
            target=self._download, args=(progress, started), name="cendat-fetch", daemon=True
        )
        self._thread = thread
        thread.start()

        expired = not self._wake.wait(self.time_limit)
        with self._lock:
            self._closed = True
            outcome = self._outcome
            sock = self._socket
        if self._cancel.is_set():
            raise FetchCancelled("cancelled")
        if expired or outcome is None:
            if sock is not None:
                _free_socket(sock)
            raise FetchTimedOut(f"no result within {self.time_limit:g} s")
        kind, value = outcome
        if kind == "error":
            raise value  # type: ignore[misc]
        return value  # type: ignore[return-value]

    def _close(self) -> None:
        with self._lock:
            self._closed = True

    # -- the download thread ------------------------------------------------------

    def _download(self, progress: ProgressCallback | None, started: float) -> None:
        session = self._session or requests.Session()
        response = None
        try:
            response = session.get(
                self.url,
                stream=True,
                timeout=(CONNECT_TIMEOUT, self._read_timeout),
                verify=self.ca_bundle,
                headers={"Accept": "application/json", "User-Agent": f"cendat-gui/{__version__}"},
            )
            with self._lock:
                if self._closed:
                    raise _Abandoned
                self._socket = _underlying_socket(response)
            response.raise_for_status()
            total = _content_length(response)
            body = bytearray()
            for chunk in response.iter_content(self._chunk_size):
                body += chunk
                position = _raw_position(response, len(body))
                # Holding the lock while reporting means no progress call can
                # still be running, or start, once run() has returned.
                with self._lock:
                    if self._closed:
                        raise _Abandoned
                    if progress is not None:
                        progress(position, total)
            result = FetchResult(
                dataset_count=count_datasets(json.loads(bytes(body))),
                bytes_received=len(body),
                seconds=round(time.monotonic() - started, 3),
                ca_bundle=self.ca_bundle,
            )
            self._finish(("ok", result))
        except _Abandoned:
            pass
        except Exception as exc:  # noqa: BLE001 - handed to run(), or discarded if abandoned
            self._finish(("error", exc))
        finally:
            with self._lock:
                self._socket = None
            if response is not None:
                try:
                    response.close()
                except Exception:  # noqa: BLE001
                    pass
            if self._session is None:
                session.close()

    def _finish(self, outcome: tuple[str, object]) -> None:
        with self._lock:
            if self._closed:
                return
            self._outcome = outcome
        self._wake.set()


def _free_socket(sock: socket.socket) -> None:
    """Best effort: make a blocked read return early.

    shutdown() wakes a blocked recv() on Linux and macOS. On Windows it often
    does not; closing the socket usually does. On POSIX the socket is not
    closed from this thread, because another thread is inside a call on its
    file descriptor and the number could be reused.
    """
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    if os.name == "nt":
        try:
            sock.close()
        except OSError:
            pass


def _content_length(response: requests.Response) -> int | None:
    value = response.headers.get("Content-Length")
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _raw_position(response: requests.Response, decoded: int) -> int:
    """Bytes read off the wire, comparable with Content-Length when compressed."""
    tell = getattr(response.raw, "tell", None)
    if callable(tell):
        try:
            return int(tell())
        except Exception:  # noqa: BLE001
            pass
    return decoded


def _underlying_socket(response: requests.Response) -> socket.socket | None:
    """The socket a streaming response reads from, when urllib3 exposes it."""
    raw = response.raw
    candidates = (
        lambda: raw._connection.sock,
        lambda: raw._fp.fp.raw._sock,
    )
    for get in candidates:
        try:
            sock = get()
        except AttributeError:
            continue
        if isinstance(sock, socket.socket):
            return sock
    return None
