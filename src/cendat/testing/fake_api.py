"""A fake Census Data API and TIGERweb that see only what the real ones see.

:class:`FakeCensusAPI` is a function from an HTTP request (method, full URL
with its query string, headers) to an HTTP response (status, headers, body
bytes), computed from a :class:`~cendat.testing.world.World` and nothing
else. It parses the URL itself; it has no access to an engine, a plan,
work, partitions or expected columns. A wrong product, vintage, level,
layer or column list gets that request's answer, never the intended one.

**The data API** (``https://api.census.gov/data/{vintage}/{dataset}``) and
**TIGERweb** (``https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb``).
What each behaviour rests on: *measured against the live service* with
the date it was measured, and the recorded reply under
``tests/unit/fixtures/recorded/`` where one exists; *assumed* is not
measured yet.

=======================================================  ==========================================  ============================================================
Behaviour                                                Answer                                      Basis
=======================================================  ==========================================  ============================================================
data request without a key (any dataset, even one that   HTTP 302, ``Location:`` ``.../data/``       measured against the live service, 2026-12-20;
does not exist: the key is checked first)                ``missing_key.html``, no body; header       recorded ``api_data_2023_acs_acs5_a1e0c529a6.json``
                                                         ``x-datawebapi-keyerror: 1``; and           (the cookie assumed, as on the answer below)
                                                         ``Set-Cookie: originalReferer=`` the
                                                         request's URL
data request with a key the service does not know        HTTP 302, ``Location:`` ``.../data/``       measured against the live service, 2026-12-21 (a made-up
(``accepted_keys``; by default every key is known)       ``invalid_key.html``, no body; header       key of the right shape): the refusal repeats the key it
                                                         ``x-datawebapi-keyerror: 1``; and           refuses
                                                         ``Set-Cookie: originalReferer=`` the
                                                         request's URL, the key included
a dataset or vintage that does not exist (data or        HTTP 404, ``text/html``, a 427-byte page    measured against the live service, 2026-12-20
metadata)                                                titled "HTTP Status 404 – Not Found"
an unknown variable                                      400 ``error: unknown variable 'NAME'``      measured against the live service, 2026-12-20
an unknown group                                         400 ``error: Group ' NAME ' does not        measured against the live service, 2026-12-20
                                                         exist.``
an unknown level                                         400 ``error: unknown/unsupported            measured against the live service, 2026-12-20
                                                         geography hierarchy``
more than :data:`MAX_GET` (50) items in ``get``          400 ``error: 'get' is limited to 50         measured against the live service, 2026-12-18 and 2026-12-20
                                                         variables``
two groups in one request                                HTTP 400                                    measured against the live service, 2026-12-19 (the text
                                                                                                     assumed)
a parent that is not the level's, or named twice         400 ``error: unknown/unsupported            assumed
                                                         geography hierarchy``
no ``get`` or no ``for``                                 400 ``error: missing '...' parameter``      assumed
a concrete code under a list of parent codes, or under   400 ``error: wildcard mismatch in           measured against the live service, 2026-12-19
a wildcard parent                                        geography hierarchy``
a concrete code with a parent left out                   400 ``error: ambiguous geography``          measured against the live service, 2026-12-19
which parents a level lets stay a wildcard               the level's record                          recorded ``api_data_2023_acs_acs5_geography_json_
(``World.level_record``), enforced by the same record    (``wildcard`` in ``geography.json``)        525bb63284.json``: ACS 5-year 2023 tracts let the
the engines' catalog is made from                                                                    county stay open under a named state, measured
                                                                                                     against the live service, 2026-12-20 (the lookup
                                                                                                     ``*_3b4551e9ae.json`` shows its columns)
a wildcard parent the level does not let stay open       400 ``error: wildcard not allowed for       measured against the live service, 2026-12-19
                                                         'NAME'``
a parent left out that the level does not let stay open  400 ``error: ambiguous geography``          measured against the live service, 2026-12-19 (block
                                                                                                     groups)
a code the world does not hold, in a list                dropped; a repeated code gives one row      measured against the live service, 2026-12-19
a list of more than :data:`MAX_LISTED` (1,000) codes,    answered HTTP 200 from its first 999 codes  measured against the live service, 2026-12-21
in ``for`` or in ``in``                                  only, the rest dropped without a sign
a request matching nothing                               HTTP 204, no body                           measured against the live service, 2026-12-19 and
                                                                                                     2026-12-20
columns                                                  the ``get`` items in order, then the        measured against the live service, 2026-12-19;
                                                         geography (all parents, then the level)     recorded ``api_data_2023_acs_acs5_d908d4bb1a.json``
a group                                                  its members, sorted by name                 measured against the live service, 2026-12-19
row order                                                the service's own: here a hash order of     measured against the live service, 2026-12-19 (the
                                                         the request and ``order_seed``, so two      order itself assumed; that two requests may order
                                                         requests (two chunks of columns) differ     their rows differently is assumed)
a microdata place                                        as many identical rows as it holds          measured against the live service, 2026-12-19 (the
                                                                                                     counts assumed)
a URL longer than ``max_url_bytes`` (default             HTTP 520 with a 7,339-byte HTML page        measured against the live service, 2026-12-21 (key
:data:`MAX_URL_BYTES`, 7,498: the largest measured as    (``long_url_status``: 400 gives the 435-    included): 7,498 bytes accepted, 7,830 refused with
accepted)                                                byte HTML 400 page, 414 a bare HTTP 414)    HTTP 520 and a 7,339-byte HTML page, once with HTTP
                                                                                                     400 and a 435-byte HTML page for the same URL
metadata shapes (``data.json``, ``geography.json``,      as recorded                                 recorded ``api_data_json_dada9df17c.json`` and the
``variables.json``, ``groups.json``,                                                                 ``*_geography_json_*``, ``*_variables_json_*`` and
``groups/{NAME}.json``)                                                                              ``*_groups_json_*`` files
``optionalWithWCFor``                                    written in ``geography.json``, never        assumed
                                                         enforced
TIGERweb page size: at most ``max_records`` features     ``exceededTransferLimit`` when more remain  the service's limit (``maxRecordCount``, 100,000)
(default :data:`TIGER_MAX_RECORDS`, 100,000). The                                                    measured against the live service, 2026-12-20;
engine's own default page is far smaller: 1,000                                                      recorded ``tigerweb_arcgis_rest_services_TIGERweb_
(``PlanPolicy.page_size``); a request matching more                                                  tigerWMS_ACS2023_MapServer_d1a3bc3323.json``
features than its page gets one page of them
several pages of one ordered query                       each page the next ``resultRecordCount``    assumed, not measured: the fake's pages are stable
                                                         features in ``orderByFields`` order         with or without an ordering field
a count-only query                                       ``{"count": n}``                            measured against the live service, 2026-12-20; recorded
                                                                                                     ``tigerweb_s_rest_services_TIGERweb_tigerWMS_
                                                                                                     ACS2023_MapServer_82_query_429916ba32.json``
a feature's ``GEOID``                                    the codes run together, no prefix           recorded ``tigerweb_s_rest_services_TIGERweb_
                                                                                                     tigerWMS_ACS2023_MapServer_82_query_8f8378f8c0.json``
a layer that does not exist                              HTTP 200, ``{"error": {"code": 404,         measured against the live service, 2026-12-20
                                                         "message": "Layer not found"}}``
a service that does not exist; a field or filter it      HTTP 200 with an error object               assumed
cannot read; another output format
a size limit on a reply with geometry                    none                                        assumed
=======================================================  ==========================================  ============================================================

A feature is returned in GeoJSON with the fields ``STATE``, ``COUNTY``,
``TRACT`` (as the level has them), ``GEOID`` and ``NAME``; ``where`` is
read as ``1=1`` or ``FIELD IN ('a','b')`` terms joined by ``AND``.

Not implemented: other output formats, spatial filters, statistics,
pagination without an ordering field being unstable (the order is always
the same here), throttling, and every endpoint not named above (HTTP 404).
"""

