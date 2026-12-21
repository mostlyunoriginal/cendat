"""The real transport: each request sent to the Census services with
``requests``, and each response turned into a
:class:`~cendat.contracts.Reply`.

:class:`HttpTransport` implements
:class:`cendat.contracts.transport.Transport`. What it guarantees:

* **The URL is built, never passed in.** A send takes a
  :class:`~cendat.contracts.Request`; its URL is
  :func:`~cendat.contracts.transport.request_url`, the fixed template of
  its endpoint kind, for one of exactly two origins (the data API and
  TIGERweb). Anything that is not a ``Request`` is
  :class:`~cendat.contracts.TransportPolicyError`.
* **The origin is checked on the prepared request**, immediately before it
  is sent: scheme ``https``, the exact host of the request's origin, the
  default port, no user name, and the URL exactly as built (nothing added
  or re-encoded by the preparation). Anything else is
  :class:`~cendat.contracts.TransportPolicyError`, and nothing is sent.
* **The key goes only to the data API, and only on data requests.** It is
  read from ``SendContext.credential`` (:meth:`Credential.reveal`) in one
  place, :func:`_with_key`, after the URL is built and before the request
  is prepared, and is appended as the ``key`` query parameter, the form
  :func:`~cendat.contracts.transport.encoded_length` sizes. It is never
  put in a header, never in a metadata or boundary request, never logged.
* **Redirects are never followed.** The prepared request is handed to the
  session's transport adapter directly (``adapter.send``): the session's
  redirect machinery, which reads a redirect's body without a ceiling and
  prepares the next request, is never entered. A 3xx comes back as a reply
  like any other and is classified (``redirect``, or the invalid-key
  answer).
* **No cookie is stored or sent** (see "Cookies" below).
* **Certificate checks and proxies are those of ``requests``.** Each send
  takes the environment's settings exactly as ``requests`` merges them
  (``Session.merge_environment_settings``: the proxies, the ``no_proxy``
  rule, a certificate bundle named by ``REQUESTS_CA_BUNDLE`` or
  ``CURL_CA_BUNDLE``). Verification is never turned off: nothing here can
  turn it off, and a setting that would is replaced by the default.
  Credentials in a ``.netrc`` file are not attached (the request is
  prepared without the session's authentication). A certificate that
  cannot be verified is a final failure, ``certificate_unverified``, whose
  reason says so and names the usual cause (a network that inspects
  encrypted traffic); other trouble setting up the secure connection is a
  retryable ``connection_error`` (see :func:`_verification_failed`).
* **Limits.** A connect timeout (the smaller of ``connect_timeout`` and the
  send's ``timeout``) and a no-bytes timeout (the send's ``timeout``); the
  send's ``deadline``, first byte to last, on the transport's clock. The
  body is read as it arrives: each read takes what has arrived, at most
  :data:`CHUNK` bytes, and does not wait for more (see "The two lines of
  ``urllib3``" below), so the deadline, the cancel token and
  :meth:`HttpTransport.close` are noticed within one no-bytes timeout of
  happening, however slowly a server sends. They are read before the send,
  once more immediately before the request is handed to the adapter, and
  after each read and each step of decompression. The body is decompressed
  here (``gzip`` and ``deflate``, the encodings the request accepts, at
  most :data:`MAX_ENCODINGS` layers; a reply whose body is encoded any
  other way, or in more layers, is a failed reply, whatever its bytes), in
  steps of at most :data:`CHUNK` bytes, and what each layer makes is
  bounded by the ceiling (``SendContext.max_reply_bytes``) as the final
  body is: past it the read stops (``reply_too_large``). When the reply has a ``Content-Length``, the
  bytes read must come to it, or the reply was cut short.
* **What is held.** The bytes read are held once, in one buffer that grows,
  and handed to :func:`~cendat.engine.replies.decode_reply` as they are; a
  failed read holds none of them past its return. The ceiling bounds the
  bytes read (at most the ceiling plus one step). Turning a table into rows
  costs a multiple of them (measured at 7 to 8 times at the peak for
  ordinary tables, more for tables of tiny cells): that is the engine's
  budget to enforce, not this ceiling's.
* **A gzip body may hold several members.** Each is read to its end and
  must pass its check. Bytes after a complete member that begin another
  (the gzip magic, ``1f 8b``; a lone ``1f`` at the end counts) are that
  member, which must end and pass its check too, or the whole reply cannot
  be read; bytes that do not begin a member are ignored, as ``urllib3``
  ignores them.
* **A throttled reply keeps what its headers said.** Once the status line
  and headers of an HTTP 429 or 503 have arrived, the reply is that status
  with its ``Retry-After``: its body is not read, so a body that then
  times out, is cut short or passes the ceiling changes nothing.
* **Nothing of ``requests`` crosses back.** A response becomes a reply only
  through :func:`cendat.engine.replies.decode_reply` (which also refuses a
  reply that repeats a key held, and recognises the invalid-key answer); a
  send without a complete response becomes one through
  :func:`~cendat.contracts.transport.classify`. The failure reasons are
  written here, one fixed text per kind of trouble: they name no exception
  class, no URL and nothing a server sent.
* **A user agent** naming the package and its version, and nothing else.

**Cookies.** Each session's cookie jar refuses every cookie, the session's
cookie handling is never entered, and a prepared request that carries a
``Cookie`` header is refused, so no cookie is ever sent. ``requests``' own
adapter (``HTTPAdapter.build_response``) copies a reply's cookies into the
response object's jar (the service's refusal of a key sets one holding the
whole request URL, key included): the transport empties that jar as soon
as the adapter returns the response, before anything else is read from it.
Nothing copies a cookie anywhere else.

**Connections.** A connection goes back to its pool only when its HTTP
message was read to its end. One abandoned earlier (a throttled reply whose
body is not read, a reply past the ceiling, a body that cannot be
decompressed, an encoding not accepted, the deadline, a cancel, a close) is
closed and not given back: the pool opens a new one when it needs one.
(After a read that fails inside ``urllib3``, ``urllib3`` itself closes the
connection and may give the closed connection object back to its pool,
which then opens a new socket for it.)

**Sessions.** One ``requests.Session`` per origin, made on the first send
to it and closed by :meth:`HttpTransport.close`. Its connection pool holds
``max_in_flight`` connections when the transport is given that number
(:meth:`HttpTransport.from_settings` reads it from
:class:`~cendat.contracts.EngineSettings`), else ``requests``' default.

**Closing.** :meth:`HttpTransport.close` closes the sessions. A send in
progress then returns a failed reply (``connection_error``) at its next
read or step, or when its response arrives; a send after ``close`` is a
failed reply of the same kind, not an exception: an engine may still have
sends lingering when its transport is closed, and they must end quietly.

**The logs of the HTTP libraries.** ``urllib3`` writes each request line,
the query string included, to ``urllib3.connectionpool`` at DEBUG, and
``urllib3.connection`` writes the request URL at WARNING when a server or
a proxy sends headers it cannot parse (a WARNING is printed even when
nobody configured logging). One filter serves the whole process, shared by
every transport: it is put on the logger ``urllib3`` and every logger under
it, and on ``requests`` and every logger under it, that exist when a key
starts being held (they are looked for again each time, so a logger made
later is covered from the next keyed send), and it is never removed. It
knows every key held by a send in progress, in any transport (counted, so
two sends holding the same key do not release each other), and does
nothing while none is held. While one is, it redacts each record as it
will be printed: its message formatted with its arguments, which then
replace the message (the arguments are emptied), and its exception text
and stack text, each by the engine's redaction
(:class:`~cendat.engine.credential.Redactor`: the key plain, in any letter
case, or written character by character in the forms the redactor
recognises). A record that cannot be formatted is dropped. **Not
covered:** ``http.client``'s own debug output (``debuglevel``), which goes
to standard output, not to logging; a record written to a logger outside
those two families (by the caller's own code, say); a logger of the two
families made after the last keyed send began, until the next one; a
record whose text was formatted before it reached the logger (by a
caller's filter or adapter); and tracing installed by the caller.

**Throttling.** The transport keeps, per host, a limit on requests in
flight: halved on HTTP 429 or 503 (never below one), raised by one after
twenty healthy replies in a row (up to the starting limit), and reports
every change to the callbacks registered with
:meth:`HttpTransport.on_throttle`, as ``(host, limit, why)`` with ``why``
``"throttled"`` or ``"recovered"``. A healthy reply is a table, a document
or an empty answer (a 2xx, or a 204, that decoded); any other reply ends
the run of healthy ones: a 404, an error, a failure without a reply (a
send cancelled or closed by the caller before its reply arrived says
nothing of the host and is not counted). It reports the limit; it does not
hold sends back itself. A callback is called on the thread of the send
whose reply changed the limit, after the transport's locks are released;
what it raises is ignored; it must not block.

**The two lines of ``urllib3``.** ``requests`` 2.27, the oldest supported,
goes with ``urllib3`` 1.26. ``urllib3`` 2 has ``HTTPResponse.read1``, which
reads what has arrived: the transport uses it. On 1.26 it does not exist;
the transport then reads the ``http.client`` response under it
(``HTTPResponse._fp.read1``), which takes what has arrived the same way, so
the bound above holds on both lines; reading it directly bypasses
``urllib3``'s own bookkeeping, which the transport does not use (it counts
the bytes itself and closes or gives back the connection itself). Only
``urllib3`` 2 checks a ``Content-Length`` on its own by default; the
transport checks it on both.
"""

