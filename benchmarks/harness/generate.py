"""Deterministic, API-shaped generated data.

Everything here is a pure function of its arguments and ``SEED``: the same request
or size always yields the same bytes, so runs on different code are comparable.

The Census Data API answers a data or discovery query with a JSON list of lists of
strings, header row first: the requested columns, then one column per geography
level in the ``in`` clause, then the ``for`` level, for example::

    [["B01001_001E", "state", "county"], ["5321", "06", "001"], ...]
"""

import json
import random
import zlib
from typing import Callable, Dict, List, Optional

from .fake_http import parse_geo_clause

SEED = 20261218

#: How many children of each level a generated discovery response lists.
CHILDREN_PER_LEVEL = {
    "state": 52,
    "county": 60,  # "a state of about 60 counties"
    "county subdivision": 8,
    "tract": 25,
    "block group": 3,
}
DEFAULT_CHILDREN = 5

#: Code width per level, as the API formats FIPS codes.
CODE_WIDTH = {"state": 2, "county": 3, "county subdivision": 5, "tract": 6, "block group": 1}

#: Summary level per level name, for generated ``GEO_ID`` values (which begin
#: with it: ``0500000US10001`` is a county).
SUMLEV = {"state": "040", "county": "050", "county subdivision": "060", "tract": "140",
          "block group": "150", "place": "160", "public use microdata area": "795"}

#: Rows a generated wildcard data response returns.
ROWS_PER_DATA_CALL = 10


def rng_for(text: str) -> random.Random:
    """A generator seeded from ``SEED`` and a text identity."""
    return random.Random(SEED ^ zlib.crc32(text.encode("utf-8")))


def child_codes(level: str, n: int) -> List[str]:
    """``n`` plausible codes for ``level``: odd numbers, as county FIPS codes are."""
    width = CODE_WIDTH.get(level, 5)
    if level == "block group":
        return [str(i + 1) for i in range(n)]
    if level == "tract":
        return [f"{(i + 1) * 100:0{width}d}" for i in range(n)]
    return [f"{2 * i + 1:0{width}d}" for i in range(n)]


def state_codes(n: int) -> List[str]:
    """The first ``n`` state FIPS codes (01, 02, 04, ...: the real gaps are kept)."""
    real = [1, 2, 4, 5, 6, 8, 9, 10, 11, 12, 13, 15, 16, 17, 18, 19, 20, 21, 22, 23,
            24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41,
            42, 44, 45, 46, 47, 48, 49, 50, 51, 53, 54, 55, 56, 72]
    return [f"{code:02d}" for code in real[:n]]


def _split_for(values: List[str]):
    level, _, codes = (values[0] if values else ":").partition(":")
    return level.strip(), codes


def _geo_positions(params: Dict[str, List[str]], for_count: Callable[[str], int]):
    """The geography columns of a reply and the codes of each row.

    Returns ``(names, rows)``: ``names`` are the ``in`` levels then the ``for``
    level, as the API orders its geography columns; ``rows`` the code tuples, one
    per reply row. A listed level (``county:001,003``) yields each code; a
    wildcard yields generated codes: the outermost wildcard ``for_count`` of them
    (``CHILDREN_PER_LEVEL`` / ``ROWS_PER_DATA_CALL``), every wildcard inside it
    one, so that ``for=block group:*&in=state:01 county:001 tract:*`` (as 1.0
    asks) has as many rows as ``for=block group:*&in=state:01&in=county:001``
    (as 0.x asks). A request whose only wildcard is the ``for`` level gets
    exactly the rows it always got.
    """
    level, codes = _split_for(params.get("for", []))
    if not level:
        return None, None
    parents = parse_geo_clause(params.get("in", []))
    names = list(parents) + [level]
    texts = list(parents.values()) + [codes]
    choices = []
    wildcard_seen = False
    for name, text in zip(names, texts):
        if text == "*":
            n = 1 if wildcard_seen else for_count(name)
            wildcard_seen = True
            choices.append(child_codes(name, n))
        else:
            choices.append(text.split(","))
    rows = [()]
    for options in choices:
        rows = [row + (code,) for row in rows for code in options]
    return names, rows


