"""HTTP interception for the benchmarks.

The interception point is ``requests.adapters.HTTPAdapter.send``: every request made
through ``requests`` (module-level ``requests.get``, a ``Session``, a pooled session
with mounted adapters, an adapter's own ``send`` called directly) ends there.
Patching it rather than ``requests.get`` inside a cendat module keeps the harness
working across the package's module layouts: 0.x calls ``requests.get``; 1.0 sends
through a session's adapter with ``stream=True`` and reads ``response.raw``.

Two transports are provided:

* ``FakeCensus`` (offline): answers from canned or generated responses. Every reply
  is a real ``requests.Response`` whose body is still to be read (``raw`` is a
  stream with ``read`` and ``read1``, ``Content-Length`` is set), so a client that
  streams and one that calls ``.json()`` both read it. A request it cannot answer
  is logged in ``unexpected`` and fails the case by name; sockets are blocked for
  the duration, so nothing can reach the network even by another route. How the
  failure reaches the client depends on ``fatal``: see ``FakeCensus``.
* ``CountingTransport`` (live): passes requests to the real adapter, counting them,
  and refuses any host other than the Census Data API and TIGERweb.

Both count requests by endpoint kind; see ``classify``.
"""

import io
import json
import re
import socket
import threading
from collections import Counter
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict

#: Endpoint kinds, in report order.
KINDS = (
    "catalog",  # https://api.census.gov/data.json
    "geography",  # <product>/geography.json
    "groups",  # <product>/groups.json (and groups/<name>.json)
    "variables",  # <product>/variables.json (and variables/<name>.json)
    "discovery",  # data endpoint asking only for NAME / GEO_ID / ucgid
    "data",  # data endpoint asking for at least one variable
    "tigerweb",  # anything on tigerweb.geo.census.gov
    "other",  # any other api.census.gov URL (for example missing_key.html)
)

CENSUS_HOST = "api.census.gov"
TIGERWEB_HOST = "tigerweb.geo.census.gov"

#: Columns a discovery request asks for. A data-endpoint request whose ``get``
#: holds nothing else is counted as discovery, not data.
GEO_ONLY_COLUMNS = {"NAME", "GEO_ID", "ucgid"}

REPO_ROOT = Path(__file__).resolve().parents[2]
RECORDED_DIR = REPO_ROOT / "tests" / "unit" / "fixtures" / "recorded"

#: Recorded files the harness may load: metadata only, never data responses.
METADATA_GLOBS = (
    "api_data_json_*.json",
    "api_data_*_geography_json_*.json",
    "api_data_*_groups_json_*.json",
    "api_data_*_groups_*_json_*.json",
    "api_data_*_variables_json_*.json",
    "tigerweb_arcgis_rest_services_TIGERweb_*.json",
)


class UnexpectedRequest(BaseException):
    """A request the fake transport has no answer for, or a blocked socket.

    It derives from ``BaseException`` on purpose: cendat 0.x catches
    ``RequestException``, ``OSError`` and, in places, ``Exception`` and only prints
    them. A ``BaseException`` passes through those handlers (and through
    ``Future.result()``) so the benchmark fails loudly instead of measuring a run
    that silently skipped work.
    """


class _Refused(Exception):
    """Internal: a request the fake does not answer, when ``fatal`` is off."""


def query_params(request_url: str) -> Dict[str, List[str]]:
    """All query parameters of a prepared URL, as name -> list of values."""
    params: Dict[str, List[str]] = {}
    for name, value in parse_qsl(urlsplit(request_url).query, keep_blank_values=True):
        params.setdefault(name, []).append(value)
    return params


def classify(url: str) -> str:
    """Endpoint kind of a request URL (one of ``KINDS``, or ``"foreign"``)."""
    parts = urlsplit(url)
    host, path = parts.hostname or "", parts.path.rstrip("/")
    if host == TIGERWEB_HOST:
        return "tigerweb"
    if host != CENSUS_HOST:
        return "foreign"
    if path == "/data.json":
        return "catalog"
    if path.endswith("/geography.json"):
        return "geography"
    if "/groups" in path and path.endswith(".json"):
        return "groups"
    if "/variables" in path and path.endswith(".json"):
        return "variables"
    if not path.startswith("/data/") or "." in path.rsplit("/", 1)[-1]:
        return "other"
    get = ",".join(query_params(url).get("get", []))
    columns = {c.strip() for c in get.split(",") if c.strip()}
    if columns and columns <= GEO_ONLY_COLUMNS:
        return "discovery"
    return "data"


