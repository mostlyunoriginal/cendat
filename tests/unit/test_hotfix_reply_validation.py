"""Regression tests for fixes from the first independent review of this release (0.9.0).

* R1: a reply that is valid JSON but not a usable Census table (an error
  object, ``null``, ``[]``, a short row, a missing requested column, a
  non-200 2xx status) was treated as data or as "no data"; an error object
  next to a good reply discarded the good rows (a regression against 0.8.1);
  discovery replies had the same weaknesses, and a sole discovery HTTP 204
  was reported as a planning failure.
* R3: the API key could reach TIGERweb through a discovered code, survive
  redaction in another letter case or fully percent-encoded, stay in nested
  failure records or in an exception's context, and escape the scrubber
  through a hostile ``repr``; a short loaded "key" blanked ordinary words.
* R6: geometry completeness ignored the features actually received; a bad
  count discarded the tabular data; an explicit ``"*"`` reached TIGERweb.
* R9: retry reports understated the requests actually sent.

All tests are offline; ``FakeAPI`` (from ``test_hotfix_failure_visibility``)
stands in for ``requests.get``.
"""

import json
import re
from urllib.parse import unquote

import pytest
import requests

from cendat import CenDatHelper

from conftest import HELPER_MODULE
from test_hotfix_failure_visibility import (
    ACS5_URL,
    FAKE_KEY,
    FakeAPI,
    acs5_helper,
    assert_failures_clean,
    data_reply,
    is_data_call,
    rows,
)
from test_hotfix_key_hygiene import assert_exception_clean

DE = {"state": "10"}
RI = {"state": "44"}
TIGER_HOST = "https://tigerweb.geo.census.gov/"
QUERY_URL = (
    "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/"
    "tigerWMS_ACS2023/MapServer/82/query"
)


def is_discovery(base, params):
    return base == ACS5_URL and params.get("get") == "NAME"


def data_failures(response):
    return [f for f in response.failures if f["stage"] == "data"]


def key_free(text):
    """No form of the key: any letter case, raw or percent-decoded."""
    lowered = unquote(unquote(text)).lower()
    return FAKE_KEY.lower() not in lowered and FAKE_KEY.lower() not in text.lower()


# --- R1: data replies that are not usable tables ---------------------------------------

SHAPES = {
    "error object": (200, {"error": "oops"}),
    "null": (200, None),
    "empty list": (200, []),
    "short row": (200, [["B01001_001E", "state", "county"], ["1"]]),
    "variable missing": (200, [["state", "county"], ["10", "001"]]),
    "HTTP 206": (206, [["B01001_001E", "state", "county"], ["1", "10", "001"]]),
    "scalar": (200, 42),
    "long row": (200, [["B01001_001E", "state", "county"], ["1", "10", "001", "x"]]),
}


@pytest.mark.parametrize("shape", list(SHAPES))
def test_unusable_data_reply_is_a_failure(monkeypatch, capsys, shape):
    def route(base, params):
        if is_data_call(base, params):
            return SHAPES[shape]
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within=DE)
    out = capsys.readouterr().out

    assert rows(response) == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["params"]["in"] == "state:10"
    assert ".failures" in out
    assert_failures_clean(response.failures)


def test_error_object_reason_carries_the_api_message(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            return 200, {"error": "unknown variable 'NOPE'"}
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE)
    [failure] = response.failures
    assert "unknown variable 'NOPE'" in failure["reason"]


def test_header_only_reply_and_204_are_empty_not_failures(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            if params.get("in") == "state:44":
                return 200, [params["get"].split(",") + ["state", "county"]]
            return 204, ""
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=[DE, RI])
    assert rows(response) == []
    assert response.failures == []
    assert response.complete is True


