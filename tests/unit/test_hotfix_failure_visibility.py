"""Regression tests for failure visibility, fixed in 0.9.0.

* F05: a non-retryable HTTP error (such as a 400 for an unknown variable) was
  treated as "no data"; retryable failures affecting 10% or less of a batch
  were never retried; requests still failing after the last retry were
  dropped. The response carried no record of any of it.
* F18: a missing or invalid API key (HTTP 302 to ``missing_key.html`` or
  ``invalid_key.html``) was not reported as a key problem.
* F21: a 200 reply could hide a failure: a non-JSON body, a TIGERweb error
  object, or a failed parent-geography discovery call (whose dependent data
  calls were then never planned).

Every request must now end as data, an API-confirmed empty result (HTTP 204),
or an entry in ``CenDatResponse.failures``.

All tests are offline: ``FakeAPI`` stands in for ``requests.get`` inside
``cendat.CenDatHelper``; it serves the recordings under
``tests/unit/fixtures/`` unless a test's ``route`` answers a request itself.
"""

import json
import threading

import pytest
import requests

from cendat import CenDatHelper, CenDatResponse

import replay
from conftest import HELPER_MODULE

FAKE_KEY = "FAKEKEY0123456789abcdef0123456789abcdef"
ACS5 = r"/acs/acs5\)$"
ACS5_URL = "https://api.census.gov/data/2023/acs/acs5"
TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"
SERVICES_URL = TIGER
LAYERS_URL = f"{TIGER}/tigerWMS_ACS2023/MapServer"
QUERY_URL = f"{TIGER}/tigerWMS_ACS2023/MapServer/82/query"
MISSING_KEY_URL = "https://api.census.gov/data/missing_key.html"
INVALID_KEY_URL = "https://api.census.gov/data/invalid_key.html"
TIGER_ERROR = {"error": {"code": 400, "message": "Unable to complete operation.", "details": []}}


# --- The fake transport ------------------------------------------------------


def make_response(prepared, status, body="", headers=None):
    response = requests.Response()
    response.status_code = status
    response.url = prepared.url
    response.request = prepared
    response.encoding = "utf-8"
    response.headers.update(headers or {})
    if not isinstance(body, (str, bytes)):
        body = json.dumps(body)
    response._content = body.encode("utf-8") if isinstance(body, str) else body
    return response


class FakeAPI:
    """Replacement for ``requests.get``. ``route(base, params)`` returns None
    (serve the recording), an exception to raise, or ``(status, body)`` /
    ``(status, body, headers)``. ``params`` never contains ``key``."""

    def __init__(self, monkeypatch, route=None):
        self.recordings = replay.Recordings()
        self.route = route or (lambda base, params: None)
        self.sent = []  # (base, params, full_url as sent)
        self._lock = threading.Lock()
        monkeypatch.setattr(HELPER_MODULE.requests, "get", self.get)

    def get(self, url, params=None, timeout=None, allow_redirects=True, **kwargs):
        prepared = requests.Request("GET", url, params=params).prepare()
        base, norm = replay.normalize(url, params)
        with self._lock:
            self.sent.append((base, norm, prepared.url))
        outcome = self.route(base, norm)
        if outcome is None:
            response = self.recordings.get(url, params=params, allow_redirects=allow_redirects)
            response.url = prepared.url
            return response
        if isinstance(outcome, BaseException):
            raise outcome
        return make_response(prepared, *outcome)

    def count(self, base, **match):
        return sum(
            1
            for b, p, _ in self.sent
            if b == base and all(p.get(k) == v for k, v in match.items())
        )


def data_reply(params, value="100"):
    """A plausible data-API reply for a `for` / `in` query."""
    header = params["get"].split(",")
    row = [value] * len(header)
    geo = {}
    for part in params.get("in", "").split(" "):
        if part:
            k, v = part.split(":", 1)
            geo[k] = v
    level, code = params["for"].split(":", 1)
    geo[level] = "001" if code == "*" else code
    return 200, [header + list(geo), row + list(geo.values())]


def is_data_call(base, params):
    return base == ACS5_URL and params.get("get") != "NAME"


def acs5_helper(geos, variables="B01001_001E", key=FAKE_KEY):
    cdh = CenDatHelper(key=key)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos(geos)
    cdh.set_variables(variables)
    return cdh


