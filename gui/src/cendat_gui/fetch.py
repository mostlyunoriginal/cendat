"""Fetch the Census API dataset catalog over verified TLS. No Qt imports.

``FetchJob.run`` blocks; call it from a worker thread. ``FetchJob.cancel`` may
be called from any other thread. Once the response has started it takes
effect at once: the socket is shut down under a blocked read. While the
connection is still being made it takes effect when the connect returns or
times out (at most CONNECT_TIMEOUT seconds); the window does not wait for that.
"""

from __future__ import annotations

import json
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


class FetchJob:
    """One cancellable download of the catalog."""

    def __init__(
        self,
        url: str = CATALOG_URL,
        *,
        time_limit: float | None = None,
        session: requests.Session | None = None,
        ca_bundle: str | None = None,
        chunk_size: int = CHUNK_SIZE,
    ) -> None:
        self.url = url
        self.time_limit = time_limit
        self.ca_bundle = ca_bundle or ca_bundle_path()
        self._session = session
        self._chunk_size = chunk_size
        self._cancel = threading.Event()
        self._expired = threading.Event()
        self._lock = threading.Lock()
        self._response: requests.Response | None = None
        self._socket: socket.socket | None = None

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        """Ask the job to stop. Safe to call from any thread, more than once."""
        self._cancel.set()
        with self._lock:
            sock = self._socket
        if sock is not None:
            # close() alone does not wake a thread blocked in recv(); shutdown() does.
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _expire(self) -> None:
        self._expired.set()
        self.cancel()

    def _check(self) -> None:
        if self._expired.is_set():
            raise FetchTimedOut(f"no result within {self.time_limit:g} s")
        if self._cancel.is_set():
            raise FetchCancelled("cancelled")

    def run(self, progress: ProgressCallback | None = None) -> FetchResult:
        started = time.monotonic()
        timer = None
        if self.time_limit is not None:
            timer = threading.Timer(self.time_limit, self._expire)
            timer.daemon = True
            timer.start()
        session = self._session or requests.Session()
        try:
            return self._run(session, progress, started)
        except (FetchCancelled, FetchTimedOut):
            raise
        except Exception:
            # Closing the response under a blocked read surfaces as an
            # arbitrary I/O error; report it as what it is.
            self._check()
            raise
        finally:
            if timer is not None:
                timer.cancel()
            with self._lock:
                response, self._response = self._response, None
                self._socket = None
            if response is not None:
                response.close()
            if self._session is None:
                session.close()

    def _run(self, session: requests.Session, progress, started: float) -> FetchResult:
        self._check()
        response = session.get(
            self.url,
            stream=True,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            verify=self.ca_bundle,
            headers={
                "Accept": "application/json",
                "User-Agent": f"cendat-gui/{__version__}",
            },
        )
        with self._lock:
            self._response = response
            self._socket = _underlying_socket(response)
        self._check()
        response.raise_for_status()

        total = _content_length(response)
        body = bytearray()
        for chunk in response.iter_content(self._chunk_size):
            self._check()
            body += chunk
            if progress is not None:
                progress(_raw_position(response, len(body)), total)
        self._check()
        count = count_datasets(json.loads(bytes(body)))
        return FetchResult(
            dataset_count=count,
            bytes_received=len(body),
            seconds=round(time.monotonic() - started, 3),
            ca_bundle=self.ca_bundle,
        )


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
