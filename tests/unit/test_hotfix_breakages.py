"""Regression tests for WP2.1, the verified breakages fixed in 0.8.2.

* F01: ``to_polars(destring=True)`` (and so unfiltered ``tabulate``) failed on
  current Polars because the destring path passed ``orient="dicts"``.
* F02: product titles ended in the full ``https://`` access URL instead of the
  short API path, once Census switched its catalog to https.
* F08 (the crash part): a failed TIGERweb lookup crashed ``get_data`` or reused
  the previous parameter set's layer IDs; an error message said "is currently
  supported" where it meant "is not".

All tests run offline through the ``replay_http`` fixture (see
``tests/unit/conftest.py``); failures are injected by wrapping it.
"""

import re

import pytest
import requests

from cendat import CenDatHelper

import replay
from conftest import HELPER_MODULE

ACS5 = r"/acs/acs5\)$"
ACS5_2023_SHORT = r"\(2023/acs/acs5\)"
DE = {"state": "10"}

SERVICES_URL = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"
LAYERS_URL = (
    "https://tigerweb.geo.census.gov/arcgis/rest/services/"
    "TIGERweb/tigerWMS_ACS2023/MapServer"
)


def acs5_2023_helper(geos, variables="B01001_001E"):
    cdh = CenDatHelper()
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos(geos)
    cdh.set_variables(variables)
    return cdh


def failing_get(replay_http, monkeypatch, fail):
    """Serve recordings, except that ``fail(base_url, n)`` may answer instead.

    ``n`` counts the requests made so far to that base URL (1 for the first).
    ``fail`` returns ``None`` to let the recording through, an exception
    instance to raise, or an HTTP status code to answer with an empty body.
    """
    counts = {}

    def get(url, params=None, **kwargs):
        base, norm = replay.normalize(url, params)
        counts[base] = counts.get(base, 0) + 1
        outcome = fail(base, counts[base])
        if outcome is None:
            return replay_http.get(url, params=params, **kwargs)
        replay_http.requests.append((base, norm))
        if isinstance(outcome, BaseException):
            raise outcome
        return replay.make_response(
            {"url": url, "params": params or {}, "status": outcome, "body": ""}
        )

    monkeypatch.setattr(HELPER_MODULE.requests, "get", get)
    return counts


@pytest.fixture
def captured_plan(monkeypatch):
    """Replace both fetchers with recorders; return what they were given."""
    plan = {"data_calls": [], "geometry_tasks": []}

    def fake_data_fetching(self, tasks=None, *args, **kwargs):
        plan["data_calls"].extend(tasks)
        for param in self.params:
            param["data"] = []

    def fake_geometry_fetching(self, tasks, *args, **kwargs):
        plan["geometry_tasks"].extend(dict(task) for task in tasks)

    monkeypatch.setattr(CenDatHelper, "_data_fetching", fake_data_fetching)
    monkeypatch.setattr(CenDatHelper, "_geometry_fetching", fake_geometry_fetching)
    return plan


# --- F01: Polars conversion with destring=True --------------------------------


def test_f01_readme_quick_start_to_polars_destring(replay_http):
    """The README quick-start: ACS5 2023 counties in Delaware, as numbers."""
    pl = pytest.importorskip("polars")
    cdh = acs5_2023_helper("050")
    response = cdh.get_data(within=DE, include_names=False)
    df = response.to_polars(concat=True, destring=True)

    assert isinstance(df, pl.DataFrame)
    assert df.shape == (3, 7)
    assert df.columns == [
        "B01001_001E", "state", "county", "product", "vintage", "sumlev", "desc",
    ]
    assert df.schema["B01001_001E"].is_numeric()
    assert df.schema["county"] == pl.String  # geography codes stay text
    assert dict(zip(df["county"], df["B01001_001E"])) == {
        "001": 185043, "003": 573030, "005": 247799,
    }


def test_f01_to_polars_destring_without_concat(replay_http):
    pytest.importorskip("polars")
    cdh = acs5_2023_helper("050")
    frames = cdh.get_data(within=DE).to_polars(destring=True)
    assert len(frames) == 1
    assert frames[0]["B01001_001E"].dtype.is_numeric()


# --- F02: product titles end in the short API path ---------------------------


