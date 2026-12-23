"""Opt-in live scenarios (``run.py --live``) against the real Census APIs.

They need a real key in the ``CENSUS_API_KEY`` environment variable: missing,
empty, or starting with ``REPLACE`` (the placeholder in a fresh ``.env``) counts as
no key, and ``run.py`` refuses to start. The harness never reads ``.env`` itself.

The key never appears in results or on screen. The 0.8.1 package can print it
when a request fails, so every live run's output is captured, and every string
that leaves the worker (printed-error lines, exception messages, the results
JSON, the worker's own stderr) passes through ``scrub`` first. The made-up key
the 1.0 adapter uses offline is scrubbed the same way.

The scenarios use the adapter (``api.load()``), so the same command measures
0.x or 1.0. On 1.0 the helper is given the real key from the environment and
``reporter=None``.

Requests go through ``CountingTransport``: counted by endpoint kind and limited
to ``api.census.gov`` and ``tigerweb.geo.census.gov`` over HTTPS. Live cases
default to one timed run and no warm-up, to be gentle on the API.
"""

import os
from typing import Optional
from urllib.parse import quote, quote_plus

from . import scenarios
from .api_1x import FAKE_KEY
from .fake_http import CountingTransport
from .scenarios import Case, nothing

KEY_ENV = "CENSUS_API_KEY"
REDACTED = "[CENSUS_API_KEY]"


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


#: The made-up key the 1.0 adapter uses offline is scrubbed as a real one would
#: be (``FAKE_KEY``), so it appears in no results file.


def scrub(value, key: Optional[str] = None):
    """Replace every form of the key, and of the made-up key, in ``value``
    (str, list, dict, nested)."""
    keys = [k for k in (key if key is not None else api_key(), FAKE_KEY) if k]
    if isinstance(value, str):
        for k in keys:
            for form in {k, quote(k), quote(k, safe=""), quote_plus(k)}:
                value = value.replace(form, REDACTED)
        return value
    if isinstance(value, list):
        return [scrub(v, key) for v in value]
    if isinstance(value, tuple):
        return tuple(scrub(v, key) for v in value)
    if isinstance(value, dict):
        return {scrub(k, key): scrub(v, key) for k, v in value.items()}
    return value


def _live_headline(api):
    def headline(result, response):
        out = {
            "requests_total": result["requests_total"],
            "data_requests": result["requests"].get("data", 0),
            "rows": api.rows(response),
            "median_s": round(result["wall_s"]["median"], 3),
        }
        out.update(api.live_notes(response))
        return out

    return headline


TRACT_STATES = ["06", "48", "36", "12", "17"]  # CA, TX, NY, FL, IL


def live_cases(**_):
    """Live scenarios. Each times the fetch only; the metadata chain runs in setup.

    * ``live_tracts``: tracts in five states, ACS 5-year 2023, one variable.
    * ``live_pums``: ACS 1-year PUMS 2022, all PUMAs of Delaware, four variables
      (0.x is asked for ``public use microdata area: *`` in the state; 1.0 takes
      the areas as the level and the state as the scope).
    * ``live_geometry``: Delaware counties with ``include_geometry=True``. On 1.0
      the fetch is ``get_data(strict="data")``: missing data fails the case, a
      missing boundary does not. The headline gives the boundaries matched
      (``boundary_features``, ``rows_without_boundary``) and, when the result is
      incomplete, ``not_measured``, which ``run.py`` also prints: today 1.0's
      engine has no boundary service wired in, so it returns the rows without
      boundaries (``geometry_unsupported``) and only the data fetch is measured.
    """
    api = scenarios.adapter()

    def setup(year, pattern, sumlev, variables):
        return lambda _: api.helper(year, pattern, sumlev, variables, key=api_key())

    specs = [
        ("live_tracts", "tracts, 5 states, ACS5 2023, 1 variable",
         setup(2023, api.ACS5_2023, "140", ["B01001_001E"]),
         lambda h: api.fetch(h, {"state": TRACT_STATES}),
         {"states": TRACT_STATES, "variables": ["B01001_001E"]}),
        ("live_pums", "PUMS 2022 ACS1, Delaware, 4 variables",
         setup(2022, api.PUMS_2022, "795", ["AGEP", "SEX", "PWGTP", "RAC1P"]),
         lambda h: api.fetch(h, api.pums_within("10")),
         {"state": "10", "variables": ["AGEP", "SEX", "PWGTP", "RAC1P"]}),
        ("live_geometry", "Delaware counties with geometry, ACS5 2023",
         setup(2023, api.ACS5_2023, "050", ["B01001_001E"]),
         lambda h: api.fetch(h, {"state": "10"}, geometry=True),
         {"state": "10", "include_geometry": True}),
    ]
    return [
        Case(
            scenario=name,
            name="default",
            description=desc,
            prepare=nothing,
            setup=make,
            run=run,
            headline=_live_headline(api),
            params=params,
            transport=CountingTransport,
            warmup=False,
            default_repeats=1,
            teardown=lambda ctx, value: (api.close(value), api.close(ctx)),
            printed_errors=api.PRINTS_ERRORS,
        )
        for name, desc, make, run, params in specs
    ]


LIVE_SCENARIOS = {case.scenario: (lambda c=case, **_: [c]) for case in live_cases()}