def assert_no_key(*texts):
    for text in texts:
        assert FAKE_KEY not in text, f"API key found in: {text!r}"


def assert_failures_clean(failures):
    assert_no_key(json.dumps(failures, default=str))
    for failure in failures:
        assert "key" not in (failure.get("params") or {})


def rows(response):
    return [row for item in response._data for row in item.get("data", [])]


# --- F05: non-retryable HTTP errors -------------------------------------------


def test_400_on_one_data_call_among_good_ones(monkeypatch, capsys):
    message = "error: unknown variable 'NOPE'"

    def route(base, params):
        if is_data_call(base, params):
            if params.get("in") == "state:44":
                return 400, message
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=[{"state": "10"}, {"state": "44"}, {"state": "24"}])
    out = capsys.readouterr().out

    states = sorted(row[-2] for row in rows(response))
    assert states == ["10", "24"]
    assert response.complete is False
    assert len(response.failures) == 1
    failure = response.failures[0]
    assert failure["stage"] == "data"
    assert failure["url"] == ACS5_URL
    assert failure["params"]["for"] == "county:*"
    assert failure["params"]["in"] == "state:44"
    assert failure["status"] == 400
    assert message in failure["reason"]
    assert failure["sumlev"] == "050"
    assert "2023/acs/acs5" in failure["product"]
    assert message in out
    assert "state:44" in out
    assert ".failures" in out
    assert "incomplete" in out
    assert cdh.failures == response.failures
    assert_failures_clean(response.failures)
    assert_no_key(out)


# --- F05: retries --------------------------------------------------------------


def test_one_retryable_failure_in_twenty_is_retried(monkeypatch, capsys, recorded_sleeps):
    attempts = {}

    def route(base, params):
        if is_data_call(base, params):
            n = attempts[params["in"]] = attempts.get(params["in"], 0) + 1
            if params["in"] == "state:13" and n == 1:
                return 503, "Service Unavailable"
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    states = [f"{i:02d}" for i in range(1, 21)]
    response = cdh.get_data(within=[{"state": s} for s in states])
    out = capsys.readouterr().out

    assert sorted(row[-2] for row in rows(response)) == states
    assert response.complete is True
    assert response.failures == []
    assert attempts["state:13"] == 2
    assert recorded_sleeps == [2]
    assert "Not retrying" not in out


def test_503_every_time_is_retried_then_recorded(monkeypatch, capsys, recorded_sleeps):
    def route(base, params):
        if is_data_call(base, params):
            return 503, "Service Unavailable"
        return None

    api = FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within={"state": "10"}, max_retries=2)
    out = capsys.readouterr().out

    assert api.count(ACS5_URL, get="B01001_001E") == 3  # 1 + max_retries
    assert recorded_sleeps == [2, 4]
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["status"] == 503
    assert "retries exhausted" in failure["reason"]
    assert "retries exhausted" in out
    assert_failures_clean(response.failures)
    assert_no_key(out)


def test_503_with_auto_retry_off_is_recorded_after_first_pass(monkeypatch, capsys, recorded_sleeps):
    def route(base, params):
        if is_data_call(base, params):
            return 503, "Service Unavailable"
        return None

    api = FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within={"state": "10"}, auto_retry=False)

    assert api.count(ACS5_URL, get="B01001_001E") == 1
    assert recorded_sleeps == []
    [failure] = response.failures
    assert failure["status"] == 503
    assert "auto_retry" in failure["reason"]


def test_connection_failure_every_time_is_recorded_without_status(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return requests.exceptions.ConnectionError("Connection refused")
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within={"state": "10"}, max_retries=1)
    out = capsys.readouterr().out

    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["status"] is None
    assert "connection" in failure["reason"].lower()
    assert response.complete is False
    assert_failures_clean(response.failures)
    assert_no_key(out)


# --- HTTP 204: valid query, no data -----------------------------------------------


def test_http_204_is_an_empty_result_not_a_failure(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            if params.get("in") == "state:44":
                return 204, ""
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=[{"state": "10"}, {"state": "44"}])
    out = capsys.readouterr().out

    assert [row[-2] for row in rows(response)] == ["10"]
    assert response.failures == []
    assert response.complete is True
    assert "❌" not in out


# --- F18: missing and invalid keys --------------------------------------------------


