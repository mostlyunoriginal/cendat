"""The fake Census services behind ``requests``: the real transport's code
run against them in memory, with no socket.

:class:`FakeCensusAdapter` is a ``requests`` transport adapter (a
``requests.adapters.BaseAdapter``). Mounted on a session, it is where a
prepared request goes instead of the network: it records what arrived
(:class:`Seen`: the URL, the headers, the certificate, proxy and timeout
settings), hands the request to a service (a function from an
:class:`~cendat.testing.fake_api.HttpRequest` to an
:class:`~cendat.testing.fake_api.HttpResponse`, by default a
:class:`~cendat.testing.fake_api.FakeCensusAPI`), and returns the answer as
a real ``requests.Response``, built as ``requests``' own adapter builds
one (``HTTPAdapter.build_response``, so a ``Set-Cookie`` lands in the
response's cookie jar as it does in real life), whose raw body is a
``urllib3`` response over a body that behaves as a socket file does
(``read(n)`` gives ``n`` bytes or all that is left; ``read1(n)`` gives what
has arrived, at most ``chunk_size`` bytes), with a ``Content-Length``,
optionally compressed (``encoding``: ``"gzip"`` or ``"deflate"``, with its
``Content-Encoding``), so the client's streaming read, its decompression
and its ceiling on reply bytes run for real.

It adds what a network does that the fake services cannot say
(:class:`NetworkFault`, :data:`NETWORK_FAULTS`):

==================  ========================================================
``refused``         the connection cannot be made (a connection error)
``connect_timeout`` the connection is not made in time
``read_timeout``    no bytes for too long: before the headers (``after``
                    None), or after ``after`` bytes of the body
``cut_short``       the connection ends after ``after`` bytes of a body
                    whose ``Content-Length`` promised more
``redirect``        HTTP 302 to ``location``, with a small body
``set_cookie``      the true answer with a ``Set-Cookie`` header
``expanding``       HTTP 200, gzip-encoded: a small body that expands to
                    ``size`` bytes
``after_close``     the true answer, sent only once the adapter is closed
                    (the transport's ``close``), or after ``wait`` seconds
``gate``            held until ``gate`` (a ``threading.Event``) is set, or
                    ``wait`` seconds pass; then the true answer
``answer``          the response ``response`` instead of the true one
==================  ========================================================

:func:`http_transport` makes an
:class:`~cendat.engine.http.HttpTransport` whose sessions are mounted on
one such adapter.

**The acceptance exercise over HTTP.** :class:`HttpFakeTransport` is the
:class:`~cendat.testing.transport.FakeTransport` of the exercise (its faults,
barriers, trace and wire are those of the fake transport) whose sends go
through a real :class:`~cendat.engine.http.HttpTransport` mounted on the
adapter: the engine calls ``send``; the transport builds, checks and
prepares the request and hands it to the adapter; the adapter asks the fake
services, where a scripted fault answers or holds as it does in the fake
transport (a hold whose send passes its deadline on the clock ends as a
read timeout); the transport reads, decompresses and decodes the response.
The send's trace (which run, work and attempt, and whether a data request
is a lookup) reaches the fault layer beside the request, on the sending
thread, never in it: nothing of it is sent. :class:`HttpHarness` is the
:class:`~cendat.testing.ReferenceHarness` whose engines are given that
transport.
"""

from __future__ import annotations

import gzip
import http.client
import io
import socket
import threading
import zlib
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

import requests
import urllib3

from cendat.contracts.transport import cancelled_reply
from cendat.engine.http import HttpTransport
from cendat.engine.replies import decode_reply

from .fake_api import FakeCensusAPI, HttpRequest, HttpResponse
from .harness import TEST_KEY
from .reference_harness import ReferenceHarness
from .transport import FakeTransport
from .world import World

__all__ = [
    "NETWORK_FAULTS",
    "FakeCensusAdapter",
    "HttpFakeTransport",
    "HttpHarness",
    "NetworkFault",
    "Seen",
    "http_transport",
]

NETWORK_FAULTS = ("refused", "connect_timeout", "read_timeout", "cut_short", "redirect", "set_cookie", "expanding",
                  "after_close", "gate", "answer")
#: How long, in real seconds, a hold waits at most by default: a safety net
#: for a test that forgets to release it.
SAFETY_NET = 30.0