def discovery_response(url: str, params: Dict[str, List[str]]) -> Optional[list]:
    """Answer ``get=NAME&for=<level>:*&in=<parents>`` with generated children."""
    names, geo_rows = _geo_positions(
        params, lambda level: CHILDREN_PER_LEVEL.get(level, DEFAULT_CHILDREN))
    if names is None:
        return None
    level = names[-1]
    columns = [c for c in ",".join(params.get("get", [])).split(",") if c]
    rows = [columns + names]
    for codes in geo_rows:
        state = codes[names.index("state")] if "state" in names[:-1] else ""
        row = []
        for column in columns:
            if column == "NAME":
                row.append(f"{level.title()} {codes[-1]}, Generated State {state}")
            else:
                row.append(f"0000000US{''.join(codes)}")
        rows.append(row + list(codes))
    return rows


def data_response(url: str, params: Dict[str, List[str]]) -> Optional[list]:
    """Answer a data query with generated integer estimates.

    A wildcard returns ``ROWS_PER_DATA_CALL`` rows; listed codes return one row
    each. Values depend only on the request, never on call order.
    """
    names, geo_rows = _geo_positions(params, lambda level: ROWS_PER_DATA_CALL)
    if names is None:
        return None
    level = names[-1]
    columns = [c for c in ",".join(params.get("get", [])).split(",") if c]
    rng = rng_for(url + repr(sorted(params.items())))
    rows = [columns + names]
    for codes in geo_rows:
        row = []
        for column in columns:
            if column == "NAME":
                row.append(f"{level.title()} {codes[-1]}")
            elif column == "GEO_ID":
                row.append(f"{SUMLEV.get(level, '150')}0000US{''.join(codes)}")
            else:
                row.append(str(rng.randint(0, 5000)))
        rows.append(row + list(codes))
    return rows


# --- Responses built directly (convert_destring, tabulate) -------------------

AGG_INT_VARS = [f"B01001_{i:03d}E" for i in range(2, 12)]  # 10 integer estimates
AGG_FLOAT_VARS = ["B01002_001E", "B01002_002E"]  # 2 decimal estimates (median age)
AGG_VARS = AGG_INT_VARS + AGG_FLOAT_VARS  # 12 variables
AGG_GEO = ["state", "county", "tract", "block group"]


def _column(rng: random.Random, n: int, pool: List[str]) -> List[str]:
    return rng.choices(pool, k=n)


def aggregate_item(n_rows: int) -> Dict:
    """One ``get_data`` result item of block-group estimates, ``n_rows`` x 12 variables.

    Shaped exactly like an item of ``CenDatHelper.params`` after retrieval: the
    variable metadata (names, labels, types, attributes) plus ``schema`` and
    ``data``. Values are strings as the API sends them, including the ACS
    ``-666666666`` sentinel and occasional nulls.
    """
    rng = random.Random(SEED + n_rows)
    int_pool = [str(v) for v in range(0, 4000, 7)] + ["-666666666"]
    float_pool = [f"{v / 10:.1f}" for v in range(150, 650)] + ["-666666666.0"]
    columns = []
    for name in AGG_INT_VARS:
        col = _column(rng, n_rows, int_pool)
        for i in range(0, n_rows, 211):  # a sprinkling of nulls
            col[i] = None
        columns.append(col)
    for name in AGG_FLOAT_VARS:
        columns.append(_column(rng, n_rows, float_pool))
    states = _column(rng, n_rows, state_codes(52))
    counties = _column(rng, n_rows, child_codes("county", 60))
    tracts = _column(rng, n_rows, child_codes("tract", 25))
    groups = _column(rng, n_rows, ["1", "2", "3"])
    columns += [states, counties, tracts, groups]
    data = [list(row) for row in zip(*columns)]
    return {
        "product": "ACS 5-Year Detailed Tables (2023/acs/acs5)",
        "vintage": [2023],
        "sumlev": "150",
        "desc": "block group",
        "requires": ["state", "county", "tract"],
        "wildcard": ["county", "tract"],
        "optionalWithWCFor": "tract",
        "names": list(AGG_VARS),
        "labels": [f"Estimate!!Total:!!Generated {i}" for i in range(len(AGG_VARS))],
        "values": ["N/A"] * len(AGG_VARS),
        "types": ["int"] * len(AGG_INT_VARS) + ["float"] * len(AGG_FLOAT_VARS),
        "attributes": [f"{v}A,{v[:-1]}M,{v[:-1]}MA" for v in AGG_VARS],
        "url": "https://api.census.gov/data/2023/acs/acs5",
        "is_microdata": False,
        "schema": AGG_VARS + AGG_GEO,
        "data": data,
    }


