"""Regression tests for WP2.2, key hygiene, fixed in 0.8.2.

* F03: the API key reached printed output and exception text when a request
  failed (the params dict was printed, and ``requests`` exception text carries
  the full URL with ``key=``).
* F04: the key was attached to whatever URL a product had, on a substring
  match of the catalog's access URL; HTTPS was not enforced and redirects were
  followed.
* F11 (part): the key was injected by mutating the caller's params dict.

All tests are offline. ``Transport`` stands in for ``requests.get`` inside
``cendat.CenDatHelper``: it records the full URL of every request exactly as
``requests`` would send it (key included), serves the recordings under
``tests/unit/fixtures/`` by default, lets a test answer or fail particular
requests, and follows redirects itself when (and only when) the caller lets
``requests.get`` follow them. Its responses and exceptions carry the keyed URL
the way live ones do, so a leak shows up here as it would in a notebook.
"""

import traceback
from urllib.parse import urljoin, urlsplit

import pytest
import requests
import urllib3

from cendat import CenDatHelper

import replay
from conftest import HELPER_MODULE

FAKE_KEY = "FAKEKEY0123456789abcdef0123456789abcdef"
ACS5 = r"/acs/acs5\)$"
DE = {"state": "10"}
CATALOG_URL = "https://api.census.gov/data.json"
ACS5_URL = "https://api.census.gov/data/2023/acs/acs5"
SERVICES_URL = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"


# --- The fake transport ------------------------------------------------------


def make_response(prepared, status, body="", headers=None):
    """A real ``requests.Response`` whose URL is the keyed URL that was sent."""
    response = requests.Response()
    response.status_code = status
    response.url = prepared.url
    response.request = prepared
    response.encoding = "utf-8"
    response.headers.update(headers or {})
    response._content = body.encode("utf-8") if isinstance(body, str) else body
    return response


def connection_error(prepared):
    """What ``requests`` raises when the host refuses: the message, the
    wrapped urllib3 error and the chained cause all name the keyed URL."""
    try:
        raise urllib3.exceptions.MaxRetryError(
            None, prepared.path_url, reason=OSError("[Errno 111] Connection refused")
        )
    except urllib3.exceptions.MaxRetryError as cause:
        return requests.exceptions.ConnectionError(cause, request=prepared)


def read_timeout(prepared):
    try:
        raise urllib3.exceptions.ReadTimeoutError(
            None, prepared.url, "Read timed out. (read timeout=30)"
        )
    except urllib3.exceptions.ReadTimeoutError as cause:
        return requests.exceptions.ReadTimeout(cause, request=prepared)


class Transport:
    """Replacement for ``requests.get`` as called inside cendat.CenDatHelper.

    ``answer(prepared)`` may return ``None`` (serve the recording), a
    ``requests.Response``, or an exception instance to raise.
    """

    def __init__(self, monkeypatch, answer=None):
        self.recordings = replay.Recordings()
        self.answer = answer or (lambda prepared: None)
        #: Every request sent, as ``(full_url, allow_redirects)``.
        self.sent = []
        monkeypatch.setattr(HELPER_MODULE.requests, "get", self.get)

    def get(self, url, params=None, timeout=None, allow_redirects=True, **kwargs):
        prepared = requests.Request("GET", url, params=params).prepare()
        self.sent.append((prepared.url, allow_redirects))
        outcome = self.answer(prepared)
        if outcome is None:
            outcome = self.recordings.get(url, params=params, allow_redirects=False)
            outcome.url = prepared.url
            outcome.request = prepared
        if isinstance(outcome, BaseException):
            raise outcome
        location = outcome.headers.get("Location")
        if allow_redirects and outcome.is_redirect and location:
            followed = self.get(urljoin(prepared.url, location), timeout=timeout)
            followed.history = [outcome] + followed.history
            return followed
        return outcome

    def urls(self):
        return [url for url, _ in self.sent]

    def keyed_hosts(self):
        """Every (scheme, host) that received the key."""
        return {
            (urlsplit(url).scheme, urlsplit(url).netloc)
            for url in self.urls()
            if FAKE_KEY in url
        }