def test_recorded_missing_key_redirect_on_data_path(monkeypatch, capsys):
    api = FakeAPI(monkeypatch)
    cdh = acs5_helper("040", key=None)
    capsys.readouterr()
    response = cdh.get_data(within={"state": "44"})
    out = capsys.readouterr().out

    assert api.count(ACS5_URL, get="B01001_001E") == 1  # not retried
    assert not [u for _, _, u in api.sent if "missing_key" in u]
    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["status"] == 302
    assert failure["kind"] == "missing_key"
    assert "missing API key" in failure["reason"]
    assert "missing API key" in out
    assert out.count("load_key") == 1  # the advice is given once
    assert response.complete is False


def test_synthetic_invalid_key_redirect_on_data_path(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return 302, "", {"Location": INVALID_KEY_URL, "x-datawebapi-keyerror": "1"}
        return None

    api = FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=[{"state": "10"}, {"state": "44"}])
    out = capsys.readouterr().out

    assert api.count(ACS5_URL, get="B01001_001E") == 2  # one each, not retried
    assert len(response.failures) == 2
    assert {f["kind"] for f in response.failures} == {"invalid_key"}
    assert all("invalid API key" in f["reason"] for f in response.failures)
    assert out.count("invalid API key") == 1  # one report line for both calls
    assert out.count("load_key") == 1
    assert_failures_clean(response.failures)
    assert_no_key(out)


def test_key_error_header_alone_is_recognised(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return 302, "", {"Location": "/data/somewhere_else.html", "x-datawebapi-keyerror": "1"}
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within={"state": "10"})
    [failure] = response.failures
    assert failure["kind"] == "invalid_key"  # a key was loaded


@pytest.mark.parametrize("target, words", [(MISSING_KEY_URL, "missing API key"), (INVALID_KEY_URL, "invalid API key")])
def test_key_error_on_metadata_path_is_reported(monkeypatch, capsys, target, words):
    def route(base, params):
        if base == "https://api.census.gov/data.json":
            return 302, "", {"Location": target, "x-datawebapi-keyerror": "1"}
        return None

    api = FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    capsys.readouterr()
    assert cdh.list_products() == []
    out = capsys.readouterr().out
    assert len(api.sent) == 1
    assert words in out
    assert "load_key" in out
    assert_no_key(out)


def test_key_error_on_discovery_is_recorded(monkeypatch, capsys):
    """Discovery calls are data queries: without a key they are refused too."""

    def route(base, params):
        if base == ACS5_URL and params.get("get") == "NAME":
            return 302, "", {"Location": MISSING_KEY_URL, "x-datawebapi-keyerror": "1"}
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("155", key=None)  # county (or part): requires state, place
    capsys.readouterr()
    response = cdh.get_data(within={"state": "10"})
    out = capsys.readouterr().out
    [failure] = response.failures
    assert failure["stage"] == "discovery"
    assert failure["kind"] == "missing_key"
    assert "missing API key" in out
    assert out.count("load_key") == 1


# --- F21: 200 replies that hide failures -------------------------------------------------


def test_non_json_200_on_data_call_is_recorded(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return 200, "<html>Something went wrong</html>"
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within={"state": "10"})
    out = capsys.readouterr().out
    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["status"] == 200
    assert failure["kind"] == "malformed_reply"
    assert "not valid JSON" in failure["reason"]
    assert "not valid JSON" in out


def test_parent_discovery_failure_for_one_state(monkeypatch, capsys):
    """County (or part), summary level 155, requires state and place, with no
    wildcard: places are discovered state by state. Discovery fails for Rhode
    Island; Delaware's data still comes back."""

    def route(base, params):
        if base != ACS5_URL:
            return None
        if params.get("get") == "NAME":
            if params.get("in") == "state:44":
                return 503, "Service Unavailable"
            return 200, [["NAME", "state", "place"], ["Dover city, Delaware", "10", "21200"]]
        return data_reply(params)

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("155")
    capsys.readouterr()
    response = cdh.get_data(within=[{"state": "10"}, {"state": "44"}])
    out = capsys.readouterr().out

    data = rows(response)
    assert len(data) == 1 and "10" in data[0]
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "discovery"
    assert failure["params"]["for"] == "place:*"
    assert failure["params"]["in"] == "state:44"
    assert failure["status"] == 503
    assert "not planned" in failure["reason"]
    assert failure["sumlev"] == "155"
    assert "state:44" in out
    assert_failures_clean(response.failures)


