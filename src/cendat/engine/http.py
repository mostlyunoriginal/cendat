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
* **No cookie is stored or sent.** Each session's cookie jar refuses every
  cookie, no cookie is extracted from a response (the session's cookie
  handling is never entered), and a prepared request that carries a
  ``Cookie`` header is refused.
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
  send's ``deadline``, first byte to last, on the transport's clock,
  checked between chunks; the body is read as a stream and decompressed
  here (``gzip`` and ``deflate``, the encodings the request accepts), in
  steps of at most :data:`CHUNK` bytes, so at most the ceiling
  (``SendContext.max_reply_bytes``) plus one step is ever held; past the
  ceiling the read stops (``reply_too_large``). The send's cancel token is
  read before the send and between chunks.
* **Nothing of ``requests`` crosses back.** A response becomes a reply only
  through :func:`cendat.engine.replies.decode_reply` (which also refuses a
  reply that repeats a key held, and recognises the invalid-key answer); a
  send without a complete response becomes one through
  :func:`~cendat.contracts.transport.classify`. The failure reasons are
  written here, one fixed text per kind of trouble: they name no exception
  class, no URL and nothing a server sent.
* **A user agent** naming the package and its version, and nothing else.

**Sessions.** One ``requests.Session`` per origin, made on the first send
to it and closed by :meth:`HttpTransport.close`. Its connection pool holds
``max_in_flight`` connections when the transport is given that number
(:meth:`HttpTransport.from_settings` reads it from
:class:`~cendat.contracts.EngineSettings`), else ``requests``' default.

**Closing.** :meth:`HttpTransport.close` closes the sessions. A send in
progress then returns a failed reply (``connection_error``) at its next
chunk, or when its response arrives; a send after ``close`` is a failed
reply of the same kind, not an exception: an engine may still have sends
lingering when its transport is closed, and they must end quietly.

**The request log.** ``urllib3`` writes each request line, the query
string included, to the logger ``urllib3.connectionpool`` at DEBUG level.
While a send with a key is in progress, a filter on that logger rewrites
every key in use out of each record's message and arguments, plain and
percent-encoded (the engine's redaction,
:class:`~cendat.engine.credential.Redactor`). It is added before the first
send with a key and removed when the last such send has returned. Outside
this: ``http.client``'s own debug switch, which prints to standard
output, and tracing installed by the caller.

