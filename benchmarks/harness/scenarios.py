"""Offline benchmark scenarios.

Each scenario expands into one or more cases. A case has:

* ``prepare()``: build inputs once per worker (not measured);
* ``setup(prepared)``: per-run preparation, for example a fresh ``CenDatHelper``
  with products, geographies and variables set (not timed; its HTTP requests are
  reported separately as ``setup_requests``);
* ``run(ctx)``: the measured work;
* ``headline(result, value)``: the few numbers that matter for this scenario.

The scenarios use the public ``CenDatHelper`` / ``CenDatResponse`` API as it is
today. When the 1.0 engine changes that API, a case that can no longer run is
recorded with ``"status": "error"`` rather than dropped, and the scenario code is
the one place to adapt.
"""

import inspect
import sys
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from . import generate
from .fake_http import FakeCensus, load_recorded_metadata

#: Title patterns that pick one product from the catalog. They match the title
#: suffix whether a release strips the access URL down to the API path or not.
ACS5_2023 = r"2023/acs/acs5\)$"


@dataclass
class Case:
    scenario: str
    name: str
    description: str
    prepare: Callable[[], object]
    setup: Callable[[object], object]
    run: Callable[[object], object]
    headline: Optional[Callable[[Dict, object], Dict]] = None
    params: Dict = field(default_factory=dict)
    transport: Optional[Callable[[], object]] = None  # factory, None = no HTTP
    warmup: bool = False
    default_repeats: int = 3


# --- Shared helpers -----------------------------------------------------------


def fake_census() -> FakeCensus:
    """Recorded metadata plus generated discovery and data responses."""
    return FakeCensus(
        load_recorded_metadata(),
        handlers={
            "discovery": generate.discovery_response,
            "data": generate.data_response,
        },
    )


def acs5_helper(sumlev: str, variables: List[str]):
    """A helper with ACS 5-year 2023, one summary level and ``variables`` set."""
    from cendat import CenDatHelper

    helper = CenDatHelper(years=2023)
    helper.list_products(patterns=ACS5_2023)
    helper.set_products()
    helper.set_geos(sumlev)
    helper.set_variables(variables)
    return helper


def nothing(_=None):
    return None


def response_rows(response) -> Optional[int]:
    """Total data rows in a ``CenDatResponse`` (0.8-style), else ``None``."""
    try:
        return sum(len(item.get("data") or []) for item in response._data)
    except Exception:
        return None


# --- metadata_workflow ------------------------------------------------------------


def _metadata_workflow(_ctx):
    from cendat import CenDatHelper

    helper = CenDatHelper(years=2023)
    products = helper.list_products(patterns=ACS5_2023)
    helper.set_products(products[0]["title"])
    helper.list_groups()
    helper.set_groups("B01001")
    helper.describe_groups()
    helper.list_variables()
    helper.set_variables(["B01001_001E", "B01001_002E", "B01001_026E"])
    return helper


def _metadata_headline(result, _value):
    req = result["requests"]
    return {k: req.get(k, 0) for k in ("catalog", "groups", "variables", "geography")}


def metadata_workflow_cases(**_):
    """``metadata_workflow``: the discovery chain a user walks through for one
    product: ``list_products`` -> ``set_products`` -> ``list_groups`` ->
    ``set_groups`` -> ``describe_groups`` -> ``list_variables`` ->
    ``set_variables`` (ACS 5-year 2023, group B01001).

    Headline: how many times each metadata endpoint (catalog, groups.json,
    variables.json) is fetched. One fetch each is the floor; today
    ``variables.json`` and ``groups.json`` are re-downloaded by most steps (F06b).
    """
    return [
        Case(
            scenario="metadata_workflow",
            name="acs5_2023_b01001",
            description="list/set products, groups, variables for one product",
            prepare=nothing,
            setup=nothing,
            run=_metadata_workflow,
            headline=_metadata_headline,
            transport=fake_census,
            warmup=True,
            default_repeats=5,
        )
    ]


# --- plan_discovery ---------------------------------------------------------------


def _planned_calls(helper):
    return getattr(helper, "n_calls", None)


def _discovery_headline(result, helper):
    return {
        "discovery_requests": result["requests"].get("discovery", 0),
        "peak_threads": result["peak_threads"],
        "threads_started": result["threads_started"],
        "median_ms": round(result["wall_s"]["median"] * 1000, 2),
        "planned_data_calls": _planned_calls(helper),
    }