# --- Assertions ----------------------------------------------------------------


def assert_no_key(text):
    assert FAKE_KEY not in text, f"API key found in: {text!r}"


def assert_output_clean(capsys):
    captured = capsys.readouterr()
    assert_no_key(captured.out)
    assert_no_key(captured.err)
    return captured.out


def assert_exception_clean(exc, seen=None):
    """No trace of the key anywhere a user could see or log it."""
    seen = seen if seen is not None else set()
    if exc is None or id(exc) in seen:
        return
    seen.add(id(exc))
    assert_no_key(str(exc))
    assert_no_key(repr(exc))
    assert_no_key(repr(exc.args))
    assert_no_key("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    for name in ("request", "response"):
        carried = getattr(exc, name, None)
        if carried is not None:
            assert_no_key(str(getattr(carried, "url", "")))
            request = getattr(carried, "request", None)
            if request is not None:
                assert_no_key(str(getattr(request, "url", "")))
    for arg in exc.args:
        if isinstance(arg, BaseException):
            assert_exception_clean(arg, seen)
    assert_exception_clean(exc.__cause__, seen)
    assert_exception_clean(exc.__context__, seen)


def call_public(method, *args, **kwargs):
    """Call a public method; check any exception that escapes, then swallow it."""
    try:
        return method(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the point is to inspect it
        assert_exception_clean(exc)
        return None


def keyed_helper():
    return CenDatHelper(key=FAKE_KEY)


def acs5_2023_helper(geos, variables="B01001_001E", key=FAKE_KEY):
    cdh = CenDatHelper(key=key)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos(geos)
    cdh.set_variables(variables)
    return cdh


def is_data_call(prepared):
    return prepared.url.split("?")[0] == ACS5_URL


def catalog_with(*access_urls):
    return {
        "dataset": [
            {
                "title": f"Product {i}",
                "description": "ACS 5-year",
                "c_vintage": 2023,
                "c_dataset": ["acs", "acs5"],
                "c_isAggregate": True,
                "distribution": [{"accessURL": url}],
            }
            for i, url in enumerate(access_urls)
        ]
    }


def json_response(prepared, payload, status=200):
    import json

    return make_response(prepared, status, json.dumps(payload))


# --- F03: HTTP errors ----------------------------------------------------------


def test_http_400_on_metadata_call_keeps_key_out_of_output(monkeypatch, capsys):
    def answer(prepared):
        if prepared.url.startswith(CATALOG_URL):
            return make_response(prepared, 400, "error: bad request")
        return None

    Transport(monkeypatch, answer)
    cdh = keyed_helper()
    assert call_public(cdh.list_products) == []
    out = assert_output_clean(capsys)
    assert "400" in out  # the failure is still reported


def test_http_400_on_data_call_keeps_key_out_of_output(monkeypatch, capsys):
    def answer(prepared):
        if is_data_call(prepared):
            return make_response(prepared, 400, "error: unknown variable 'NOPE'")
        return None

    Transport(monkeypatch, answer)
    cdh = acs5_2023_helper("050")
    call_public(cdh.get_data, within=DE)
    assert_output_clean(capsys)


def test_http_400_from_plain_fetch_keeps_key_out_of_output(monkeypatch, capsys):
    """The metadata fetcher also used to print the params with the key."""

    def answer(prepared):
        return make_response(prepared, 400, "error: bad")

    Transport(monkeypatch, answer)
    cdh = keyed_helper()
    assert cdh._get_json_from_url(ACS5_URL, {"get": "NAME", "for": "state:*"}) is None
    out = assert_output_clean(capsys)
    assert "'key'" not in out


# --- F03: connection failures and timeouts -------------------------------------


def test_connection_failure_on_metadata_call(monkeypatch, capsys):
    transport = Transport(monkeypatch, connection_error)
    cdh = keyed_helper()
    assert call_public(cdh.list_products) == []
    out = assert_output_clean(capsys)
    assert "Connection failed" in out
    # The request was retried, and every attempt was sent with the key.
    assert len(transport.sent) == 4
    assert all(FAKE_KEY in url for url in transport.urls())


def test_timeout_on_metadata_call(monkeypatch, capsys):
    def answer(prepared):
        if "geography.json" in prepared.url:
            return read_timeout(prepared)
        return None

    Transport(monkeypatch, answer)
    cdh = acs5_2023_helper("050")
    capsys.readouterr()
    call_public(cdh.list_geos)
    out = assert_output_clean(capsys)
    assert "Connection failed" in out


def test_connection_failure_and_timeout_on_data_calls(monkeypatch, capsys):
    attempts = []

    def answer(prepared):
        if is_data_call(prepared):
            attempts.append(prepared.url)
            return connection_error(prepared) if len(attempts) % 2 else read_timeout(prepared)
        return None

    Transport(monkeypatch, answer)
    cdh = acs5_2023_helper("050")
    call_public(cdh.get_data, within=DE)
    assert attempts
    assert_output_clean(capsys)


def test_non_requests_os_error_escaping_a_public_method_is_clean(monkeypatch, capsys):
    """An ``OSError`` that ``requests`` did not wrap escapes ``list_products``;
    nothing it carries may name the key."""

    def answer(prepared):
        return OSError(f"[Errno 101] Network is unreachable: {prepared.url}")

    Transport(monkeypatch, answer)
    cdh = keyed_helper()
    with pytest.raises(OSError) as info:
        cdh.list_products()
    assert_exception_clean(info.value)
    assert_output_clean(capsys)


def test_retry_helper_raises_a_clean_exception(monkeypatch, capsys):
    """The one sending path attaches the key itself, and what it raises
    after the last retry is clean."""
    transport = Transport(monkeypatch, connection_error)
    cdh = keyed_helper()
    with pytest.raises(requests.exceptions.ConnectionError) as info:
        cdh._request_with_retry(ACS5_URL, {"get": "NAME", "for": "us:1"})
    assert all(FAKE_KEY in url for url in transport.urls())
    assert_exception_clean(info.value)
    assert_output_clean(capsys)


# --- F03: a 200 reply that is not JSON ----------------------------------------


def test_non_json_200_keeps_key_out_of_output(monkeypatch, capsys):
    def answer(prepared):
        if "geography.json" in prepared.url:
            return make_response(prepared, 200, f"<html>Server error at {prepared.url}</html>")
        return None

    Transport(monkeypatch, answer)
    cdh = acs5_2023_helper("050")
    capsys.readouterr()
    assert call_public(cdh.list_geos) == []
    out = assert_output_clean(capsys)
    assert "Failed to decode JSON" in out


# --- F03: worker tasks, master tasks and geometry lookups ------------------------


def test_worker_task_failure_in_get_data(monkeypatch, capsys):
    def answer(prepared):
        if is_data_call(prepared):
            return OSError(f"socket failure while fetching {prepared.url}")
        return None

    Transport(monkeypatch, answer)
    cdh = acs5_2023_helper("050")
    capsys.readouterr()
    call_public(cdh.get_data, within=DE, auto_retry=False)
    assert_output_clean(capsys)


def test_master_task_failure_in_get_data(monkeypatch, capsys):
    transport = Transport(monkeypatch)
    cdh = acs5_2023_helper("050")
    keyed_url = f"{ACS5_URL}?get=NAME&key={FAKE_KEY}"

    def broken_fetching(self, *args, **kwargs):
        raise RuntimeError(f"unexpected failure for {keyed_url}")

    monkeypatch.setattr(CenDatHelper, "_data_fetching", broken_fetching)
    capsys.readouterr()
    call_public(cdh.get_data, within=DE)
    out = assert_output_clean(capsys)
    assert "master fetching task failed" in out
    assert transport.sent


@pytest.mark.parametrize("failing", ["services", "layers", "query"])
def test_geometry_lookup_failures_with_key_loaded(monkeypatch, capsys, failing):
    def answer(prepared):
        url = prepared.url
        if not url.startswith("https://tigerweb.geo.census.gov/"):
            return None
        if failing == "services" and url.split("?")[0] == SERVICES_URL:
            return connection_error(prepared)
        if failing == "layers" and url.split("?")[0].endswith("/MapServer"):
            return make_response(prepared, 500, "TIGERweb error")
        if failing == "query" and url.split("?")[0].endswith("/query"):
            return OSError(f"failure fetching {url}")
        return None

    transport = Transport(monkeypatch, answer)
    cdh = acs5_2023_helper("050")
    capsys.readouterr()
    call_public(cdh.get_data, within=DE, include_geometry=True, auto_retry=False)
    assert_output_clean(capsys)
    tiger = [u for u in transport.urls() if "tigerweb" in u]
    assert tiger
    assert not [u for u in tiger if "key=" in u]


# --- F11: the caller's params dict is never mutated -------------------------------


@pytest.mark.parametrize(
    "fetch", ["_get_json_from_url", "_get_json_from_url_with_status", "_request_with_retry"]
)
def test_callers_params_are_not_mutated(monkeypatch, fetch):
    transport = Transport(monkeypatch, lambda prepared: json_response(prepared, [["X"]]))
    cdh = keyed_helper()
    params = {"get": "NAME", "for": "state:*"}
    getattr(cdh, fetch)(ACS5_URL, params)
    assert params == {"get": "NAME", "for": "state:*"}
    assert FAKE_KEY in transport.urls()[0]  # the key was still sent


def test_get_data_task_params_are_not_mutated(monkeypatch):
    seen = []

    def answer(prepared):
        return None

    Transport(monkeypatch, answer)
    cdh = acs5_2023_helper("050")
    original = HELPER_MODULE.CenDatHelper._get_json_from_url_with_status

    def spy(self, url, params=None, timeout=30):
        before = dict(params)
        result = original(self, url, params, timeout)
        seen.append((before, dict(params)))
        return result

    monkeypatch.setattr(CenDatHelper, "_get_json_from_url_with_status", spy)
    cdh.get_data(within=DE)
    assert seen
    assert all(before == after and "key" not in after for before, after in seen)


# --- F04: where the key is sent --------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://api.census.gov.example.invalid/data/2023/acs/acs5",
        "https://example.invalid/api.census.gov/data/2023/acs/acs5",
        "http://api.census.gov/data/2023/acs/acs5",
        "https://api.census.gov:8443/data/2023/acs/acs5",
        "https://user@example.invalid/data/2023/acs/acs5",
        "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb",
    ],
)
def test_key_is_sent_only_to_https_api_census_gov(monkeypatch, url):
    transport = Transport(monkeypatch, lambda prepared: json_response(prepared, [["X"]]))
    cdh = keyed_helper()
    cdh._get_json_from_url(url, {"get": "NAME"})
    cdh._get_json_from_url(ACS5_URL, {"get": "NAME"})
    assert transport.keyed_hosts() == {("https", "api.census.gov")}
    assert FAKE_KEY not in transport.urls()[0]