from __future__ import annotations

import json
import re
import zlib
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qsl, urlsplit

from cendat.contracts import ALL, ProductRef

from .world import BOUNDARY_LAYERS, LEVELS, World

__all__ = [
    "API_HOST",
    "FakeCensusAPI",
    "HttpRequest",
    "HttpResponse",
    "MAX_GET",
    "MAX_LISTED",
    "LONG_URL_STATUSES",
    "MAX_URL_BYTES",
    "Received",
    "TIGER_HOST",
    "TIGER_MAX_RECORDS",
    "key_refusal",
]

API_HOST = "api.census.gov"
TIGER_HOST = "tigerweb.geo.census.gov"
TIGER_ROOT = "/arcgis/rest/services/TIGERweb"
#: The most items a ``get`` may hold.
MAX_GET = 50
#: The most codes a list in ``for`` or ``in`` is answered for whole: a
#: longer list is answered from its first ``MAX_LISTED - 1`` codes only, the
#: rest dropped without a sign (measured against the live service).
MAX_LISTED = 1000
#: By default, above this many bytes (the key included) a URL is refused:
#: the largest URL measured as accepted by the live service, 7,498 bytes
#: (one of 7,830 was refused; see the module docstring).
MAX_URL_BYTES = 7498
#: How an over-long URL is refused (``long_url_status``): the measured HTTP
#: 520 with its HTML page by default; the HTML 400 page it once gave; or a
#: bare HTTP 414.
LONG_URL_STATUSES = (520, 400, 414)
#: By default, the most features one TIGERweb page returns: the
#: ``maxRecordCount`` the boundary services report.
TIGER_MAX_RECORDS = 100_000
_FIELDS = {"state": "STATE", "county": "COUNTY", "tract": "TRACT"}
_LEVEL_OF_FIELD = {v: k for k, v in _FIELDS.items()}
_LAYER_NAMES = {80: "States", 82: "Counties", 8: "Census Tracts"}
_TERM = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s+IN\s*\(\s*('[^']*'(?:\s*,\s*'[^']*')*)\s*\)\s*$", re.IGNORECASE)
_NOT_FOUND_TITLE = "HTTP Status 404 \u2013 Not Found"
_NOT_FOUND_PAGE = (
    '<!doctype html><html lang="en"><head><title>' + _NOT_FOUND_TITLE + '</title><style type="text/css">body '
    '{font-family:Tahoma,Arial,sans-serif;} h1 {color:white;background-color:#525D76;}</style></head><body><h1>'
    + _NOT_FOUND_TITLE + '</h1></body></html>'
).encode("utf-8")
_NOT_FOUND_PAGE = _NOT_FOUND_PAGE + b" " * max(0, 427 - len(_NOT_FOUND_PAGE))
_LONG_URL_PAGE = (b"<html><head><title>400 Bad Request</title></head><body><h1>Bad Request</h1>"
                  b"<p>The request line is too long.</p></body></html>")
