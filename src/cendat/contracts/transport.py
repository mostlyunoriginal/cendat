"""The transport: one send, the context it needs, what it comes to, and the
exact URL a request stands for.

**The interface.** A :class:`Transport` sends one :class:`~.plan.Request`
with a :class:`SendContext` and returns one :class:`~.plan.Reply`. It never
raises for a network or HTTP problem and never returns an object of the
HTTP library: every problem is a failed reply. It owns throttling, because
every run shares it: :meth:`Transport.throttle` is the one authority on a
host's present limit and pause (:class:`HostThrottle`), and the callbacks
registered with :meth:`Transport.on_throttle` are told of changes of the
limit, as advice.

**The URL.** :func:`request_url` is the exact URL, without the key, that a
request stands for; :func:`encoded_length` its length in bytes once a key of
a stated length is appended. The planner's URL budget and the transport's
prepared request are both defined by these two functions, so a plan's
promise that a request fits is the transport's promise too. The encoding
is fixed:

* The origin and path come from a fixed template per endpoint kind:
  ``https://api.census.gov/data.json`` (``catalog``),
  ``/data/{vintage}/{dataset}`` and its ``geography.json``,
  ``groups.json``, ``variables.json``, ``groups/{NAME}.json``;
  ``https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb`` and
  ``/{service}/MapServer`` and ``/{service}/MapServer/{layer}/query``.
* Query parameters are written in a fixed order (:func:`request_params`),
  as ``name=value`` joined by ``&``. Each value is percent-encoded as UTF-8,
  every character except ASCII letters, digits and ``- . _ ~ * , : ( )``,
  so a space is ``%20`` (never ``+``), a quote ``%27`` and ``=`` ``%3D``.
* A data request: ``get`` (``group(NAME)`` first when a group is asked
  for, then the names, joined by commas), ``for`` (``level:codes``, codes
  joined by commas, ``*`` for every code), and ``in`` when there are
  parents (``level:codes`` for each parent, joined by spaces).
* The key is appended last as ``&key=...`` to data requests only; a key is
  letters and digits, so it is never encoded and adds exactly
  ``len("&key=") + key_length`` bytes.
* TIGERweb: the service listing and a service's layers are asked for with
  ``f=pjson``. A count and a page ask for ``where`` (the filters as
  ``FIELD IN ('a','b')`` joined by `` AND ``, or ``1=1`` with none),
  ``outFields`` (the fields, or ``*``), ``returnGeometry``,
  ``returnCountOnly``, ``outSR=4326``, ``f=geojson``, ``timeout=30``, then
  for a page ``resultOffset`` and ``resultRecordCount`` (when a page size
  is set) and ``orderByFields`` (when an ordering field is set).
* The boundary service (a :class:`~.plan.TigerQuery` that names its
  folder): the listing of the root's folders is
  ``https://tigerweb.geo.census.gov/arcgis/rest/services`` (``tiger_root``),
  a folder's services ``/{folder}`` (``tiger_folder``), a service's layers
  ``/{folder}/{service}/MapServer``, all with ``f=json``; a count and a
  page ``/{folder}/{service}/MapServer/{layer}/query`` with ``where`` (its
  :class:`~.plan.TigerWhere`, or ``1=1``), ``outFields``,
  ``returnGeometry``, ``returnCountOnly``, ``outSR=4326``, ``f=geojson``,
  ``maxAllowableOffset`` (when a step is set), then for a page
  ``orderByFields``, ``resultOffset`` and ``resultRecordCount``. No server
  time limit is sent (a large reply was measured taking 38.6 seconds).

**What a send comes to.** :func:`classify` turns what was observed of one
send (:class:`SendFacts`) into one of the closed set of outcomes
(:data:`~.plan.REPLY_OUTCOMES`), with its failure kind, deciding in this
order; the first row that matches decides:

====  ==================================================  =======================================
1     no reply: connection error, no-bytes timeout,       ``retryable``, ``connection_error``
      hard deadline
2     no reply: the service's certificate could not be    ``final``, ``certificate_unverified``
      verified (trying again cannot cure it; other
      trouble with the secure connection is row 1)
3     the reply passed the ceiling on reply bytes         ``final``, ``reply_too_large``
4     the reply holds a key the engine holds, by          ``final``, ``credential_echo``
      :func:`cendat.engine.credential.reply_echoes`;
      never the API's refusal of a key, which repeats
      the key it refuses and is row 5 (see below)
5     the API's invalid-key answer                        ``key_refused``, ``invalid_key``
6     any other 3xx (redirects are never followed)        ``final``, ``redirect``
7     a batched request that is too long for the          ``too_long`` (subdivide, do not resend)
      service: HTTP 414, or over :data:`OVER_LONG_URL`
      bytes and an HTTP 400 whose body is an HTML page,
      or an HTTP 520 (whatever its body)
7a    a boundary query that may be divided                ``too_long``, ``reply_too_large``
      (:func:`divisible`) answered with the boundary      (divide, do not resend)
      service's size refusal (HTTP 200, an HTML page
      titled "Request Rejected": ``size_refused``)
8     HTTP 429, 500, 502, 503, 504, 520 to 524            ``retryable``, ``server_error``; the wait
                                                          the service asked for, capped
9     HTTP 204 (no content, so no header)                 ``empty``
10    HTTP 200 whose body is the API's error object       ``final``, ``error_object``
11    HTTP 200 with the expected JSON: a table (a         ``table`` or ``document``
      header and any number of rows, none included)
      or a document
12    HTTP 200 that is not the expected JSON              ``retryable``, ``malformed_reply``
13    HTTP 400 or 404 whose body is the API's error text  ``final``, ``error_object``
14    any other status                                    ``final``, ``unexpected_status``
====  ==================================================  =======================================

Every transport decides by the same function from the bytes it observed:
:func:`cendat.engine.replies.decode_reply` reads the status, headers and
body, finds what the body is, looks for every held key, and applies this
table. The API's refusal of a key (its key-error header, or a redirect to
its key page) is recognised from the status and headers before the reply is
searched for a key, and is never ``echoed_key``: it repeats the key it
refuses (in a cookie holding the request's URL), and is row 5, with nothing
of it kept. A body that parses as JSON a reply cannot hold (a number that is
not finite, nesting deeper than a reply may have, a text that is not
Unicode text) is not the expected JSON: row 12 on HTTP 200. Any status
number gives an outcome (row 13 for one this table does not name).

**Empty answers.** Only HTTP 204 is ``empty``. An HTTP 200 table with a
header and no data rows is a ``table`` reply with zero rows: the
:class:`~.plan.Reply` carries its :class:`~.plan.ReplyTable`, and the
executor checks the header exactly as it checks a table with rows
(:mod:`cendat.engine.checks`) before it settles the work as empty. The
attempt records the status (200 or 204), so the evidence for a confirmed
empty answer says which it was: a checked table without rows, or no
content.

This module imports only the standard library and the contracts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol
from urllib.parse import quote

from .ids import ALL
from .plan import FailureInfo, Reply, Request
from .settings import DEFAULT_REPLY_BYTES

API_ORIGIN = "https://api.census.gov"
TIGER_ORIGIN = "https://tigerweb.geo.census.gov"
#: The two hosts a transport ever sends to.
HOSTS = ("api.census.gov", "tigerweb.geo.census.gov")
TIGER_ROOT = f"{TIGER_ORIGIN}/arcgis/rest/services"
TIGER_SERVICES = f"{TIGER_ROOT}/TIGERweb"
#: The server-side time limit every TIGERweb count and page asks for.
TIGER_SERVER_TIMEOUT = 30
#: Characters written as they are in a query value, beside ASCII letters,
#: digits and ``-._~``; everything else is percent-encoded as UTF-8.
URL_SAFE = "*,:()"
#: The name of the parameter that carries the key.
KEY_PARAMETER = "key"
#: Above this many bytes, an HTML 400 or an HTTP 520 to a batched request
#: means the URL was too long for the service.
OVER_LONG_URL = 2000
#: The longest wait a service may impose before a retry, in seconds.
MAX_RETRY_WAIT = 120.0
#: The shortest and longest key a credential holds: the one home of these
#: bounds (:class:`cendat.engine.Credential` and the planning inputs read
#: them here). A Census key is 40 hexadecimal characters; no code, name or
#: identifier the API uses is that long and that shape.
MIN_KEY_LENGTH = 32
MAX_KEY_LENGTH = 128


def is_key_length(value: Any) -> bool:
    """Whether ``value`` is a key length a plan can be sized for: 0 (no
    key), or :data:`MIN_KEY_LENGTH` to :data:`MAX_KEY_LENGTH`."""
    return isinstance(value, int) and not isinstance(value, bool) and (value == 0 or MIN_KEY_LENGTH <= value <= MAX_KEY_LENGTH)

_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504, 520, 521, 522, 523, 524})


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _codes_text(codes: Any) -> str:
    return "*" if codes is ALL else ",".join(codes)


# --------------------------------------------------------------------------
# The URL
# --------------------------------------------------------------------------


def request_path(request: Request) -> str:
    """The origin and path a request is sent to, with no query string: what
    a failure record shows as its ``url``."""
    if not isinstance(request, Request):
        raise TypeError("request is a Request")
    endpoint = request.endpoint
    if endpoint == "catalog":
        return f"{API_ORIGIN}/data.json"
    if request.product is not None:
        base = f"{API_ORIGIN}/data/{request.product.api_path}"
        if endpoint == "data":
            return base
        if endpoint == "group":
            return f"{base}/groups/{request.group}.json"
        return f"{base}/{endpoint}.json"
    if endpoint == "tiger_services":
        return TIGER_SERVICES
    if endpoint == "tiger_root":
        return TIGER_ROOT
    tiger = request.tiger
    if endpoint == "tiger_folder":
        return f"{TIGER_ROOT}/{tiger.folder}"
    base = TIGER_SERVICES if tiger.folder is None else f"{TIGER_ROOT}/{tiger.folder}"
    if endpoint == "tiger_layers":
        return f"{base}/{tiger.service}/MapServer"
    return f"{base}/{tiger.service}/MapServer/{tiger.layer}/query"


def request_params(request: Request) -> tuple:
    """The query parameters of a request, as ``(name, value)`` pairs in the
    order they are written, values not yet encoded; never the key."""
    if not isinstance(request, Request):
        raise TypeError("request is a Request")
    endpoint = request.endpoint
    if endpoint == "data":
        items = ([f"group({request.group})"] if request.group is not None else []) + list(request.get)
        name, codes = request.for_
        out = [("get", ",".join(items)), ("for", f"{name}:{_codes_text(codes)}")]
        if request.in_:
            out.append(("in", " ".join(f"{n}:{_codes_text(c)}" for n, c in request.in_)))
        return tuple(out)
    if endpoint in ("tiger_root", "tiger_folder"):
        return (("f", "json"),)
    if endpoint in ("tiger_services", "tiger_layers"):
        return (("f", "pjson") if request.tiger is None or request.tiger.folder is None else ("f", "json"),)
    if endpoint in ("tiger_count", "tiger_query") and request.tiger.folder is not None:
        return _boundary_params(request.tiger, endpoint == "tiger_count")
    if endpoint in ("tiger_count", "tiger_query"):
        tiger = request.tiger
        where = " AND ".join(f"{field} IN ({','.join(repr_code(c) for c in codes)})" for field, codes in tiger.filters) or "1=1"
        count = endpoint == "tiger_count"
        out = [
            ("where", where),
            ("outFields", ",".join(tiger.out_fields) or "*"),
            ("returnGeometry", "false" if count else "true"),
            ("returnCountOnly", "true" if count else "false"),
            ("outSR", "4326"),
            ("f", "geojson"),
            ("timeout", str(TIGER_SERVER_TIMEOUT)),
        ]
        if not count:
            out.append(("resultOffset", str(tiger.offset)))
            if tiger.page_size is not None:
                out.append(("resultRecordCount", str(tiger.page_size)))
            if tiger.order_by is not None:
                out.append(("orderByFields", tiger.order_by))
        return tuple(out)
    return ()


def _boundary_params(tiger: Any, count: bool) -> tuple:
    """The parameters of a boundary query (one that names its folder)."""
    out = [
        ("where", "1=1" if tiger.where is None else tiger.where.text()),
        ("outFields", ",".join(tiger.out_fields) or "*"),
        ("returnGeometry", "true" if tiger.return_geometry and not count else "false"),
        ("returnCountOnly", "true" if count else "false"),
        ("outSR", "4326"),
        ("f", "geojson"),
    ]
    if tiger.step is not None and not count:
        out.append(("maxAllowableOffset", tiger.step))
    if not count:
        if tiger.order_by is not None:
            out.append(("orderByFields", tiger.order_by))
        out.append(("resultOffset", str(tiger.offset)))
        if tiger.page_size is not None:
            out.append(("resultRecordCount", str(tiger.page_size)))
    return tuple(out)


def divisible(request: Request) -> bool:
    """Whether a request is a page of the boundary service that is divided,
    never sent again unchanged, when the service refuses its reply as too
    large: a ``tiger_query`` that names its folder. A request of any other
    kind is classified as before (the service's refusal page, an HTML page
    on HTTP 200, is then ``malformed_reply``)."""
    return isinstance(request, Request) and request.endpoint == "tiger_query" and request.tiger.folder is not None


def repr_code(code: str) -> str:
    """A code as a quoted literal in a TIGERweb filter. Codes never hold a
    quote, so no escaping is needed."""
    return f"'{code}'"


def encode_value(value: str) -> str:
    """One query value, percent-encoded as the module docstring states."""
    return quote(value, safe=URL_SAFE, encoding="utf-8", errors="strict")


def request_url(request: Request) -> str:
    """The exact URL a request stands for, without the key."""
    params = request_params(request)
    path = request_path(request)
    if not params:
        return path
    return path + "?" + "&".join(f"{name}={encode_value(value)}" for name, value in params)


def encoded_length(request: Request, *, key_length: int) -> int:
    """The length in bytes of the request's complete URL once a key of
    ``key_length`` characters is appended (``0``: no key). Only a data
    request carries the key."""
    _require(is_key_length(key_length), f"key_length is 0 (no key) or a whole number from {MIN_KEY_LENGTH} to {MAX_KEY_LENGTH}")
    size = len(request_url(request).encode("ascii"))
    if request.keyed and key_length:
        size += len(f"&{KEY_PARAMETER}=") + key_length
    return size


# --------------------------------------------------------------------------
# One send
# --------------------------------------------------------------------------


def _positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


#: What a send is for, as its trace names it: the kind of the work it
#: belongs to (:data:`~.plan.WORK_KINDS`), or ``metadata``.
TRACE_KINDS = ("metadata", "lookup", "data", "confirm", "geometry_count", "geometry_page")


@dataclass(frozen=True, slots=True, kw_only=True)
class SendTrace:
    """Who a send belongs to, for observation only: the run, the work item
    (None for a send that belongs to no work, such as metadata), the
    attempt (1, 2 ...) and what the work is (:data:`TRACE_KINDS`).

    A transport may record these, and a test transport may let them steer
    a fault or a pause; they never decide the content of an answer, which
    comes from the request alone. They are what tells a lookup apart from a
    data request with the same URL."""

    run: str
    work: Optional[str] = None
    attempt: int = 1
    kind: str = "data"

    def __post_init__(self) -> None:
        _require(isinstance(self.run, str) and self.run != "", "SendTrace.run is a run id")
        _require(self.work is None or (isinstance(self.work, str) and self.work != ""), "SendTrace.work is a work id or None")
        _require(isinstance(self.attempt, int) and not isinstance(self.attempt, bool) and self.attempt >= 1,
                 "SendTrace.attempt is 1 or more")
        _require(self.kind in TRACE_KINDS, f"SendTrace.kind is one of {TRACE_KINDS}")


@dataclass(frozen=True, slots=True, kw_only=True)
class SendContext:
    """What one send needs beyond its request.

    * ``credential``: the key to attach to a data request, or ``None``; a
      credential object, never the key as text. It is used for data
      requests to ``api.census.gov`` only. Every reply, of every kind, is
      searched for every key the engine holds (this one, the engine's
      current key, and the key of every run still alive), not only this
      one, by :func:`cendat.engine.credential.reply_echoes`.
    * ``held``: those keys, as credential objects: a tuple, or a function
      of no arguments that returns one, read when the reply arrives (a key
      the engine is given while a send is on the wire is looked for too).
      A reply read as it arrives (``decoding.receive``) is searched for the
      keys held when the first of it is read into rows (all of it is
      kept until then), in everything; a key the engine is given after
      that is looked for, once the reply has arrived and before anything of it
      is used, in what is still held of it then (its headers, what was kept of
      a body that is no table, its rows): the bytes already read into rows and
      let go cannot be searched again, and nothing of them is left.
      ``credential`` is looked for whether or not it is among them. The
      transport cannot know them otherwise.
    * ``trace``: a :class:`SendTrace`, or None: who the send belongs to,
      for observation.
    * ``timeout``: seconds without receiving a byte before the send is
      abandoned (``connection_error``).
    * ``deadline``: the hard limit on one send, from the moment the
      transport is given it to the last byte, in seconds. (Once
      ``decoding.receive`` gave a receiver, what is left is what its ``left()``
      says instead.) An engine gives
      what is left of its attempt's deadline, not the attempt's original
      duration, so it may be shorter than ``timeout``. Every socket-level wait (to
      connect, for the headers, for each read of the body) is bounded by
      the lesser of ``timeout`` and what is left of ``deadline`` when the
      wait begins.
    * ``max_reply_bytes``: the ceiling on the reply body, after
      decompression, enforced while reading (``reply_too_large``); by
      default the run's default budget for one reply
      (:attr:`~.settings.Budgets.reply_bytes`).
    * ``cancel``: a token with a ``cancelled`` flag. **A send whose token
      is set when it enters is never sent**: every transport returns
      :func:`cancelled_reply` for it, records nothing as sent and serves
      nothing. At the last check before handoff to the network a closed
      transport reports that it is closed, ahead of both cancellation
      and expiry. An open transport reports expiry (:data:`EXPIRED_REASON`)
      when both hold, and cancellation if the token alone is set.
      A transport may also stop a send already on the wire when
      the token is set, and then returns the failed reply :func:`classify`
      gives for a send without a complete reply; it need not: a send
      already on the wire may run to its end, and one that stops it returns
      :func:`cancelled_in_flight_reply`.
    * ``decoding``: None, or what lets a transport say when the reply had
      arrived and share the interpreter while it decodes it. It has two
      members, and may have a third (below). ``arrived(received)`` is called once, with the body bytes read
      (decompressed), as soon as the reply has been read to its end (its
      status and headers alone when its body is not read) and before anything
      else is done, the connection given back included: this is the moment ``deadline`` is held against, so what
      comes after it cannot make the reply late. It returns whether the reply
      is still wanted; one that is not need not be decoded, and is returned
      as cancelled in flight. ``turn()`` is a context manager to decode a
      body in; entering it may wait, so it is entered holding nothing
      another send needs. A transport that uses neither is judged by when
      :meth:`Transport.send` returned.

      **A reply read as it arrives.** ``receive``, when ``decoding`` has it, may
      be called once, for a data request, when the status and headers are in and
      a body is to be read: ``receive(status, headers, url_bytes=..., batched=...,
      now=...)``. None: the reply is read as without it. Otherwise a
      *receiver*, which takes the place of the decoding and of the limits
      above for this reply. The transport gives it the body, decompressed, in
      order, in pieces of at most 64 KiB, by ``take(piece)``, which may take
      its time (it is not counted against the send) and returns None to go on or
      a word that says why to stop: ``"cancelled"``, ``"deadline"``,
      ``"too_large"`` (past the ceiling: ``max_reply_bytes`` is not looked at),
      or ``"failed"`` (on the engine's side: it is no trouble of the
      connection's). ``left()`` is the seconds the send still has, for the wait
      of the next read, and ``reading()`` is told that it begins. A reply that came to its end is told by ``arrived``,
      then ``finish(seconds)`` gives the :class:`~.plan.Reply`, whose table has
      its header and no rows (the engine has them), or None when nobody wants it
      any more (the send is then one cancelled in flight). For one that did not,
      ``abandon()``: nothing of it is kept. ``received`` is the body bytes
      taken. Everything is called on the send's own thread, holding nothing. One
      read brings little enough that the service is never kept waiting long:
      of a compressed body no more than what can expand to a few MiB.
      A transport need not use it: a reply it reads whole has
      ``max_reply_bytes`` for its ceiling, as any other.

    **What a transport can and cannot interrupt.** Between the steps of a
    send, a cancel, the deadline and the transport's ``close`` are noticed
    at once (the HTTP transport looks before it hands the request to the
    network, after each read of the body and before each step of
    decompression). *Inside* one blocking step it cannot be noticed: making
    the connection (at most the lesser of the connect timeout, ``timeout``
    and what is left of ``deadline``), waiting for the headers and one read
    of the socket (each at most the lesser of ``timeout`` and what is left
    of ``deadline``). One exception has no bound of the transport's: when
    a body is sent in chunks, the standard library reads a chunk's framing
    (its size line, up to 64 KiB, and the trailers after the last chunk)
    inside one read of the body, and each socket read there waits up to
    that same timeout, so a server that sends the framing a byte at a time,
    each byte in time, holds that one read for as long as it keeps sending
    (the reads of a receiver's reply included).
    So a transport does not return control at once: the **engine** does.
    It stops waiting for a send when its run is cancelled or its deadline
    passes, and gives a reply that comes afterwards no authority over the
    run; the send keeps its place among the sends in flight until it
    physically returns, however long after its deadline that is.
    """

    credential: Any = None
    timeout: float = 30.0
    deadline: float = 300.0
    max_reply_bytes: int = DEFAULT_REPLY_BYTES
    cancel: Any = None
    held: Any = ()
    trace: Optional[SendTrace] = None
    decoding: Any = None

    def __post_init__(self) -> None:
        _require(not isinstance(self.credential, (str, bytes, bytearray)), "SendContext.credential is a credential object, never the key as text")
        _require(callable(self.held) or (isinstance(self.held, tuple) and not any(isinstance(c, (str, bytes, bytearray))
                                                                                   for c in self.held)),
                 "SendContext.held is a tuple of credential objects (never keys as text), or a function returning one")
        _require(self.trace is None or isinstance(self.trace, SendTrace), "SendContext.trace is a SendTrace or None")
        _require(_positive(self.timeout), "SendContext.timeout is a positive number of seconds")
        _require(_positive(self.deadline), "SendContext.deadline is a positive number of seconds")
        _require(
            isinstance(self.max_reply_bytes, int) and not isinstance(self.max_reply_bytes, bool) and self.max_reply_bytes >= 1,
            "SendContext.max_reply_bytes is a positive whole number",
        )
        _require(self.decoding is None or all(callable(getattr(self.decoding, name, None)) for name in ("arrived", "turn")),
                 "SendContext.decoding has the functions 'arrived' and 'turn', or is None")
        _require(self.cancel is None or hasattr(self.cancel, "cancelled"), "SendContext.cancel has a 'cancelled' flag")

    @classmethod
    def for_run(cls, settings: Any, *, credential: Any = None, cancel: Any = None) -> "SendContext":
        """The context of every send of a run with these
        :class:`~.settings.RunSettings`."""
        return cls(
            credential=credential,
            timeout=settings.timeout,
            deadline=settings.deadline,
            max_reply_bytes=settings.budgets.reply_bytes,
            cancel=cancel,
        )

    @property
    def cancelled(self) -> bool:
        return self.cancel is not None and bool(self.cancel.cancelled)

    @property
    def credentials(self) -> tuple:
        """Every credential a reply is searched for, now: ``held``, and
        ``credential`` when it is not among them."""
        held = self.held() if callable(self.held) else self.held
        held = tuple(c for c in held if not isinstance(c, (str, bytes, bytearray)))
        if self.credential is None or any(c is self.credential for c in held):
            return held
        return held + (self.credential,)


#: ``(host, new limit on requests in flight, why)``.
ThrottleCallback = Callable[[str, int, str], None]


@dataclass(frozen=True, slots=True, kw_only=True)
class HostThrottle:
    """One consistent observation of a host's throttle, from
    :meth:`Transport.throttle`: ``limit``, the most sends to the host at
    once (None: no limit), and ``pause_until``, the instant on the
    transport's monotonic clock, which is its engine's (a transport that
    keeps another clock converts), before which nothing should be sent to it
    (None: no pause pending). :data:`UNTHROTTLED` is "no limit, no pause".

    ``version`` says which state of the throttle was observed: a transport
    that throttles gives a larger number after every change of a host's limit
    or pause, in the same step (a pause that merely ends is no change), so of
    two observations the later state is known whichever was made last. It takes no
    part in comparing two observations; a transport that does not count its
    changes leaves it 0."""

    limit: Optional[int] = None
    pause_until: Optional[float] = None
    version: int = field(default=0, compare=False)

    def __post_init__(self) -> None:
        _require(self.limit is None or (isinstance(self.limit, int) and not isinstance(self.limit, bool) and self.limit >= 1),
                 "HostThrottle.limit is a whole number of 1 or more, or None")
        _require(self.pause_until is None or (isinstance(self.pause_until, (int, float)) and not isinstance(self.pause_until, bool)
                                              and math.isfinite(self.pause_until)),
                 "HostThrottle.pause_until is an instant on the transport's monotonic clock, or None")
        _require(isinstance(self.version, int) and not isinstance(self.version, bool) and self.version >= 0,
                 "HostThrottle.version is a whole number, 0 or more")


#: What a transport that never throttles reports for every host.
UNTHROTTLED = HostThrottle()

#: The reason of a send that was refused before it was sent, because its
#: cancellation was set: nothing went out. Kept for that alone: an engine
#: does not count such an attempt.
CANCELLED_REASON = "No reply: the send's run was cancelled."
#: The reason of a send that was refused before it was sent, because its
#: deadline had passed by then: nothing went out, and an engine does not count
#: it. Kept for that alone: a deadline that passes once the request was handed
#: to the network has another reason.
EXPIRED_REASON = "No reply: the send's deadline passed before it was sent."
#: The reason of a send that stopped for its cancellation once the request had
#: been handed to the network: it may have reached the service, and counts.
IN_FLIGHT_REASON = "No complete reply: the send was cancelled while it was in flight."


class Transport(Protocol):
    """Sends requests. Shared by every run of an engine and safe to use from
    any thread.

    * :meth:`send` makes exactly one send and returns its
      :class:`~.plan.Reply`, classified by :func:`classify`; it never
      raises for a network or HTTP problem. A request outside the approved
      endpoints raises :class:`~.errors.TransportPolicyError`, a programming
      error. It never follows a redirect, never stores or sends a cookie,
      and attaches the key to data requests only.
      A send whose cancellation is set when it enters is not sent
      (:func:`cancelled_reply`). One whose deadline passes before the request
      is handed to the network is not sent either: a retryable
      ``connection_error`` with :data:`EXPIRED_REASON`.
    * :meth:`throttle` is the authority on a host's throttle: one
      consistent :class:`HostThrottle`, the limit on sends at once and the
      instant before which nothing should be sent. It changes on every
      throttled reply (HTTP 429 or 503), at the lowest limit too: a wait
      the reply asks for (``Retry-After``) moves the pause whatever else
      the reply is classified as. A transport that never throttles returns
      :data:`UNTHROTTLED`. An engine asks before every send (as it grants the
      send its place, and again just before it is dispatched) and once each
      reply is in, from any thread, and nothing is sent meanwhile: it must
      not block.
    * :meth:`on_throttle` registers a callback told of changes of the
      limit on requests in flight to one host (halved on a 429 or a 503,
      never below one; raised by one after twenty healthy replies); it
      returns a function that unregisters it. The callbacks are
      **advisory**: called on the threads of the sends whose replies made
      the changes, they may arrive out of order, and they are not told of
      a pause; :meth:`throttle` is the truth, and all an engine needs. The
      callback must not block.
    * :meth:`close` closes the connections; a send in progress returns.
    """

    def send(self, request: Request, context: SendContext) -> Any: ...

    def throttle(self, host: str) -> HostThrottle: ...

    def on_throttle(self, callback: ThrottleCallback) -> Callable[[], None]: ...

    def close(self) -> None: ...


# --------------------------------------------------------------------------
# Classifying a send
# --------------------------------------------------------------------------

#: What went wrong before any reply arrived.
SEND_ERRORS = ("connection", "timeout", "deadline", "certificate", "too_large")
#: What a reply's body was found to be.
BODY_KINDS = ("table", "document", "error_object", "error_text", "html", "other")


@dataclass(frozen=True, slots=True, kw_only=True)
class SendFacts:
    """What was observed of one send, for :func:`classify`.

    ``error`` is set when no complete reply arrived: ``connection``,
    ``timeout`` (no bytes for ``timeout`` seconds), ``deadline``,
    ``certificate`` (the service's certificate could not be verified) or
    ``too_large`` (the body passed the ceiling). Otherwise ``status`` is the
    HTTP status and ``body`` what the body was found to be: a table, a
    header and any number of rows, none included (``table``), a JSON
    document (``document``), the API's error object in JSON
    (``error_object``), the API's ``error:`` text (``error_text``), an HTML
    page (``html``) or anything else (``other``). ``expects`` says which a
    success must be. ``invalid_key`` is the API's invalid-key answer (a
    redirect to its error page, its error header, or the page itself);
    ``echoed_key`` that the reply holds a key the engine holds, by
    :func:`cendat.engine.credential.reply_echoes` (never set for the API's
    refusal of a key, which repeats the key it refuses).
    ``url_bytes`` and ``batched`` (the request asks for more than one code
    at its level) decide whether a failure means the URL was too long.
    ``retry_after`` is the wait the service asked for, in seconds
    (:func:`cendat.engine.replies.retry_after` reads it from the
    ``Retry-After`` header: digits with an optional decimal part, or an HTTP
    date). ``size_refused`` is set when the reply is the boundary service's
    refusal of a reply too large (an HTML page titled "Request Rejected" on
    HTTP 200) to a request that may be divided (:func:`divisible`).
    """

    error: Optional[str] = None
    status: Optional[int] = None
    body: Optional[str] = None
    expects: str = "table"
    invalid_key: bool = False
    echoed_key: bool = False
    url_bytes: int = 0
    batched: bool = False
    retry_after: Optional[float] = None
    size_refused: bool = False

    def __post_init__(self) -> None:
        _require(isinstance(self.size_refused, bool), "SendFacts.size_refused is a bool")
        _require(not self.size_refused or (self.status == 200 and self.body == "html"),
                 "SendFacts.size_refused is an HTML page on HTTP 200")
        _require(self.error is None or self.error in SEND_ERRORS, f"SendFacts.error is one of {SEND_ERRORS} or None")
        _require(self.status is None or (isinstance(self.status, int) and not isinstance(self.status, bool)), "SendFacts.status is an int or None")
        _require(self.error is not None or self.status is not None, "a send that did not fail has a status")
        _require(self.body is None or self.body in BODY_KINDS, f"SendFacts.body is one of {BODY_KINDS} or None")
        _require(self.expects in ("table", "document"), "SendFacts.expects is 'table' or 'document'")
        _require(isinstance(self.url_bytes, int) and self.url_bytes >= 0, "SendFacts.url_bytes is a non-negative int")
        _require(self.retry_after is None or (isinstance(self.retry_after, (int, float)) and math.isfinite(self.retry_after)
                                              and self.retry_after >= 0), "SendFacts.retry_after is None or a non-negative number")


@dataclass(frozen=True, slots=True, kw_only=True)
class Classification:
    """The outcome of one send: one of :data:`~.plan.REPLY_OUTCOMES`, its
    failure kind (None for a success), and the wait before a retry (only for
    ``retryable``, capped at :data:`MAX_RETRY_WAIT`)."""

    outcome: str
    kind: Optional[str] = None
    retry_after: Optional[float] = None

    @property
    def failed(self) -> bool:
        return self.kind is not None

    @property
    def retryable(self) -> bool:
        return self.outcome == "retryable"

    def failure(self, reason: str) -> Optional[FailureInfo]:
        """The :class:`~.plan.FailureInfo` a failed reply carries, with
        ``reason`` (newly written text, never the key)."""
        if self.kind is None:
            return None
        return FailureInfo(kind=self.kind, reason=reason, retryable=self.retryable)


def _wait(value: Optional[float]) -> Optional[float]:
    return None if value is None else min(MAX_RETRY_WAIT, float(value))


def cancelled_reply(*, seconds: float = 0.0) -> Reply:
    """The reply of a send that was refused before it went out: a retryable
    ``connection_error`` with :data:`CANCELLED_REASON`, by :func:`classify`.
    Every transport returns it for a send whose cancellation is set on
    entry. At the last check before handoff to the network, a closed
    transport reports closure first. An open one reports expiry if time
    is up, even if the token is set, and returns this reply for a cancel
    still in time. Nothing was sent and the attempt is not counted.
    After handoff a cancelled send is
    :func:`cancelled_in_flight_reply`'s."""
    verdict = classify(SendFacts(error="connection"))
    return Reply(outcome=verdict.outcome, failure=verdict.failure(CANCELLED_REASON), seconds=seconds, retry_after=verdict.retry_after)


def cancelled_in_flight_reply(*, seconds: float = 0.0, received: int = 0) -> Reply:
    """The reply of a send that a transport stopped for its cancellation
    once the request had been handed to the network, whether or not anything
    had come back (``received`` body bytes): a retryable
    ``connection_error`` with :data:`IN_FLIGHT_REASON`. The request may have
    reached the service: the attempt stays counted."""
    verdict = classify(SendFacts(error="connection"))
    return Reply(outcome=verdict.outcome, failure=verdict.failure(IN_FLIGHT_REASON), bytes=received, seconds=seconds,
                 retry_after=verdict.retry_after)


def classify(facts: SendFacts) -> Classification:
    """The outcome of one send, by the table in the module docstring."""
    if not isinstance(facts, SendFacts):
        raise TypeError("facts is a SendFacts")
    if facts.error in ("connection", "timeout", "deadline"):
        return Classification(outcome="retryable", kind="connection_error", retry_after=_wait(facts.retry_after))
    if facts.error == "certificate":
        return Classification(outcome="final", kind="certificate_unverified")
    if facts.error == "too_large":
        return Classification(outcome="final", kind="reply_too_large")
    if facts.echoed_key:
        return Classification(outcome="final", kind="credential_echo")
    if facts.invalid_key:
        return Classification(outcome="key_refused", kind="invalid_key")
    status = facts.status
    if 300 <= status < 400:
        return Classification(outcome="final", kind="redirect")
    if facts.batched and (
        status == 414 or (facts.url_bytes > OVER_LONG_URL and (status == 520 or (status == 400 and facts.body == "html")))
    ):
        return Classification(outcome="too_long", kind="server_error" if status == 520 else "http_error")
    if facts.size_refused:
        return Classification(outcome="too_long", kind="reply_too_large")
    if status in _RETRY_STATUSES:
        return Classification(outcome="retryable", kind="server_error", retry_after=_wait(facts.retry_after))
    if status == 204:
        return Classification(outcome="empty")
    if status == 200:
        if facts.body == "error_object":
            return Classification(outcome="final", kind="error_object")
        if facts.body == facts.expects:
            return Classification(outcome=facts.expects)
        return Classification(outcome="retryable", kind="malformed_reply")
    if status in (400, 404) and facts.body == "error_text":
        return Classification(outcome="final", kind="error_object")
    return Classification(outcome="final", kind="unexpected_status")


__all__ = [
    "API_ORIGIN",
    "CANCELLED_REASON",
    "Classification",
    "HOSTS",
    "HostThrottle",
    "IN_FLIGHT_REASON",
    "MAX_KEY_LENGTH",
    "MIN_KEY_LENGTH",
    "OVER_LONG_URL",
    "SendContext",
    "SendFacts",
    "SendTrace",
    "TIGER_ORIGIN",
    "TIGER_ROOT",
    "TRACE_KINDS",
    "Transport",
    "UNTHROTTLED",
    "cancelled_in_flight_reply",
    "cancelled_reply",
    "classify",
    "divisible",
    "encoded_length",
    "is_key_length",
    "request_params",
    "request_path",
    "request_url",
]