from __future__ import annotations

import logging
import math
import re
import ssl
import threading
import zlib
from datetime import datetime
from http.cookiejar import DefaultCookiePolicy
from importlib import metadata
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import requests

from cendat.contracts import ALL, EngineSettings, Issue, Reply, Request, TransportPolicyError
from cendat.contracts.errors import TRANSPORT_POLICY
from cendat.contracts.transport import (
    API_ORIGIN,
    HOSTS,
    KEY_PARAMETER,
    TIGER_ORIGIN,
    SendContext,
    SendFacts,
    classify,
    request_url,
)

from .clock import Clock
from .credential import Redactor
from .replies import decode_reply, header_value

__all__ = ["CHUNK", "HEALTHY_TO_RAISE", "LIBRARY_LOGGERS", "MAX_ENCODINGS", "REQUEST_LOGGER", "USER_AGENT", "HttpTransport"]

#: The most bytes read from the connection at once, and the most bytes one
#: step of decompression yields.
CHUNK = 64 * 1024
#: Healthy replies in a row after which a lowered limit is raised by one.
HEALTHY_TO_RAISE = 20
#: The logger ``urllib3`` writes each request line to.
REQUEST_LOGGER = "urllib3.connectionpool"
#: The loggers the request-log filter is put on: each, and every logger
#: under it.
LIBRARY_LOGGERS = ("urllib3", "requests")
#: The encodings a request accepts, and the only ones decoded.
ACCEPT_ENCODING = "gzip, deflate"
#: The most ``Content-Encoding`` layers a reply may name.
MAX_ENCODINGS = 2
_ACCEPTED = ("gzip", "x-gzip", "deflate")
_GZIP_MAGIC = b"\x1f\x8b"
#: The statuses of a throttled reply: the limit halves on them, and their
#: body is never read.
_THROTTLED = (429, 503)


