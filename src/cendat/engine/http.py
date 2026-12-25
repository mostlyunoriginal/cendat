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
* **No cookie is sent, and none persists** (see "Cookies" below: one
  that a reply sets is taken into the response by ``requests``' adapter
  and removed before the reply is read).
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
* **Time.** The send's ``deadline`` is what is left of its attempt's
  deadline when the send is given (the engine passes the remainder), and
  runs on the transport's clock from the moment ``send`` is entered. Every
  socket-level wait is bounded by the lesser of the no-bytes timeout (the
  send's ``timeout``) and what is left of the deadline when the wait
  begins: connecting (also at most ``connect_timeout``), waiting for the
  headers, and each read of the body (the timeout of the connection's
  socket is set before each read, and given back afterwards; where no such
  socket can be found, or it refuses the timeout, the read goes on bounded
  only by the timeout set when the request was sent, and
  :attr:`HttpTransport.unbounded_reads` counts it). The body is
  read as it arrives: each read takes what has arrived, at most
  :data:`CHUNK` bytes, and does not wait for more (see "The two lines of
  ``urllib3``" below). The deadline, the cancel token and
  :meth:`HttpTransport.close` are looked at before the send, once more
  immediately before the request is handed to the adapter, after each read
  and before every step of decompression (a step that makes no output
  included); a socket that times out once the deadline has passed is
  reported as the deadline. **What cannot be interrupted** is one blocking
  step: a connect, the wait for the headers, one read of the socket (each
  bounded as above), and, for a body sent in chunks, the standard library
  reading a chunk's framing (its size line, up to 64 KiB, and the trailers)
  inside one read, each byte of which may take up to that bound, so a
  server that sends the framing slowly holds that one read for as long as
  it keeps sending. The transport does not return control at once; the
  engine does, and keeps the send's place among the sends in flight until
  it returns.
* **Encodings.** The body is decompressed here: ``gzip`` (``x-gzip`` is
  read as its alias) and ``deflate``, the encodings the request accepts, at
  most :data:`MAX_ENCODINGS` layers (``identity`` is no layer). A reply
  with a body encoded any other way, or in more layers, is a failed reply,
  whatever its bytes; a reply without a body has nothing to decode and is
  not refused for its ``Content-Encoding``. Decompression goes in steps of
  at most :data:`CHUNK` bytes. The ceiling (``SendContext.max_reply_bytes``)
  counts the final body: past it the read stops (``reply_too_large``). What a
  layer makes for the next one is never held, only passed on a step at a time;
  so that it cannot go on for ever and make nothing, it may be longer than the
  ceiling by :func:`_packing`, more than any packing adds to what it packs,
  and past that the read stops the same way.
* **The declared length is honoured or the reply refused.** When the reply
  has a body that a ``Content-Length`` measures (not a 1xx, 204 or 304, nor
  a body sent in chunks), the bytes read off the wire, counted before
  decompression and by the transport itself on both lines of ``urllib3``,
  must come to it, or the reply was cut short. The declaration is read as
  text: space around a value is dropped, leading zeros too, and the digits
  are compared as they are, however many there are; a value repeated (in
  one header, ``42, 42``, or in two headers that agree) is that value.
  Values that disagree, or text that is not a length, make the reply a
  failed one (retryable, ``connection_error``) whose reason says the
  declared length could not be checked; its body is not read. (A body sent
  in chunks ends at its zero-length chunk: the standard library accepts a
  zero chunk followed by the end of the connection without the last blank
  line, and so does the transport.)
* **A data reply may be read as it arrives** (``SendContext.decoding.receive``,
  :class:`cendat.engine.attempts.Arrival`). Its body is then given to a receiver
  piece by piece as it is decompressed, and nothing of it is kept here; the
  ceiling, the time that is left and the decoding are the receiver's. The
  receiver works between two reads, so a read brings no more than it can work
  through in a short time: :data:`CHUNK` bytes of a plain body, and of a
  compressed one :data:`PACKED_READ` bytes, whatever the reply was like so far
  (deflate makes at most 1,032 bytes of one, so about 4 MiB; with two layers
  :data:`PACKED_READ_TWICE`, for the same). What
  it says went wrong on the engine's side is no trouble of the connection's:
  the send ends as one that is not wanted, and is not counted against the host.
* **What is held** of any other reply. The bytes read are held once, in one buffer that grows,
  and handed to :func:`~cendat.engine.replies.decode_reply` as they are; a
  failed read holds none of them past its return. The ceiling bounds the
  bytes read (at most the ceiling plus one step). A table is then decoded
  a row at a time, backed by that buffer: measured at 1.08 to 3.2 times the
  body at the peak (the higher figures for small bodies). Holding a whole
  reply is the engine's budget to enforce, not this ceiling's.
* **A gzip body may hold several members.** Each is read to its end and
  must pass its check. Bytes after a complete member that begin another
  (the gzip magic, ``1f 8b``; a lone ``1f`` at the end counts) are that
  member, which must end and pass its check too, or the whole reply cannot
  be read; bytes that do not begin a member are ignored, as ``urllib3``
  ignores them. A layer of more than :data:`MAX_GZIP_MEMBERS` members is a
  failed reply (and one more for each 4 KiB the layer made, so a long
  reply whose every block is a member is read).
* **A throttled reply keeps what its headers said.** Once the status line
  and headers of an HTTP 429 or 503 have arrived, the reply is that status
  with its ``Retry-After``: its body is not read, so a body that then
  times out, is cut short or passes the ceiling changes nothing.
* **Nothing of ``requests`` crosses back.** A response becomes a reply only
  through :func:`cendat.engine.replies.decode_reply` (which also refuses a
  reply that repeats a key held, and recognises the invalid-key answer, and,
  for a boundary page that may be divided
  (:func:`~cendat.contracts.transport.divisible`), the boundary service's
  refusal of a reply too large); a
  send without a complete response becomes one through
  :func:`~cendat.contracts.transport.classify`. The failure reasons are
  written here, one fixed text per kind of trouble: they name no exception
  class, no URL and nothing a server sent.
* **A user agent** naming the package and its version, and nothing else.

**Cookies.** Each session's cookie jar refuses every cookie, the session's
cookie handling is never entered, and a prepared request that carries a
``Cookie`` header is refused, so no cookie is ever sent. ``requests``' own
adapter (``HTTPAdapter.build_response``) extracts a reply's cookies into the
response object's jar (the service's refusal of a key sets one holding the
whole request URL, key included): the transport empties that jar as soon
as the adapter returns the response, before anything else is read from it.
Nothing copies a cookie anywhere else, and nothing of one persists past the
send.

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

**Closing and cancelling.** :meth:`HttpTransport.close` closes the
sessions. A send in progress then returns a failed reply
(``connection_error``) at its next read or step, or when its response
arrives; a send after ``close`` is a failed reply of the same kind, not an
exception: an engine may still have sends lingering when its transport is
closed, and they must end quietly. A token set on entry gives
:func:`~cendat.contracts.transport.cancelled_reply` even on a closed
transport. At the last check before handoff to the adapter a closed
transport reports closure first. An open one reports expiry
(``EXPIRED_REASON``) if the deadline has passed, even if the token is
set, and cancellation if the token alone is set. In each case nothing
was sent. From handoff on, the request may reach the service. A send
then stopped for its cancel, by an exception or between two reads, with
bytes received or without, gives
:func:`~cendat.contracts.transport.cancelled_in_flight_reply`.

**When a reply arrived.** The reply's moment (``Reply.seconds``, and what
``SendContext.decoding`` is told) is taken as soon as it has been read, before
its socket is given its own timeout back and its connection is given back. A
body is then decoded in a turn of the
engine's interpreter permit, taken once the connection is back and the keys
the reply is searched for have been read; a reply
without a body (a throttled one, whose body is not read, and the refusal of a
key) takes none, so a host's pause is noted at once. A reply nobody wants any
more is not decoded.

