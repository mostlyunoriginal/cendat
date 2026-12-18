"""Tests of the offline harness, plus end-to-end replays that pin today's behaviour.

* The harness itself: the sleep recorder, the network guard and the replay
  layer's handling of a request with no recording.
* End-to-end runs of ``get_data`` against real recorded responses (see
  ``tests/unit/replay.py``); the values asserted are the API's own.
* F18: what the code does when the API refuses a request for want of a key
  (HTTP 302 to ``missing_key.html``). Since WP2.2 the redirect is not followed;
  since WP2.3 it is reported as a missing key and recorded as a failure.
"""

import socket

import pytest
import requests

from cendat import CenDatHelper

import replay
from conftest import HELPER_MODULE, NetworkAccessError

ACS5 = r"/acs/acs5\)$"


def acs5_2023_helper(geos, variables):
    cdh = CenDatHelper()
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos(geos)
    cdh.set_variables(variables)
    return cdh


# --- The harness -----------------------------------------------------------


def test_network_guard_blocks_sockets(no_network):
    with pytest.raises(NetworkAccessError, match="must not use the network"):
        socket.create_connection(("api.census.gov", 443), timeout=1)
    assert no_network  # the attempt was recorded ...
    no_network.clear()  # ... and cleared so this test itself passes.


def test_backoff_sleeps_are_recorded_not_slept(recorded_sleeps, monkeypatch):
    """_request_with_retry backs off 2, 4, 8 s with no jitter (F11)."""
    def refuse(*args, **kwargs):
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(HELPER_MODULE.requests, "get", refuse)
    with pytest.raises(requests.exceptions.ConnectionError):
        CenDatHelper()._request_with_retry("https://example.invalid")
    assert recorded_sleeps == [2, 4, 8]


def test_low_failure_rate_is_retried(recorded_sleeps, monkeypatch):
    """F05(b): with 10% or fewer server errors the failures used to be
    dropped; since WP2.3 they are retried like any other retryable failure."""
    cdh = CenDatHelper()
    cdh.params = [{}]
    responses = iter([(None, 503)] + [([["X"], ["1"]], 200)] * 10)
    monkeypatch.setattr(
        CenDatHelper, "_get_json_from_url_with_status", lambda *a, **k: next(responses)
    )
    tasks = [("https://u", {"get": "X"}, {"param_index": 0})] * 10
    cdh._data_fetching(tasks=tasks, max_workers=1)
    assert recorded_sleeps == [2]
    assert cdh.params[0]["data"] == [["1"]] * 10  # nothing lost
    assert cdh.failures == []


def test_unrecorded_request_names_url_and_params(replay_http):
    with pytest.raises(replay.UnrecordedRequestError) as info:
        CenDatHelper()._get_json_from_url(
            "https://api.census.gov/data/1999/nothing", {"get": "X", "key": "k"}
        )
    message = str(info.value)
    assert "https://api.census.gov/data/1999/nothing" in message
    assert '"get": "X"' in message
    assert "key" not in message.split("params", 1)[1].split("\n")[0]


def test_replay_ignores_key_parameter(replay_http):
    with_key = replay_http.get(
        "https://api.census.gov/data/2023/acs/acs5/geography.json", params={"key": "k"}
    )
    assert with_key.status_code == 200
    assert "fips" in with_key.json()


# --- End-to-end replays ------------------------------------------------------


#: ACS 5-year 2023 total population (B01001_001E) of Delaware's counties.
DE_COUNTY_POP = {"001": "185043", "003": "573030", "005": "247799"}


def test_counties_of_delaware_to_pandas(replay_http):
    cdh = acs5_2023_helper("050", "B01001_001E")
    df = cdh.get_data(within={"state": "10"}).to_pandas(concat=True)
    assert list(df.columns) == [
        "B01001_001E", "state", "county", "product", "vintage", "sumlev", "desc",
    ]
    assert dict(zip(df["county"], df["B01001_001E"])) == DE_COUNTY_POP
    assert set(df["state"]) == {"10"}
    assert df["B01001_001E"].map(type).eq(str).all()  # values stay text


def test_tracts_of_one_county(replay_http):
    """New Castle County, Delaware: 145 tracts, two of them (9801, 9901)
    unpopulated, summing to the county total."""
    cdh = acs5_2023_helper("140", "B01001_001E")
    df = cdh.get_data(within={"state": "10", "county": "003"}).to_pandas(concat=True)
    assert len(df) == 145
    assert df["tract"].is_unique
    assert set(df["county"]) == {"003"}
    assert df["tract"].iloc[0] == "000200" and df["tract"].iloc[-1] == "990100"
    population = df["B01001_001E"].astype(int)
    assert population.sum() == int(DE_COUNTY_POP["003"])
    assert sorted(df.loc[population == 0, "tract"]) == ["980100", "990100"]