def _version() -> str:
    try:
        return metadata.version("cendat")
    except metadata.PackageNotFoundError:  # pragma: no cover - running from a source tree without metadata
        return "0"


#: The user agent of every request: the package and its version.
USER_AGENT = f"cendat/{_version()}"

#: The host of each origin.
_HOSTS: dict = {API_ORIGIN: HOSTS[0], TIGER_ORIGIN: HOSTS[1]}


def _policy(message: str) -> TransportPolicyError:
    return TransportPolicyError(Issue(code=TRANSPORT_POLICY, message=message))


def _origin(request: Request) -> str:
    return TIGER_ORIGIN if request.endpoint.startswith("tiger_") else API_ORIGIN


def _with_key(url: str, request: Request, credential: Any) -> str:
    """The URL a request is sent to: ``url``, and for a data request with a
    credential, the key as the last parameter. The one place the key is
    attached."""
    if not request.keyed or credential is None or _origin(request) != API_ORIGIN:
        return url
    return f"{url}&{KEY_PARAMETER}={credential.reveal()}"


# --------------------------------------------------------------------------
# What went wrong, newly written
# --------------------------------------------------------------------------

#: The reasons of a send without a complete response: fixed texts, one per
#: kind of trouble, naming no exception, no URL and nothing a server sent.
_TROUBLE = {
    "refused": ("connection", "No reply: the connection to the service could not be made."),
    "connect_timeout": ("timeout", "No reply: the connection to the service was not made in time."),
    "certificate": ("certificate", "No reply: the service's certificate could not be verified. cendat never turns "
                                   "certificate verification off; the usual cause is a network that inspects encrypted "
                                   "traffic (a workplace proxy or security software)."),
    "secure": ("connection", "No reply: the secure connection to the service failed before it was set up."),
    "proxy": ("connection", "No reply: the proxy could not carry the request."),
    "read_timeout": ("timeout", "No complete reply: the service sent nothing for the time allowed."),
    "cut_short": ("connection", "No complete reply: the connection ended before the reply was complete."),
    "undecodable": ("connection", "No complete reply: the reply's compressed body could not be read."),
    "encoding": ("connection", "No complete reply: the reply's body is encoded in a way the request does not accept."),
    "deadline": ("deadline", "No complete reply: the send passed its hard deadline."),
    "too_large": ("too_large", "The reply passed the ceiling on reply bytes; reading stopped there."),
    "closed": ("connection", "No reply: the transport was closed."),
    "cancelled": ("connection", "No reply: the send's run was cancelled."),
    "failed": ("connection", "No reply: the send failed."),
}
#: Troubles of the caller's making, which say nothing of the host.
_OURS = ("closed", "cancelled")


def _named(exc: BaseException, *names: str) -> bool:
    return any(c.__name__ in names for c in type(exc).__mro__)


def _verification_failed(exc: BaseException) -> bool:
    """Whether the service's certificate failed verification somewhere in
    the exception's chain. ``requests`` wraps what ``urllib3`` raised (a
    ``MaxRetryError`` whose ``reason`` is ``urllib3``'s ``SSLError``, whose
    first argument is the error of the ``ssl`` module), in every version the
    package supports (``requests`` 2.27 and later, ``urllib3`` 1.26 and 2):
    the chain is followed through ``reason``, the arguments, ``__cause__``
    and ``__context__``. A failed verification is ``ssl``'s
    ``SSLCertVerificationError`` (an untrusted, expired or self-signed
    certificate, or one for another host), or a ``CertificateError`` of
    ``urllib3``'s own host-name check. Any other trouble with the secure
    connection (a handshake cut off, a protocol or version error) is not."""
    seen: set = set()
    todo = [exc]
    while todo and len(seen) < 32:
        item = todo.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, ssl.SSLCertVerificationError) or _named(item, "CertificateError"):
            return True
        nested = [getattr(item, "reason", None), item.__cause__, item.__context__] + list(getattr(item, "args", ()))
        todo.extend(n for n in nested if isinstance(n, BaseException))
    return False