@pytest.mark.parametrize(
    "rogue_url",
    [
        "https://example.invalid/api.census.gov/data/2023/acs/acs5",
        "https://api.census.gov.example.invalid/data/2023/acs/acs5",
        "https://example.invalid/data/2023/acs/acs5?x=api.census.gov/data",
        "ftp://api.census.gov/data/2023/acs/acs5",
        "https://api.census.gov/notdata/2023/acs/acs5?api.census.gov/data",
    ],
)
def test_catalog_entry_on_another_host_is_skipped(monkeypatch, capsys, rogue_url):
    def answer(prepared):
        if prepared.url.split("?")[0] == CATALOG_URL:
            return json_response(prepared, catalog_with(rogue_url))
        if urlsplit(prepared.url).netloc != "api.census.gov":
            return json_response(prepared, {"fips": [], "groups": [], "variables": {}})
        return None

    transport = Transport(monkeypatch, answer)
    cdh = keyed_helper()
    assert cdh.list_products() == []
    # Even pressing on, nothing is ever sent to the rogue host with the key.
    cdh.set_products()
    call_public(cdh.list_geos)
    call_public(cdh.list_groups)
    call_public(cdh.list_variables)
    assert transport.keyed_hosts() <= {("https", "api.census.gov")}
    assert [u for u in transport.urls() if urlsplit(u).netloc != "api.census.gov"] == []
    assert_output_clean(capsys)


