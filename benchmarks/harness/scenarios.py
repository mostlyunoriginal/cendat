"""Offline benchmark scenarios.

Each scenario expands into one or more cases. A case has:

* ``prepare()``: build inputs once per worker (not measured);
* ``setup(prepared)``: per-run preparation, for example a fresh helper with
  products, geographies and variables set (not timed; its HTTP requests are
  reported separately as ``setup_requests``);
* ``run(ctx)``: the measured work;
* ``teardown(ctx, value)``: release what the run made (not timed);
* ``headline(result, value)``: the few numbers that matter for this scenario.

The scenarios are written once, against an adapter (``api.load()``: ``api_0x``
for cendat 0.x, ``api_1x`` for 1.0) that knows how one generation of the package
builds a client, plans, fetches, converts and tabulates. Where the two
generations do the same work the case has the same name on both; where they
cannot, the 1.0 case has its own name and ``pairs.PAIRS`` says which 0.x case it
stands beside and why the work differs.
"""

from dataclasses import dataclass, field
from typing import Callable, Dict, Optional

from . import api as api_module
from . import generate
from .fake_http import FakeCensus, load_recorded_metadata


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
    teardown: Optional[Callable[[object, object], None]] = None
    printed_errors: bool = True  # a printed "❌" line fails the case (0.x)


# --- Shared helpers -----------------------------------------------------------


def adapter():
    return api_module.load()


#: Endpoint kinds the fake refuses every request of (``run.py --fake-refuse``).
REFUSE_KINDS: tuple = ()


def fake_census() -> FakeCensus:
    """Recorded metadata plus generated discovery and data responses, refusing
    unknown requests in the way the adapter's package needs."""
    return FakeCensus(
        load_recorded_metadata(),
        handlers={
            "discovery": generate.discovery_response,
            "data": generate.data_response,
        },
        fatal=adapter().FATAL_FAKE,
        refuse=REFUSE_KINDS,
    )


def nothing(_=None):
    return None


def _case(api, **kwargs) -> Case:
    """A ``Case`` whose teardown releases what a run made and which treats a
    printed error mark as a failure only for a package that reports so."""
    kwargs.setdefault("teardown", lambda ctx, value: (api.close(value), api.close(ctx)))
    kwargs.setdefault("printed_errors", api.PRINTS_ERRORS)
    return Case(**kwargs)


def _size_label(size: int) -> str:
    return f"{size // 1000}k" if size % 1000 == 0 else str(size)


# --- metadata_workflow ------------------------------------------------------------


def _metadata_headline(result, _value):
    req = result["requests"]
    return {k: req.get(k, 0) for k in ("catalog", "groups", "variables", "geography")}


def metadata_workflow_cases(**_):
    """``metadata_workflow``: the discovery chain a user walks through for one
    product: ``list_products`` -> ``set_products`` -> ``list_groups`` ->
    ``set_groups`` -> ``describe_groups`` -> ``list_variables`` ->
    ``set_variables`` (ACS 5-year 2023, group B01001). The client is made inside
    the timed part, so every run starts with nothing read.

    0.x sets the product from the listing's title and prints the description;
    1.0 sets it from the listing itself and ``describe_groups`` returns the
    description. The work asked of the service is the same.

    Headline: how many times each metadata endpoint (catalog, groups.json and
    groups/<name>.json, variables.json) is fetched. One fetch each is the floor;
    0.8.1 re-downloads ``variables.json`` and ``groups.json`` in most steps.
    """
    api = adapter()
    return [
        _case(
            api,
            scenario="metadata_workflow",
            name="acs5_2023_b01001",
            description="list/set products, groups, variables for one product",
            prepare=nothing,
            setup=nothing,
            run=lambda _ctx: api.metadata_workflow(),
            headline=_metadata_headline,
            transport=fake_census,
            warmup=True,
            default_repeats=5,
        )
    ]


# --- plan_discovery ---------------------------------------------------------------


def _discovery_headline(api):
    def headline(result, planned):
        return {
            "discovery_requests": result["requests"].get("discovery", 0),
            "peak_threads": result["peak_threads"],
            "threads_started": result["threads_started"],
            "median_ms": round(result["wall_s"]["median"] * 1000, 2),
            **api.plan_numbers(planned),
        }

    return headline