def test_group_call_is_not_checked_for_named_columns(monkeypatch, capsys):
    """A group(...) call names no columns, so any well-formed table is used."""

    def route(base, params):
        if is_data_call(base, params):
            return 200, [["B19013_001E", "state", "county"], ["5", "10", "001"]]
        return None

    FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=r"/acs/acs5\)$")
    cdh.set_products()
    cdh.set_geos("050")
    cdh.list_groups(patterns="^B19013$")
    cdh.set_groups("B19013")
    response = cdh.get_data(within=DE)
    assert response.failures == []
    assert len(rows(response)) == 1


def test_unhashable_header_is_recorded_without_an_exception(monkeypatch, capsys):
    def route(base, params):
        if is_data_call(base, params):
            if params.get("in") == "state:44":
                return 200, [["B01001_001E", ["state"], "county"], ["1", "44", "001"]]
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within=[DE, RI], max_workers=1)
    assert [row[-2] for row in rows(response)] == ["10"]
    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["params"]["in"] == "state:44"


def test_error_object_next_to_good_data_keeps_the_good_rows(monkeypatch, capsys):
    """The 0.8.1 behavior: Delaware's rows survive Rhode Island's bad reply."""

    def route(base, params):
        if is_data_call(base, params):
            if params.get("in") == "state:44":
                return 200, {"error": "down", "status": 403}
            return (
                200,
                [
                    params["get"].split(",") + ["state", "county"],
                    ["1", "10", "001"],
                    ["2", "10", "003"],
                    ["3", "10", "005"],
                ],
            )
        return None

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    response = cdh.get_data(within=[DE, RI])
    assert sorted(row[-1] for row in rows(response)) == ["001", "003", "005"]
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "data"
    assert failure["params"]["in"] == "state:44"
    assert "down" in failure["reason"]


def test_exception_while_aggregating_is_contained_per_request(monkeypatch, capsys):
    """An exception handling one reply is recorded against that request."""

    real = CenDatHelper._get_json_from_url_with_status

    class Exploding(list):
        def __getitem__(self, index):
            raise RuntimeError("cannot index this reply")

        def __len__(self):
            raise RuntimeError("cannot size this reply")

    def fetch(self, url, params=None, timeout=30):
        if params.get("in") == "state:44":
            return Exploding([1, 2]), 200
        return real(self, url, params, timeout)

    def route(base, params):
        return data_reply(params) if is_data_call(base, params) else None

    FakeAPI(monkeypatch, route)
    monkeypatch.setattr(CenDatHelper, "_get_json_from_url_with_status", fetch)
    response = acs5_helper("050").get_data(within=[DE, RI])
    assert [row[-2] for row in rows(response)] == ["10"]
    [failure] = response.failures
    assert failure["params"]["in"] == "state:44"


# --- R1: discovery replies ---------------------------------------------------------------


def place_reply(state):
    return 200, [["NAME", "state", "place"], [f"Somewhere, {state}", state, "21200"]]


def test_discovery_error_object_for_one_parent(monkeypatch, capsys):
    def route(base, params):
        if is_discovery(base, params):
            if params.get("in") == "state:44":
                return 200, {"error": "down"}
            return place_reply("10")
        if is_data_call(base, params):
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("155").get_data(within=[DE, RI])
    data = rows(response)
    assert len(data) == 1 and "10" in data[0]
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "discovery"
    assert failure["params"]["in"] == "state:44"
    assert "down" in failure["reason"]


def test_short_discovery_row_is_recorded_not_raised(monkeypatch, capsys):
    def route(base, params):
        if is_discovery(base, params):
            return 200, [["NAME", "state", "place"], ["Dover city, Delaware", "10"]]
        if is_data_call(base, params):
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("155").get_data(within=DE)
    assert rows(response) == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["stage"] == "discovery"