MICRO_VARS = ["SEX", "RAC1P", "MAR", "AGEP", "PWGTP"]
MICRO_GEO = ["state", "public use microdata area"]


def microdata_item(n_rows: int) -> Dict:
    """One ACS PUMS-shaped result item: person records with a few categorical
    variables (SEX, RAC1P, MAR), age (AGEP) and the person weight (PWGTP)."""
    rng = random.Random(SEED + 7 * n_rows)
    columns = [
        _column(rng, n_rows, ["1", "2"]),
        _column(rng, n_rows, [str(v) for v in range(1, 10)]),
        _column(rng, n_rows, [str(v) for v in range(1, 6)]),
        _column(rng, n_rows, [str(v) for v in range(0, 96)]),
        _column(rng, n_rows, [str(v) for v in range(1, 400)]),
        _column(rng, n_rows, ["10"]),
        _column(rng, n_rows, [f"{v:05d}" for v in (100, 200, 300, 400, 500)]),
    ]
    data = [list(row) for row in zip(*columns)]
    return {
        "product": "2022 American Community Survey: 1-Year Estimates - Public Use "
        "Microdata Sample (2022/acs/acs1/pums)",
        "vintage": [2022],
        "sumlev": "795",
        "desc": "public use microdata area",
        "requires": ["state"],
        "wildcard": None,
        "optionalWithWCFor": None,
        "names": list(MICRO_VARS),
        "labels": ["Sex", "Recoded detailed race code", "Marital status", "Age",
                   "Person's weight"],
        "values": ["N/A"] * len(MICRO_VARS),
        "types": ["int"] * len(MICRO_VARS),
        "attributes": ["N/A"] * len(MICRO_VARS),
        "url": "https://api.census.gov/data/2022/acs/acs1/pums",
        "is_microdata": True,
        "schema": MICRO_VARS + MICRO_GEO,
        "data": data,
    }


# --- The same rows, served as replies (the 1.0 side builds its result by a run) ----

#: Rows per reply when a generated table is served to a client that fetches it:
#: block groups in chunks of this many per state, PUMS records likewise.
AGG_ROWS_PER_STATE = 10_000
MICRO_ROWS_PER_STATE = 25_000


