"""Recorded-response replay for the offline unit suite.

Recorded responses live as JSON files under ``tests/unit/fixtures/``. Each file
holds one HTTP exchange::

    {
      "provenance": "recorded" | "synthetic",
      "url": "https://api.census.gov/data/2023/acs/acs5",
      "params": {"for": "county:*", "get": "B01001_001E", "in": "state:10"},
      "status": 200,
      "headers": {"Location": "..."},          # optional
      "body": <parsed JSON, or a string for a non-JSON body>,
      "note": "optional remark, for example how the payload was trimmed"
    }

Layout:

* ``fixtures/recorded/``: captured live by ``tests/tools/record_fixtures.py``.
* ``fixtures/synthetic/``: hand-built in the exact shape the API returns, for
  requests that could not be recorded (the Census data API refuses keyless data
  queries). Re-running the recorder with ``CENSUS_API_KEY`` set captures the
  real responses into ``recorded/``; a recording always wins over a synthetic
  file for the same request, after which the synthetic file can be deleted.

A request is identified by its URL without the query string plus every query
parameter, whether it came in the URL or in ``params``. The ``key`` parameter is
always dropped, so recordings never depend on (or contain) an API key.

A recording with a 3xx status and a ``Location`` header is followed, like
``requests.get`` does by default, to the recording of the target URL.

This module is shared by the recorder and by ``tests/unit/conftest.py``, so it
imports nothing beyond the standard library and ``requests``.
"""

import hashlib
import json
import re
from pathlib import Path
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import requests

FIXTURES_DIR = Path(__file__).parent / "fixtures"
RECORDED_DIR = FIXTURES_DIR / "recorded"
SYNTHETIC_DIR = FIXTURES_DIR / "synthetic"

#: Query parameters that never form part of a recording's identity.
IGNORED_PARAMS = {"key"}


class UnrecordedRequestError(AssertionError):
    """Raised when code under test asks for a URL that has no recording.

    It derives from ``AssertionError`` (not ``RequestException`` or
    ``OSError``) so that cendat's network error handlers do not swallow it.
    """


def normalize(url: str, params: Optional[Dict] = None) -> Tuple[str, Dict[str, str]]:
    """Return ``(base_url, params)`` with query-string params merged in.

    Values are converted to strings (that is what ``requests`` sends), ``None``
    values are dropped (``requests`` drops them too) and ``key`` is removed.
    """
    parts = urlsplit(url)
    merged = dict(parse_qsl(parts.query, keep_blank_values=True))
    for name, value in (params or {}).items():
        if value is not None:
            merged[name] = str(value)
    for name in IGNORED_PARAMS:
        merged.pop(name, None)
    base = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return base, dict(sorted(merged.items()))


def request_id(url: str, params: Optional[Dict] = None) -> str:
    """A stable text identity for a request, used as the lookup key."""
    base, norm = normalize(url, params)
    return base + "?" + json.dumps(norm, sort_keys=True)


def fixture_filename(url: str, params: Optional[Dict] = None) -> str:
    """A readable, collision-free file name for a recording."""
    base, _ = normalize(url, params)
    parts = urlsplit(base)
    host = parts.netloc.split(".")[0]  # "api" or "tigerweb"
    slug = re.sub(r"[^A-Za-z0-9]+", "_", parts.path).strip("_")[-60:]
    digest = hashlib.sha1(request_id(url, params).encode()).hexdigest()[:10]
    return f"{host}_{slug}_{digest}.json"


def make_response(record: Dict) -> requests.Response:
    """Build a real ``requests.Response`` from a recording, so that
    ``raise_for_status`` and ``json`` behave as they do against the live API."""
    base, norm = normalize(record["url"], record["params"])
    response = requests.Response()
    response.status_code = record["status"]
    response.url = requests.Request("GET", base, params=norm).prepare().url
    response.encoding = "utf-8"
    response.headers.update(record.get("headers") or {})
    body = record["body"]
    if isinstance(body, str):
        response._content = body.encode("utf-8")
    else:
        response._content = json.dumps(body).encode("utf-8")
    response.request = requests.Request("GET", base, params=norm).prepare()
    return response


class Recordings:
    """All recordings, indexed by request identity, served as ``requests.get``."""

    def __init__(self, directories=(SYNTHETIC_DIR, RECORDED_DIR)):
        # Later directories override earlier ones: recorded beats synthetic.
        self._by_id = {}
        for directory in directories:
            for path in sorted(Path(directory).glob("*.json")):
                record = json.loads(path.read_text(encoding="utf-8"))
                self._by_id[request_id(record["url"], record["params"])] = record
        #: Every request served, in order, as ``(base_url, params)`` pairs.
        self.requests = []

    def __len__(self) -> int:
        return len(self._by_id)

    def _lookup(self, url, params) -> Dict:
        base, norm = normalize(url, params)
        record = self._by_id.get(request_id(url, params))
        if record is None:
            raise UnrecordedRequestError(
                "No recorded response for GET "
                f"{base} with params {json.dumps(norm, sort_keys=True)}.\n"
                "Add it to tests/tools/record_fixtures.py (or hand-build it under "
                "tests/unit/fixtures/synthetic/)."
            )
        return record

    def get(self, url, params=None, allow_redirects=True, **kwargs) -> requests.Response:
        """Drop-in replacement for ``requests.get`` (other kwargs are ignored)."""
        self.requests.append(normalize(url, params))
        record = self._lookup(url, params)
        history = []
        while (
            allow_redirects
            and 300 <= record["status"] < 400
            and (record.get("headers") or {}).get("Location")
        ):
            history.append(make_response(record))
            target = record["headers"]["Location"]
            self.requests.append(normalize(target))
            record = self._lookup(target, None)
        response = make_response(record)
        response.history = history
        return response