@pytest.mark.parametrize(
    "reply",
    [(200, None), (200, []), (200, 7), (206, [["NAME", "state", "place"], ["x", "10", "1"]]),
     (200, [["NAME", "state"], ["x", "10"]])],
    ids=["null", "empty list", "scalar", "HTTP 206", "level missing"],
)
def test_unusable_discovery_reply_is_a_failure(monkeypatch, capsys, reply):
    def route(base, params):
        if is_discovery(base, params):
            return reply
        if is_data_call(base, params):
            return data_reply(params)
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("155").get_data(within=DE)
    assert response.complete is False
    assert [f["stage"] for f in response.failures] == ["discovery"]


def test_sole_discovery_204_is_an_empty_complete_result(monkeypatch, capsys):
    def route(base, params):
        if is_discovery(base, params):
            return 204, ""
        return None

    api = FakeAPI(monkeypatch, route)
    response = acs5_helper("155").get_data(within=DE)
    out = capsys.readouterr().out
    assert rows(response) == []
    assert response.failures == []
    assert response.complete is True
    assert "❌" not in out
    assert not [p for b, p, _ in api.sent if is_data_call(b, p)]


# --- R6: geometry reconciliation ---------------------------------------------------------


def feature(geoid):
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-75.5, 39.0]},
        "properties": {"GEOID": geoid, "NAME": f"Place {geoid}"},
    }


def collection(features, exceeded=False):
    body = {"type": "FeatureCollection", "features": features}
    if exceeded:
        body["exceededTransferLimit"] = True
    return body


def geometry_route(count, page):
    def route(base, params):
        if base == QUERY_URL:
            if params.get("returnCountOnly") == "true":
                return 200, {"count": count}
            return 200, page(params)
        return None

    return route


GEOMETRY_CASES = {
    "count 3, empty page": (3, lambda p: collection([]), 0, True),
    "count 3, one GEOID three times": (
        3, lambda p: collection([feature("10001")] * 3), 1, True,
    ),
    "count 1001, one feature per page": (
        1001, lambda p: collection([feature("10001")]), 1, True,
    ),
    "count -1": (-1, lambda p: collection([]), 0, True),
    "count '3'": ("3", lambda p: collection([]), 0, True),
    "count true": (True, lambda p: collection([]), 0, True),
    "last page flagged exceededTransferLimit": (
        3,
        lambda p: collection([feature(g) for g in ("10001", "10003", "10005")], True),
        3,
        True,
    ),
    "all present": (
        3, lambda p: collection([feature(g) for g in ("10001", "10003", "10005")]), 3, False,
    ),
}


@pytest.mark.parametrize("case", list(GEOMETRY_CASES))
def test_geometry_is_reconciled_with_its_count(monkeypatch, capsys, case):
    count, page, n_features, should_fail = GEOMETRY_CASES[case]
    FakeAPI(monkeypatch, geometry_route(count, page))
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)

    # The tabular data is always returned.
    assert sorted(row[-1] for row in rows(response)) == ["001", "003", "005"]
    geometry = response._data[0].get("geometry")
    assert geometry is not None
    assert len(geometry) == n_features
    if n_features:
        assert geometry["GEOID"].is_unique
    # Per-request records carry a URL; the coverage summary (no URL) is
    # recorded alongside them whenever a data row has no geometry (0.9.0).
    failures = [f for f in response.failures if f["stage"] == "geometry" and f["url"]]
    summaries = [f for f in response.failures if f["stage"] == "geometry" and not f["url"]]
    if should_fail:
        assert len(failures) == 1, response.failures
        assert len(summaries) == (1 if n_features < 3 else 0), response.failures
        assert response.complete is False
    else:
        assert response.failures == []
        assert response.complete is True
    assert_failures_clean(response.failures)


def test_shortfall_reason_says_expected_and_received(monkeypatch, capsys):
    FakeAPI(monkeypatch, geometry_route(3, lambda p: collection([feature("10001")])))
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)
    [failure] = [f for f in response.failures if f["url"]]  # the per-request record
    assert "3" in failure["reason"] and "1" in failure["reason"]
    assert "expected" in failure["reason"]