@dataclass
class NetworkFault:
    """A fault of the network for the requests that match: ``match`` (a
    function of the URL, or None for every request); the next ``times``
    matching requests, or every one when None. See :data:`NETWORK_FAULTS`
    for ``kind`` and what the other fields mean to each."""

    kind: str
    match: Optional[Callable[[str], bool]] = None
    times: Optional[int] = None
    after: Optional[int] = None
    location: str = "https://example.org/elsewhere"
    cookie: str = "session=abc123; Domain=.census.gov; Path=/"
    size: int = 64 * 1024 * 1024
    wait: float = SAFETY_NET
    gate: Optional[threading.Event] = None
    response: Optional[HttpResponse] = None
    hits: int = 0

    def __post_init__(self) -> None:
        if self.kind not in NETWORK_FAULTS:
            raise ValueError(f"NetworkFault.kind is one of {NETWORK_FAULTS}")
        if self.kind == "answer" and not isinstance(self.response, HttpResponse):
            raise ValueError("an 'answer' fault gives its HttpResponse")
        if self.kind == "gate" and self.gate is None:
            self.gate = threading.Event()


@dataclass(frozen=True)
class Seen:
    """A request as it reached the adapter: the evidence of what was sent.
    ``index``: its send's place in the services' trace
    (:meth:`~cendat.testing.transport.FakeTransport.sends`); None where no
    such trace was made of it."""

    url: str
    method: str
    headers: tuple
    verify: Any
    cert: Any
    proxies: Any
    timeout: Any
    stream: bool
    index: Optional[int] = None


class _Body(io.RawIOBase):
    """A response body as a socket file gives it: ``read(n)`` gives ``n``
    bytes or all that is left, as a buffered socket file waits for them;
    ``read1(n)`` gives what has arrived, at most ``chunk`` bytes. After
    ``stop`` bytes, a timeout (``timeout``) or the end."""

    def __init__(self, data: bytes, chunk: int, *, stop: Optional[int] = None, timeout: bool = False) -> None:
        super().__init__()
        self._data = data
        self._at = 0
        self._chunk = max(1, chunk)
        self._stop = len(data) if stop is None else min(stop, len(data))
        self._timeout = timeout

    def readable(self) -> bool:
        return True

    def _take(self, amt: Optional[int], most: int) -> bytes:
        if self.closed:
            return b""
        if self._at >= self._stop:
            if self._timeout and self._stop < len(self._data):
                raise socket.timeout("timed out")
            return b""
        left = self._stop - self._at
        size = min(most, left if amt is None or amt < 0 else min(amt, left))
        out = self._data[self._at:self._at + size]
        self._at += len(out)
        return out

    def read(self, amt: int = -1) -> bytes:
        return self._take(amt, len(self._data))

    def read1(self, amt: int = -1) -> bytes:
        return self._take(amt, self._chunk)

    def readinto(self, b: Any) -> int:  # pragma: no cover - urllib3 calls read() or read1()
        out = self.read(len(b))
        b[:len(out)] = out
        return len(out)


class _Original:
    """What ``urllib3`` keeps of the ``http.client`` response it wraps, as
    ``requests`` reads it: the header message (its cookie extraction reads
    ``Set-Cookie`` there), and whether the body is closed."""

    def __init__(self, pairs: list, body: _Body) -> None:
        self.msg = http.client.HTTPMessage()
        for name, value in pairs:
            self.msg[name] = value
        self._body = body
        self._method = "GET"

    def isclosed(self) -> bool:
        return self._body.closed

    def close(self) -> None:
        self._body.close()


_EXPANDING: dict = {}