_LONG_URL_PAGE = _LONG_URL_PAGE + b" " * max(0, 435 - len(_LONG_URL_PAGE))
_ORIGIN_ERROR_PAGE = (b"<!DOCTYPE html><html><head><title>520: Web server is returning an unknown error</title></head>"
                      b"<body><h1>Web server is returning an unknown error</h1><p>Error code 520</p></body></html>")
_ORIGIN_ERROR_PAGE = _ORIGIN_ERROR_PAGE + b" " * max(0, 7339 - len(_ORIGIN_ERROR_PAGE))
#: The refusal of an over-long URL, by status.
_LONG_URL_REFUSALS = {
    520: (("Content-Type", "text/html; charset=UTF-8"),), 400: (("Content-Type", "text/html"),), 414: (),
}


@dataclass(frozen=True)
class HttpRequest:
    """An HTTP request as it goes on the wire: the method, the full URL with
    its query string (the key included, where one is sent) and the headers
    as ``(name, value)`` pairs."""

    url: str
    method: str = "GET"
    headers: tuple = ()


@dataclass(frozen=True)
class HttpResponse:
    """An HTTP response: the status, the headers as ``(name, value)`` pairs
    and the body bytes."""

    status: int
    headers: tuple = ()
    body: bytes = b""


@dataclass(frozen=True)
class Received:
    """A request as the fake service reads it from its URL alone.

    ``endpoint`` is ``data``, ``metadata`` (a data API ``.json`` endpoint),
    ``tiger_query``, ``tiger_count``, ``tiger_meta`` or ``unknown``.
    ``product`` the data API product of the path (None for TIGERweb);
    ``vintage`` its vintage, or the vintage of a TIGERweb service;
    ``level`` the level asked for (``for``, or the layer's level);
    ``path`` the parents, ``(name, code or ALL)`` outermost first, as the
    request names them (a list of codes reads as ``ALL``: it covers more
    than one); ``codes`` the codes at the level (``ALL`` for a wildcard),
    sorted; ``columns`` the ``get`` items; ``keyed`` whether a key was sent;
    ``service`` and ``layer`` for TIGERweb; ``url`` the URL without the key;
    ``for_`` and ``in_`` a data request's predicate exactly as written:
    ``(level, codes)`` and ``((parent, codes), ...)``, the codes in the
    order the request gives them (``ALL`` for ``*``)."""

    endpoint: str
    url: str
    product: Optional[ProductRef] = None
    vintage: Optional[int] = None
    level: Optional[str] = None
    path: tuple = ()
    codes: Any = None
    columns: tuple = ()
    keyed: bool = False
    service: Optional[str] = None
    layer: Optional[int] = None
    params: tuple = field(default=(), repr=False)
    for_: Any = None
    in_: tuple = ()