def test_explicit_wildcard_is_not_sent_to_tigerweb(monkeypatch, capsys):
    api = FakeAPI(monkeypatch)
    response = acs5_helper("050").get_data(
        within={"state": "10", "county": "*"}, include_geometry=True
    )
    wheres = [p.get("where") for b, p, _ in api.sent if b.startswith(TIGER_HOST) and "where" in p]
    assert wheres
    assert not [w for w in wheres if "'*'" in w]
    assert response.complete is True
    assert len(response._data[0]["geometry"]) == 3


def test_geometry_master_exception_keeps_the_data(monkeypatch, capsys):
    FakeAPI(monkeypatch)

    def broken(self, *args, **kwargs):
        raise RuntimeError("geometry went wrong")

    monkeypatch.setattr(CenDatHelper, "_geometry_fetching", broken)
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)
    assert sorted(row[-1] for row in rows(response)) == ["001", "003", "005"]
    [failure] = response.failures
    assert failure["stage"] == "geometry"
    assert "geometry went wrong" in failure["reason"]


# --- R3: key hardening ----------------------------------------------------------------------


def test_discovered_key_is_never_sent_to_tigerweb(monkeypatch, capsys):
    """Tracts with geometry discover counties; a hostile reply names the key."""

    def route(base, params):
        if is_discovery(base, params):
            return 200, [
                ["NAME", "state", "county"],
                ["Kent County, Delaware", "10", "001"],
                ["Hostile", "10", FAKE_KEY],
            ]
        if is_data_call(base, params):
            return data_reply(params)
        if base.startswith(TIGER_HOST) and base.endswith("/query"):
            return 200, {"count": 0}
        return None

    api = FakeAPI(monkeypatch, route)
    response = acs5_helper("140").get_data(within=DE, include_geometry=True)
    out = capsys.readouterr().out

    tiger = [url for b, _, url in api.sent if b.startswith(TIGER_HOST)]
    assert tiger
    assert all(key_free(url) for url in tiger)
    # Nor is it used in a later Census request.
    assert not [
        p for b, p, _ in api.sent if is_data_call(b, p) and FAKE_KEY in p.get("in", "")
    ]
    assert response.complete is False
    # TIGERweb counts no tracts here, so the tract row has no geometry: since
    # the second fix round that is also recorded (geometry completeness follows coverage).
    assert [(f["stage"], f["kind"]) for f in response.failures] == [
        ("discovery", "invalid_code"), ("geometry", "incomplete_geometry"),
    ]
    assert key_free(out)
    assert key_free(json.dumps(response.failures))


def percent_encoded(text, upper=True):
    template = "%{:02X}" if upper else "%{:02x}"
    return "".join(template.format(b) for b in text.encode("utf-8"))


def test_echoed_key_in_other_forms_is_redacted(monkeypatch, capsys):
    body = (
        f"bad request: {FAKE_KEY.upper()} / {FAKE_KEY.lower()} / "
        f"{percent_encoded(FAKE_KEY)} / {percent_encoded(FAKE_KEY, upper=False)}"
    )

    def route(base, params):
        if is_data_call(base, params):
            return 400, body
        return None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE)
    out = capsys.readouterr().out
    [failure] = response.failures
    assert "bad request" in failure["reason"]
    assert key_free(out)
    assert key_free(json.dumps(response.failures))


def test_key_nested_in_within_is_not_stored(monkeypatch, capsys):
    FakeAPI(monkeypatch)
    response = acs5_helper("050").get_data(within={"stats": FAKE_KEY})
    out = capsys.readouterr().out
    assert response.failures
    assert key_free(json.dumps(response.failures))
    assert key_free(out)


