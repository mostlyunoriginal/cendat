"""The 0.x adapter: the benchmark scenarios' work, written against cendat 0.x.

This is the code the scenarios held before the 1.0 package existed, moved here
unchanged in what it does, so that a 0.x release (0.8.1, 0.9.x) is measured
exactly as it was. The interface every adapter offers is described in
``benchmarks/harness/api.py``.

0.x specifics:

* ``CenDatHelper()`` is configured with bare setters that act on the last
  listing (``list_products`` then ``set_products()``).
* ``get_data(preview_only=True)`` plans; the number of data calls planned is the
  public ``n_calls`` attribute.
* A result is a ``CenDatResponse``; its rows are counted by iterating it (each
  item is a dict whose ``data`` holds the rows). A response is also built
  directly, ``CenDatResponse([item])``, from a generated item.
* 0.x reports many failures only by printing a line starting with "❌": the
  harness counts such a line as a failed case (``PRINTS_ERRORS``), and the fake
  service raises ``UnexpectedRequest`` (a ``BaseException``) through 0.x's own
  exception handlers (``FATAL_FAKE``).
* ``tabulate`` prints its table; it uses Polars when importable, else pandas.
"""

import inspect
import sys
from typing import Dict, List, Optional

from . import generate

NAME = "0.x"
PRINTS_ERRORS = True
FATAL_FAKE = True

#: Title patterns that pick one product from the catalog. They match the title
#: suffix whether a release strips the access URL down to the API path or not.
ACS5_2023 = r"2023/acs/acs5\)$"
PUMS_2022 = r"2022/acs/acs1/pums\)$"

#: (case-name part, destring) for ``convert_destring``.
CONVERT_MODES = (("destring", True), ("raw", False))
#: Backends ``tabulate`` is measured on (0.x chooses one by what is importable).
TABULATE_BACKENDS = ("polars", "pandas")
#: Whether a tabulation's text is formatted apart from computing it (0.x prints
#: while it computes, so there is nothing to time separately).
FORMATS_TABULATION = False


def close(_value) -> None:
    """Nothing to release in 0.x."""


# --- the helper -------------------------------------------------------------------


def helper(year: int, pattern: str, sumlev: str, variables: List[str], key: Optional[str] = None):
    """A helper with one product (the first ``pattern`` lists), one summary level
    and ``variables`` set."""
    from cendat import CenDatHelper

    h = CenDatHelper(years=year, key=key) if key else CenDatHelper(years=year)
    h.list_products(patterns=pattern)
    h.set_products()
    h.set_geos(sumlev)
    h.set_variables(variables)
    return h


def metadata_workflow():
    from cendat import CenDatHelper

    h = CenDatHelper(years=2023)
    products = h.list_products(patterns=ACS5_2023)
    h.set_products(products[0]["title"])
    h.list_groups()
    h.set_groups("B01001")
    h.describe_groups()
    h.list_variables()
    h.set_variables(["B01001_001E", "B01001_002E", "B01001_026E"])
    return h


# --- planning and fetching -------------------------------------------------------------


def plan(h, within, geometry: bool):
    kwargs = {"include_geometry": True} if geometry else {}
    h.get_data(within=within, preview_only=True, **kwargs)
    return h


def plan_numbers(planned) -> Dict:
    """What a plan says it will send: the data calls planned (``n_calls``)."""
    return {"planned_data_requests": getattr(planned, "n_calls", None)}


def fetch(h, within, geometry: bool = False):
    kwargs = {"include_geometry": True} if geometry else {}
    return h.get_data(within=within, **kwargs)


def rows(response) -> Optional[int]:
    """Total data rows in a ``CenDatResponse``, read through its public
    item access (``response[i]``, iterated until ``IndexError``)."""
    try:
        return sum(len(item.get("data") or []) for item in response)
    except Exception:
        return None


def live_notes(_response) -> Dict:
    """Nothing beyond the row count is read from a 0.x response."""
    return {}


def execute_within(states: List[str], counties: List[str]):
    """One clause per county: 0.x plans one data call per clause."""
    return [{"state": state, "county": county} for state in states for county in counties]


def pums_within(state: str):
    return {"state": state, "public use microdata area": "*"}


# --- conversion ---------------------------------------------------------------------


def convert_input(size: int, backend: str):
    __import__(backend)
    return generate.aggregate_item(size)


def fresh_response(item):
    """A new ``CenDatResponse`` over copies of the rows (conversion may mutate)."""
    from cendat import CenDatResponse

    copy = dict(item)
    copy["schema"] = list(item["schema"])
    copy["data"] = [list(row) for row in item["data"]]
    return CenDatResponse([copy])


convert_setup = fresh_response


def convert(response, backend: str, typed: bool):
    method = "to_polars" if backend == "polars" else "to_pandas"
    return getattr(response, method)(concat=True, destring=typed)


def convert_call(backend: str, typed: bool) -> str:
    method = "to_polars" if backend == "polars" else "to_pandas"
    return f"{method}(concat=True, destring={typed})"


# --- tabulation ----------------------------------------------------------------------


class _HidePolars:
    """Make ``import polars`` fail, so 0.x ``tabulate`` falls back to pandas."""

    def __enter__(self):
        self.saved = {k: v for k, v in sys.modules.items()
                      if k == "polars" or k.startswith("polars.")}
        for name in self.saved:
            del sys.modules[name]
        sys.modules["polars"] = None
        return self

    def __exit__(self, *exc):
        del sys.modules["polars"]
        sys.modules.update(self.saved)
        return False


def tabulate_input(n_rows: int, backend: Optional[str]):
    __import__(backend)
    return generate.microdata_item(n_rows)


tabulate_setup = fresh_response


def tabulate(response, variables, kwargs, backend: Optional[str]):
    """The table is printed (and captured by the harness)."""
    if "backend" in inspect.signature(response.tabulate).parameters:
        return response.tabulate(*variables, backend=backend, **kwargs)
    if backend == "pandas":
        with _HidePolars():
            return response.tabulate(*variables, **kwargs)
    return response.tabulate(*variables, **kwargs)


def tabulation_numbers(_value) -> Dict:
    """0.x prints its table and returns nothing to count."""
    return {}