**The logs of the HTTP libraries.** ``urllib3`` writes each request line,
the query string included, to ``urllib3.connectionpool`` at DEBUG, and
``urllib3.connection`` writes the request URL at WARNING when a server or
a proxy sends headers it cannot parse (a WARNING is printed even when
nobody configured logging). One filter serves the whole process, shared by
every transport: it is put on the logger ``urllib3`` and every logger under
it, and on ``requests`` and every logger under it, that exist when a key
starts being held (they are looked for again each time, the look repeated
until no logger was made during it, so a logger made later is covered from
the next send that holds a key), and it is never removed. It knows every
key held for a send in progress, in any transport: the send's own key and
every key its context names (``SendContext.credentials``, the keys the
engine holds, ``held`` included), counted, so two sends holding the same
key do not release each other; it does nothing while none is held. While
one is, it takes one fixed snapshot of the keys held as it begins a record,
used for the whole record (a hold that ends meanwhile changes nothing), and
redacts the record as it will be printed: its message formatted with its
arguments, which then replace the message (the arguments are emptied), its
exception text and stack text, and **every other field of the record**
(each value in the record's dictionary: text, bytes, and tuples, lists and
mappings of them, to :data:`~cendat.engine.credential.REDACT_DEPTH`
levels; so an ``extra=`` field, the thread's name and every standard field
a formatter may print), each by the engine's redaction
(:class:`~cendat.engine.credential.Redactor`: the key plain, in any letter
case, or written character by character in the forms the redactor
recognises). A record that cannot be formatted is dropped. **Not
covered:** a key that a caller's format string assembles from pieces in
different fields (each field alone holds no key, so neither is changed,
and a format that prints them side by side prints the key); a field whose
value is an object of another kind, printed through its own text; a record
written to a logger outside those two families (by the caller's own code,
say); a logger of the two families made after the last look, until the
next send that holds a key; ``http.client``'s own debug output
(``debuglevel``), which goes to standard output, not to logging; a record
whose text was formatted before it reached the logger (by a caller's filter
or adapter); and tracing installed by the caller.

