"""Regression tests for fixes from the third independent review of this release (0.9.0).

* Listings: only the user's own ``list_*`` call makes a listing. An explicit
  setter leaves every listing as it was, a failed setter keeps its own
  listing, and a listing applies while the same set of products is selected
  (in any order) and, for variables, while its variables belong to the
  selected groups.
* Geometry planning: the wildcard list was cut once per ``within`` clause
  instead of once, and a level's TIGERweb filter held keys that do not apply
  to it.
* An explicit target on a summary level that shares its name with another
  level of the product, with a required parent missing, is refused rather than
  answered by the API for the other level.
* ``get_data`` locks are per helper object, whatever the class defines for
  equality and hashing.
* Failure records hold only plain data (sets, other objects, non-string keys),
  a short string loaded as a key does not make a geography code invalid, and
  a ``within`` key that is not a string is reported, not raised.

All tests are offline: ``FakeAPI`` serves the recordings under
``tests/unit/fixtures/`` unless a route answers a request itself.
"""

import copy
import gc
import json
import pickle
import threading

import pytest

from cendat import CenDatHelper

from conftest import HELPER_MODULE
from test_hotfix_failure_visibility import (
    ACS5,
    ACS5_URL,
    FAKE_KEY,
    FakeAPI,
    acs5_helper,
    data_reply,
    rows,
)
from test_hotfix_second_review import (
    ACS5_2022_URL,
    DE,
    PUMA,
    PUMS,
    PUMS_URL,
    RI,
    Switch,
    answer_data,
    data_calls,
    is_data,
    kinds,
    set_names,
)

METRO_PART = "metropolitan statistical area/micropolitan statistical area (or part)"
NO_VARIABLES = "No variables to set. Run `list_variables` first."
OTHER_SELECTION = (
    "The last `list_variables` result was made under a different product or group "
    "selection. Run `list_variables` again."
)


def helper(years=2023, pattern=ACS5):
    cdh = CenDatHelper(key=FAKE_KEY)
    assert cdh.list_products(years=years, patterns=pattern)
    cdh.set_products()
    return cdh


def gets(api, urls=(ACS5_URL, ACS5_2022_URL)):
    """The `get` of every data call sent, as sorted name lists."""
    return [sorted(p["get"].split(",")) for p in data_calls(api, urls)]


@pytest.fixture
def plan(monkeypatch):
    """Replace the two fetchers with recorders; return the captured plan."""
    captured = {"data": [], "geometry": []}

    def data_fetching(self, tasks=None, *args, **kwargs):
        captured["data"].extend(
            (url, dict(params), context["param_index"]) for url, params, context in tasks
        )
        for param in self.params:
            param["data"] = []

    def geometry_fetching(self, tasks, *args, **kwargs):
        captured["geometry"].extend(dict(task) for task in tasks)

    monkeypatch.setattr(CenDatHelper, "_data_fetching", data_fetching)
    monkeypatch.setattr(CenDatHelper, "_geometry_fetching", geometry_fetching)
    return captured


def for_in(captured):
    return sorted((p.get("for"), p.get("in")) for _, p, _ in captured["data"])


# --- A. Listings ------------------------------------------------------------------------