def _trouble_of_sending(exc: Exception) -> str:
    """What an exception raised while sending (before the response's
    headers) stands for."""
    if _verification_failed(exc):
        return "certificate"
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return "connect_timeout"
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy"
    if isinstance(exc, requests.exceptions.SSLError):
        return "secure"
    if isinstance(exc, requests.exceptions.Timeout) or isinstance(exc, TimeoutError) or _named(exc, "TimeoutError"):
        return "read_timeout"
    if isinstance(exc, requests.exceptions.ConnectionError):
        return "refused"
    return "failed"


def _trouble_of_reading(exc: Exception) -> str:
    """What an exception raised while reading the body stands for."""
    if isinstance(exc, requests.exceptions.Timeout) or isinstance(exc, TimeoutError) or _named(exc, "TimeoutError"):
        return "read_timeout"
    return "cut_short"


# --------------------------------------------------------------------------
# The body, decompressed in bounded steps
# --------------------------------------------------------------------------


class _Undecodable(Exception):
    """The compressed body could not be read."""


class _Unaccepted(Exception):
    """The reply names an encoding the request did not accept, or more
    layers than :data:`MAX_ENCODINGS`."""


class _TooLarge(Exception):
    """A layer of decompression made more than the ceiling."""


class _Inflate:
    """One ``gzip`` or ``deflate`` layer, decompressed in steps of at most
    :data:`CHUNK` bytes (a small body that expands enormously is never
    expanded at once). ``deflate`` is read as zlib data, or as raw deflate
    data when it does not start as zlib data does. ``gzip`` may hold several
    members: bytes after a complete member that begin with the gzip magic
    are another member, which must end and pass its check (a lone first
    byte of the magic at the end is a member cut short); bytes that do not
    begin a member are ignored, as ``urllib3`` ignores them. A stream that
    stops before its end, or that cannot be read, raises
    :class:`_Undecodable`."""

    def __init__(self, encoding: str) -> None:
        self._gzip = encoding in ("gzip", "x-gzip")
        self._object = zlib.decompressobj(16 + zlib.MAX_WBITS if self._gzip else zlib.MAX_WBITS)
        self._head = b""  # deflate: the first bytes, until it is known which kind
        self._decided = self._gzip
        self._fed = False  # the current stream has been given bytes
        self._after = b""  # gzip: bytes after a complete member, until it is known whether they begin another
        self._ignoring = False
        self._pending = False  # the last step was full: more output may wait

    def _decide(self, data: bytes) -> bytes:
        """For ``deflate``: zlib data or raw deflate data, from its first two
        bytes. Returns the bytes to decompress now (none until two came)."""
        self._head += data
        if len(self._head) < 2:
            return b""
        data, self._head = self._head, b""
        self._decided = True
        try:
            zlib.decompressobj(zlib.MAX_WBITS).decompress(data[:2])
        except zlib.error:
            self._object = zlib.decompressobj(-zlib.MAX_WBITS)
        return data

    def _steps(self, data: bytes) -> Any:
        while not self._ignoring:
            obj = self._object
            if obj.eof:
                if not self._gzip:
                    self._ignoring = bool(data)
                    return
                data, self._after = self._after + data, b""
                if len(data) < len(_GZIP_MAGIC):
                    self._after = data  # not yet known whether another member begins
                    return
                if data[:len(_GZIP_MAGIC)] != _GZIP_MAGIC:
                    self._ignoring = True
                    return
                obj = self._object = zlib.decompressobj(16 + zlib.MAX_WBITS)
                self._fed = False
            if not data and not self._pending:
                return
            self._fed = self._fed or bool(data)
            try:
                out = obj.decompress(data, CHUNK)
            except zlib.error:
                raise _Undecodable() from None
            # A full step may leave output inside the stream.
            self._pending = len(out) >= CHUNK
            if out:
                yield out
            if obj.eof:
                self._pending = False
                data = obj.unused_data
            else:
                data = obj.unconsumed_tail

    def feed(self, data: bytes) -> Any:
        if not self._decided:
            data = self._decide(data)
        yield from self._steps(data)

    def flush(self) -> Any:
        if not self._decided and self._head:
            data, self._head, self._decided = self._head, b"", True
            yield from self._steps(data)
        yield from self._steps(b"")
        if self._ignoring:
            return
        if self._after:  # one byte after a complete member
            if self._after == _GZIP_MAGIC[:1]:
                raise _Undecodable()  # the first byte of a member, and nothing more
            return
        if self._fed and not self._object.eof:
            raise _Undecodable()  # the stream stopped before its end