def plan_discovery_cases(**_):
    """``plan_discovery``: ``get_data(preview_only=True)`` for one state whose
    discovery responses list 60 counties (8 county subdivisions per county).

    Cases:

    * ``block_groups_state``: block groups in one state. Today the wildcard rules
      plan this without discovery; kept as the reference point.
    * ``block_groups_state_geometry``: the same with ``include_geometry=True``,
      which drops the county wildcard and discovers counties (plus two TIGERweb
      metadata requests).
    * ``place_remainder_state``: summary level 070 (place/remainder within county
      subdivision) in one state: two levels of discovery, counties then county
      subdivisions in each, through nested thread pools (F06c).

    Headline: discovery request count, peak live threads, preview time and the
    number of data calls planned.
    """
    cases = []
    for name, sumlev, geometry, desc in (
        ("block_groups_state", "150", False, "block groups in a 60-county state"),
        ("block_groups_state_geometry", "150", True, "block groups + geometry, 60 counties"),
        ("place_remainder_state", "070", False, "sumlev 070: counties x county subdivisions"),
    ):

        def run(helper, geometry=geometry):
            kwargs = {"include_geometry": True} if geometry else {}
            helper.get_data(within={"state": "06"}, preview_only=True, **kwargs)
            return helper

        cases.append(
            Case(
                scenario="plan_discovery",
                name=name,
                description=desc,
                prepare=nothing,
                setup=lambda _, sumlev=sumlev: acs5_helper(sumlev, ["B01001_001E"]),
                run=run,
                headline=_discovery_headline,
                params={"sumlev": sumlev, "state": "06", "include_geometry": geometry,
                        "counties": generate.CHILDREN_PER_LEVEL["county"]},
                transport=fake_census,
                warmup=True,
                default_repeats=5,
            )
        )
    return cases


# --- execute_many -----------------------------------------------------------------

EXEC_STATES = 25
EXEC_COUNTIES = 80


def _execute_within():
    return [
        {"state": state, "county": county}
        for state in generate.state_codes(EXEC_STATES)
        for county in generate.child_codes("county", EXEC_COUNTIES)
    ]


def _execute_run(ctx):
    helper, within = ctx
    return helper.get_data(within=within)


def _execute_headline(result, response):
    calls = result["requests"].get("data", 0)
    median = result["wall_s"]["median"]
    return {
        "data_requests": calls,
        "per_call_us": round(median / calls * 1e6, 1) if calls else None,
        "peak_threads": result["peak_threads"],
        "threads_started": result["threads_started"],
        "tracemalloc_peak_mb": result["tracemalloc_peak_mb"],
        "rows": response_rows(response),
    }


def execute_many_cases(**_):
    """``execute_many``: a full ``get_data`` of 2,000 planned data calls (block
    groups for each of 80 counties in 25 states, three variables) answered
    instantly by the fake transport with 10 rows each.

    Headline: wall time per data call (the client's own overhead: planning,
    threads, request building, JSON parsing, aggregation), peak live threads and
    peak memory.
    """
    return [
        Case(
            scenario="execute_many",
            name="block_groups_2000_calls",
            description=f"{EXEC_STATES} states x {EXEC_COUNTIES} counties, 3 variables",
            prepare=_execute_within,
            setup=lambda within: (
                acs5_helper("150", ["B01001_001E", "B01001_002E", "B01001_026E"]),
                within,
            ),
            run=_execute_run,
            headline=_execute_headline,
            params={"planned_calls": EXEC_STATES * EXEC_COUNTIES,
                    "rows_per_call": generate.ROWS_PER_DATA_CALL},
            transport=fake_census,
            warmup=True,
            default_repeats=3,
        )
    ]


# --- convert_destring -------------------------------------------------------------

DEFAULT_SIZES = (10_000, 100_000, 500_000)


def _fresh_response(item):
    """A new ``CenDatResponse`` over copies of the rows (conversion may mutate)."""
    from cendat import CenDatResponse

    copy = dict(item)
    copy["schema"] = list(item["schema"])
    copy["data"] = [list(row) for row in item["data"]]
    return CenDatResponse([copy])


def _numeric_columns(frame) -> Optional[int]:
    try:  # Polars
        return sum(1 for dtype in frame.dtypes if dtype.is_numeric())
    except AttributeError:
        pass
    try:  # pandas
        return int(frame.select_dtypes("number").shape[1])
    except Exception:
        return None