**Throttling.** The transport keeps, per host, a limit on requests in
flight: halved on HTTP 429 or 503 (never below one), raised by one after
twenty healthy replies in a row (up to the starting limit); and a pause:
the instant, on the transport's clock, before which nothing should be sent,
moved later by every 429 or 503 that asks for a wait (``Retry-After``, at
most two minutes), whatever else the reply is classified as (one that
repeats a key or refuses one included: such a reply itself carries no
wait), at the lowest limit too. :meth:`HttpTransport.throttle` returns both
as one consistent :class:`~cendat.contracts.transport.HostThrottle`, with a
version that grows at every change of either: it is
the authority. Every change of the limit is also told to the callbacks
registered with :meth:`HttpTransport.on_throttle`, as ``(host, limit,
why)`` with ``why`` ``"throttled"`` or ``"recovered"``. They are advice: a
callback is called on the thread of the send whose reply changed the limit,
after the transport's locks are released, so changes made at once may be
told in either order; it is not told of a pause; what it raises is ignored;
it must not block. A healthy reply is a table, a document or an empty
answer (a 2xx, or a 204, that decoded); any other reply ends the run of
healthy ones: a 404, an error, a failure without a reply (a send cancelled
or closed by the caller before its reply arrived says nothing of the host
and is not counted). It reports the limit and the pause; it does not hold
sends back itself.