@pytest.mark.parametrize("where", ["preflight", "page", "services", "layers"])
def test_tigerweb_error_objects_are_recorded(monkeypatch, capsys, where):
    def route(base, params):
        if where == "services" and base == SERVICES_URL:
            return 200, TIGER_ERROR
        if where == "layers" and base == LAYERS_URL:
            return 200, TIGER_ERROR
        if base == QUERY_URL:
            counting = params.get("returnCountOnly") == "true"
            if (where == "preflight" and counting) or (where == "page" and not counting):
                return 200, TIGER_ERROR
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within={"state": "10"}, include_geometry=True)
    out = capsys.readouterr().out

    df = response.to_pandas(concat=True)
    assert sorted(df["county"]) == ["001", "003", "005"]
    assert response.complete is False
    # Per-request records carry a URL; since 0.9.0 a geometry request that
    # failed also leaves its data rows without geometry, which one coverage
    # summary (no URL) counts.
    geometry = [f for f in response.failures if f["stage"] == "geometry" and f["url"]]
    assert len(geometry) == 1
    assert "Unable to complete operation" in geometry[0]["reason"]
    assert geometry[0]["kind"] == "error_object"
    summaries = [f for f in response.failures if f["stage"] == "geometry" and not f["url"]]
    if where in ("preflight", "page"):
        [summary] = summaries
        assert summary["reason"].startswith("3 of 3 data rows have no geometry")
    else:
        assert summaries == []  # no geometry was planned
    assert ".failures" in out
    assert_failures_clean(response.failures)


# --- Bounded reports ------------------------------------------------------------------------


def test_thousands_of_identical_failures_print_a_bounded_report(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return 400, "error: unknown variable 'NOPE'"
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    capsys.readouterr()
    within = [{"state": "10", "county": f"{i:03d}"} for i in range(1, 2001)]
    response = cdh.get_data(within=within)
    out = capsys.readouterr().out

    assert len(response.failures) == 2000
    assert len(out.splitlines()) <= 12
    assert out.count("unknown variable 'NOPE'") == 1
    assert "2000" in out


# --- Unchanged when everything works ---------------------------------------------------------


def test_successful_run_prints_what_it_printed_before(replay_http, capsys):
    cdh = acs5_helper("050", key=None)
    capsys.readouterr()
    response = cdh.get_data(within={"state": "10"})
    out = capsys.readouterr().out
    assert out == (
        "✅ Parameters created for 1 geo-variable/group combinations.\n"
        "✅ Data fetching complete. Stacking results.\n"
    )
    assert response.failures == []
    assert response.complete is True
    assert cdh.failures == []


def test_in_place_run_exposes_failures_on_the_helper(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return 400, "error: unknown variable 'NOPE'"
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    assert cdh.get_data(within={"state": "10"}, in_place=True) is None
    [failure] = cdh.failures
    assert failure["status"] == 400


def test_failures_reset_between_runs(monkeypatch, capsys):
    calls = []

    def route(base, params):
        if is_data_call(base, params):
            calls.append(1)
            return (400, "error: bad") if len(calls) == 1 else data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    first = cdh.get_data(within={"state": "10"})
    cdh.set_variables("B01001_001E")
    second = cdh.get_data(within={"state": "10"})
    assert len(first.failures) == 1
    assert second.failures == [] and second.complete is True
    assert cdh.failures == []


def test_response_built_directly_is_complete():
    response = CenDatResponse([{"schema": ["X"], "data": [["1"]]}])
    assert response.failures == []
    assert response.complete is True
    assert CenDatResponse([]).complete is True


def test_failure_record_shape(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return 400, "error: unknown variable 'NOPE'"
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within={"state": "10"})
    [failure] = response.failures
    assert set(failure) == {
        "stage", "kind", "url", "params", "status", "reason", "product", "vintage", "sumlev",
    }
    json.dumps(failure)  # plain, serialisable values


# --- No load_key message about rate limits ---------------------------------------------------


def test_no_key_message_says_data_queries_need_a_key(capsys):
    CenDatHelper().load_key(None)
    out = capsys.readouterr().out
    assert "need" in out and "key" in out
    assert "key_signup" in out
    assert "rate limit" not in out