def test_http_catalog_entry_is_listed_and_used_over_https(monkeypatch, capsys):
    http_url = "http://api.census.gov/data/2023/acs/acs5"

    def answer(prepared):
        if prepared.url.split("?")[0] == CATALOG_URL:
            return json_response(
                prepared, catalog_with(http_url, "https://api.census.gov/data/2022/acs/acs5")
            )
        return None

    transport = Transport(monkeypatch, answer)
    cdh = keyed_helper()
    products = cdh.list_products(patterns=r"\(2023/acs/acs5\)$")
    assert [p["title"] for p in products] == ["Product 0 (2023/acs/acs5)"]
    assert products[0]["url"] == ACS5_URL
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within=DE)
    assert len(response[0]["data"]) == 3
    assert transport.sent
    assert all(url.startswith("https://") for url in transport.urls())
    assert_output_clean(capsys)


# --- F04: redirects ----------------------------------------------------------------


def test_redirect_to_another_origin_is_not_followed(monkeypatch, capsys):
    def answer(prepared):
        if prepared.url.split("?")[0] == CATALOG_URL:
            return make_response(
                prepared, 302, "", {"Location": "https://elsewhere.invalid/landing?from=api"}
            )
        if "elsewhere.invalid" in prepared.url:
            return json_response(prepared, {"dataset": []})
        return None

    transport = Transport(monkeypatch, answer)
    cdh = keyed_helper()
    assert call_public(cdh.list_products) == []
    assert [u for u in transport.urls() if "elsewhere.invalid" in u] == []
    assert all(allow is False for _, allow in transport.sent)
    out = assert_output_clean(capsys)
    assert "❌" in out
    assert "redirect" in out.lower()
    assert "https://elsewhere.invalid/landing" in out
    assert "from=api" not in out