def _convert_headline(result, frame):
    rows = getattr(frame, "shape", (None, None))
    median = result["wall_s"]["median"]
    return {
        "shape": list(rows),
        "numeric_columns": _numeric_columns(frame),
        "rows_per_s": round(rows[0] / median) if rows[0] and median else None,
    }


def _import_backend(backend):
    __import__(backend)


def convert_destring_cases(sizes=DEFAULT_SIZES, **_):
    """``convert_destring``: ``CenDatResponse`` built directly from generated
    API-shaped rows (block groups, 12 estimate variables with attribute
    metadata, string values incl. sentinels and nulls), then converted with
    ``to_polars(concat=True)`` / ``to_pandas(concat=True)``, each with
    ``destring=True`` and ``destring=False``, at each size.

    Headline: time and peak memory per size. ``destring=False`` is the cost of the
    conversion itself; the difference to ``destring=True`` is the cost of turning
    strings into numbers (F06d). ``numeric_columns`` confirms destring worked.
    """
    cases = []
    for size in sizes:
        label = f"{size // 1000}k" if size % 1000 == 0 else str(size)
        for backend, method in (("polars", "to_polars"), ("pandas", "to_pandas")):
            for destring in (True, False):

                def prepare(size=size, backend=backend):
                    _import_backend(backend)
                    return generate.aggregate_item(size)

                def run(response, method=method, destring=destring):
                    return getattr(response, method)(concat=True, destring=destring)

                cases.append(
                    Case(
                        scenario="convert_destring",
                        name=f"{method}_{'destring' if destring else 'raw'}_{label}",
                        description=f"{method}(concat=True, destring={destring}), "
                        f"{size:,} rows x 12 variables",
                        prepare=prepare,
                        setup=_fresh_response,
                        run=run,
                        headline=_convert_headline,
                        params={"rows": size, "variables": len(generate.AGG_VARS),
                                "backend": backend, "destring": destring},
                        default_repeats=3 if size <= 100_000 else 1,
                    )
                )
    return cases


# --- tabulate ---------------------------------------------------------------------

TABULATE_ROWS = 500_000

TABULATIONS = {
    "unweighted": (("SEX", "RAC1P"), {}),
    "weighted": (("SEX", "RAC1P"), {"weight_var": "PWGTP"}),
    "stratified": (("RAC1P",), {"strat_by": "SEX", "weight_var": "PWGTP"}),
    "where": (("RAC1P",), {"weight_var": "PWGTP", "where": "AGEP >= 18"}),
}


class _HidePolars:
    """Make ``import polars`` fail, so 0.8.x ``tabulate`` falls back to pandas."""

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


def _tabulate(response, variables, kwargs, backend):
    if "backend" in inspect.signature(response.tabulate).parameters:
        return response.tabulate(*variables, backend=backend, **kwargs)
    if backend == "pandas":
        with _HidePolars():
            return response.tabulate(*variables, **kwargs)
    return response.tabulate(*variables, **kwargs)


def tabulate_cases(**_):
    """``tabulate``: ``CenDatResponse.tabulate`` on a generated PUMS-shaped response
    of 500,000 person records (SEX, RAC1P, MAR, AGEP, PWGTP): unweighted,
    weighted, stratified, and weighted with a ``where`` filter, each on the
    Polars and the pandas backend. The printed table is captured and discarded.

    Headline: time per tabulation. In 0.8.x every tabulation destrings all
    variable cells in Python first, and ``where`` filters row by row (F06d, F06e).
    """
    cases = []
    for backend in ("polars", "pandas"):
        for name, (variables, kwargs) in TABULATIONS.items():

            def prepare(backend=backend):
                _import_backend(backend)
                return generate.microdata_item(TABULATE_ROWS)

            def run(response, variables=variables, kwargs=kwargs, backend=backend):
                return _tabulate(response, variables, kwargs, backend)

            cases.append(
                Case(
                    scenario="tabulate",
                    name=f"{backend}_{name}",
                    description=f"tabulate({', '.join(variables)}"
                    + "".join(f", {k}={v!r}" for k, v in kwargs.items())
                    + f") on {backend}",
                    prepare=prepare,
                    setup=_fresh_response,
                    run=run,
                    params={"rows": TABULATE_ROWS, "backend": backend,
                            "variables": list(variables), **kwargs},
                    default_repeats=1,
                )
            )
    return cases


SCENARIOS = {
    "metadata_workflow": metadata_workflow_cases,
    "plan_discovery": plan_discovery_cases,
    "execute_many": execute_many_cases,
    "convert_destring": convert_destring_cases,
    "tabulate": tabulate_cases,
}