def test_f02_titles_from_https_catalog_end_in_short_form(replay_http):
    cdh = CenDatHelper()
    products = cdh.list_products()
    assert products
    for product in products:
        assert re.search(r" \(\d{4}/[a-z0-9/]+\)$", product["title"]), product["title"]
        assert "://" not in product["title"]

    selected = cdh.list_products(patterns=ACS5_2023_SHORT)
    assert [p["title"] for p in selected] == ["ACS 5-Year Detailed Tables (2023/acs/acs5)"]
    # The URL used for requests is exactly what the catalog gave.
    assert selected[0]["url"] == "https://api.census.gov/data/2023/acs/acs5"


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_f02_title_is_short_whatever_the_scheme(monkeypatch, scheme):
    access_url = f"{scheme}://api.census.gov/data/2023/acs/acs5"
    catalog = {
        "dataset": [
            {
                "title": "American Community Survey",
                "description": "ACS 5-year",
                "c_vintage": 2023,
                "c_dataset": ["acs", "acs5"],
                "c_isAggregate": True,
                "distribution": [{"accessURL": access_url}],
            }
        ]
    }
    cdh = CenDatHelper()
    monkeypatch.setattr(cdh, "_get_json_from_url", lambda *a, **k: catalog)
    products = cdh.list_products(patterns=ACS5_2023_SHORT)
    assert [p["title"] for p in products] == ["American Community Survey (2023/acs/acs5)"]
    # WP2.2 (F04): an http access URL is upgraded, since the key is sent to it.
    assert products[0]["url"] == "https://api.census.gov/data/2023/acs/acs5"


# --- F08: failed TIGERweb lookups ----------------------------------------------


def test_f08_services_list_failure_skips_geometry_and_keeps_data(
    replay_http, monkeypatch, capsys
):
    def fail(base, n):
        if base == SERVICES_URL:
            return requests.exceptions.ConnectionError("TIGERweb down")
        return None

    failing_get(replay_http, monkeypatch, fail)
    cdh = acs5_2023_helper("050")
    response = cdh.get_data(within=DE, include_geometry=True)
    out = capsys.readouterr().out

    assert "Skipping geometry" in out
    df = response.to_pandas(concat=True)
    assert sorted(df["county"]) == ["001", "003", "005"]
    assert "geometry" not in df.columns
    # No layer lookup or geometry query was attempted.
    assert not [b for b, _ in replay_http.requests if "/MapServer" in b]


def test_f08_layer_lookup_failure_on_first_param_skips_geometry(
    replay_http, monkeypatch, captured_plan, capsys
):
    def fail(base, n):
        return 503 if base == LAYERS_URL else None

    failing_get(replay_http, monkeypatch, fail)
    cdh = acs5_2023_helper("050")
    cdh.get_data(within=DE, include_geometry=True)
    out = capsys.readouterr().out

    assert len(captured_plan["data_calls"]) == 1
    assert captured_plan["geometry_tasks"] == []
    assert "Skipping geometry" in out


def test_f08_failed_layer_lookup_never_reuses_previous_layer_ids(
    replay_http, monkeypatch, captured_plan, capsys
):
    """Two parameter sets (states, counties): the first layer lookup works,
    the second fails. The counties set must get no geometry tasks at all,
    and certainly none carrying the states layer ID."""

    def fail(base, n):
        return 503 if base == LAYERS_URL and n == 2 else None

    counts = failing_get(replay_http, monkeypatch, fail)
    cdh = acs5_2023_helper(["040", "050"])
    # Parameter sets are built in this order, so param_index 0 is looked up first.
    assert [geo["sumlev"] for geo in cdh.geos] == ["040", "050"]
    cdh.get_data(within=DE, include_geometry=True)
    out = capsys.readouterr().out

    assert counts[LAYERS_URL] == 2
    first, second = 0, 1  # parameter sets in lookup order
    tasks = captured_plan["geometry_tasks"]
    first_layers = {t["layer_id"] for t in tasks if t["param_index"] == first}
    assert first_layers, "the successful lookup should still yield geometry tasks"
    assert [t for t in tasks if t["param_index"] == second] == []
    assert not any(
        t["param_index"] == second and t["layer_id"] in first_layers for t in tasks
    )
    assert {c[2]["param_index"] for c in captured_plan["data_calls"]} == {0, 1}
    assert "Skipping geometry" in out


def test_f08_unsupported_summary_level_message(replay_http, captured_plan, capsys):
    cdh = acs5_2023_helper("500")  # congressional district: no geometry support
    cdh.get_data(within=DE, include_geometry=True)
    out = capsys.readouterr().out

    assert "(500) is not currently supported for geometry" in out
    assert "is currently supported" not in out
    assert captured_plan["geometry_tasks"] == []
    assert len(captured_plan["data_calls"]) == 1