def test_explicit_set_variables_keeps_the_listing(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_geos("050")
    cdh.set_groups("B01001")
    listed = cdh.list_variables(to_dicts=False)
    assert len(listed) == 49
    cdh.set_variables("B01001_001E")
    assert cdh.get_data(within=DE).complete is True
    assert gets(api) == [["B01001_001E"]]
    cdh.set_variables()
    assert set_names(cdh) == sorted(listed)
    api.sent.clear()
    assert cdh.get_data(within=DE).complete is True
    assert gets(api) == [sorted(listed)]


def test_listing_made_with_groups_argument_is_set_after_set_groups(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_geos("050")
    cdh.list_variables(groups="B01001", patterns="^B01001_001E$", match_in="name")
    cdh.set_groups("B01001")
    cdh.set_variables()
    assert set_names(cdh) == ["B01001_001E"]
    response = cdh.get_data(within=DE)
    assert gets(api) == [["B01001_001E"]]
    assert response.complete is True and response.failures == []
    assert len(rows(response)) == 1


def test_geos_listing_survives_reselecting_the_same_products_in_another_order(monkeypatch, capsys, plan):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper(years=[2022, 2023])
    assert len(cdh.products) == 2
    cdh.list_geos(patterns="^state$")
    cdh.set_products([p["title"] for p in reversed(cdh.products)])
    cdh.set_geos()
    assert sorted((g["sumlev"], g["url"]) for g in cdh.geos) == [
        ("040", ACS5_2022_URL), ("040", ACS5_URL),
    ]
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(preview_only=True)
    assert response.failures == []
    assert cdh.n_calls == 2


def test_never_listed_variables_are_not_set_by_an_argumentless_call(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")  # B01001_001E set explicitly; nothing listed
    cdh.set_groups("B19013")
    capsys.readouterr()
    cdh.set_variables()
    assert NO_VARIABLES in capsys.readouterr().out
    assert "set_variables" in cdh._failed_setters
    response = cdh.get_data(within=DE)
    assert not [g for g in gets(api) if "B01001_001E" in g]
    assert response.complete is False
    assert kinds(response.failures) == ["failed_selection"]


def test_variables_listing_of_another_group_is_refused(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_geos("050")
    cdh.set_groups("B01001")
    assert cdh.list_variables()
    cdh.set_groups("B19013")
    capsys.readouterr()
    cdh.set_variables()
    assert OTHER_SELECTION in capsys.readouterr().out
    assert cdh.variables == [] and "set_variables" in cdh._failed_setters


def test_ungrouped_listing_survives_a_failed_set_groups(monkeypatch, capsys):
    def route(base, params):
        return data_reply(params) if base == PUMS_URL and "for" in params else None

    api = FakeAPI(monkeypatch, route)
    cdh = helper(years=2022, pattern=PUMS)
    cdh.set_geos("795")
    assert cdh.list_variables(patterns="^AGEP$", match_in="name")
    assert cdh.list_groups() == []
    cdh.set_groups()  # nothing to set: fails
    cdh.set_variables()
    assert set_names(cdh) == ["AGEP"]
    response = cdh.get_data(within={"state": "10", PUMA: "*"})
    assert [p["get"] for p in data_calls(api, (PUMS_URL,))] == ["AGEP"]
    assert response.complete is True


def test_geos_listing_of_other_products_is_refused(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper(years=[2022, 2023])
    titles = {p["url"]: p["title"] for p in cdh.products}
    cdh.set_products(titles[ACS5_URL])
    assert cdh.list_geos(patterns="^state$")
    cdh.set_products(titles[ACS5_2022_URL])
    capsys.readouterr()
    cdh.set_geos()
    assert "The last `list_geos` result was made under a different" in capsys.readouterr().out
    assert cdh.geos == [] and "set_geos" in cdh._failed_setters


def test_failed_explicit_setter_keeps_its_listing(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    listed = cdh.list_variables(patterns="^B01001_00[23]E$", match_in="name", to_dicts=False)
    assert listed == ["B01001_002E", "B01001_003E"]
    cdh.set_variables("TYPO")
    assert "set_variables" in cdh._failed_setters and cdh.variables == []
    cdh.set_variables()
    assert set_names(cdh) == listed
    api.sent.clear()
    response = cdh.get_data(within=DE)
    assert gets(api) == [listed]
    assert response.complete is True


def test_explicit_set_geos_leaves_no_listing_behind(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_geos("050")
    capsys.readouterr()
    cdh.set_geos()
    assert "No geos to set. Run `list_geos` first." in capsys.readouterr().out
    assert cdh.geos == [] and "set_geos" in cdh._failed_setters


@pytest.mark.parametrize(
    "listing, explicit, attribute, expected",
    [
        (lambda c: c.list_geos(patterns="^state$"), lambda c: c.set_geos("050"),
         "geos", lambda c: sorted({g["sumlev"] for g in c.geos}) == ["040"]),
        (lambda c: c.list_groups(patterns="^B19013$", match_in="name"),
         lambda c: c.set_groups("B01001"),
         "groups", lambda c: [g["name"] for g in c.groups] == ["B19013"]),
        (lambda c: c.list_variables(patterns="^B19013_001E$", match_in="name"),
         lambda c: c.set_variables("B01001_001E"),
         "variables", lambda c: set_names(c) == ["B19013_001E"]),
    ],
    ids=["geos", "groups", "variables"],
)
def test_explicit_setter_leaves_the_users_listing(monkeypatch, capsys, listing, explicit, attribute, expected):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    assert listing(cdh)
    explicit(cdh)
    getattr(cdh, f"set_{attribute}")()
    assert expected(cdh)


def test_explicit_set_products_leaves_the_products_listing(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    listed = cdh.list_products(years=2023, patterns=ACS5)
    other = cdh.list_products(years=2022, patterns=ACS5)
    assert len(listed) == 1 and len(other) == 1
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products(other[0]["title"])
    cdh.set_products("No such product (2099/none/none)")  # fails: keeps the listing
    cdh.set_products()
    assert [p["url"] for p in cdh.products] == [ACS5_URL]


def test_group_mode_with_a_group_selected_for_one_product_only(monkeypatch, capsys):
    switch = Switch(f"{ACS5_2022_URL}/groups.json", on=True)
    api = FakeAPI(monkeypatch, switch)
    cdh = helper(years=[2022, 2023])
    cdh.set_geos("050")
    assert cdh.list_groups(patterns="^B19013$", match_in="name", to_dicts=False) == ["B19013"]
    switch.on = False  # 2022 has the group too, but only 2023's was listed
    cdh.set_groups()
    assert [(g["url"], g["name"]) for g in cdh.groups] == [(ACS5_URL, "B19013")]
    capsys.readouterr()
    response = cdh.get_data(within=DE)
    assert "different product or group selection" not in capsys.readouterr().out
    assert [p["get"] for p in data_calls(api)] == ["group(B19013)"]
    assert [b for b, p, _ in api.sent if is_data(b, p)] == [ACS5_URL]
    assert kinds(response.failures) == ["product_not_covered"]


# --- B. Geometry planning -----------------------------------------------------------------


def test_every_clause_keeps_its_wildcards_with_geometry(monkeypatch, capsys, plan):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("150")
    cdh.get_data(within={"state": "44", "county": ["001", "007"]}, include_geometry=True)
    assert cdh.n_calls == 2
    assert for_in(plan) == [
        ("block group:*", "state:44 county:001 tract:*"),
        ("block group:*", "state:44 county:007 tract:*"),
    ]
    assert sorted(t["where_clause"] for t in plan["geometry"]) == [
        "STATE IN ('44') AND COUNTY IN ('001')",
        "STATE IN ('44') AND COUNTY IN ('007')",
    ]


def test_second_clause_is_planned_as_the_first(monkeypatch, capsys, plan):
    FakeAPI(monkeypatch, answer_data)
    for within in ({"state": "44", "county": "007"}, {"state": "44", "county": ["001", "007"]}):
        plan["data"].clear()
        cdh = acs5_helper("150")
        cdh.get_data(within=within, include_geometry=True)
        assert ("block group:*", "state:44 county:007 tract:*") in for_in(plan)
        assert all(p["in"].endswith("tract:*") for _, p, _ in plan["data"])


def test_geometry_filter_holds_only_the_keys_of_its_level(monkeypatch, capsys, plan):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(["040", "050"])
    cdh.get_data(within={"state": "10", "county": "001"}, include_geometry=True)
    assert for_in(plan) == [("county:001", "state:10"), ("state:10", None)]
    assert sorted((t["layer_id"], t["where_clause"]) for t in plan["geometry"]) == [
        (80, "STATE IN ('10')"),
        (82, "STATE IN ('10') AND COUNTY IN ('001')"),
    ]


# --- C. An explicit target on a level that shares its name --------------------------------


def test_explicit_target_on_a_shared_name_level_without_its_parents_is_refused(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("322")
    capsys.readouterr()
    response = cdh.get_data(within={"state": "10", "county": "*"})
    out = capsys.readouterr().out
    assert data_calls(api) == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["kind"] == "invalid_scope" and failure["sumlev"] == "322"
    assert METRO_PART in failure["reason"] and "322" in failure["reason"]
    assert "leave 'county' out" in failure["reason"]
    assert "shares its name" in out


def test_shared_name_level_without_an_explicit_target_still_looks_up_parents(monkeypatch, capsys, plan):
    def route(base, params):
        if base == ACS5_URL and params.get("get") == "NAME":
            assert params == {"get": "NAME", "for": f"{METRO_PART}:*", "in": "state:10"}
            return 200, [["NAME", "state", METRO_PART], ["Dover", "10", "20100"]]
        return answer_data(base, params)

    FakeAPI(monkeypatch, route)
    response = acs5_helper("322").get_data(within=DE)
    assert for_in(plan) == [("county:*", f"state:10 {METRO_PART}:20100")]
    assert response.failures == []


@pytest.mark.parametrize(
    "within, expected",
    [({"state": "10", "county": "*"}, ("county:*", "state:10")), ({"county": "*"}, ("county:*", None))],
)
def test_county_level_050_with_an_explicit_target_is_unchanged(monkeypatch, capsys, plan, within, expected):
    FakeAPI(monkeypatch, answer_data)
    response = acs5_helper("050").get_data(within=within)
    assert for_in(plan) == [expected]
    assert response.failures == []


def test_050_and_322_with_an_explicit_target(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(["050", "322"])
    response = cdh.get_data(within={"state": "10", "county": "*"})
    assert [(p["for"], p["in"]) for p in data_calls(api)] == [("county:*", "state:10")]
    by_level = {item["sumlev"]: item for item in response._data}
    assert len(by_level["050"]["data"]) == 1
    assert not by_level["322"].get("data")
    [failure] = response.failures
    assert (failure["kind"], failure["sumlev"]) == ("invalid_scope", "322")


def test_050_and_322_without_an_explicit_target_each_plan_their_own(monkeypatch, capsys, plan):
    def route(base, params):
        if base == ACS5_URL and params.get("get") == "NAME":
            return 200, [["NAME", "state", METRO_PART], ["Dover", "10", "20100"]]
        return answer_data(base, params)

    FakeAPI(monkeypatch, route)
    response = acs5_helper(["050", "322"]).get_data(within=DE)
    assert response.failures == []
    sumlevs = [item["sumlev"] for item in response._data]
    planned = sorted((sumlevs[i], p["for"], p["in"]) for _, p, i in plan["data"])
    assert planned == [
        ("050", "county:*", "state:10"),
        ("322", "county:*", f"state:10 {METRO_PART}:20100"),
    ]


def test_shared_names_are_kept_off_the_dicts_users_see(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    geos = cdh.list_geos(to_dicts=True)
    assert all(set(g) == {"sumlev", "desc", "product", "vintage", "requires", "wildcard",
                          "optionalWithWCFor", "url"} for g in geos)
    assert "county" in cdh._shared_level_names[ACS5_URL]
    assert "state" not in cdh._shared_level_names[ACS5_URL]


# --- D. One lock per helper object --------------------------------------------------------


class SameEverywhere(CenDatHelper):
    def __eq__(self, other):
        return isinstance(other, SameEverywhere)

    def __hash__(self):
        return 7


class Unhashable(CenDatHelper):
    def __eq__(self, other):
        return self is other


def ready(cls):
    cdh = cls(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    return cdh


@pytest.mark.parametrize("cls", [SameEverywhere, Unhashable], ids=["equal-and-hash-equal", "unhashable"])
@pytest.mark.parametrize("other", [False, True], ids=["same-helper", "second-helper"])
def test_nested_get_data_is_refused_only_on_the_same_helper(monkeypatch, capsys, cls, other):
    inner = {}
    helpers = {}

    def route(base, params):
        if is_data(base, params) and "response" not in inner:
            target = helpers["second"] if other else helpers["first"]
            inner["response"] = target.get_data(within=RI, preview_only=True)
            inner["n_calls"] = target.n_calls
        return answer_data(base, params)

    FakeAPI(monkeypatch, route)
    helpers["first"] = ready(cls)
    helpers["second"] = ready(cls)
    outer = {}
    thread = threading.Thread(
        target=lambda: outer.setdefault("r", helpers["first"].get_data(within=DE)), daemon=True
    )
    thread.start()
    thread.join(5)
    assert not thread.is_alive()
    if other:
        assert inner["response"].failures == [] and inner["n_calls"] == 1
    else:
        assert kinds(inner["response"].failures) == ["reentrant_call"]
    assert outer["r"].complete is True


def test_each_helper_object_has_its_own_lock():
    one, two = SameEverywhere(), SameEverywhere()
    assert one == two and hash(one) == hash(two)
    assert HELPER_MODULE._retrieval_lock(one) is HELPER_MODULE._retrieval_lock(one)
    assert HELPER_MODULE._retrieval_lock(one) is not HELPER_MODULE._retrieval_lock(two)
    three = Unhashable()
    assert HELPER_MODULE._retrieval_lock(three) is HELPER_MODULE._retrieval_lock(three)
    assert HELPER_MODULE._retrieval_lock(three) is not HELPER_MODULE._retrieval_lock(Unhashable())
    assert not hasattr(HELPER_MODULE, "_unhashable_retrieval_lock")


def test_lock_entry_goes_when_its_helper_does():
    cdh = Unhashable()
    key = id(cdh)
    HELPER_MODULE._retrieval_lock(cdh)
    assert key in HELPER_MODULE._retrieval_locks
    del cdh
    gc.collect()
    assert key not in HELPER_MODULE._retrieval_locks


def test_lock_is_not_stored_on_the_helper_and_copies_get_their_own(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = ready(Unhashable)
    lock = HELPER_MODULE._retrieval_lock(cdh)
    assert lock not in vars(cdh).values()
    clone = copy.deepcopy(cdh)
    restored = pickle.loads(pickle.dumps(cdh))
    assert HELPER_MODULE._retrieval_lock(clone) is not lock
    assert HELPER_MODULE._retrieval_lock(restored) is not lock
    assert clone.get_data(within=DE).complete is True
    assert restored.get_data(within=RI).complete is True


# --- E. Plain failure records, short keys, odd `within` keys ------------------------------


MARK = "a1b2c3d4e5" * 4


def test_a_set_of_codes_is_redacted_in_the_failure_records(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    monkeypatch.setattr(HELPER_MODULE, "_loaded_keys", set(HELPER_MODULE._loaded_keys))
    cdh = acs5_helper("050")
    cdh.load_key(MARK)
    response = cdh.get_data(within={"state": {MARK}}, preview_only=True)
    assert kinds(response.failures) == ["invalid_scope"]
    assert MARK not in json.dumps(response.failures)
    assert MARK not in capsys.readouterr().out
    assert response.failures[0]["params"]["within"] == {"state": ["[REDACTED]"]}


class Opaque:
    def __repr__(self):
        return f"Opaque({MARK})"


def test_failure_records_hold_only_plain_data(monkeypatch):
    monkeypatch.setattr(HELPER_MODULE, "_loaded_keys", set(HELPER_MODULE._loaded_keys) | {MARK})
    value = {
        "within": {"state": frozenset({"10", MARK}), 0: (Opaque(), None, 1.5, True)},
        ("a", 1): {MARK, "b"},
    }
    clean = HELPER_MODULE._redact_deep(value)
    assert clean == {
        "within": {
            "state": ["10", "[REDACTED]"],  # set items in the order of their repr
            "0": ["Opaque([REDACTED])", None, 1.5, True],
        },
        "('a', 1)": ["[REDACTED]", "b"],
    }
    assert json.loads(json.dumps(clean, sort_keys=True)) == clean


def test_a_short_string_loaded_as_a_key_does_not_invalidate_a_code(monkeypatch, capsys):
    monkeypatch.setattr(HELPER_MODULE, "_loaded_keys", set(HELPER_MODULE._loaded_keys))
    FakeAPI(monkeypatch)
    CenDatHelper().load_key("10")
    assert HELPER_MODULE._is_geo_code("10")
    response = acs5_helper("050").get_data(within=DE, include_geometry=True)
    assert response.failures == [] and response.complete is True
    assert len(rows(response)) == 3
    assert len(response._data[0]["geometry"]) == 3


def test_a_long_loaded_key_is_still_not_a_code(monkeypatch):
    monkeypatch.setattr(HELPER_MODULE, "_loaded_keys", set(HELPER_MODULE._loaded_keys))
    HELPER_MODULE._remember_key("ABCDEFGH12")
    assert not HELPER_MODULE._is_geo_code("abcdefgh12")
    assert HELPER_MODULE._is_geo_code("ABCDEFGH13")


@pytest.mark.parametrize("bad_key", [0, None, ("county",), 1.5])
def test_a_within_key_that_is_not_a_string_is_an_invalid_scope(monkeypatch, capsys, bad_key):
    FakeAPI(monkeypatch, answer_data)
    response = acs5_helper("050").get_data(
        within=[{"state": "10", bad_key: "001"}, {"state": "10", "nonsense": "1"}],
        preview_only=True,
    )
    assert kinds(response.failures) == ["invalid_scope", "invalid_scope"]
    for failure in response.failures:
        assert all(isinstance(k, str) for k in failure["params"]["within"])
    json.dumps(response.failures, sort_keys=True)


def test_describe_groups_with_a_name_that_is_not_a_string(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.describe_groups([0])
    assert "No variables found for the specified group(s): 0" in capsys.readouterr().out
