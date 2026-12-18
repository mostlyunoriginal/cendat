"""Characterization tests: which API calls does ``get_data`` plan today?

Each case drives the public API (``list_products``, ``set_products``,
``set_geos``, ``set_variables`` or ``set_groups``, ``get_data``) against the
recorded responses, then captures what ``get_data`` hands to its two fetchers:

* the data-API calls given to ``_data_fetching`` (URL, params, param index);
* the TIGERweb tasks given to ``_geometry_fetching``.

The fetchers themselves are replaced, so no data is downloaded. The captured
plan is sorted into a deterministic order and compared with
``tests/unit/snapshots/planned_calls/<case>.json``. Run
``pytest tests/unit/test_planned_calls.py --update-snapshots`` to rewrite the
snapshots after an intended change, and review the diff.

These tests pin today's behaviour, defects included; comments name the finding
IDs from PLAN.md where a pinned behaviour is a known defect.
"""

import difflib
import json
from pathlib import Path

import pytest

from cendat import CenDatHelper

SNAPSHOT_DIR = Path(__file__).parent / "snapshots" / "planned_calls"

ACS5 = r"/acs/acs5\)$"
PUMS = r"/acs/acs1/pums\)$"
DHC = r"/dec/dhc\)$"

DE = {"state": "10"}
RI = {"state": "44"}

# Each case: years and title pattern for list_products, geos for set_geos,
# exactly one of variables / group, and the get_data keyword arguments.
CASES = {
    "01_acs5_2023_states_us": dict(
        years=2023, pattern=ACS5, geos="040", variables="B01001_001E",
        get_data=dict(within="us"),
    ),
    "02_acs5_2023_counties_us": dict(
        years=2023, pattern=ACS5, geos="050", variables="B01001_001E",
        get_data=dict(within="us"),
    ),
    "03_acs5_2023_counties_de": dict(
        years=2023, pattern=ACS5, geos="050", variables="B01001_001E",
        get_data=dict(within=DE),
    ),
    "04_acs5_2023_counties_de_ri": dict(
        years=2023, pattern=ACS5, geos="050", variables="B01001_001E",
        get_data=dict(within={"state": ["10", "44"]}),
    ),
    "05_acs5_2023_specific_counties": dict(
        years=2023, pattern=ACS5, geos="050", variables="B01001_001E",
        get_data=dict(within={"state": "10", "county": ["001", "003"]}),
    ),
    "06_acs5_2023_tracts_de": dict(
        years=2023, pattern=ACS5, geos="140", variables="B01001_001E",
        get_data=dict(within=DE),
    ),
    "07_acs5_2023_tracts_de_county": dict(
        years=2023, pattern=ACS5, geos="140", variables="B01001_001E",
        get_data=dict(within={"state": "10", "county": "003"}),
    ),
    "08_acs5_2023_block_groups_de": dict(
        years=2023, pattern=ACS5, geos="150", variables="B01001_001E",
        get_data=dict(within=DE),
    ),
    "09_acs5_2023_places_ri": dict(
        years=2023, pattern=ACS5, geos="160", variables="B01001_001E",
        get_data=dict(within=RI),
    ),
    "10_acs5_2023_county_subdivisions_ri": dict(
        years=2023, pattern=ACS5, geos="060", variables="B01001_001E",
        get_data=dict(within=RI),
    ),
    "11_acs5_2022_2023_counties_de": dict(
        years=[2022, 2023], pattern=ACS5, geos="050", variables="B01001_001E",
        get_data=dict(within=DE),
    ),
    "12_acs5_2023_group_b19013_counties_de": dict(
        years=2023, pattern=ACS5, geos="050", group="B19013",
        get_data=dict(within=DE),
    ),
    # Attribute names come from a set, so their order in `get` varies from
    # run to run (F07-adjacent nondeterminism; see _stable_get).
    "13_acs5_2023_counties_de_names_geoids_attributes": dict(
        years=2023, pattern=ACS5, geos="050", variables="B01001_001E",
        get_data=dict(
            within=DE, include_names=True, include_geoids=True,
            include_attributes=True,
        ),
    ),
    "14_dhc_2020_counties_us": dict(
        years=2020, pattern=DHC, geos="050", variables="H9_001N",
        get_data=dict(within="us"),
    ),
    # Microdata needs the target geography inside the `within` dict today.
    "15_pums_2022_pumas_de": dict(
        years=2022, pattern=PUMS, geos="795", variables=["AGEP", "SEX", "PWGTP"],
        get_data=dict(within={"state": "10", "public use microdata area": "*"}),
    ),
    "16_acs5_2023_counties_de_geometry": dict(
        years=2023, pattern=ACS5, geos="050", variables="B01001_001E",
        get_data=dict(within=DE, include_geometry=True),
    ),
    "17_acs5_2023_tracts_mixed_within": dict(
        years=2023, pattern=ACS5, geos="140", variables="B01001_001E",
        get_data=dict(within=[DE, {"state": "44", "county": "007"}]),
    ),
    # Geometry drops the first wildcard level, so the counties of Delaware
    # are discovered and queried one by one.
    "18_acs5_2023_tracts_de_geometry": dict(
        years=2023, pattern=ACS5, geos="140", variables="B01001_001E",
        get_data=dict(within=DE, include_geometry=True),
    ),
    # F08: the wildcard list is re-sliced once per `within` clause, so the
    # second clause (Rhode Island) loses the tract wildcard as well and
    # discovers tracts county by county, while Delaware keeps `tract:*`.
    "19_acs5_2023_block_groups_de_ri_geometry": dict(
        years=2023, pattern=ACS5, geos="150", variables="B01001_001E",
        get_data=dict(within=[DE, RI], include_geometry=True),
    ),
}