def _chunks(n_rows: int, per_state: int) -> List[tuple]:
    """``(state, start, stop)`` for each state's share of ``n_rows`` rows."""
    states = state_codes(52)
    needed = -(-n_rows // per_state)
    if needed > len(states):
        raise ValueError(f"{n_rows:,} rows need {needed} states of {per_state:,} rows; "
                         f"there are {len(states)}")
    return [(states[i], i * per_state, min(n_rows, (i + 1) * per_state))
            for i in range(needed)]


def aggregate_table(n_rows: int) -> Dict:
    """The rows of ``aggregate_item(n_rows)`` as replies to a fetch, by state.

    The 12 variables' values are the same strings, in the same order. The
    geography is rewritten so that it is what a reply to
    ``for=block group:*&in=state:SS county:* tract:*`` holds: every row of a
    state's reply is in that state, and no block group appears twice.
    Returns ``{"variables": [...], "states": [...], "by_state": {state: rows}}``
    where each row is the 12 values then county, tract, block group.
    """
    item = aggregate_item(n_rows)
    width = len(AGG_VARS)
    by_state: Dict[str, list] = {}
    for state, start, stop in _chunks(n_rows, AGG_ROWS_PER_STATE):
        rows = []
        for j, row in enumerate(item["data"][start:stop]):
            county = f"{2 * (j // 9000) + 1:03d}"
            tract = f"{(j // 3) % 3000 + 1:04d}00"
            rows.append(row[:width] + [county, tract, str(j % 3 + 1)])
        by_state[state] = rows
    return {"variables": list(AGG_VARS), "states": list(by_state), "by_state": by_state}


def microdata_table(n_rows: int) -> Dict:
    """The rows of ``microdata_item(n_rows)`` as replies to a fetch, by state
    (``for=public use microdata area:*&in=state:SS``): the five variables'
    values unchanged, each row's state the state asked for."""
    item = microdata_item(n_rows)
    width = len(MICRO_VARS)
    by_state: Dict[str, list] = {}
    for state, start, stop in _chunks(n_rows, MICRO_ROWS_PER_STATE):
        by_state[state] = [row[:width] + [row[-1]] for row in item["data"][start:stop]]
    return {"variables": list(MICRO_VARS), "states": list(by_state), "by_state": by_state}


def table_handler(table: Dict, geo_after_state: List[str]):
    """A ``data`` handler serving ``table`` (``aggregate_table`` /
    ``microdata_table``): a request for the table's variables in one of its
    states is answered with that state's rows; anything else gets ``None``
    (an unexpected request)."""
    variables = table["variables"]

    def handler(url: str, params: Dict[str, List[str]]) -> Optional[list]:
        columns = [c for c in ",".join(params.get("get", [])).split(",") if c]
        level, codes = _split_for(params.get("for", []))
        parents = parse_geo_clause(params.get("in", []))
        state = parents.get("state")
        if sorted(columns) != sorted(variables) or state not in table["by_state"] or codes != "*":
            return None
        if list(parents)[1:] + [level] != geo_after_state:
            return None
        order = [variables.index(c) for c in columns]
        width = len(variables)
        header = columns + ["state"] + geo_after_state
        return [header] + [[row[i] for i in order] + [state] + row[width:]
                           for row in table["by_state"][state]]

    return handler


# --- Metadata the recordings lack -------------------------------------------------

ACS5_2023_URL = "https://api.census.gov/data/2023/acs/acs5"
PUMS_2022_URL = "https://api.census.gov/data/2022/acs/acs1/pums"


def _median_age(name: str, label: str) -> Dict:
    return {"concept": "Median Age by Sex", "group": "B01002", "label": label,
            "limit": 0, "predicateType": "float", "universe": "Total population",
            "attributes": f"{name}A,{name[:-1]}M,{name[:-1]}MA"}


def supplemented_metadata(metadata: Dict[str, object]) -> Dict[str, object]:
    """``metadata`` (recorded bodies by URL) with the variables the generated
    tables use and the recordings were trimmed of: group B01002 (median age,
    two decimal estimates) in ACS 5-year 2023, and RAC1P and MAR in ACS 1-year
    PUMS 2022, described as the real service describes them. A copy: the
    recorded bodies are not changed.

    Only the 1.0 side needs this, to fetch the tables it then converts and
    tabulates (1.0 checks every name against the metadata; 0.x builds those
    responses directly and never reads it).
    """
    out = json.loads(json.dumps(metadata))
    acs_vars = out[f"{ACS5_2023_URL}/variables.json"]["variables"]
    group = {}
    for name, label in (("B01002_001E", "Estimate!!Median age --!!Total:"),
                        ("B01002_002E", "Estimate!!Median age --!!Male")):
        acs_vars[name] = group[name] = _median_age(name, label)
    out[f"{ACS5_2023_URL}/groups/B01002.json"] = {"variables": group}
    out[f"{ACS5_2023_URL}/groups.json"]["groups"].append(
        {"description": "Median Age by Sex", "name": "B01002",
         "universe ": "Total population",
         "variables": f"{ACS5_2023_URL}/groups/B01002.json"})
    pums_vars = out[f"{PUMS_2022_URL}/variables.json"]["variables"]
    for name, label in (("RAC1P", "Recoded detailed race code"),
                        ("MAR", "Marital status")):
        pums_vars[name] = {"group": "N/A", "label": label, "limit": 0,
                           "predicateType": "int", "suggested-weight": "PWGTP"}
    return out