def _json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _ok(value: Any) -> HttpResponse:
    return HttpResponse(200, (("Content-Type", "application/json;charset=utf-8"),), _json(value))


def _error_text(status: int, text: str) -> HttpResponse:
    return HttpResponse(status, (("Content-Type", "text/plain;charset=utf-8"),), f"error: {text}".encode("utf-8"))


def _not_found() -> HttpResponse:
    return HttpResponse(404, (("Content-Type", "text/html;charset=utf-8"),), _NOT_FOUND_PAGE)


def _tiger_error(code: int, message: str) -> HttpResponse:
    return _ok({"error": {"code": code, "message": message, "details": []}})


def key_refusal(url: str, page: str = "invalid_key") -> HttpResponse:
    """The service's refusal of a key, as measured: HTTP 302 to its key page
    (``missing_key`` or ``invalid_key``), its key-error header, no body, and
    a cookie holding the request's URL as sent (``url``: with the key, when
    one was sent)."""
    return HttpResponse(302, (("Location", f"https://api.census.gov/data/{page}.html"), ("x-datawebapi-keyerror", "1"),
                              ("Set-Cookie", f"originalReferer={url}")), b"")


def _codes(text: str) -> Any:
    if text == "*":
        return ALL
    return tuple(c for c in text.split(","))


def _without_key(url: str) -> str:
    parts = urlsplit(url)
    kept = [(n, v) for n, v in parse_qsl(parts.query, keep_blank_values=True) if n != "key"]
    if not kept:
        return url.split("?", 1)[0]
    # Rebuilt from the URL's own text, so the encoding is the request's.
    pieces = [p for p in parts.query.split("&") if not p.startswith("key=")]
    return url.split("?", 1)[0] + "?" + "&".join(pieces)


def _answered_codes(name: str, codes: Any) -> tuple:
    """``(name, codes)`` as the service answers them: a list of more than
    :data:`MAX_LISTED` codes is cut to its first ``MAX_LISTED - 1``, in the
    order the request gives them."""
    if codes is not ALL and len(codes) > MAX_LISTED:
        codes = codes[:MAX_LISTED - 1]
    return name, codes


def _split_predicate(text: str) -> Optional[tuple]:
    name, sep, codes = text.rpartition(":")
    if not sep or not name or not codes:
        return None
    return name, _codes(codes)