def _stable_get(get, params):
    """Return ``get`` with the attribute names sorted.

    ``get_data(include_attributes=True)`` appends attribute names from a set,
    so their order is not stable between runs. The non-attribute prefix keeps
    its exact order.
    """
    attributes = {
        name
        for param in params
        for entry in param.get("attributes") or []
        if entry and entry != "N/A"
        for name in entry.split(",")
    }
    items = get.split(",")
    head = [item for item in items if item not in attributes]
    tail = sorted(item for item in items if item in attributes)
    return ",".join(head + tail)


@pytest.fixture
def capture_plan(monkeypatch):
    """Replace the two fetchers with recorders; return the captured plan."""
    plan = {"data_calls": [], "geometry_tasks": []}

    def fake_data_fetching(self, tasks=None, *args, **kwargs):
        for url, params, context in tasks:
            assert "key" not in params
            params = dict(params)
            params["get"] = _stable_get(params["get"], self.params)
            plan["data_calls"].append(
                {"url": url, "params": params, "param_index": context["param_index"]}
            )
        for param in self.params:
            param["data"] = []

    def fake_geometry_fetching(self, tasks, *args, **kwargs):
        plan["geometry_tasks"].extend(dict(task) for task in tasks)

    monkeypatch.setattr(CenDatHelper, "_data_fetching", fake_data_fetching)
    monkeypatch.setattr(CenDatHelper, "_geometry_fetching", fake_geometry_fetching)
    return plan


def _sorted(items):
    return sorted(items, key=lambda item: json.dumps(item, sort_keys=True))


def run_case(case):
    """Drive the public API for one case and return the helper."""
    cdh = CenDatHelper()
    products = cdh.list_products(years=case["years"], patterns=case["pattern"])
    assert products, f"no product matched {case['pattern']!r}"
    cdh.set_products()
    cdh.set_geos(case["geos"])
    if "group" in case:
        cdh.set_groups(case["group"])
    else:
        cdh.set_variables(case["variables"])
    cdh.get_data(**case["get_data"])
    return cdh


@pytest.mark.parametrize("name", sorted(CASES))
def test_planned_calls(name, replay_http, capture_plan, request):
    cdh = run_case(CASES[name])
    actual = {
        "case": name,
        "n_calls": cdh.n_calls,
        "data_calls": _sorted(capture_plan["data_calls"]),
        "geometry_tasks": _sorted(capture_plan["geometry_tasks"]),
    }
    actual_text = json.dumps(actual, indent=1, sort_keys=True) + "\n"
    path = SNAPSHOT_DIR / f"{name}.json"

    if request.config.getoption("--update-snapshots", default=False):
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(actual_text, encoding="utf-8")
        return

    assert path.exists(), f"Missing snapshot {path.name}; run with --update-snapshots."
    expected_text = path.read_text(encoding="utf-8")
    if actual_text != expected_text:
        diff = "".join(
            difflib.unified_diff(
                expected_text.splitlines(keepends=True),
                actual_text.splitlines(keepends=True),
                fromfile=f"snapshot/{path.name}",
                tofile="actual",
            )
        )
        pytest.fail(f"Planned calls differ from the snapshot:\n{diff}", pytrace=False)
