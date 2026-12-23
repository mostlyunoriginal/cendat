"""The 1.0 adapter: the benchmark scenarios' work, written against cendat 1.0.

The interface every adapter offers is described in ``benchmarks/harness/api.py``.
Only the 1.0 package's public interface is used.

1.0 specifics:

* A client is ``CenDatHelper(years=..., key=..., reporter=None)``: silent, and
  given a key because 1.0 sends keyed lookups while planning. Offline the key is
  ``FAKE_KEY``, of valid form and obviously not real; never a real key, never the
  environment's. A setter is given what to set (the listing ``list_products``
  returned, or names).
* ``helper.plan(...)`` returns a ``Plan``; ``plan.summary()`` says how many data
  requests it will send and how many lookups it sent while resolving.
* ``get_data`` blocks and returns a ``Result`` or raises: ``strict="all"`` (the
  default, kept) raises ``IncompleteResultError`` when anything asked for is
  missing. That exception, or any other, is how a case fails; nothing is printed
  (``PRINTS_ERRORS`` is off). Rows are counted from the result,
  ``sum(s.n_rows for s in result.sets)``.
* The fake service answers a request it does not know with HTTP 404
  (``FATAL_FAKE`` off) rather than raising into the engine's threads; the
  request is still recorded and fails the case by name.
* A helper owns an engine with threads of its own: ``close`` closes the helpers
  and results a run made, outside the timed part.
* ``result.to_polars`` / ``to_pandas`` take ``typed`` (each column typed as a
  whole) instead of 0.x's ``destring``; ``result.tabulate`` returns a
  ``Tabulation`` and prints nothing, ``str(tabulation)`` formats it.
"""

from typing import Dict, List, Optional

from . import generate
from .fake_http import FakeCensus, load_recorded_metadata

NAME = "1.0"
PRINTS_ERRORS = False
FATAL_FAKE = False

#: A made-up key of valid form (letters and digits, 32 to 128 of them). It is
#: obviously not a real one, and the harness scrubs it from what it writes.
FAKE_KEY = "BenchmarkFakeKeyNotReal0000000000000000"

ACS5_2023 = r"2023/acs/acs5\)$"
PUMS_2022 = r"2022/acs/acs1/pums\)$"

CONVERT_MODES = (("typed", True), ("text", False))
#: 1.0 tabulates without a data-frame library: one backend.
TABULATE_BACKENDS = (None,)
FORMATS_TABULATION = True


def close(value) -> None:
    """Close the helpers and results in ``value`` (one, or a tuple of them)."""
    from cendat import CenDatHelper

    items = value if isinstance(value, (tuple, list)) else (value,)
    for item in items:
        # A helper, or a result (read on the type: a closed result's values
        # are not read here).
        if isinstance(item, CenDatHelper) or callable(getattr(type(item), "raise_for_incomplete", None)):
            item.close()


# --- the helper -------------------------------------------------------------------


def client(years, key: Optional[str] = None):
    from cendat import CenDatHelper

    return CenDatHelper(years=years, key=key or FAKE_KEY, reporter=None)


def helper(year: int, pattern: str, sumlev: str, variables: List[str], key: Optional[str] = None):
    """A helper with the products ``pattern`` lists, one summary level and
    ``variables`` set."""
    h = client(year, key)
    h.set_products(h.list_products(patterns=pattern))
    h.set_geos(sumlev)
    h.set_variables(variables)
    return h


def metadata_workflow():
    h = client(2023)
    products = h.list_products(patterns=ACS5_2023)
    h.set_products(products)
    h.list_groups()
    h.set_groups(["B01001"])
    description = h.describe_groups()
    h.list_variables()
    h.set_variables(["B01001_001E", "B01001_002E", "B01001_026E"])
    return h, description


# --- planning and fetching -------------------------------------------------------------


def plan(h, within, geometry: bool):
    return h.plan(within=within, include_geometry=geometry)