def test_counties_of_delaware_with_geometry(replay_http):
    cdh = acs5_2023_helper("050", "B01001_001E")
    gdf = cdh.get_data(within={"state": "10"}, include_geometry=True).to_gpd()
    assert sorted(gdf["GEOID"]) == ["10001", "10003", "10005"]
    assert gdf.geometry.notna().all()
    assert gdf.crs is None  # F08: returned geometry carries no CRS


def test_get_data_in_place_returns_none(replay_http):
    """F10: get_data(in_place=True) returns None."""
    cdh = acs5_2023_helper("050", "B01001_001E")
    assert cdh.get_data(within={"state": "10"}, in_place=True) is None
    assert len(cdh.params[0]["data"]) == 3


# --- F18: a missing key is silently treated as "no data" ----------------------

PROBE_URL = "https://api.census.gov/data/2023/acs/acs5"
PROBE_PARAMS = {"get": "B01001_001E", "for": "state:44"}


def test_f18_redirect_is_followed_to_html(replay_http):
    response = replay_http.get(PROBE_URL, params=PROBE_PARAMS)
    assert response.status_code == 200
    assert response.history[0].status_code == 302
    assert response.url.endswith("missing_key.html")
    assert "Missing Key" in response.text


def test_f18_status_variant_reports_the_redirect_status(replay_http, capsys):
    """F18: the redirect is not followed (WP2.2), so the key error comes back
    as (None, 302), no longer as an empty (None, 200). Since WP2.3 it is
    classified as a missing key and left for the batch, which reports it once
    (see test_hotfix_failure_visibility.py) instead of once per request."""
    cdh = CenDatHelper()
    result, failure = HELPER_MODULE._call_with_outcome(
        cdh._get_json_from_url_with_status, PROBE_URL, dict(PROBE_PARAMS)
    )
    assert result == (None, 302)
    assert [base for base, _ in replay_http.requests] == [PROBE_URL]
    assert failure["kind"] == "missing_key"
    assert failure["status"] == 302
    assert "redirect to https://api.census.gov/data/missing_key.html" in failure["reason"]
    assert capsys.readouterr().out == ""


def test_f18_plain_variant_reports_unfollowed_redirect(replay_http, capsys):
    """F18: the redirect is reported as a failed request (WP2.2), no longer
    as a JSON failure blamed on an 'in' geography special case, and names the
    missing key as the cause, with advice (WP2.3)."""
    assert CenDatHelper()._get_json_from_url(PROBE_URL, dict(PROBE_PARAMS)) is None
    out = capsys.readouterr().out
    assert "❌" in out
    assert "missing API key" in out
    assert "load_key" in out
    assert "HTTP 302 redirect to https://api.census.gov/data/missing_key.html" in out
    assert "was not followed" in out
    assert "Failed to decode JSON" not in out
    assert "'in' geography being a special case" not in out


def test_f18_get_data_returns_empty_result_and_reports_redirect(replay_http, capsys):
    """F18: get_data still returns no rows, but since WP2.2 the unfollowed
    redirect is reported, and since WP2.3 it is named as a missing key and
    recorded, so the response says it is incomplete."""
    cdh = acs5_2023_helper("040", "B01001_001E")
    response = cdh.get_data(within={"state": "44"})
    out = capsys.readouterr().out
    assert response[0]["data"] == []
    assert response.to_pandas() == []
    assert "❌" in out
    assert "redirect to https://api.census.gov/data/missing_key.html" in out
    assert "missing API key" in out
    assert "Data fetching complete" in out
    assert response.complete is False
    assert [f["kind"] for f in response.failures] == ["missing_key"]


# --- Placeholder key: treated as no key by the recorder and integration tests --


def _load_module(relative_path):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / relative_path
    spec = importlib.util.spec_from_file_location(path.stem + "_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "relative_path", ["tools/record_fixtures.py", "integration/test_parent_combos.py"]
)
@pytest.mark.parametrize(
    "value, usable, reason_word",
    [
        (None, False, "not set"),
        ("", False, "not set"),
        ("REPLACE_WITH_YOUR_CENSUS_API_KEY", False, "placeholder"),
        ("replace-me", False, "placeholder"),
        ("0123456789abcdef", True, None),
    ],
)
def test_census_key_helper(monkeypatch, relative_path, value, usable, reason_word):
    from pathlib import Path

    if not (Path(__file__).resolve().parents[1] / relative_path).is_file():
        # The sdist ships tests/unit but not tests/tools or tests/integration.
        pytest.skip(f"tests/{relative_path} is not present in this tree (not in the sdist)")
    module = _load_module(relative_path)
    if value is None:
        monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    else:
        monkeypatch.setenv("CENSUS_API_KEY", value)
    key, reason = module.census_key()
    if usable:
        assert key == value and reason is None
    else:
        assert key is None and reason_word in reason
        if value:
            assert value not in reason