def plan_discovery_cases(**_):
    """``plan_discovery``: plan, without fetching, for one state whose generated
    lookup replies list 60 counties (8 county subdivisions per county). 0.x:
    ``get_data(preview_only=True)``; 1.0: ``helper.plan(...)``.

    Cases:

    * ``block_groups_state``: block groups in one state, planned without lookups;
      the reference point.
    * ``block_groups_state_geometry``: the same with ``include_geometry=True``.
      0.8.1 drops the county wildcard and looks counties up (plus two TIGERweb
      metadata requests). 1.0's engine has no boundary service wired in yet: it
      plans the data alone and says so in a ``geometry.unsupported`` warning (in
      the headline's ``plan_warnings``). Not comparable until it has one.
    * ``place_remainder_state``: summary level 070 (place/remainder within county
      subdivision) in one state: two levels of lookups, counties then the county
      subdivisions of each.

    Headline: lookups sent (``discovery_requests``, the requests that ask for
    names only; 1.0 also reports its own count, ``lookups_sent``), peak live
    threads, planning time and the data requests planned. The counts differ
    between 0.x and 1.0 by design (1.0 plans requests of a different shape): a
    comparison shows both and calls neither a regression nor a gain.
    """
    api = adapter()
    cases = []
    for name, sumlev, geometry, desc in (
        ("block_groups_state", "150", False, "block groups in a 60-county state"),
        ("block_groups_state_geometry", "150", True, "block groups + geometry, 60 counties"),
        ("place_remainder_state", "070", False, "sumlev 070: counties x county subdivisions"),
    ):
        cases.append(
            _case(
                api,
                scenario="plan_discovery",
                name=name,
                description=desc,
                prepare=nothing,
                setup=lambda _, sumlev=sumlev: api.helper(2023, api.ACS5_2023, sumlev,
                                                          ["B01001_001E"]),
                run=lambda h, geometry=geometry: api.plan(h, {"state": "06"}, geometry),
                headline=_discovery_headline(api),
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


def _execute_headline(api):
    def headline(result, response):
        calls = result["requests"].get("data", 0)
        median = result["wall_s"]["median"]
        n_rows = api.rows(response)
        return {
            "data_requests": calls,
            "rows": n_rows,
            "median_ms": round(median * 1000, 2),
            "per_call_us": round(median / calls * 1e6, 1) if calls else None,
            "per_1000_rows_ms": round(median / n_rows * 1e6, 3) if n_rows else None,
            "peak_threads": result["peak_threads"],
            "threads_started": result["threads_started"],
            "tracemalloc_peak_mb": result["tracemalloc_peak_mb"],
        }

    return headline


def execute_many_cases(**_):
    """``execute_many``: a full fetch of block groups in 2,000 counties (80
    counties in each of 25 states, three variables), every data request
    answered at once by the fake service with 10 rows.

    0.x is asked for 2,000 one-county clauses (one data call each). 1.0 takes at
    most 1,000 clauses in a scope, so it is asked for the same 2,000 counties as
    25 clauses of 80 (case ``block_groups_2000_counties``); it may send a
    different number of requests.

    Headline: data requests sent, rows, total time, time per request and time per
    1,000 rows (the figure that compares across a different number of requests),
    peak live threads and peak memory.
    """
    api = adapter()
    states = generate.state_codes(EXEC_STATES)
    counties = generate.child_codes("county", EXEC_COUNTIES)
    name = "block_groups_2000_calls" if api.NAME == "0.x" else "block_groups_2000_counties"
    shape = (f"{EXEC_STATES * EXEC_COUNTIES} one-county clauses" if api.NAME == "0.x"
             else f"{EXEC_STATES} clauses of {EXEC_COUNTIES} counties")
    return [
        _case(
            api,
            scenario="execute_many",
            name=name,
            description=f"{EXEC_STATES} states x {EXEC_COUNTIES} counties, 3 variables "
                        f"({shape})",
            prepare=lambda: api.execute_within(states, counties),
            setup=lambda within: (
                api.helper(2023, api.ACS5_2023, "150",
                           ["B01001_001E", "B01001_002E", "B01001_026E"]),
                within,
            ),
            run=lambda ctx: api.fetch(ctx[0], ctx[1]),
            headline=_execute_headline(api),
            params={"counties": EXEC_STATES * EXEC_COUNTIES,
                    "clauses": len(api.execute_within(states, counties)),
                    "rows_per_call": generate.ROWS_PER_DATA_CALL},
            transport=fake_census,
            warmup=True,
            default_repeats=3,
        )
    ]


# --- convert_destring -------------------------------------------------------------

DEFAULT_SIZES = (10_000, 100_000, 500_000)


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


def convert_destring_cases(sizes=DEFAULT_SIZES, **_):
    """``convert_destring``: block-group rows x 12 estimate variables (string
    values as the API sends them, with the ACS ``-666666666`` sentinel and
    nulls) converted to one frame, ``to_polars(concat=True)`` /
    ``to_pandas(concat=True)``, with and without typing, at each size.

    The input is built untimed. 0.x: a ``CenDatResponse`` built directly from the
    generated item (fresh copies per run, as conversion may change it); cases
    ``<method>_destring_<size>`` (``destring=True``) and ``<method>_raw_<size>``.
    1.0: a ``Result`` made by running the 1.0 client over the fake service, which
    serves the same values (one reply per state of up to 10,000 rows); cases
    ``<method>_typed_<size>`` (``typed=True``) and ``<method>_text_<size>``
    (``typed=False``).

    How the two differ: 0.x destrings cell by cell in Python and turns each value
    that looks numeric into a number. 1.0 types a column as a whole, from the
    variable's metadata and what the column holds; a code with leading zeros (the
    geography columns) stays text, and 1.0 adds its context columns. So
    ``numeric_columns`` and the frame's width may differ; the time is the cost of
    getting a typed (or untyped) frame of the same rows.

    Headline: time and peak memory per size; ``numeric_columns`` confirms typing
    happened.
    """
    api = adapter()
    cases = []
    for size in sizes:
        label = _size_label(size)
        for backend in ("polars", "pandas"):
            method = "to_polars" if backend == "polars" else "to_pandas"
            for mode, typed in api.CONVERT_MODES:
                cases.append(
                    _case(
                        api,
                        scenario="convert_destring",
                        name=f"{method}_{mode}_{label}",
                        description=f"{api.convert_call(backend, typed)}, "
                                    f"{size:,} rows x 12 variables",
                        prepare=lambda size=size, backend=backend: api.convert_input(size, backend),
                        setup=api.convert_setup,
                        run=lambda ctx, backend=backend, typed=typed: api.convert(ctx, backend, typed),
                        headline=_convert_headline,
                        params={"rows": size, "variables": len(generate.AGG_VARS),
                                "backend": backend,
                                ("destring" if api.NAME == "0.x" else "typed"): typed},
                        default_repeats=3 if size <= 100_000 else 1,
                        teardown=None,
                    )
                )
    return cases


# --- tabulate ---------------------------------------------------------------------

TABULATIONS = {
    "unweighted": (("SEX", "RAC1P"), {}),
    "weighted": (("SEX", "RAC1P"), {"weight_var": "PWGTP"}),
    "stratified": (("RAC1P",), {"strat_by": "SEX", "weight_var": "PWGTP"}),
    "where": (("RAC1P",), {"weight_var": "PWGTP", "where": "AGEP >= 18"}),
}


def tabulate_rows(sizes) -> int:
    """Records tabulated: the largest of ``--sizes`` (500,000 by default)."""
    return max(sizes)


def _tabulation_call(variables, kwargs) -> str:
    return (f"tabulate({', '.join(variables)}"
            + "".join(f", {k}={v!r}" for k, v in kwargs.items()) + ")")


def tabulate_cases(sizes=DEFAULT_SIZES, **_):
    """``tabulate``: unweighted, weighted, stratified, and weighted with a
    ``where`` filter, on a PUMS-shaped set of person records (SEX, RAC1P, MAR,
    AGEP, PWGTP); as many records as the largest of ``--sizes`` (500,000 by
    default).

    0.x: ``CenDatResponse.tabulate`` on a response built from the generated item,
    on the Polars and on the pandas backend (cases ``<backend>_<kind>``); it
    prints the table, which is captured and discarded, so its time includes
    formatting. In 0.8.1 every tabulation destrings all variable cells in Python
    first, and ``where`` filters row by row.

    1.0: ``result.tabulate`` on a result made by running the 1.0 client over the
    fake service (the same values; one reply per state of up to 25,000 records).
    It uses no data-frame library and returns a ``Tabulation`` (cases
    ``<kind>``); formatting the table as text, ``str(tabulation)``, is its own
    case (``format_<kind>``), so a comparison with a version that printed can add
    the two. ``pairs.PAIRS`` sets each 1.0 case beside both 0.x backends.

    Headline: time per tabulation; on 1.0 also the table's rows and the records
    it counted, or their weights (``table_rows``, ``n_total``), which show the work
    was done.
    """
    api = adapter()
    n_rows = tabulate_rows(sizes)
    cases = []
    for backend in api.TABULATE_BACKENDS:
        for kind, (variables, kwargs) in TABULATIONS.items():
            name = f"{backend}_{kind}" if backend else kind
            cases.append(
                _case(
                    api,
                    scenario="tabulate",
                    name=name,
                    description=_tabulation_call(variables, kwargs)
                    + (f" on {backend}" if backend else "") + f", {n_rows:,} records",
                    prepare=lambda backend=backend: api.tabulate_input(n_rows, backend),
                    setup=api.tabulate_setup,
                    run=lambda ctx, variables=variables, kwargs=kwargs, backend=backend:
                        api.tabulate(ctx, variables, kwargs, backend),
                    headline=lambda _result, value: api.tabulation_numbers(value),
                    params={"rows": n_rows, "backend": backend,
                            "variables": list(variables), **kwargs},
                    default_repeats=1,
                    teardown=None,
                )
            )
    if api.FORMATS_TABULATION:
        for kind, (variables, kwargs) in TABULATIONS.items():

            def prepare(variables=variables, kwargs=kwargs):
                result = api.tabulate_input(n_rows, None)
                return api.tabulate(result, variables, kwargs, None)

            cases.append(
                _case(
                    api,
                    scenario="tabulate",
                    name=f"format_{kind}",
                    description=f"str() of {_tabulation_call(variables, kwargs)}, "
                                f"{n_rows:,} records",
                    prepare=prepare,
                    setup=lambda tabulation: tabulation,
                    run=api.format_tabulation,
                    params={"rows": n_rows, "variables": list(variables), **kwargs},
                    default_repeats=3,
                    teardown=None,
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