def _expanding(size: int) -> bytes:
    """A gzip body that expands to ``size`` bytes of JSON (a list holding
    only spaces), compressed a piece at a time so that its expanded form is
    never held here."""
    if size not in _EXPANDING:
        packer = zlib.compressobj(9, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
        parts = [packer.compress(b"[")]
        piece = b" " * (1024 * 1024)
        left = max(0, size - 2)
        while left:
            parts.append(packer.compress(piece[:min(left, len(piece))]))
            left -= min(left, len(piece))
        parts.append(packer.compress(b"]"))
        parts.append(packer.flush())
        _EXPANDING[size] = b"".join(parts)
    return _EXPANDING[size]


def _encode(body: bytes, encoding: Optional[str]) -> bytes:
    if encoding == "gzip":
        return gzip.compress(body, compresslevel=1)
    if encoding == "deflate":
        return zlib.compress(body, 1)
    return body


class FakeCensusAdapter(requests.adapters.BaseAdapter):
    """A ``requests`` transport adapter over a service (see the module
    docstring). ``service`` answers an
    :class:`~cendat.testing.fake_api.HttpRequest`; ``encoding`` compresses
    every non-empty body (``"gzip"``, ``"deflate"`` or None); ``chunk_size``
    is the most bytes one read of the body gives. Safe to use from any
    thread."""

    def __init__(self, service: Optional[Callable[[HttpRequest], HttpResponse]] = None, *, encoding: Optional[str] = None,
                 chunk_size: int = 16 * 1024) -> None:
        super().__init__()
        if encoding not in (None, "gzip", "deflate"):
            raise ValueError("encoding is 'gzip', 'deflate' or None")
        self.service = service if service is not None else FakeCensusAPI(World())
        self.encoding = encoding
        self.chunk_size = chunk_size
        self.closed = threading.Event()
        self._lock = threading.Lock()
        self._faults: list = []
        self._seen: list = []
        self._local = threading.local()  # .at: the place in _seen of the request this thread carries

    # -- faults and evidence ---------------------------------------------------

    def add(self, fault: NetworkFault) -> NetworkFault:
        """Apply ``fault`` to matching requests from now on (the first fault
        added that matches a request applies to it)."""
        if not isinstance(fault, NetworkFault):
            raise TypeError("add() takes a NetworkFault")
        with self._lock:
            self._faults.append(fault)
        return fault

    def seen(self) -> tuple:
        """Every request that reached the adapter, in order, as :class:`Seen`."""
        with self._lock:
            return tuple(self._seen)

    def traced(self, index: int) -> None:
        """The service, on the thread of the request it answers: the trace
        holds it at ``index``."""
        with self._lock:
            self._seen[self._local.at] = replace(self._seen[self._local.at], index=index)

    def _take(self, url: str) -> Optional[NetworkFault]:
        with self._lock:
            for fault in self._faults:
                if fault.times is not None and fault.hits >= fault.times:
                    continue
                if fault.match is not None and not fault.match(url):
                    continue
                fault.hits += 1
                return fault
        return None

    # -- the adapter -----------------------------------------------------------

    def close(self) -> None:
        self.closed.set()

    def send(self, request: Any, stream: bool = False, timeout: Any = None, verify: Any = True, cert: Any = None,
             proxies: Any = None) -> requests.Response:
        url = request.url
        headers = tuple((str(n), str(v)) for n, v in request.headers.items())
        with self._lock:
            self._local.at = len(self._seen)
            self._seen.append(Seen(url, request.method, headers, verify, cert, proxies, timeout, stream))
        if self.closed.is_set():
            raise requests.exceptions.ConnectionError("the connection pool is closed")
        fault = self._take(url)
        kind = None if fault is None else fault.kind
        if kind == "refused":
            raise requests.exceptions.ConnectionError("connection refused")
        if kind == "connect_timeout":
            raise requests.exceptions.ConnectTimeout("connect timed out")
        if kind == "read_timeout" and fault.after is None:
            raise requests.exceptions.ReadTimeout("read timed out")
        if kind == "after_close":
            self.closed.wait(fault.wait)
        if kind == "gate":
            fault.gate.wait(fault.wait)
        if kind == "answer":
            answer = fault.response
        elif kind == "expanding":
            answer = None
        else:
            answer = self.service(HttpRequest(url, request.method or "GET", headers))
        if kind == "expanding":
            status, pairs = 200, [("Content-Type", "application/json"), ("Content-Encoding", "gzip")]
            wire = _expanding(fault.size)
        else:
            status, pairs, body = answer.status, list(answer.headers), answer.body
            if kind == "redirect":
                status, pairs, body = 302, [("Location", fault.location), ("Content-Type", "text/html")], b"<html>Moved</html>"
            if kind == "set_cookie":
                pairs.append(("Set-Cookie", fault.cookie))
            encoded = any(n.lower() == "content-encoding" for n, _ in pairs)
            if self.encoding is not None and body and not encoded:
                body = _encode(body, self.encoding)
                pairs.append(("Content-Encoding", self.encoding))
            wire = body
        pairs = [(n, v) for n, v in pairs if n.lower() != "content-length"] + [("Content-Length", str(len(wire)))]
        stop = fault.after if kind in ("read_timeout", "cut_short") else None
        body = _Body(wire, self.chunk_size, stop=stop, timeout=kind == "read_timeout")
        raw = urllib3.HTTPResponse(
            body=body,
            headers=pairs,
            status=status,
            reason="",
            preload_content=False,
            decode_content=False,
            enforce_content_length=True,
            original_response=_Original(pairs, body),
        )
        return requests.adapters.HTTPAdapter.build_response(self, request, raw)


def http_transport(service: Optional[Callable[[HttpRequest], HttpResponse]] = None, *, clock: Any = None,
                   encoding: Optional[str] = None, chunk_size: int = 16 * 1024, max_in_flight: Optional[int] = None,
                   connect_timeout: float = 10.0) -> tuple:
    """``(transport, adapter)``: an :class:`~cendat.engine.http.HttpTransport`
    whose sessions, for both origins, are mounted on one
    :class:`FakeCensusAdapter` over ``service`` (by default the fake services
    over a new :class:`~cendat.testing.world.World`)."""
    adapter = FakeCensusAdapter(service, encoding=encoding, chunk_size=chunk_size)
    transport = HttpTransport(clock=clock, max_in_flight=max_in_flight, connect_timeout=connect_timeout,
                              adapter=lambda origin: adapter)
    return transport, adapter


# --------------------------------------------------------------------------
# The acceptance exercise over HTTP
# --------------------------------------------------------------------------


class HttpFakeTransport(FakeTransport):
    """The exercise's fake transport, its sends carried over HTTP (see the
    module docstring). ``encoding`` compresses the fake services' bodies."""

    def __init__(self, api: FakeCensusAPI, *, wire: Any = None, clock: Any = None, echo_text: str = TEST_KEY,
                 encoding: Optional[str] = None) -> None:
        super().__init__(api, wire=wire, clock=clock, echo_text=echo_text)
        self._local = threading.local()
        self.adapter = FakeCensusAdapter(self.answer, encoding=encoding)
        self.http = HttpTransport(clock=clock, adapter=lambda origin: self.adapter)

    def on_throttle(self, callback: Any) -> Any:
        return self.http.on_throttle(callback)

    def throttle(self, host: str) -> Any:
        return self.http.throttle(host)

    def close(self) -> None:
        self.http.close()

    def send(self, request: Any, context: Any) -> Any:
        if context.cancelled:
            return cancelled_reply()  # cancelled before it entered: never sent, never counted on the wire
        local = self._local
        local.context, local.index, local.response = context, None, None
        wire = self.wire
        wire.enter()
        try:
            keys = context.credentials
            reply = self.http.send(request, context)
            if local.index is not None:
                seen = reply
                if reply.table is not None and local.response is not None:  # the trace shows the rows, which the engine may have
                    seen = decode_reply(status=local.response.status, headers=local.response.headers, body=local.response.body,
                                        credentials=keys)
                self.record_reply(local.index, seen)
            return reply
        finally:
            local.context, local.index, local.response = None, None, None
            wire.exit()

    def answer(self, http: HttpRequest) -> HttpResponse:
        """What the services answer to a request that reached the adapter
        (:meth:`~cendat.testing.transport.FakeTransport.serve`, with the
        context of the send on this thread); a held send waits here, and one
        held past its deadline ends as a read timeout."""
        served = self.serve(http, getattr(self._local, "context", None))
        self._local.index = served.index
        self.adapter.traced(served.index)
        if served.response is None:
            raise requests.exceptions.ReadTimeout("held past the send's deadline")
        self._local.response = served.response
        return served.response


def _http_fake_transport(encoding: Optional[str]) -> Callable[..., HttpFakeTransport]:
    def make(api: FakeCensusAPI, **options: Any) -> HttpFakeTransport:
        return HttpFakeTransport(api, encoding=encoding, **options)

    return make


class HttpHarness(ReferenceHarness):
    """The acceptance harness of the reference engine whose every send goes
    through the real HTTP transport to the fake services
    (:class:`HttpFakeTransport`). ``encoding`` compresses every body; the
    other arguments are :class:`~cendat.testing.ReferenceHarness`'s."""

    def __init__(self, *, encoding: Optional[str] = None, **options: Any) -> None:
        super().__init__(transport=_http_fake_transport(encoding), **options)