def plan_numbers(planned) -> Dict:
    """What a plan says: data requests it will send, lookups sent while
    resolving it, and the codes of its warnings."""
    summary = planned.summary()
    return {
        "planned_data_requests": summary.data_requests,
        "lookups_sent": summary.lookups_sent,
        "plan_warnings": sorted({w.code for w in planned.warnings}),
    }


def fetch(h, within, geometry: bool = False):
    """``get_data(strict="all")``; with boundaries ``strict="data"``, so that the
    data is measured even where 1.0 cannot fetch the boundaries yet (the result
    then says so: see ``live_notes``)."""
    return h.get_data(within=within, include_geometry=geometry,
                      strict="data" if geometry else "all")


def rows(result) -> Optional[int]:
    return sum(s.n_rows for s in result.sets)


def live_notes(result) -> Dict:
    """Boundaries matched to rows (when boundaries were asked for) and the codes
    of the result's notices."""
    out: Dict = {"notices": sorted({n.code for n in result.notices})}
    if not result.query.options.geometry:
        return out
    geometries = [s.geometry for s in result.sets if s.geometry is not None]
    out["boundary_features"] = sum(g.n_features for g in geometries)
    out["rows_without_boundary"] = sum(g.unmatched_rows for g in geometries)
    if not result.complete:
        out["not_measured"] = (
            "boundaries: 1.0 returned the data without them ("
            + (", ".join(sorted({getattr(f, "kind", "?") for f in result.failures})) or "incomplete")
            + "); only the data fetch is measured")
    return out


def execute_within(states: List[str], counties: List[str]):
    """One clause per state, each listing its counties: 1.0 takes at most
    1,000 clauses in a scope, so 2,000 one-county clauses are refused."""
    return [{"state": state, "county": list(counties)} for state in states]


def pums_within(state: str):
    """1.0 takes the PUMS areas as the level and the state as the scope."""
    return {"state": state}


# --- a result made by a run over the fake service (untimed) ---------------------------


def _fetched(year: int, pattern: str, sumlev: str, table: Dict, geo_after_state: List[str]):
    fake = FakeCensus(generate.supplemented_metadata(load_recorded_metadata()),
                      handlers={"data": generate.table_handler(table, geo_after_state)},
                      fatal=False)
    with fake:
        with helper(year, pattern, sumlev, table["variables"]) as h:
            result = h.get_data(within={"state": table["states"]})
    if fake.unexpected:
        result.close()
        raise RuntimeError(f"building the input made an unexpected request: {fake.unexpected[0]}")
    return result


def convert_input(size: int, backend: str):
    """A result of ``size`` block-group rows x 12 variables, fetched by 1.0 from
    the fake service (one reply per state of up to 10,000 rows)."""
    __import__(backend)
    return _fetched(2023, ACS5_2023, "150", generate.aggregate_table(size),
                    ["county", "tract", "block group"])


def convert_setup(result):
    """A result is read, never changed, by a conversion: the same one serves
    every run."""
    return result


def convert(result, backend: str, typed: bool):
    method = "to_polars" if backend == "polars" else "to_pandas"
    return getattr(result, method)(concat=True, typed=typed)


def convert_call(backend: str, typed: bool) -> str:
    method = "to_polars" if backend == "polars" else "to_pandas"
    return f"{method}(concat=True, typed={typed})"


# --- tabulation ----------------------------------------------------------------------


def tabulate_input(n_rows: int, backend: Optional[str]):
    """A result of ``n_rows`` PUMS-shaped person records, fetched by 1.0 from
    the fake service (one reply per state of up to 25,000 records)."""
    return _fetched(2022, PUMS_2022, "795", generate.microdata_table(n_rows),
                    ["public use microdata area"])


def tabulate_setup(result):
    return result


def tabulate(result, variables, kwargs, backend: Optional[str]):
    return result.tabulate(*variables, **kwargs)


def format_tabulation(tabulation) -> str:
    return str(tabulation)


def tabulation_numbers(tabulation) -> Dict:
    """The table's rows and the sum of its ``n`` column (records, or their
    weights when weighted)."""
    n = tabulation.columns.index("n")
    return {"table_rows": len(tabulation.rows),
            "n_total": sum(row[n] for row in tabulation.rows)}