class _Decoder:
    """The body through every ``Content-Encoding`` layer the response names,
    last applied first. A response that names an encoding the request did
    not accept, or more than :data:`MAX_ENCODINGS` layers (``identity`` is
    no layer), raises :class:`_Unaccepted` at its first body byte (an empty
    body has nothing to decode). With a ``ceiling``, what any layer but the
    last makes for the next is bounded by it (:class:`_TooLarge`); the last
    layer's output, the body, is bounded by the reader."""

    def __init__(self, header: Optional[str], *, ceiling: Optional[int] = None) -> None:
        names = [n.strip().lower() for n in (header or "").split(",") if n.strip()]
        names = [n for n in names if n != "identity"]
        self._refused = len(names) > MAX_ENCODINGS or any(n not in _ACCEPTED for n in names)
        self._layers = [] if self._refused else [_Inflate(n) for n in reversed(names)]
        self._ceiling = ceiling
        self._made = [0] * len(self._layers)

    def _counted(self, i: int, pieces: Any) -> Any:
        for piece in pieces:
            self._made[i] += len(piece)
            if self._ceiling is not None and self._made[i] > self._ceiling:
                raise _TooLarge()
            yield piece

    def _out(self, i: int, pieces: Any) -> Any:
        """What layer ``i`` makes, counted when another layer reads it."""
        return self._counted(i, pieces) if i < len(self._layers) - 1 else pieces

    def _through(self, pieces: Any, i: int) -> Any:
        """``pieces`` through layer ``i`` and every layer after it."""
        if i == len(self._layers):
            yield from pieces
            return
        layer = self._layers[i]
        for piece in pieces:
            yield from self._through(self._out(i, layer.feed(piece)), i + 1)

    def feed(self, data: bytes) -> Any:
        if self._refused and data:
            raise _Unaccepted()
        yield from self._through(iter((data,)), 0)

    def flush(self) -> Any:
        # Each layer's tail goes through the layers after it, then their tails.
        for i, layer in enumerate(self._layers):
            yield from self._through(self._out(i, layer.flush()), i + 1)


# --------------------------------------------------------------------------
# Reading the response
# --------------------------------------------------------------------------

_DIGITS = re.compile(r"[0-9]{1,18}")


def _reader(raw: Any) -> Callable[[int], bytes]:
    """A function that reads at most ``n`` bytes of the raw body, as they
    arrived, without waiting for more than one arrival. For a ``urllib3``
    response: ``urllib3`` 2's ``read1``; on ``urllib3`` 1.26, which has
    none, the ``read1`` of the ``http.client`` response under it; else its
    ``read``. For any other raw body (an adapter of another kind): its
    ``read1``, else its ``read``."""
    if raw is None:
        return lambda n: b""
    if any(c.__module__.startswith("urllib3.") for c in type(raw).__mro__):  # the urllib3 that requests carries
        read1 = getattr(raw, "read1", None)
        if callable(read1):
            return lambda n: read1(n, decode_content=False)
        under = getattr(getattr(raw, "_fp", None), "read1", None)
        if callable(under):
            return lambda n: under(n)
        return lambda n: raw.read(n, decode_content=False)  # pragma: no cover - a response over a file without read1
    read1 = getattr(raw, "read1", None)
    return read1 if callable(read1) else (lambda n: raw.read(n))


def _content_length(status: int, pairs: tuple) -> Optional[int]:
    """The bytes a reply's ``Content-Length`` promises, when it is one whole
    number and the reply has a body that it measures (not a 1xx, 204 or 304,
    nor a body sent in chunks)."""
    if status < 200 or status in (204, 304) or header_value(pairs, "transfer-encoding") is not None:
        return None
    value = (header_value(pairs, "content-length") or "").strip()
    return int(value) if _DIGITS.fullmatch(value) else None


def _forget_cookies(response: Any) -> None:
    """Empty the cookie jar ``requests``' adapter filled from the reply."""
    try:
        response.cookies.clear()
    except Exception:  # noqa: BLE001 - a jar that cannot be emptied is replaced
        try:
            response.cookies = requests.cookies.RequestsCookieJar(policy=_NoCookies())
        except Exception:  # noqa: BLE001  # pragma: no cover - an object refusing both; nothing reads it afterwards
            pass


class _Read:
    """What reading one response came to: ``trouble`` (None when the body
    is complete), the status and headers, the body (only when complete),
    how many body bytes were held, and whether the HTTP message was read to
    its end (only then is its connection given back)."""

    __slots__ = ("trouble", "status", "pairs", "body", "received", "whole")

    def __init__(self, trouble: Optional[str], status: Optional[int] = None, pairs: tuple = (), body: Any = None,
                 received: int = 0, whole: bool = False) -> None:
        self.trouble, self.status, self.pairs, self.body = trouble, status, pairs, body
        self.received, self.whole = received, whole


# --------------------------------------------------------------------------
# The logs of the HTTP libraries
# --------------------------------------------------------------------------


class _KeyFilter(logging.Filter):
    """While the redactor holds a key, rewrites each record as it will be
    printed (see the module docstring); else passes it untouched."""

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._redactor.count:
            return True
        redact = self._redactor.redact
        try:
            message = redact(record.getMessage())
            exc_text = record.exc_text
            if record.exc_info and not exc_text:
                exc_text = logging.Formatter().formatException(record.exc_info)
            exc_text = redact(exc_text) if exc_text else exc_text
            stack = redact(record.stack_info) if record.stack_info else record.stack_info
        except Exception:  # noqa: BLE001 - a record that cannot be read is dropped rather than passed on
            return False
        record.msg, record.args = message, ()
        record.exc_info, record.exc_text, record.stack_info = None, exc_text, stack
        return True