def test_failure_record_fields_are_redacted_recursively():
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh._record_failure(
        "data",
        f"https://api.census.gov/data/{FAKE_KEY}",
        {"within": {"a": [FAKE_KEY, {"b": FAKE_KEY.upper()}]}, "get": FAKE_KEY},
        400,
        "http_error",
        f"echo {FAKE_KEY}",
    )
    cdh.params = [{"product": f"Title {FAKE_KEY}", "vintage": [2023], "sumlev": "050"}]
    cdh._record_failure("data", None, None, None, "x", "y", 0)
    assert key_free(json.dumps(cdh.failures))


def key_context_exception():
    """A clean-looking ConnectionError raised `from None` over a keyed one."""
    try:
        raise ValueError(f"inner failure for https://api.census.gov/x?key={FAKE_KEY}")
    except ValueError:
        try:
            raise requests.exceptions.ConnectionError("connection refused") from None
        except requests.exceptions.ConnectionError as exc:
            return exc


def test_scrubbed_exception_has_no_keyed_context(monkeypatch, capsys):
    exc = key_context_exception()
    assert exc.__suppress_context__ and FAKE_KEY in str(exc.__context__)
    FakeAPI(monkeypatch, lambda base, params: exc)
    cdh = CenDatHelper(key=FAKE_KEY)
    with pytest.raises(requests.exceptions.RequestException) as info:
        cdh._request_with_retry(ACS5_URL, {"get": "NAME"})
    assert_exception_clean(info.value)
    assert key_free(capsys.readouterr().out)


class HostileError(Exception):
    def __repr__(self):
        raise RuntimeError(f"repr failed for key={FAKE_KEY}")

    def __str__(self):
        raise RuntimeError(f"str failed for {FAKE_KEY}")


def test_exception_whose_repr_raises_is_replaced(monkeypatch, capsys):
    FakeAPI(monkeypatch, lambda base, params: HostileError())
    cdh = CenDatHelper(key=FAKE_KEY)
    with pytest.raises(requests.exceptions.RequestException) as info:
        cdh._request_with_retry(ACS5_URL, {"get": "NAME"})
    assert type(info.value) is requests.exceptions.RequestException
    assert_exception_clean(info.value)


def test_exception_whose_repr_raises_does_not_escape_get_data(monkeypatch, capsys):
    def route(base, params):
        return HostileError() if is_data_call(base, params) else None

    FakeAPI(monkeypatch, route)
    response = acs5_helper("050").get_data(within=DE)
    out = capsys.readouterr().out
    assert response.complete is False
    assert key_free(out)
    assert key_free(json.dumps(response.failures))


def test_short_loaded_key_does_not_blank_ordinary_output(monkeypatch, capsys):
    monkeypatch.setattr(HELPER_MODULE, "_loaded_keys", set(HELPER_MODULE._loaded_keys))
    FakeAPI(monkeypatch)
    cdh = acs5_helper("050", key="state")
    capsys.readouterr()
    cdh.set_geos("050")
    out = capsys.readouterr().out
    assert "state" in out
    assert HELPER_MODULE._redact("county within state, /x?for=state&key=state") == (
        "county within state, /x?for=state&key=[REDACTED]"
    )


# --- R9: honest retry reporting --------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"auto_retry": False}, {"max_retries": 0}],
    ids=["defaults", "auto_retry off", "max_retries 0"],
)
def test_retry_reports_match_requests_sent(monkeypatch, capsys, kwargs):
    def route(base, params):
        if is_data_call(base, params):
            return requests.exceptions.ConnectionError("Connection refused")
        return None

    api = FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=DE, **kwargs)
    out = capsys.readouterr().out

    sent = api.count(ACS5_URL, get="B01001_001E")
    [failure] = response.failures
    assert f"sent {sent} times" in failure["reason"]
    assert f"sent {sent} times" in out
    # Each "Connection failed after N attempts" line covers one pass.
    per_pass = [int(n) for n in re.findall(r"Connection failed after (\d+) attempts", out)]
    assert sum(per_pass) == sent
    if kwargs.get("auto_retry") is False:
        assert "not retried" not in failure["reason"]
        assert "not retried" not in out