def base_url(url: str) -> str:
    """``scheme://host/path`` with the query string removed."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def load_recorded_metadata() -> Dict[str, object]:
    """Recorded metadata bodies keyed by base URL (query string ignored)."""
    if not RECORDED_DIR.is_dir():
        raise FileNotFoundError(f"recorded metadata not found: {RECORDED_DIR}")
    bodies: Dict[str, object] = {}
    for pattern in METADATA_GLOBS:
        for path in sorted(RECORDED_DIR.glob(pattern)):
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("status") == 200 and not isinstance(record["body"], str):
                bodies[base_url(record["url"])] = record["body"]
    return bodies


def build_response(
    request: requests.PreparedRequest,
    status: int,
    content: bytes,
    content_type: str = "application/json;charset=utf-8",
) -> requests.Response:
    """A real ``requests.Response``, as ``HTTPAdapter.build_response`` would make,
    whose body is still to be read: ``raw`` is a stream over ``content`` (with
    ``read`` and ``read1``, as a socket file has) and ``Content-Length`` says how
    long it is. A client that streams (``stream=True``, reading ``raw``) and one
    that reads ``response.content`` / ``response.json()`` both get the bytes."""
    response = requests.Response()
    response.status_code = status
    response.reason = "OK" if status == 200 else "Error"
    response.headers = CaseInsensitiveDict(
        {"Content-Type": content_type, "Content-Length": str(len(content))})
    response.encoding = "utf-8"
    response.url = request.url
    response.request = request
    response.raw = io.BytesIO(content)
    return response


class _Counting:
    """Thread-safe request counting shared by both transports."""

    def __init__(self):
        self._lock = threading.Lock()
        self.counts: Counter = Counter()
        self.unexpected: List[str] = []
        self._original_send = None

    def reset(self) -> None:
        with self._lock:
            self.counts.clear()
            self.unexpected.clear()

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {k: v for k, v in self.counts.items() if v}

    def _count(self, kind: str) -> None:
        with self._lock:
            self.counts[kind] += 1

    #: Whether a refused request raises ``UnexpectedRequest`` (see ``FakeCensus``).
    fatal = True

    def _fail(self, message: str) -> None:
        with self._lock:
            self.unexpected.append(message)
        if self.fatal:
            raise UnexpectedRequest(message)
        raise _Refused(message)

    def _send(self, adapter, request, *args, **kwargs):  # pragma: no cover - abstract
        raise NotImplementedError

    def __enter__(self):
        transport = self
        self._original_send = HTTPAdapter.send

        def send(adapter_self, request, *args, **kwargs):
            return transport._send(adapter_self, request, *args, **kwargs)

        HTTPAdapter.send = send
        return self

    def __exit__(self, *exc):
        HTTPAdapter.send = self._original_send
        return False


class FakeCensus(_Counting):
    """Offline transport: serves canned responses and counts them by kind.

    ``metadata`` maps base URLs to JSON bodies (catalog, geography, groups,
    variables, TIGERweb service listings). ``handlers`` maps a kind (``"data"``,
    ``"discovery"``, ``"tigerweb"``) to ``f(base_url, params) -> body or None``,
    where ``params`` maps each query parameter to its list of values. A ``None``
    answer, or a request no table or handler covers, fails loudly.

    Serialized responses are cached by request identity (the ``key`` parameter is
    ignored), so repeats measure the client, not the generator.

    A request it cannot answer is always recorded in ``unexpected`` (which fails
    the case, by name, whatever the client did with it). ``fatal`` says how the
    client sees it:

    * ``fatal=True`` (for 0.x): ``UnexpectedRequest``, a ``BaseException``, is
      raised from ``send`` and from a blocked socket, through 0.x's handlers.
    * ``fatal=False`` (for 1.0): the request is answered with HTTP 404 and a short
      text body, and a blocked socket raises ``ConnectionRefusedError``. 1.0 runs
      requests on its own threads and turns every failed request into a recorded
      failure (and ``strict="all"`` into ``IncompleteResultError``); an exception
      that is not an ``Exception`` must not be thrown into those threads.

    ``refuse`` names endpoint kinds the fake answers no request of, as though it
    had no canned response (``run.py --fake-refuse KIND``): a way to see a case
    fail on purpose.
    """

    def __init__(
        self,
        metadata: Dict[str, object],
        handlers: Optional[Dict[str, Callable]] = None,
        fatal: bool = True,
        refuse: Tuple[str, ...] = (),
    ):
        super().__init__()
        self.metadata = metadata
        self.handlers = handlers or {}
        self.fatal = fatal
        self.refuse = frozenset(refuse)
        self._cache: Dict[Tuple, bytes] = {}
        self._socket_originals = None

    def _send(self, adapter, request, *args, **kwargs):
        try:
            return self._answer(request)
        except _Refused as refused:
            return build_response(request, 404, f"benchmark fake: {refused}".encode("utf-8"),
                                  "text/plain;charset=utf-8")

    def _answer(self, request):
        if request.method != "GET":
            self._fail(f"unexpected {request.method} {base_url(request.url)}")
        kind = classify(request.url)
        if kind == "foreign":
            self._fail(f"unexpected host: GET {base_url(request.url)}")
        self._count(kind)
        params = query_params(request.url)
        params.pop("key", None)
        url = base_url(request.url)
        cache_key = (url, tuple(sorted((k, tuple(v)) for k, v in params.items())))
        content = self._cache.get(cache_key)
        if content is None:
            if kind in self.refuse:
                self._fail(f"no canned response for {kind} request GET {url} "
                           f"(refused on purpose: --fake-refuse {kind})")
            if url in self.metadata:
                body = self.metadata[url]
            elif kind in self.handlers:
                body = self.handlers[kind](url, params)
            else:
                body = None
            if body is None:
                shown = {k: v for k, v in sorted(params.items())}
                self._fail(f"no canned response for {kind} request GET {url} {shown}")
            content = json.dumps(body).encode("utf-8")
            self._cache[cache_key] = content
        return build_response(request, 200, content)

    def __enter__(self):
        transport = self

        def blocked_connect(sock, address, *args, **kwargs):
            try:
                transport._fail(f"socket connection attempted during an offline run: {address}")
            except _Refused as refused:
                raise ConnectionRefusedError(str(refused)) from None

        self._socket_originals = (socket.socket.connect, socket.socket.connect_ex)
        socket.socket.connect = blocked_connect
        socket.socket.connect_ex = blocked_connect
        return super().__enter__()

    def __exit__(self, *exc):
        socket.socket.connect, socket.socket.connect_ex = self._socket_originals
        return super().__exit__(*exc)


class CountingTransport(_Counting):
    """Live transport: real HTTP through the original adapter, counted by kind.

    Only the Census Data API and TIGERweb are allowed, over HTTPS.
    """

    def _send(self, adapter, request, *args, **kwargs):
        kind = classify(request.url)
        if kind == "foreign" or urlsplit(request.url).scheme != "https":
            self._fail(f"refused: {request.method} {base_url(request.url)}")
        self._count(kind)
        return self._original_send(adapter, request, *args, **kwargs)


_PAIR = re.compile(r"([A-Za-z][A-Za-z /()\-]*?):(\S+)")


def parse_geo_clause(values: List[str]) -> Dict[str, str]:
    """Parse ``in`` values such as ``["state:06 county:001"]`` into a dict.

    Accepts one or several ``in`` parameters; level names may contain spaces
    (``county subdivision:12345``).
    """
    clause: Dict[str, str] = {}
    for value in values:
        for name, code in _PAIR.findall(value):
            clause[name.strip()] = code
    return clause