def test_redirect_with_key_echoed_in_location_is_reported_without_it(monkeypatch, capsys):
    def answer(prepared):
        if prepared.url.split("?")[0] == CATALOG_URL:
            return make_response(
                prepared,
                301,
                "",
                {"Location": f"https://elsewhere.invalid/x?key={FAKE_KEY}"},
            )
        return None

    transport = Transport(monkeypatch, answer)
    cdh = keyed_helper()
    assert call_public(cdh.list_products) == []
    assert len(transport.sent) == 1
    out = assert_output_clean(capsys)
    assert "https://elsewhere.invalid/x" in out


def test_recorded_missing_key_redirect_is_not_followed(monkeypatch, capsys):
    """The recorded keyless query: HTTP 302 to missing_key.html (F18)."""
    transport = Transport(monkeypatch)
    cdh = acs5_2023_helper("040", key=None)
    capsys.readouterr()
    response = cdh.get_data(within={"state": "44"})
    out = capsys.readouterr().out
    assert response[0]["data"] == []
    assert [u for u in transport.urls() if "missing_key" in u] == []
    assert "❌" in out
    assert "redirect" in out.lower()
    assert "https://api.census.gov/data/missing_key.html" in out


def test_recorded_missing_key_redirect_via_metadata_fetcher(monkeypatch, capsys):
    transport = Transport(monkeypatch)
    cdh = keyed_helper()
    params = {"get": "B01001_001E", "for": "state:44"}
    assert cdh._get_json_from_url(ACS5_URL, params) is None
    assert cdh._get_json_from_url_with_status(ACS5_URL, params) == (None, 302)
    assert [u for u in transport.urls() if "missing_key" in u] == []
    out = assert_output_clean(capsys)
    assert "missing_key.html" in out
    assert "'in' geography being a special case" not in out