**Throttling.** The transport keeps, per host, a limit on requests in
flight: halved on HTTP 429 or 503 (never below one), raised by one after
twenty healthy replies in a row (up to the starting limit), and reports
every change to the callbacks registered with
:meth:`HttpTransport.on_throttle`, as ``(host, limit, why)`` with ``why``
``"throttled"`` or ``"recovered"``. It reports the limit; it does not hold
sends back itself. A callback is called on the thread of the send whose
reply changed the limit, after the transport's locks are released; what it
raises is ignored; it must not block.
"""

from __future__ import annotations

import email.utils
import logging
import math
import ssl
import threading
import zlib
from collections.abc import Mapping
from datetime import datetime, timezone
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

__all__ = ["CHUNK", "HEALTHY_TO_RAISE", "REQUEST_LOGGER", "USER_AGENT", "HttpTransport"]

#: The most bytes read from the connection at once, and the most bytes one
#: step of decompression yields.
CHUNK = 64 * 1024
#: Healthy replies in a row after which a lowered limit is raised by one.
HEALTHY_TO_RAISE = 20
#: The logger ``urllib3`` writes each request line to.
REQUEST_LOGGER = "urllib3.connectionpool"
#: The encodings a request accepts, and the only ones decoded.
ACCEPT_ENCODING = "gzip, deflate"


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
    "deadline": ("deadline", "No complete reply: the send passed its hard deadline."),
    "too_large": ("too_large", "The reply passed the ceiling on reply bytes; reading stopped there."),
    "closed": ("connection", "No reply: the transport was closed."),
    "cancelled": ("connection", "No reply: the send's run was cancelled."),
    "failed": ("connection", "No reply: the send failed."),
}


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


class _Inflate:
    """One ``gzip`` or ``deflate`` layer, decompressed in steps of at most
    :data:`CHUNK` bytes (a small body that expands enormously is never
    expanded at once). ``deflate`` is read as zlib data, or as raw deflate
    data when it does not start as zlib data does. ``gzip`` may hold several
    members; bytes after a complete stream that do not begin another member
    are ignored, as ``urllib3`` ignores them. A stream that stops before its
    end, or that cannot be read, raises :class:`_Undecodable`."""

    def __init__(self, encoding: str) -> None:
        self._gzip = encoding in ("gzip", "x-gzip")
        self._object = zlib.decompressobj(16 + zlib.MAX_WBITS if self._gzip else zlib.MAX_WBITS)
        self._head = b""  # deflate: the first bytes, until it is known which kind
        self._decided = self._gzip
        self._fed = False  # the current stream has been given bytes
        self._complete = 0  # streams read to their end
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
                if not data:
                    return
                if not self._gzip:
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
                if self._complete:
                    self._ignoring = True
                    return
                raise _Undecodable() from None
            # A full step may leave output inside the stream.
            self._pending = len(out) >= CHUNK
            if out:
                yield out
            if obj.eof:
                self._complete += 1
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
        if not self._ignoring and self._fed and not self._object.eof:
            raise _Undecodable()  # the stream stopped before its end


class _Decoder:
    """The body through every ``Content-Encoding`` layer the response names,
    last applied first. A response that names an encoding the request did
    not accept is passed through as it came (the decoder then finds it is
    not the JSON expected)."""

    def __init__(self, header: Optional[str]) -> None:
        names = [n.strip().lower() for n in (header or "").split(",") if n.strip()]
        names = [n for n in names if n != "identity"]
        if any(n not in ("gzip", "x-gzip", "deflate") for n in names):
            names = []
        self._layers = [_Inflate(n) for n in reversed(names)]

    def _through(self, pieces: Any, layers: list) -> Any:
        if not layers:
            yield from pieces
            return
        first, rest = layers[0], layers[1:]
        for piece in pieces:
            yield from self._through(first.feed(piece), rest)

    def feed(self, data: bytes) -> Any:
        yield from self._through(iter((data,)), self._layers)

    def flush(self) -> Any:
        # Each layer's tail goes through the layers after it, then their tails.
        for i, layer in enumerate(self._layers):
            yield from self._through(layer.flush(), self._layers[i + 1:])


# --------------------------------------------------------------------------
# Retry-After as a date
# --------------------------------------------------------------------------


def _wait_in_seconds(pairs: tuple, now: datetime) -> tuple:
    """``pairs`` with a ``Retry-After`` written as an HTTP date rewritten as
    the seconds from the response's ``Date`` (or ``now`` without one) to
    that date, at least 0, as the decoder reads it. A value in seconds, or
    one that is neither, is left as it is."""
    value = header_value(pairs, "retry-after")
    if value is None:
        return pairs
    try:
        float(value.strip())
        return pairs
    except ValueError:
        pass
    when = _date(value)
    if when is None:
        return pairs
    base = _date(header_value(pairs, "date") or "") or now
    seconds = max(0.0, (when - base).total_seconds())
    text = f"{seconds:.3f}" if math.isfinite(seconds) else "0"
    return tuple((n, text if n.lower() == "retry-after" else v) for n, v in pairs)


def _date(text: str) -> Optional[datetime]:
    try:
        when = email.utils.parsedate_to_datetime(text.strip())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:  # pragma: no cover - older interpreters returned None
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# The request log
# --------------------------------------------------------------------------


class _KeyFilter(logging.Filter):
    """Rewrites every key the redactor holds out of a log record's message
    and arguments (text and bytes; anything else is left as it is)."""

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def _clean(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redactor.redact(value)
        if isinstance(value, (bytes, bytearray)):
            text = bytes(value).decode("latin-1")
            cleaned = self._redactor.redact(text)
            return value if cleaned == text else cleaned.encode("latin-1", "replace")
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = self._clean(record.msg)
            args = record.args
            if isinstance(args, tuple):
                record.args = tuple(self._clean(a) for a in args)
            elif isinstance(args, Mapping):
                record.args = {k: self._clean(v) for k, v in args.items()}
        except Exception:  # noqa: BLE001 - a record that cannot be read is dropped rather than passed on
            return False
        return True


# --------------------------------------------------------------------------
# Throttling
# --------------------------------------------------------------------------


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

    def note(self, host: str, status: int) -> None:
        """Count one reply from ``host`` with this HTTP status and report a
        change of its limit. (A send without a reply is not counted.)"""
        change: tuple = ()
        with self._lock:
            state = self._hosts.setdefault(host, [self._ceiling, 0])
            if status in (429, 503):
                state[1] = 0
                lowered = max(1, state[0] // 2)
                if lowered != state[0]:
                    state[0] = lowered
                    change = (host, lowered, "throttled")
            elif status < 500:
                if state[0] < self._ceiling:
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

    ``clock`` times each send and its deadline (the real clock by default);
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
        self._redactor = Redactor()
        self._filter = _KeyFilter(self._redactor)
        self._filter_lock = threading.Lock()
        self._filtering = False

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

    def _hold(self, credential: Any) -> Callable[[], None]:
        """Hold ``credential`` for the request log's filter while its send is
        in progress; returns the release."""
        if credential is None:
            return lambda: None
        logger = logging.getLogger(REQUEST_LOGGER)
        with self._filter_lock:
            release = self._redactor.hold(credential)
            if not self._filtering:
                logger.addFilter(self._filter)
                self._filtering = True

        def done() -> None:
            with self._filter_lock:
                release()
                if self._filtering and self._redactor.count == 0:
                    logger.removeFilter(self._filter)
                    self._filtering = False

        return done

    # -- one exchange ----------------------------------------------------------

    def _exchange(self, session: requests.Session, prepared: Any, request: Request, context: SendContext, full: str,
                  started: float) -> Reply:
        try:
            settings = session.merge_environment_settings(prepared.url, {}, True, None, None)
            verify = settings.get("verify")
            if verify is False or verify is None or verify == "":
                verify = True  # verification is never off
            adapter = session.get_adapter(prepared.url)
            connect = min(self._connect_timeout, context.timeout)
            if self._closed:  # closed since the session was taken: open nothing new
                return self._without_reply("closed", started)
            response = adapter.send(prepared, stream=True, timeout=(connect, context.timeout), verify=verify,
                                    cert=settings.get("cert"), proxies=settings.get("proxies") or {})
        except Exception as exc:  # noqa: BLE001 - every problem of sending is a failed reply
            return self._without_reply(_trouble_of_sending(exc), started)
        host = _HOSTS[_origin(request)]
        complete = False
        try:
            outcome = self._read(response, context, started)
            complete = outcome[0] is None
        finally:
            self._release(response, complete)
        trouble, status, pairs, body = outcome
        if trouble is not None:
            return self._without_reply(trouble, started, received=len(body))
        pairs = _wait_in_seconds(pairs, self._now())
        codes = request.for_[1] if request.for_ is not None else ALL
        batched = isinstance(codes, tuple) and len(set(codes)) > 1
        reply = decode_reply(status=status, headers=pairs, body=body, expects="table" if request.endpoint == "data" else "document",
                             credentials=context.credentials, url_bytes=len(full.encode("ascii")), batched=batched,
                             seconds=self._seconds(started))
        self._throttle.note(host, status)
        return reply

    def _read(self, response: Any, context: SendContext, started: float) -> tuple:
        """``(trouble, status, headers, body)``: the body read and decompressed
        in steps, with ``trouble`` None when it is complete."""
        try:
            status = int(response.status_code)
            pairs = tuple((str(n), str(v)) for n, v in response.headers.items())
        except Exception:  # noqa: BLE001 - a response that cannot be read is one that did not arrive
            return "cut_short", None, (), b""
        raw = response.raw
        ceiling = context.max_reply_bytes
        parts: list = []
        size = [0]

        def held(pieces: Any) -> bool:
            """Keep ``pieces``; whether the ceiling was passed (then stop)."""
            for piece in pieces:
                parts.append(piece)
                size[0] += len(piece)
                if size[0] > ceiling:
                    return True
            return False

        try:
            decoder = _Decoder(header_value(pairs, "content-encoding"))
            while True:
                trouble = self._interrupted(context, started)
                if trouble is not None:
                    return trouble, status, pairs, b"".join(parts)
                data = raw.read(CHUNK, decode_content=False) if raw is not None else b""
                if held(decoder.feed(data) if data else decoder.flush()):
                    return "too_large", status, pairs, b"".join(parts)
                if not data:
                    break
        except _Undecodable:
            return "undecodable", status, pairs, b"".join(parts)
        except Exception as exc:  # noqa: BLE001 - every problem of reading is a failed reply
            return _trouble_of_reading(exc), status, pairs, b"".join(parts)
        return self._interrupted(context, started), status, pairs, b"".join(parts)

    def _interrupted(self, context: SendContext, started: float) -> Optional[str]:
        if self._closed:
            return "closed"
        if context.cancelled:
            return "cancelled"
        if self._clock.monotonic() - started > context.deadline:
            return "deadline"
        return None

    @staticmethod
    def _release(response: Any, complete: bool) -> None:
        """Give the connection back when the body was read to its end, else
        close it (a body left half read cannot be reused)."""
        raw = getattr(response, "raw", None)
        try:
            if not complete and raw is not None:
                raw.close()
            release = getattr(raw, "release_conn", None)
            if release is not None:
                release()
        except Exception:  # noqa: BLE001 - releasing never raises
            pass

    # -- replies ---------------------------------------------------------------

    def _now(self) -> datetime:
        now = getattr(self._clock, "now", None)
        try:
            value = now() if now is not None else None
        except Exception:  # noqa: BLE001 - a clock without a date: the system's
            value = None
        return value if isinstance(value, datetime) else datetime.now(timezone.utc)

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