class _LogGuard:
    """The one request-log filter of the process, and the keys it knows
    (see the module docstring)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.redactor = Redactor()
        self.filter = _KeyFilter(self.redactor)
        self._looked = -1  # how many loggers there were when they were last looked through

    def hold(self, credential: Any) -> Callable[[], None]:
        """Hold ``credential`` while its send is in progress, the filter on
        every logger of the libraries first; returns the release."""
        if credential is None:
            return lambda: None
        self._install()
        return self.redactor.hold(credential)

    def _install(self) -> None:
        manager = logging.Logger.manager
        with self._lock:
            if len(manager.loggerDict) == self._looked:
                return
            prefixes = tuple(f"{name}." for name in LIBRARY_LOGGERS)
            names = {n for n in list(manager.loggerDict) if n in LIBRARY_LOGGERS or n.startswith(prefixes)}
            for name in names | set(LIBRARY_LOGGERS) | {REQUEST_LOGGER, "urllib3.connection"}:
                logger = logging.getLogger(name)
                if self.filter not in logger.filters:
                    logger.addFilter(self.filter)
            self._looked = len(manager.loggerDict)


_LOG_GUARD = _LogGuard()
#: The request-log filter (for tests to find).
_LOG_FILTER = _LOG_GUARD.filter


# --------------------------------------------------------------------------
# Throttling
# --------------------------------------------------------------------------


def _healthy(reply: Reply) -> bool:
    """Whether a reply counts towards raising a lowered limit: a table, a
    document or an empty answer (a 2xx, or a 204, that decoded). Anything
    else ends the run of healthy replies."""
    return reply.outcome in ("table", "document", "empty")


class _Throttle:
    """The limit on requests in flight, per host (see the module
    docstring). Thread-safe."""

    def __init__(self, ceiling: int) -> None:
        self._ceiling = ceiling
        self._lock = threading.Lock()
        self._hosts: dict = {}  # host -> [limit, healthy in a row]
        self._callbacks: dict = {}
        self._next = 0

    def limit(self, host: str) -> int:
        with self._lock:
            return self._hosts.get(host, [self._ceiling, 0])[0]

    def register(self, callback: Callable[[str, int, str], None]) -> Callable[[], None]:
        with self._lock:
            token = self._next
            self._next += 1
            self._callbacks[token] = callback

        def unregister() -> None:
            with self._lock:
                self._callbacks.pop(token, None)

        return unregister

    def note(self, host: str, reply: Reply) -> None:
        """Count one reply from ``host`` and report a change of its limit."""
        change: tuple = ()
        with self._lock:
            state = self._hosts.setdefault(host, [self._ceiling, 0])
            if reply.status in _THROTTLED:
                state[1] = 0
                lowered = max(1, state[0] // 2)
                if lowered != state[0]:
                    state[0] = lowered
                    change = (host, lowered, "throttled")
            elif _healthy(reply) and state[0] < self._ceiling:
                state[1] += 1
                if state[1] >= HEALTHY_TO_RAISE:
                    state[0] += 1
                    state[1] = 0
                    change = (host, state[0], "recovered")
            else:
                state[1] = 0
            callbacks = list(self._callbacks.values()) if change else []
        for callback in callbacks:
            try:
                callback(change[0], change[1], change[2])
            except Exception:  # noqa: BLE001 - a callback never breaks a send
                pass


# --------------------------------------------------------------------------
# The transport
# --------------------------------------------------------------------------


class _NoCookies(DefaultCookiePolicy):
    """A cookie policy that accepts no cookie and returns none."""

    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False

    def return_ok(self, cookie: Any, request: Any) -> bool:
        return False


class HttpTransport:
    """The transport over HTTP (see the module docstring).

    ``clock`` times each send and its deadline, and gives the time a
    ``Retry-After`` date is read against (the real clock by default);
    ``max_in_flight``, when given, sizes each origin's connection pool and is
    the starting (and highest) limit the throttle reports (else ``requests``'
    default pool and :class:`~cendat.contracts.EngineSettings`' default
    limit); ``connect_timeout`` bounds the time to connect, in seconds (a
    send's own ``timeout`` when that is shorter); ``adapter`` makes the
    ``requests`` transport adapter mounted on an origin's session, given the
    origin (``requests``' ``HTTPAdapter`` by default; the test kit mounts
    its fake services here)."""

    def __init__(self, *, clock: Optional[Any] = None, max_in_flight: Optional[int] = None, connect_timeout: float = 10.0,
                 adapter: Optional[Callable[[str], Any]] = None) -> None:
        if max_in_flight is not None and (not isinstance(max_in_flight, int) or isinstance(max_in_flight, bool)
                                          or max_in_flight < 1):
            raise ValueError("max_in_flight is a whole number of 1 or more, or None")
        if not isinstance(connect_timeout, (int, float)) or isinstance(connect_timeout, bool) or not (
                math.isfinite(connect_timeout) and connect_timeout > 0):
            raise ValueError("connect_timeout is a positive number of seconds")
        if adapter is not None and not callable(adapter):
            raise TypeError("adapter makes a requests transport adapter for an origin")
        self._clock = clock if clock is not None else Clock()
        self._max_in_flight = max_in_flight
        self._connect_timeout = float(connect_timeout)
        self._adapter = adapter
        self._lock = threading.Lock()
        self._sessions: dict = {}
        self._closed = False
        self._throttle = _Throttle(max_in_flight if max_in_flight is not None else EngineSettings().max_in_flight)

    @classmethod
    def from_settings(cls, settings: EngineSettings, *, clock: Optional[Any] = None,
                      adapter: Optional[Callable[[str], Any]] = None) -> "HttpTransport":
        """The transport of an engine with these settings: pools of
        ``max_in_flight`` connections, and its ``connect_timeout``."""
        if not isinstance(settings, EngineSettings):
            raise TypeError("settings are EngineSettings")
        return cls(clock=clock, max_in_flight=settings.max_in_flight, connect_timeout=settings.connect_timeout, adapter=adapter)

    # -- the protocol ----------------------------------------------------------

    def on_throttle(self, callback: Callable[[str, int, str], None]) -> Callable[[], None]:
        """Register ``callback(host, limit, why)``, told of every change of a
        host's limit; returns the function that unregisters it."""
        if not callable(callback):
            raise TypeError("on_throttle() takes a function of (host, limit, why)")
        return self._throttle.register(callback)

    def throttle_limit(self, host: str) -> int:
        """The limit on requests in flight to ``host`` now."""
        return self._throttle.limit(host)

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        """Close the sessions. Safe to repeat; see the module docstring for
        sends in progress and sends after it."""
        with self._lock:
            self._closed = True
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:  # noqa: BLE001 - closing never raises
                pass

    def send(self, request: Request, context: SendContext) -> Reply:
        """Make one send and return its reply (see the module docstring)."""
        if not isinstance(request, Request):
            raise _policy("A transport sends only a Request for one of the approved endpoints.")
        if not isinstance(context, SendContext):
            raise TypeError("context is a SendContext")
        clock = self._clock
        started = clock.monotonic()
        origin = _origin(request)
        url = request_url(request)
        if context.cancelled:
            return self._without_reply("cancelled", started)
        session = self._session(origin)
        if session is None:
            return self._without_reply("closed", started)
        credential = context.credential if request.keyed and origin == API_ORIGIN else None
        full = _with_key(url, request, credential)
        prepared = None
        try:
            prepared = requests.Request("GET", full, headers=self._headers()).prepare()
        except Exception:  # noqa: BLE001 - raised below, without it: its text repeats the URL, and the key
            pass
        if prepared is None:
            raise _policy("A request is sent exactly as its endpoint's template builds it.")
        self._check(prepared, origin, full)
        release = self._hold(credential)
        try:
            return self._exchange(session, prepared, request, context, full, started)
        finally:
            release()

    # -- sessions and the request --------------------------------------------

    def _session(self, origin: str) -> Optional[requests.Session]:
        with self._lock:
            if self._closed:
                return None
            session = self._sessions.get(origin)
            if session is None:
                session = requests.Session()
                session.cookies = requests.cookies.RequestsCookieJar(policy=_NoCookies())
                session.max_redirects = 0
                if self._adapter is not None:
                    adapter = self._adapter(origin)
                elif self._max_in_flight is not None:
                    adapter = requests.adapters.HTTPAdapter(pool_connections=1, pool_maxsize=self._max_in_flight)
                else:
                    adapter = requests.adapters.HTTPAdapter()
                session.mount("https://", adapter)
                self._sessions[origin] = session
            return session

    @staticmethod
    def _headers() -> dict:
        return {"User-Agent": USER_AGENT, "Accept": "application/json, */*;q=0.5", "Accept-Encoding": ACCEPT_ENCODING}

    @staticmethod
    def _check(prepared: Any, origin: str, full: str) -> None:
        """The prepared request goes to ``origin`` exactly, as built, with
        nothing it must not carry; else ``TransportPolicyError``."""
        parts = urlsplit(prepared.url or "")
        try:
            port = parts.port
        except ValueError:  # pragma: no cover - preparing the request refuses such a port first
            port = -1
        host = _HOSTS[origin]
        if parts.scheme != "https" or parts.netloc != host or parts.hostname != host or port is not None:
            raise _policy("A request goes over https to the exact host of an approved origin, on its default port.")
        if prepared.url != full or prepared.method != "GET":
            raise _policy("A request is sent exactly as its endpoint's template builds it.")
        names = {n.lower() for n in (prepared.headers or {})}
        if names & {"cookie", "authorization", "proxy-authorization"} or prepared.body is not None:
            raise _policy("A request carries no cookie, no credentials in a header and no body.")

    @staticmethod
    def _hold(credential: Any) -> Callable[[], None]:
        """Hold ``credential`` for the request-log filter while its send is
        in progress; returns the release."""
        return _LOG_GUARD.hold(credential)

    # -- one exchange ----------------------------------------------------------

    def _exchange(self, session: requests.Session, prepared: Any, request: Request, context: SendContext, full: str,
                  started: float) -> Reply:
        host = _HOSTS[_origin(request)]
        try:
            settings = session.merge_environment_settings(prepared.url, {}, True, None, None)
            verify = settings.get("verify")
            if verify is False or verify is None or verify == "":
                verify = True  # verification is never off
            adapter = session.get_adapter(prepared.url)
            connect = min(self._connect_timeout, context.timeout)
            trouble = self._interrupted(context, started)  # closed, cancelled or late since the send began: send nothing
            if trouble is not None:
                return self._without_reply(trouble, started)
            response = adapter.send(prepared, stream=True, timeout=(connect, context.timeout), verify=verify,
                                    cert=settings.get("cert"), proxies=settings.get("proxies") or {})
        except Exception as exc:  # noqa: BLE001 - every problem of sending is a failed reply
            return self._noted(host, self._without_reply(_trouble_of_sending(exc), started))
        _forget_cookies(response)
        read = None
        try:
            read = self._read(response, context, started)
        finally:
            self._release(response, read is not None and read.whole)
        if read.trouble is not None:
            reply = self._without_reply(read.trouble, started, received=read.received)
            return reply if read.trouble in _OURS else self._noted(host, reply)
        codes = request.for_[1] if request.for_ is not None else ALL
        batched = isinstance(codes, tuple) and len(set(codes)) > 1
        reply = decode_reply(status=read.status, headers=read.pairs, body=read.body,
                             expects="table" if request.endpoint == "data" else "document", credentials=context.credentials,
                             url_bytes=len(full.encode("ascii")), batched=batched, seconds=self._seconds(started), now=self._now())
        return self._noted(host, reply)

    def _noted(self, host: str, reply: Reply) -> Reply:
        self._throttle.note(host, reply)
        return reply

    def _read(self, response: Any, context: SendContext, started: float) -> _Read:
        """The response read: its body read as it arrives and decompressed
        in steps into one buffer (see the module docstring); a throttled
        reply's body is not read."""
        try:
            status = int(response.status_code)
            pairs = tuple((str(n), str(v)) for n, v in response.headers.items())
        except Exception:  # noqa: BLE001 - a response that cannot be read is one that did not arrive
            return _Read("cut_short")
        if status in _THROTTLED:
            return _Read(None, status, pairs, b"")
        ceiling = context.max_reply_bytes
        body = bytearray()
        decoder = _Decoder(header_value(pairs, "content-encoding"), ceiling=ceiling)
        read = _reader(response.raw)
        expected = _content_length(status, pairs)
        wire = 0
        try:
            while True:
                trouble = self._interrupted(context, started)
                if trouble is not None:
                    return _Read(trouble, received=len(body))
                data = read(CHUNK)
                wire += len(data)
                for piece in decoder.feed(data) if data else decoder.flush():
                    body += piece
                    if len(body) > ceiling:
                        return _Read("too_large", received=len(body))
                    trouble = self._interrupted(context, started)
                    if trouble is not None:
                        return _Read(trouble, received=len(body))
                if not data:
                    break
        except _Undecodable:
            return _Read("undecodable", received=len(body))
        except _Unaccepted:
            return _Read("encoding", received=len(body))
        except _TooLarge:
            return _Read("too_large", received=len(body))
        except Exception as exc:  # noqa: BLE001 - every problem of reading is a failed reply
            return _Read(_trouble_of_reading(exc), received=len(body))
        if expected is not None and wire != expected:
            return _Read("cut_short", received=len(body))
        trouble = self._interrupted(context, started)
        if trouble is not None:
            return _Read(trouble, received=len(body), whole=True)
        return _Read(None, status, pairs, body, len(body), whole=True)

    def _interrupted(self, context: SendContext, started: float) -> Optional[str]:
        if self._closed:
            return "closed"
        if context.cancelled:
            return "cancelled"
        if self._clock.monotonic() - started > context.deadline:
            return "deadline"
        return None

    @staticmethod
    def _release(response: Any, whole: bool) -> None:
        """Give the connection back when its HTTP message was read to its
        end; else close it, and keep it from the pool (a message left half
        read cannot be reused)."""
        raw = getattr(response, "raw", None)
        if raw is None:
            return
        try:
            if whole:
                release = getattr(raw, "release_conn", None)
                if release is not None:
                    release()
            else:
                raw.close()
        except Exception:  # noqa: BLE001 - releasing never raises
            pass

    # -- replies ---------------------------------------------------------------

    def _now(self) -> Optional[datetime]:
        """The clock's date, or None (the system's is used) for a clock
        that cannot tell it."""
        now = getattr(self._clock, "now", None)
        try:
            value = now() if now is not None else None
        except Exception:  # noqa: BLE001 - a clock without a date
            value = None
        return value if isinstance(value, datetime) else None

    def _seconds(self, started: float) -> float:
        seconds = self._clock.monotonic() - started
        return seconds if math.isfinite(seconds) and seconds > 0 else 0.0

    def _without_reply(self, trouble: str, started: float, *, received: int = 0) -> Reply:
        """The reply of a send without a complete response, by
        :func:`~cendat.contracts.transport.classify`: ``received`` is how
        many body bytes, decompressed, were read before it stopped."""
        error, reason = _TROUBLE[trouble]
        verdict = classify(SendFacts(error=error))
        return Reply(outcome=verdict.outcome, failure=verdict.failure(reason), bytes=received, seconds=self._seconds(started),
                     retry_after=verdict.retry_after)
