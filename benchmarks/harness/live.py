"""Opt-in live scenarios (``run.py --live``) against the real Census APIs.

They need a real key in the ``CENSUS_API_KEY`` environment variable: missing,
empty, or starting with ``REPLACE`` (the placeholder in a fresh ``.env``) counts as
no key, and ``run.py`` refuses to start. The harness never reads ``.env`` itself.

The key never appears in results or on screen. The 0.8.x package can print it
when a request fails (F03), so every live run's output is captured, and every
string that leaves the worker (printed-error lines, exception messages, the
results JSON, the worker's own stderr) passes through ``scrub`` first.

Requests go through ``CountingTransport``: counted by endpoint kind and limited
to ``api.census.gov`` and ``tigerweb.geo.census.gov`` over HTTPS. Live cases
default to one timed run and no warm-up, to be gentle on the API.
"""

import os
from typing import Optional
from urllib.parse import quote, quote_plus

from .fake_http import CountingTransport
from .scenarios import ACS5_2023, Case, nothing, response_rows

KEY_ENV = "CENSUS_API_KEY"
REDACTED = "[CENSUS_API_KEY]"
PUMS_2022 = r"2022/acs/acs1/pums\)$"


def api_key() -> Optional[str]:
    """The key from the environment, or ``None`` when there is no real one."""
    key = (os.environ.get(KEY_ENV) or "").strip()
    if not key or key.upper().startswith("REPLACE"):
        return None
    return key


def key_problem() -> Optional[str]:
    """Why live runs cannot start, or ``None`` if they can."""
    raw = os.environ.get(KEY_ENV)
    if raw is None:
        return f"{KEY_ENV} is not set in the environment"
    if not raw.strip():
        return f"{KEY_ENV} is empty"
    if raw.strip().upper().startswith("REPLACE"):
        return f"{KEY_ENV} still holds the REPLACE... placeholder"
    return None


def scrub(value, key: Optional[str] = None):
    """Replace every form of the key in ``value`` (str, list, dict, nested)."""
    key = key if key is not None else api_key()
    if not key:
        return value
    if isinstance(value, str):
        for form in {key, quote(key), quote(key, safe=""), quote_plus(key)}:
            value = value.replace(form, REDACTED)
        return value
    if isinstance(value, list):
        return [scrub(v, key) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub(v, key) for v in value)
    if isinstance(value, dict):
        return {scrub(k, key): scrub(v, key) for k, v in value.items()}
    return value


def _helper(year: int, pattern: str, sumlev: str, variables):
    from cendat import CenDatHelper

    helper = CenDatHelper(years=year, key=api_key())
    helper.list_products(patterns=pattern)
    helper.set_products()
    helper.set_geos(sumlev)
    helper.set_variables(variables)
    return helper


def _live_headline(result, response):
    return {
        "requests_total": result["requests_total"],
        "data_requests": result["requests"].get("data", 0),
        "rows": response_rows(response),
        "median_s": round(result["wall_s"]["median"], 3),
    }


TRACT_STATES = ["06", "48", "36", "12", "17"]  # CA, TX, NY, FL, IL


def live_cases(**_):
    """Live scenarios. Each times ``get_data`` only; the metadata chain runs in setup.

    * ``live_tracts``: tracts in five states, ACS 5-year 2023, one variable.
    * ``live_pums``: ACS 1-year PUMS 2022, all PUMAs of Delaware, four variables.
    * ``live_geometry``: Delaware counties with ``include_geometry=True``.
    """

    def tracts_run(helper):
        return helper.get_data(within={"state": TRACT_STATES})

    def pums_run(helper):
        return helper.get_data(within={"state": "10", "public use microdata area": "*"})

    def geometry_run(helper):
        return helper.get_data(within={"state": "10"}, include_geometry=True)

    specs = [
        ("live_tracts", "tracts, 5 states, ACS5 2023, 1 variable",
         lambda _: _helper(2023, ACS5_2023, "140", ["B01001_001E"]), tracts_run,
         {"states": TRACT_STATES, "variables": ["B01001_001E"]}),
        ("live_pums", "PUMS 2022 ACS1, Delaware, 4 variables",
         lambda _: _helper(2022, PUMS_2022, "795", ["AGEP", "SEX", "PWGTP", "RAC1P"]),
         pums_run, {"state": "10", "variables": ["AGEP", "SEX", "PWGTP", "RAC1P"]}),
        ("live_geometry", "Delaware counties with geometry, ACS5 2023",
         lambda _: _helper(2023, ACS5_2023, "050", ["B01001_001E"]), geometry_run,
         {"state": "10", "include_geometry": True}),
    ]
    return [
        Case(
            scenario=name,
            name="default",
            description=desc,
            prepare=nothing,
            setup=setup,
            run=run,
            headline=_live_headline,
            params=params,
            transport=CountingTransport,
            warmup=False,
            default_repeats=1,
        )
        for name, desc, setup, run, params in specs
    ]


LIVE_SCENARIOS = {case.scenario: (lambda c=case, **_: [c]) for case in live_cases()}
