"""Deterministic, API-shaped generated data.

Everything here is a pure function of its arguments and ``SEED``: the same request
or size always yields the same bytes, so runs on different code are comparable.

The Census Data API answers a data or discovery query with a JSON list of lists of
strings, header row first: the requested columns, then one column per geography
level in the ``in`` clause, then the ``for`` level, for example::

    [["B01001_001E", "state", "county"], ["5321", "06", "001"], ...]
"""

import random
import zlib
from typing import Dict, List, Optional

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


def discovery_response(url: str, params: Dict[str, List[str]]) -> Optional[list]:
    """Answer ``get=NAME&for=<level>:*&in=<parents>`` with generated children."""
    level, codes = _split_for(params.get("for", []))
    if not level:
        return None
    parents = parse_geo_clause(params.get("in", []))
    if codes == "*":
        codes_list = child_codes(level, CHILDREN_PER_LEVEL.get(level, DEFAULT_CHILDREN))
    else:
        codes_list = codes.split(",")
    columns = [c for c in ",".join(params.get("get", [])).split(",") if c]
    header = columns + list(parents) + [level]
    rows = [header]
    for code in codes_list:
        row = []
        for column in columns:
            if column == "NAME":
                row.append(f"{level.title()} {code}, Generated State {parents.get('state', '')}")
            else:
                row.append(f"0000000US{''.join(parents.values())}{code}")
        rows.append(row + list(parents.values()) + [code])
    return rows


def data_response(url: str, params: Dict[str, List[str]]) -> Optional[list]:
    """Answer a data query with generated integer estimates.

    A wildcard ``for`` returns ``ROWS_PER_DATA_CALL`` rows; listed codes return one
    row each. Values depend only on the request, never on call order.
    """
    level, codes = _split_for(params.get("for", []))
    if not level:
        return None
    parents = parse_geo_clause(params.get("in", []))
    columns = [c for c in ",".join(params.get("get", [])).split(",") if c]
    rng = rng_for(url + repr(sorted(params.items())))
    if codes == "*":
        codes_list = child_codes(level, ROWS_PER_DATA_CALL)
    else:
        codes_list = codes.split(",")
    header = columns + list(parents) + [level]
    rows = [header]
    for code in codes_list:
        row = []
        for column in columns:
            if column == "NAME":
                row.append(f"{level.title()} {code}")
            elif column == "GEO_ID":
                row.append(f"1500000US{''.join(parents.values())}{code}")
            else:
                row.append(str(rng.randint(0, 5000)))
        rows.append(row + list(parents.values()) + [code])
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