class FakeCensusAPI:
    """The fake services over one world (see the module docstring).

    ``row_order`` is ``"server"`` (the service's own order) or
    ``"reverse"`` (the reverse of it), to show that an engine depends on
    no particular order of the rows in a reply. The service's own order is
    a hash order of each request, seeded with ``order_seed``: one request
    always gets its rows in one order, and two requests that differ (two
    chunks of columns of one partition, say) get theirs in orders
    independent of each other, so an engine that pairs the rows of two
    replies by position is seen. Calling the object answers an
    :class:`HttpRequest` with an :class:`HttpResponse`; it holds no state
    and is safe from any thread. ``accepted_keys`` are the keys the service
    knows (text); a data request with any other key is refused as the live
    service refuses an unknown key. By default (None) every key is known.
    A URL longer than ``max_url_bytes`` is refused with
    ``long_url_status`` (one of :data:`LONG_URL_STATUSES`)."""

    def __init__(self, world: World, *, row_order: str = "server", max_url_bytes: int = MAX_URL_BYTES,
                 max_records: int = TIGER_MAX_RECORDS, order_seed: int = 0, accepted_keys: Any = None,
                 long_url_status: int = 520) -> None:
        if long_url_status not in LONG_URL_STATUSES:
            raise ValueError(f"long_url_status is one of {LONG_URL_STATUSES}")
        self.long_url_status = long_url_status
        if accepted_keys is not None and (isinstance(accepted_keys, str) or not all(isinstance(k, str) for k in accepted_keys)):
            raise ValueError("accepted_keys is a collection of keys as text, or None")
        self.accepted_keys = None if accepted_keys is None else frozenset(accepted_keys)
        if row_order not in ("server", "reverse"):
            raise ValueError("row_order is 'server' or 'reverse'")
        if not isinstance(order_seed, int) or isinstance(order_seed, bool):
            raise ValueError("order_seed is a whole number")
        self.order_seed = order_seed
        if not (isinstance(max_url_bytes, int) and max_url_bytes > 0 and isinstance(max_records, int) and max_records > 0):
            raise ValueError("max_url_bytes and max_records are positive whole numbers")
        self.world = world
        self.row_order = row_order
        self.max_url_bytes = max_url_bytes
        self.max_records = max_records

    # -- reading a request ---------------------------------------------------

    def receive(self, request: HttpRequest) -> Received:
        """What the request asks for, read from its URL alone."""
        url = request.url
        parts = urlsplit(url)
        params = tuple(parse_qsl(parts.query, keep_blank_values=True))
        values = dict(params)
        keyed = bool(values.get("key"))
        bare = _without_key(url)
        host = parts.hostname or ""
        path = parts.path
        if host == API_HOST and path.startswith("/data/"):
            located = self._product_of(path)
            if located is None:
                return Received("unknown", bare, keyed=keyed, params=params)
            product, suffix = located
            if suffix is not None:
                return Received("metadata", bare, product=product, vintage=product.vintage, keyed=keyed, params=params)
            columns = tuple(values.get("get", "").split(",")) if values.get("get") else ()
            level, codes, own, exact = None, None, (), ()
            predicate = _split_predicate(values.get("for", ""))
            if predicate is not None:
                level, codes = predicate
                codes = codes if codes is ALL else tuple(sorted(set(codes)))
            for item in values.get("in", "").split(" ") if values.get("in") else ():
                parsed = _split_predicate(item)
                if parsed is not None:
                    name, value = parsed
                    own += ((name, ALL if value is ALL or len(value) != 1 else value[0]),)
                    exact += (parsed,)
            return Received("data", bare, product=product, vintage=product.vintage, level=level, path=own, codes=codes,
                            columns=columns, keyed=keyed, params=params, for_=predicate, in_=exact)
        if host == API_HOST and path == "/data.json":
            return Received("metadata", bare, keyed=keyed, params=params)
        if host == TIGER_HOST and path.startswith(TIGER_ROOT):
            rest = [p for p in path[len(TIGER_ROOT):].split("/") if p]
            if len(rest) == 4 and rest[1] == "MapServer" and rest[3] == "query" and rest[2].isdigit():
                service, layer = rest[0], int(rest[2])
                vintage = self._vintage_of(service)
                level = next((n for n, k in BOUNDARY_LAYERS.items() if k == layer), None) if vintage is not None else None
                filters = self._filters(values.get("where", ""))
                own, codes = (), ALL
                if level is not None and isinstance(filters, dict):
                    for name in LEVELS[level].requires:
                        got = filters.get(_FIELDS.get(name, ""))
                        own += ((name, ALL if got is None or len(got) != 1 else got[0]),)
                    got = filters.get(_FIELDS.get(level, ""))
                    codes = ALL if got is None else tuple(sorted(set(got)))
                count = values.get("returnCountOnly", "false").lower() == "true"
                return Received("tiger_count" if count else "tiger_query", bare, vintage=vintage, level=level, path=own,
                                codes=codes, service=service, layer=layer, params=params)
            return Received("tiger_meta", bare, params=params)
        return Received("unknown", bare, keyed=keyed, params=params)

    def _product_of(self, path: str) -> Optional[tuple]:
        """``(product, metadata suffix or None)`` of a data API path."""
        segments = [s for s in path.split("/")[2:] if s]
        if len(segments) < 2 or not segments[0].isdigit():
            return None
        vintage, rest = int(segments[0]), segments[1:]
        suffix = None
        if rest[-1].endswith(".json"):
            if len(rest) >= 3 and rest[-2] == "groups":
                suffix, rest = "groups/" + rest[-1][:-5], rest[:-2]
            else:
                suffix, rest = rest[-1][:-5], rest[:-1]
        try:
            return ProductRef(dataset="/".join(rest), vintage=vintage), suffix
        except Exception:  # noqa: BLE001 - not a product's path
            return None

    def _vintage_of(self, service: str) -> Optional[int]:
        m = re.fullmatch(r"tigerWMS_ACS(\d{4})", service)
        if m is None:
            return None
        vintage = int(m.group(1))
        return vintage if self.world.boundary_service(vintage) == service else None

    @staticmethod
    def _filters(where: str) -> Any:
        """The ``where`` clause as ``{FIELD: codes}``, or None when it
        cannot be read."""
        text = where.strip()
        if text == "1=1":
            return {}
        out: dict = {}
        for term in re.split(r"\s+AND\s+", text, flags=re.IGNORECASE):
            m = _TERM.match(term)
            if m is None:
                return None
            name = m.group(1).upper()
            if name in out:
                return None
            out[name] = tuple(re.findall(r"'([^']*)'", m.group(2)))
        return out

    # -- answering -----------------------------------------------------------

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not isinstance(request, HttpRequest):
            raise TypeError("the fake API answers an HttpRequest")
        if len(request.url.encode("utf-8")) > self.max_url_bytes:
            status = self.long_url_status
            body = {520: _ORIGIN_ERROR_PAGE, 400: _LONG_URL_PAGE, 414: b""}[status]
            return HttpResponse(status, _LONG_URL_REFUSALS[status], body)
        if request.method != "GET":
            return HttpResponse(405, (), b"")
        parts = urlsplit(request.url)
        if parts.scheme != "https" or parts.port is not None:
            return HttpResponse(404, (), b"")
        received = self.receive(request)
        values = dict(received.params)
        if len(values) != len(received.params):
            return _error_text(400, "a parameter is given twice")
        if received.endpoint == "data":
            return self._data(received, values, request.url)
        if received.endpoint == "metadata":
            return self._metadata(parts.path, received)
        if received.endpoint in ("tiger_query", "tiger_count"):
            return self._tiger_query(received, values)
        if received.endpoint == "tiger_meta":
            return self._tiger_meta(parts.path)
        return _not_found()

    # -- data ----------------------------------------------------------------

    def _data(self, r: Received, values: dict, url: str = "") -> HttpResponse:
        world = self.world
        product = r.product
        key = values.get("key")
        if not key:  # the key is checked before the dataset
            return key_refusal(url, "missing_key")
        if self.accepted_keys is not None and key not in self.accepted_keys:
            return key_refusal(url, "invalid_key")
        if world.kind(product) is None:
            return _not_found()
        get = values.get("get")
        if not get:
            return _error_text(400, "missing 'get' parameter")
        items = get.split(",")
        if len(items) > MAX_GET:
            return _error_text(400, f"'get' is limited to {MAX_GET} variables")
        groups = [i for i in items if i.startswith("group(") and i.endswith(")")]
        if len(groups) > 1:
            return _error_text(400, "only one group may be requested at a time")
        columns: list = []
        for item in items:
            if item in groups:
                members = world.groups(product).get(item[6:-1])
                if members is None:
                    return _error_text(400, f"Group ' {item[6:-1]} ' does not exist.")
                columns.extend(sorted(members))
            elif world.has_variable(product, item):
                columns.append(item)
            else:
                return _error_text(400, f"unknown variable '{item}'")
        predicate = _split_predicate(values.get("for", ""))
        if predicate is None:
            return _error_text(400, "missing 'for' parameter")
        level, codes = _answered_codes(predicate[0], predicate[1])
        if level not in world.levels_of(product):
            return _error_text(400, "unknown/unsupported geography hierarchy")
        # The level's record is the one statement of its rules: which
        # parents it requires and which may stay a wildcard.
        record = world.level_record(product, level)
        parents = record.level.requires
        given: dict = {}
        if values.get("in"):
            for item in values["in"].split(" "):
                parsed = _split_predicate(item)
                if parsed is None or parsed[0] not in parents or parsed[0] in given:
                    return _error_text(400, "unknown/unsupported geography hierarchy")
                given[parsed[0]] = _answered_codes(*parsed)[1]
        wildcards = record.wildcard
        loose = omitted = False
        for name in parents:
            value = given.get(name)
            if value is None or value is ALL:
                if name not in wildcards:
                    return _error_text(400, "ambiguous geography" if value is None else f"wildcard not allowed for '{name}'")
                loose = True
                omitted = omitted or value is None
            else:
                if loose:
                    return _error_text(400, "wildcard mismatch in geography hierarchy")
                loose = len(set(value)) > 1
        if codes is not ALL and loose:
            return _error_text(400, "ambiguous geography" if omitted else "wildcard mismatch in geography hierarchy")
        places = self._select(product, level, [given.get(n) for n in parents], codes, order=r.url)
        if not places:
            return HttpResponse(204, (), b"")
        hierarchy = LEVELS[level].hierarchy
        header = columns + list(hierarchy)
        table = [header]
        for place in places:
            row = self._project(product, level, place, header)
            table.extend([row] * world.copies(product, place))
        return _ok(table)

    def _select(self, product: ProductRef, level: str, parents: list, codes: Any, *, order: str = "") -> list:
        """The places of ``level`` under the parents' codes (None or ALL:
        any) with one of ``codes`` (ALL: any), in the service's order for
        the request ``order`` (its URL without the key)."""
        wanted = parents + [codes]
        found = []

        def walk(node: Any, depth: int, place: tuple) -> None:
            allowed = wanted[depth]
            keys = sorted(node) if isinstance(node, dict) else list(node)
            for code in keys:
                if allowed is not None and allowed is not ALL and code not in allowed:
                    continue
                here = place + (code,)
                if depth == len(wanted) - 1:
                    found.append(here)
                elif isinstance(node, dict):
                    walk(node[code], depth + 1, here)

        walk(self.world.tree(product), 0, ())
        salt = f"{self.order_seed}|{order}|"
        found.sort(key=lambda p: (zlib.crc32((salt + "/".join(p)).encode("utf-8")), p))
        if self.row_order == "reverse":
            found.reverse()
        return found

    def _project(self, product: ProductRef, level: str, place: tuple, header: list) -> list:
        ref = LEVELS[level]
        codes = dict(zip(ref.hierarchy, place))
        out = []
        for column in header:
            if column in codes:
                out.append(codes[column])
            elif column == "NAME":
                out.append(self.world.name(ref, place))
            elif column == "GEO_ID":
                out.append(self.world.geoid(ref, place))
            else:
                out.append(self.world.cell(product, place, column))
        return out

    # -- metadata ------------------------------------------------------------

    def _metadata(self, path: str, r: Received) -> HttpResponse:
        world = self.world
        if r.product is None:
            return _ok({"dataset": [self._catalog_entry(p) for p in world.products]})
        product = r.product
        if world.kind(product) is None:
            return _not_found()
        base = f"https://{API_HOST}/data/{product.vintage}/{product.dataset}"
        tail = path[len(f"/data/{product.vintage}/{product.dataset}/"):]
        if tail == "geography.json":
            fips = []
            for name in world.levels_of(product):
                record = world.level_record(product, name)
                level = record.level
                entry: dict = {"geoLevelDisplay": level.sumlev, "name": name, "referenceDate": f"{product.vintage}-01-01"}
                if level.requires:
                    entry["requires"] = list(level.requires)
                if record.wildcard:
                    entry["wildcard"] = list(record.wildcard)
                    entry["optionalWithWCFor"] = record.optional_with_wildcard_for
                fips.append(entry)
            return _ok({"fips": fips})
        if tail == "variables.json":
            out = {"for": {"label": "Census API FIPS 'for' clause", "concept": "Census API Geography Specification",
                           "predicateType": "fips-for", "group": "N/A"},
                   "in": {"label": "Census API FIPS 'in' clause", "concept": "Census API Geography Specification",
                          "predicateType": "fips-in", "group": "N/A"}}
            member_of = {m: g for g, members in world.groups(product).items() for m in members}
            for name in world.variables(product):
                out[name] = {"label": f"Estimate!!{name}", "concept": "Test", "predicateType": "int",
                             "group": member_of.get(name, "N/A"), "limit": 0}
            if "NAME" in world.identifiers(product):
                out["NAME"] = {"label": "Geographic Area Name", "predicateType": "string", "group": "N/A", "limit": 0}
            out["GEO_ID"] = {"label": "Geography", "predicateType": "string", "group": "N/A", "limit": 0}
            return _ok({"variables": out})
        if tail == "groups.json":
            return _ok({"groups": [{"name": g, "description": f"Group {g}", "universe ": "Total population",
                                    "variables": f"{base}/groups/{g}.json"} for g in sorted(world.groups(product))]})
        if tail.startswith("groups/") and tail.endswith(".json"):
            members = world.groups(product).get(tail[len("groups/"):-5])
            if members is None:
                return _not_found()
            variables = {}
            for m in members:
                kind = "string" if m in ("NAME", "GEO_ID") else "int"
                variables[m] = {"label": f"Estimate!!{m}", "predicateType": kind, "group": tail[len("groups/"):-5]}
            return _ok({"variables": variables})
        return HttpResponse(404, (("Content-Type", "text/html"),), b"<html><body><h1>404 Not Found</h1></body></html>")

    def _catalog_entry(self, product: ProductRef) -> dict:
        base = f"https://{API_HOST}/data/{product.vintage}/{product.dataset}"
        micro = self.world.kind(product) == "microdata"
        entry = {"c_vintage": product.vintage, "c_dataset": product.dataset.split("/"), "title": f"Test product {product.dataset}",
                 "c_geographyLink": f"{base}/geography.json", "c_variablesLink": f"{base}/variables.json",
                 "c_groupsLink": f"{base}/groups.json", "distribution": [{"accessURL": base}]}
        entry["c_isMicrodata" if micro else "c_isAggregate"] = True
        return entry

    # -- TIGERweb ------------------------------------------------------------

    def _tiger_meta(self, path: str) -> HttpResponse:
        rest = [p for p in path[len(TIGER_ROOT):].split("/") if p]
        services = [self.world.boundary_service(v) for v in (2022, 2023)]
        services = [s for s in services if s is not None]
        if not rest:
            return _ok({"currentVersion": 11.5, "folders": [],
                        "services": [{"name": f"TIGERweb/{s}", "type": "MapServer"} for s in services]})
        if len(rest) == 2 and rest[1] == "MapServer" and rest[0] in services:
            layers = [{"id": k, "name": _LAYER_NAMES.get(k, f"Layer {k}")} for k in sorted(BOUNDARY_LAYERS.values())]
            return _ok({"currentVersion": 11.5, "capabilities": "Map,Query,Data", "maxRecordCount": self.max_records,
                        "layers": layers})
        return _tiger_error(404, "Service not found.")

    def _tiger_query(self, r: Received, values: dict) -> HttpResponse:
        world = self.world
        if r.vintage is None:
            return _tiger_error(404, "Service not found.")
        if r.level is None:
            return _tiger_error(404, "Layer not found")
        if values.get("f", "html").lower() != "geojson":
            return _tiger_error(400, "Invalid or missing input parameters.")
        level = LEVELS[r.level]
        fields = [_FIELDS[n] for n in level.hierarchy] + ["GEOID", "NAME"]
        filters = self._filters(values.get("where", ""))
        if filters is None or any(name not in fields[:-1] for name in filters):
            return _tiger_error(400, "Unable to complete operation.")
        out_fields = values.get("outFields", "*")
        wanted = fields if out_fields.strip() in ("", "*") else [f.strip() for f in out_fields.split(",")]
        if any(f not in fields for f in wanted):
            return _tiger_error(400, "Unable to complete operation.")
        found = []
        for place in _layer_places(world, r.vintage, r.level):
            props = dict(zip([_FIELDS[n] for n in level.hierarchy], place))
            props["GEOID"] = "".join(place)
            if any(props.get(name) not in codes for name, codes in filters.items()):
                continue
            geometry = world.boundary(r.vintage, level, place)
            if geometry is None:
                continue
            props["NAME"] = world.name(level, place)
            found.append((props, geometry))
        if values.get("returnCountOnly", "false").lower() == "true":
            return _ok({"count": len(found)})
        order = values.get("orderByFields")
        if order:
            names = [o.strip().split(" ")[0].upper() for o in order.split(",")]
            if any(n not in fields for n in names):
                return _tiger_error(400, "Unable to complete operation.")
            found.sort(key=lambda item: tuple(item[0][n] for n in names))
        else:
            found.sort(key=lambda item: zlib.crc32(item[0]["GEOID"].encode("utf-8")))
        try:
            offset = int(values.get("resultOffset", "0"))
            size = int(values.get("resultRecordCount", str(self.max_records)))
        except ValueError:
            return _tiger_error(400, "Invalid or missing input parameters.")
        if offset < 0 or size < 1:
            return _tiger_error(400, "Invalid or missing input parameters.")
        size = min(size, self.max_records)
        page = found[offset:offset + size]
        geometry_wanted = values.get("returnGeometry", "true").lower() == "true"
        features = [{"type": "Feature", "geometry": geometry if geometry_wanted else None,
                     "properties": {f: props[f] for f in wanted}} for props, geometry in page]
        body: dict = {"type": "FeatureCollection", "features": features}
        if offset + size < len(found):
            body["exceededTransferLimit"] = True
        return _ok(body)


def _layer_places(world: World, vintage: int, level: str) -> list:
    """Every place in the vintage's layer of ``level``."""
    tree = world.boundary_tree(vintage)
    if level == "state":
        return [(s,) for s in tree]
    if level == "county":
        return [(s, c) for s in tree for c in tree[s]]
    return [(s, c, t) for s in tree for c in tree[s] for t in tree[s][c]]