**The two lines of ``urllib3``.** ``requests`` 2.27, the oldest supported,
goes with ``urllib3`` 1.26. ``urllib3`` 2 has ``HTTPResponse.read1``, which
reads what has arrived: the transport uses it. On 1.26 it does not exist;
the transport then reads the ``http.client`` response under it
(``HTTPResponse._fp.read1``), which takes what has arrived the same way, so
the bound above holds on both lines; reading it directly bypasses
``urllib3``'s own bookkeeping, which the transport does not use (it counts
the bytes itself and closes or gives back the connection itself). Only
``urllib3`` 2 checks a ``Content-Length`` on its own by default, and only
in the forms it reads; the transport checks it on both, in every form.
"""

from __future__ import annotations

import contextlib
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
    CANCELLED_REASON,
    EXPIRED_REASON,
    HOSTS,
    IN_FLIGHT_REASON,
    KEY_PARAMETER,
    TIGER_ORIGIN,
    HostThrottle,
    SendContext,
    SendFacts,
    classify,
    divisible,
    request_url,
)

from .clock import Clock
from .credential import Credential, Redactor, redact_record
from .permit import crossing
from .replies import decode_reply, header_value, retry_after

__all__ = ["CHUNK", "HEALTHY_TO_RAISE", "LIBRARY_LOGGERS", "MAX_ENCODINGS", "MAX_GZIP_MEMBERS", "REQUEST_LOGGER", "USER_AGENT",
           "HttpTransport"]

#: The most bytes read from the connection at once, and the most bytes one
#: step of decompression yields.
CHUNK = 64 * 1024
#: The most compressed bytes read at once for a receiver, with one layer of
#: compression and with two (see "A data reply may be read as it arrives").
PACKED_READ, PACKED_READ_TWICE = 4096, 4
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
#: The most gzip members one layer of a reply may hold. A server writes one
#: member, or one per block it compresses on its own; no reply the services
#: send comes near this many.
MAX_GZIP_MEMBERS = 1024
#: The shortest socket timeout set, in seconds (a timeout of zero would
#: make the socket non-blocking).
_SHORTEST_WAIT = 0.001
_ACCEPTED = ("gzip", "x-gzip", "deflate")
_GZIP_MAGIC = b"\x1f\x8b"
#: The statuses of a throttled reply: the limit halves on them, and their
#: body is never read.
_THROTTLED = (429, 503)


def _version() -> str:
    try:
        return metadata.version("cendat")
    except metadata.PackageNotFoundError:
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
    "length": ("connection", "No complete reply: the reply's declared length could not be checked (it is not one length)."),
    "undecodable": ("connection", "No complete reply: the reply's compressed body could not be read."),
    "members": ("connection", "No complete reply: the reply's compressed body holds more gzip members than any reply would."),
    "encoding": ("connection", "No complete reply: the reply's body is encoded in a way the request does not accept."),
    "deadline": ("deadline", "No complete reply: the send passed its hard deadline."),
    "too_large": ("too_large", "The reply passed the ceiling on reply bytes; reading stopped there."),
    "closed": ("connection", "No reply: the transport was closed."),
    "cancelled": ("connection", CANCELLED_REASON),
    "expired": ("deadline", EXPIRED_REASON),
    "in_flight": ("connection", IN_FLIGHT_REASON),
    "failed": ("connection", "No reply: the send failed."),
}
#: What a receiver's word to stop comes to. ``failed`` is trouble on the engine's
#: side, which it tells its owner itself.
_STOPS = {"cancelled": "in_flight", "deadline": "deadline", "too_large": "too_large", "failed": "in_flight"}
#: Troubles of the caller's making, which say nothing of the host.
_OURS = ("closed", "cancelled", "expired", "in_flight")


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


class _TooManyMembers(Exception):
    """A gzip layer holds more than :data:`MAX_GZIP_MEMBERS` members."""


class _Interrupted(Exception):
    """The send was cancelled, passed its deadline or its transport was
    closed, noticed inside a step of reading or decompressing."""

    def __init__(self, trouble: str) -> None:
        super().__init__(trouble)
        self.trouble = trouble


def _never() -> None:
    return None


class _Inflate:
    """One ``gzip`` or ``deflate`` layer, decompressed in steps of at most
    :data:`CHUNK` bytes (a small body that expands enormously is never
    expanded at once). ``deflate`` is read as zlib data, or as raw deflate
    data when it does not start as zlib data does. ``gzip`` may hold several
    members: bytes after a complete member that begin with the gzip magic
    are another member, which must end and pass its check (a lone first
    byte of the magic at the end is a member cut short); bytes that do not
    begin a member are ignored, as ``urllib3`` ignores them; more than
    :data:`MAX_GZIP_MEMBERS` members raise :class:`_TooManyMembers`. A
    stream that stops before its end, or that cannot be read, raises
    :class:`_Undecodable`. ``check`` is called before every step, whether
    or not the step makes any output; it raises to stop."""

    def __init__(self, encoding: str, check: Callable[[], None] = _never) -> None:
        self._check = check
        self._members = 1
        self._gzip = encoding in ("gzip", "x-gzip")
        self._object = zlib.decompressobj(16 + zlib.MAX_WBITS if self._gzip else zlib.MAX_WBITS)
        self._head = b""  # deflate: the first bytes, until it is known which kind
        self._decided = self._gzip
        self._fed = False  # the current stream has been given bytes
        self._after = b""  # gzip: bytes after a complete member, until it is known whether they begin another
        self._ignoring = False
        self._pending = False  # the last step was full: more output may wait
        self._made = 0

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
                self._members += 1
                if self._members > MAX_GZIP_MEMBERS + self._made // 4096:
                    raise _TooManyMembers()
                obj = self._object = zlib.decompressobj(16 + zlib.MAX_WBITS)
                self._fed = False
            if not data and not self._pending:
                return
            self._check()
            self._fed = self._fed or bool(data)
            try:
                out = obj.decompress(data, CHUNK)
            except zlib.error:
                raise _Undecodable() from None
            # A full step may leave output inside the stream.
            self._pending = len(out) >= CHUNK
            self._made += len(out)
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


def _packing(nbytes: int) -> int:
    """No less than packing ``nbytes`` once can add to them: five bytes for each
    block of 16 KiB that is stored as it is, and some twenty for each member."""
    return 1024 * 1024 + nbytes // 64


class _Decoder:
    """The body through every ``Content-Encoding`` layer the response names,
    last applied first. A response that names an encoding the request did
    not accept, or more than :data:`MAX_ENCODINGS` layers (``identity`` is
    no layer), raises :class:`_Unaccepted` at its first body byte (an empty
    body has nothing to decode). With a ``ceiling``, what any layer but the
    last makes for the next is bounded by it and :func:`_packing`
    (:class:`_TooLarge`); the last
    layer's output, the body, is bounded by the reader. ``check`` is called
    before every step of every layer (see :class:`_Inflate`)."""

    def __init__(self, header: Optional[str], *, ceiling: Optional[int] = None, check: Callable[[], None] = _never) -> None:
        names = [n.strip().lower() for n in (header or "").split(",") if n.strip()]
        names = [n for n in names if n != "identity"]
        self._refused = len(names) > MAX_ENCODINGS or any(n not in _ACCEPTED for n in names)
        self._layers = [] if self._refused else [_Inflate(n, check) for n in reversed(names)]
        self._ceiling = None if ceiling is None else ceiling + _packing(ceiling)
        self._made = [0] * len(self._layers)

    @property
    def layers(self) -> int:
        return len(self._layers)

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

#: What :func:`_content_length` returns for a declared length that cannot
#: be checked.
_UNCHECKABLE = "uncheckable"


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


def _content_length(status: int, pairs: tuple) -> Optional[str]:
    """The bytes a reply's ``Content-Length`` declares, as decimal digits
    without leading zeros (compared as text, never converted: a declaration
    may hold more digits than the interpreter reads as a number); None when
    the reply has no body it measures (a 1xx, 204 or 304, a body sent in
    chunks) or declares none; :data:`_UNCHECKABLE` when what it declares is
    not one length. Space around a value is dropped; a value repeated (in
    one header, ``42, 42``, or in several) is that value; values that
    disagree, or text that is not digits, cannot be checked."""
    if status < 200 or status in (204, 304) or header_value(pairs, "transfer-encoding") is not None:
        return None
    found: Optional[str] = None
    for name, value in pairs:
        if name.lower() != "content-length":
            continue
        for part in value.split(","):
            digits = part.strip(" \t")
            if not digits or not digits.isascii() or not digits.isdigit():
                return _UNCHECKABLE
            digits = digits.lstrip("0") or "0"
            if found is not None and digits != found:
                return _UNCHECKABLE
            found = digits
    return found


class _Socket:
    """The socket under a ``urllib3`` response (its connection's,
    ``raw._connection.sock``) and its own timeout, read once: the socket
    whose timeout each read of the body sets, and which is given its own
    timeout back afterwards. :meth:`find` gives None when there is no such
    socket, or it lacks ``gettimeout`` or ``settimeout``, or ``gettimeout``
    fails: a timeout that could not be given back would stay on a
    connection that may serve another request, so such a socket is not
    touched at all."""

    __slots__ = ("sock", "original")

    def __init__(self, sock: Any, original: Any) -> None:
        self.sock, self.original = sock, original

    @classmethod
    def find(cls, raw: Any) -> Optional["_Socket"]:
        try:
            sock = getattr(getattr(raw, "_connection", None), "sock", None)
            if not (callable(getattr(sock, "settimeout", None)) and callable(getattr(sock, "gettimeout", None))):
                return None
            return cls(sock, sock.gettimeout())
        except Exception:  # noqa: BLE001 - a socket that cannot say its timeout is not touched
            return None

    def bound(self, seconds: float) -> bool:
        """Set the socket's timeout; whether it took it."""
        try:
            self.sock.settimeout(seconds)
            return True
        except Exception:  # noqa: BLE001 - the read goes on without the bound
            return False

    def restore(self) -> bool:
        """Give the socket its own timeout back; whether it took it."""
        return self.bound(self.original)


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
    its end (only then is its connection given back). ``sock``: the socket
    whose timeout the reading changed, to be given its own again.
    ``receiver``: what the body was given to as it arrived, in place of
    ``body``."""

    __slots__ = ("trouble", "status", "pairs", "body", "received", "whole", "sock", "receiver")

    def __init__(self, trouble: Optional[str], status: Optional[int] = None, pairs: tuple = (), body: Any = None,
                 received: int = 0, whole: bool = False) -> None:
        self.trouble, self.status, self.pairs, self.body = trouble, status, pairs, body
        self.received, self.whole = received, whole
        self.sock: Optional[_Socket] = None
        self.receiver: Any = None


# --------------------------------------------------------------------------
# The logs of the HTTP libraries
# --------------------------------------------------------------------------


#: The fields of a record the filter rewrites itself; every other field is
#: redacted as it is.
_FORMATTED = frozenset({"msg", "args", "exc_info", "exc_text", "stack_info"})


class _KeyFilter(logging.Filter):
    """While the redactor holds a key, rewrites each record as it will be
    printed (see the module docstring); else passes it untouched."""

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        redact = self._redactor.snapshot()  # one set of keys for the whole record
        if redact is None:
            return True
        try:
            message = redact(record.getMessage())
            exc_text = record.exc_text
            if record.exc_info and not exc_text:
                exc_text = logging.Formatter().formatException(record.exc_info)
            exc_text = redact(exc_text) if exc_text else exc_text
            stack = redact(record.stack_info) if record.stack_info else record.stack_info
            fields = {}
            for name, value in list(vars(record).items()):
                if name not in _FORMATTED:
                    new = redact_record(value, redact)
                    if new is not value:
                        fields[name] = new
        except Exception:  # noqa: BLE001 - a record that cannot be read is dropped rather than passed on
            return False
        record.msg, record.args = message, ()
        record.exc_info, record.exc_text, record.stack_info = None, exc_text, stack
        for name, value in fields.items():
            setattr(record, name, value)
        return True


class _LogGuard:
    """The one request-log filter of the process, and the keys it knows
    (see the module docstring)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.redactor = Redactor()
        self.filter = _KeyFilter(self.redactor)
        self._looked = -1  # how many loggers there were when they were last looked through

    def hold(self, *credentials: Any) -> Callable[[], None]:
        """Hold ``credentials`` (each a :class:`Credential`; anything else is
        skipped) while their send is in progress, the filter on every
        logger of the libraries first; returns the release of them all."""
        held = []
        for credential in credentials:
            if isinstance(credential, Credential) and not any(c is credential for c in held):
                held.append(credential)
        if not held:
            return lambda: None
        self._install()
        releases = [self.redactor.hold(c) for c in held]

        def release() -> None:
            for one in releases:
                one()

        return release

    def _install(self) -> None:
        """Put the filter on every logger of the two families. The count of
        loggers is taken before each look, and the look is repeated until
        no logger was made during it, so a logger made meanwhile is never
        missed; a logger made after the last look is covered when the next
        send holds a key."""
        manager = logging.Logger.manager
        prefixes = tuple(f"{name}." for name in LIBRARY_LOGGERS)
        with self._lock:
            size = len(manager.loggerDict)
            if size == self._looked:
                return
            for _ in range(8):
                names = {n for n in list(manager.loggerDict) if n in LIBRARY_LOGGERS or n.startswith(prefixes)}
                for name in names | set(LIBRARY_LOGGERS) | {REQUEST_LOGGER, "urllib3.connection"}:
                    logger = logging.getLogger(name)
                    if self.filter not in logger.filters:
                        logger.addFilter(self.filter)
                after = len(manager.loggerDict)
                if after == size:
                    self._looked = size
                    return
                size = after
            self._looked = -1  # loggers are still being made: look again on the next hold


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
    """The limit on requests in flight and the pause, per host (see the
    module docstring). Thread-safe."""

    def __init__(self, ceiling: int) -> None:
        self._ceiling = ceiling
        self._lock = threading.Lock()
        self._hosts: dict = {}  # host -> [limit, healthy in a row, pause until (or None), version]
        self._version = 0  # grows with every change of a limit or a pause
        self._callbacks: dict = {}
        self._next = 0

    def _state(self, host: str) -> list:
        return self._hosts.get(host) or [self._ceiling, 0, None, 0]

    def limit(self, host: str) -> int:
        with self._lock:
            return self._state(host)[0]

    def observe(self, host: str, now: float) -> HostThrottle:
        """One consistent observation of ``host``: its limit and its pause
        (None once ``now`` has reached it)."""
        with self._lock:
            limit, _, until, version = self._state(host)
        return HostThrottle(limit=limit, pause_until=until if until is not None and until > now else None, version=version)

    def set_ceiling(self, ceiling: int) -> None:
        """Move the full limit. A host at it goes along; one that is lowered
        stays where it is, never above the new one, which it climbs to by
        healthy replies. A pause stays."""
        changes = []
        with self._lock:
            before, self._ceiling = self._ceiling, ceiling
            for host, state in self._hosts.items():
                now = ceiling if state[0] >= before else min(state[0], ceiling)
                if now != state[0]:
                    changes.append((host, now, "recovered" if now > state[0] else "throttled"))
                    state[0] = now
                    self._changed(state)
            callbacks = list(self._callbacks.values()) if changes else []
        self._tell(callbacks, changes)

    def _changed(self, state: list) -> None:
        """Called with the lock held, in the step that changed ``state``."""
        self._version += 1
        state[3] = self._version

    @staticmethod
    def _tell(callbacks: list, changes: list) -> None:
        for change in changes:
            for callback in callbacks:
                try:
                    callback(*change)
                except Exception:  # noqa: BLE001 - a callback never breaks a send
                    pass

    def register(self, callback: Callable[[str, int, str], None]) -> Callable[[], None]:
        with self._lock:
            token = self._next
            self._next += 1
            self._callbacks[token] = callback

        def unregister() -> None:
            with self._lock:
                self._callbacks.pop(token, None)

        return unregister

    def note(self, host: str, reply: Reply, *, wait: Optional[float] = None, now: float = 0.0) -> None:
        """Count one reply from ``host`` and report a change of its limit.
        ``wait`` is the wait a throttled reply asked for, whatever the reply
        is classified as: the pause becomes ``now + wait`` unless it already
        ends later."""
        change: tuple = ()
        with self._lock:
            state = self._hosts.setdefault(host, [self._ceiling, 0, None, 0])
            if reply.status in _THROTTLED:
                state[1] = 0
                if wait is not None and math.isfinite(now + wait) and (state[2] is None or now + wait > state[2]):
                    state[2] = now + wait
                    self._changed(state)
                lowered = max(1, state[0] // 2)
                if lowered != state[0]:
                    state[0] = lowered
                    self._changed(state)
                    change = (host, lowered, "throttled")
            elif _healthy(reply) and state[0] < self._ceiling:
                state[1] += 1
                if state[1] >= HEALTHY_TO_RAISE:
                    state[0] += 1
                    state[1] = 0
                    self._changed(state)
                    change = (host, state[0], "recovered")
            else:
                state[1] = 0
            callbacks = list(self._callbacks.values()) if change else []
        self._tell(callbacks, [change] if change else [])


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
        #: Diagnostic: how many reads of a body went without the per-read
        #: bound on the socket's timeout (see "Time" in the module
        #: docstring), because the response had no socket the transport
        #: could find under it (``raw._connection.sock`` with ``gettimeout``
        #: and ``settimeout``), or the socket refused the timeout. Such a
        #: read is still bounded by the timeout ``urllib3`` set when the
        #: request was sent (the send's no-bytes timeout, or less), and the
        #: deadline is still looked at after it. Only counted; never raises.
        self.unbounded_reads = 0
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

    def throttle(self, host: str) -> HostThrottle:
        """The throttle of ``host`` now: its limit on requests in flight and
        the instant, on this transport's clock, before which nothing should
        be sent to it (None when no pause is pending). The authority the
        callbacks only advise of."""
        return self._throttle.observe(host, self._clock.monotonic())

    def set_max_in_flight(self, limit: int) -> None:
        """Change the limit every host starts at and recovers to
        (``max_in_flight``). A host that is throttled now stays so: its limit
        is only ever cut to the new one, and climbs to it by healthy replies.
        The connection pools keep the size they were made with: a pool never
        makes a send wait, and what goes past its size is only not reused."""
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise ValueError("limit is a whole number of 1 or more")
        self._throttle.set_ceiling(limit)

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
        release = self._hold(credential, context)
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
    def _hold(credential: Any, context: SendContext) -> Callable[[], None]:
        """Hold for the request-log filter, while the send is in progress,
        its credential and every credential its context names
        (``SendContext.credentials``: the keys the engine holds); returns
        the release."""
        try:
            held = tuple(context.credentials)
        except Exception:  # noqa: BLE001 - the engine's list could not be read: the send's own key is still held
            held = ()
        return _LOG_GUARD.hold(credential, *held)

    # -- one exchange ----------------------------------------------------------

    def _exchange(self, session: requests.Session, prepared: Any, request: Request, context: SendContext, full: str,
                  started: float) -> Reply:
        host = _HOSTS[_origin(request)]
        entered = False  # whether the request was handed to the adapter: from then on it may have gone out
        try:
            settings = session.merge_environment_settings(prepared.url, {}, True, None, None)
            verify = settings.get("verify")
            if verify is False or verify is None or verify == "":
                verify = True  # verification is never off
            adapter = session.get_adapter(prepared.url)
            trouble = self._interrupted(context, started)  # closed, cancelled or late since the send began: send nothing
            if trouble is not None:
                return self._without_reply(trouble, started)
            wait = self._socket_wait(context, started)
            connect = max(_SHORTEST_WAIT, min(self._connect_timeout, wait))
            entered = True
            response = adapter.send(prepared, stream=True, timeout=(connect, wait), verify=verify,
                                    cert=settings.get("cert"), proxies=settings.get("proxies") or {})
        except Exception as exc:  # noqa: BLE001 - every problem of sending is a failed reply
            trouble = self._interrupted(context, started, entered) or _trouble_of_sending(exc)
            reply = self._without_reply(trouble, started)
            return reply if trouble in _OURS else self._noted(host, reply)
        _forget_cookies(response)
        read = None
        receiver = None
        decoding = context.decoding
        codes = request.for_[1] if request.for_ is not None else ALL
        batched = isinstance(codes, tuple) and len(set(codes)) > 1

        def begin(status: int, pairs: tuple) -> Any:
            """What takes a data reply in as it arrives, if anything does."""
            nonlocal receiver
            receive = getattr(decoding, "receive", None)
            if receive is not None and request.endpoint == "data":
                receiver = receive(status, pairs, url_bytes=len(full.encode("ascii")), batched=batched, now=self._now())
            return receiver

        wanted = True
        seconds = 0.0
        try:
            read = self._read(response, context, started, begin)
            if read.trouble is None:
                # The reply's moment: before its connection is seen to (its
                # socket given its own timeout back, then the connection
                # given back), which may take its time.
                if decoding is not None:
                    wanted = decoding.arrived(read.received)
                seconds = self._seconds(started)
        finally:
            whole = read is not None and read.whole
            if read is not None and read.sock is not None and not read.sock.restore():
                whole = False  # a socket that did not take its own timeout back is closed, not reused
            self._release(response, whole)
            if receiver is not None and (read is None or read.trouble is not None or not wanted):
                receiver.abandon()
        if read.trouble is not None:
            reply = self._without_reply(read.trouble, started, received=read.received)
            return reply if read.trouble in _OURS else self._noted(host, reply, read)
        if (read.body or read.receiver is not None) and not wanted:
            return self._without_reply("in_flight", started, received=read.received)
        if read.receiver is not None:
            took = read.receiver.finish(seconds)
            if took is None:
                return self._without_reply("in_flight", started, received=read.received)
            return self._noted(host, took, read)
        # The keys the reply is searched for: read now that it is in, and
        # outside the turn, for the engine's list of them is not ours to run
        # there.
        crossing("a reading of the keys held")
        credentials = context.credentials
        # No body, nothing to take a turn for: a throttled host's pause is
        # noted at once.
        with decoding.turn() if decoding is not None and read.body else contextlib.nullcontext():
            if decoding is not None and read.body and context.cancelled:  # while it waited
                return self._without_reply("in_flight", started, received=read.received)
            reply = decode_reply(status=read.status, headers=read.pairs, body=read.body,
                                 expects="table" if request.endpoint == "data" else "document", credentials=credentials,
                                 url_bytes=len(full.encode("ascii")), batched=batched, seconds=seconds, now=self._now(),
                                 divisible=divisible(request))
        return self._noted(host, reply, read)

    def _noted(self, host: str, reply: Reply, read: Optional[_Read] = None) -> Reply:
        """Count the reply in ``host``'s throttle. A throttled reply's wait
        is read from its headers here, so that it moves the pause whatever
        else the reply is classified as (a reply that repeats a key, or
        refuses one, carries no wait of its own)."""
        wait = None
        if read is not None and read.status in _THROTTLED:
            try:
                wait = retry_after(read.pairs, self._now())
            except Exception:  # noqa: BLE001 - a wait that cannot be read is no wait
                wait = None
        self._throttle.note(host, reply, wait=wait, now=self._clock.monotonic())
        return reply

    def _socket_wait(self, context: SendContext, started: float, receiver: Any = None) -> float:
        """The longest one blocking step may wait now: the lesser of the
        no-bytes timeout and what is left of the deadline (of a receiver's
        reply, what it says is left)."""
        left = receiver.left() if receiver is not None else context.deadline - (self._clock.monotonic() - started)
        return max(_SHORTEST_WAIT, min(context.timeout, left))

    def _read(self, response: Any, context: SendContext, started: float,
              begin: Callable[[int, tuple], Any] = lambda status, pairs: None) -> _Read:
        """The response read: its body read as it arrives and decompressed
        in steps into one buffer (see the module docstring); a throttled
        reply's body is not read. The socket is left as the reading had it
        (:attr:`_Read.sock`): whoever asked sees to it once the arrival was
        told. ``begin(status, pairs)`` gives what takes the body in piece by
        piece instead (None: nothing does)."""
        try:
            status = int(response.status_code)
            pairs = tuple((str(n), str(v)) for n, v in response.headers.items())
        except Exception:  # noqa: BLE001 - a response that cannot be read is one that did not arrive
            return _Read("cut_short")
        if status in _THROTTLED:
            return _Read(None, status, pairs, b"")
        expected = _content_length(status, pairs)
        if expected == _UNCHECKABLE:
            return _Read("length")
        receiver = begin(status, pairs)
        streams = receiver is not None and getattr(receiver, "streams", True)
        ceiling = None if streams else context.max_reply_bytes
        body = bytearray()
        # A receiver that has a ceiling of its own counts the body by it.
        packed = getattr(receiver, "ceiling", None) if streams else ceiling

        def check() -> None:
            trouble = self._interrupted(context, started, True, receiver)
            if trouble is not None:
                raise _Interrupted(trouble)

        def held() -> int:
            return len(body) if receiver is None else receiver.received

        decoder = _Decoder(header_value(pairs, "content-encoding"), ceiling=packed, check=check)
        read = _reader(response.raw)
        sock = _Socket.find(response.raw)
        touched = False  # whether the socket's timeout was changed

        def ended(got: _Read) -> _Read:
            got.receiver = receiver
            if touched:
                got.sock = sock  # the connection may serve another request: with its own timeout again
            return got

        wire = 0  # bytes off the wire, before decompression
        most = CHUNK if not streams else (CHUNK, PACKED_READ, PACKED_READ_TWICE)[decoder.layers]
        try:
            while True:
                check()
                if sock is not None and sock.bound(self._socket_wait(context, started, receiver)):
                    touched = True
                else:
                    self._count_unbounded()
                if receiver is not None:
                    receiver.reading()
                data = read(most)
                wire += len(data)
                for piece in decoder.feed(data) if data else decoder.flush():
                    if receiver is not None:
                        stop = receiver.take(piece)
                        if stop is not None:
                            return ended(_Read(_STOPS[stop], received=receiver.received))
                        continue
                    body += piece
                    if ceiling is not None and len(body) > ceiling:
                        return ended(_Read("too_large", received=len(body)))
                    check()
                if not data:
                    break
        except _Interrupted as stop:
            return ended(_Read(stop.trouble, received=held()))
        except _Undecodable:
            return ended(_Read("undecodable", received=held()))
        except _TooManyMembers:
            return ended(_Read("members", received=held()))
        except _Unaccepted:
            return ended(_Read("encoding", received=held()))
        except _TooLarge:
            return ended(_Read("too_large", received=held()))
        except Exception as exc:  # noqa: BLE001 - every problem of reading is a failed reply
            return ended(_Read(self._interrupted(context, started, True, receiver) or _trouble_of_reading(exc), received=held()))
        if expected is not None and str(wire) != expected:
            return ended(_Read("cut_short", received=held()))
        trouble = self._interrupted(context, started, True, receiver)
        if trouble is not None:
            return ended(_Read(trouble, received=held(), whole=True))
        return ended(_Read(None, status, pairs, body, held(), whole=True))

    def _count_unbounded(self) -> None:
        with self._lock:
            self.unbounded_reads += 1

    def _interrupted(self, context: SendContext, started: float, in_flight: bool = False,
                     receiver: Any = None) -> Optional[str]:
        """Why the send stops now, if it does. ``in_flight``: the request
        was handed to the network, so a cancel no longer means that nothing
        was sent. ``receiver``: who says what time is left."""
        if self._closed:
            return "closed"
        cancelled = context.cancelled
        if cancelled and in_flight:
            return "in_flight"
        # Before handoff the owner may already have abandoned an expired
        # send. When both hold here, the reason is expiry.
        if receiver.left() < 0 if receiver is not None else self._clock.monotonic() - started > context.deadline:
            return "deadline" if in_flight else "expired"
        return "cancelled" if cancelled else None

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
