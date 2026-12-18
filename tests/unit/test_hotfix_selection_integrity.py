"""Regression tests for selection and scope integrity, fixed in 0.9.0.

These close findings 2, 4, 5, 7 and 8 of the first independent review of this
release:

* R2: a product whose metadata could not be fetched (or was not what it should
  be) dropped out of the selection without a word, and the response claimed to
  be complete; names given to a setter that matched nothing likewise. Group
  mode matched variables to groups by list position (``IndexError``) and could
  reuse the variable metadata of an earlier run.
* R4: an empty or missing code in a ``within`` dict became a wildcard or made
  the clause vanish; ``within=[]`` planned a nationwide query; overlapping
  clauses returned the same aggregate row twice.
* R5: an error exit of a ``list_*`` method, or a failed explicit setter, left a
  filtered cache behind that a later argument-less setter picked up; a setter
  that raised was not marked as failed; a refused run left ``n_calls`` behind.
* R8: a failed ``set_groups`` blocked a later, valid variable query.
* R7: two ``get_data`` calls on one helper ran at the same time and mixed
  their results and failures.
* Compatibility: ``CenDatResponse.__init__`` keeps the signature it has on
  ``main``.

All tests are offline (``FakeAPI`` serves the recordings under
``tests/unit/fixtures/`` unless a route answers a request itself).
"""

import copy
import inspect
import pickle
import threading

import pytest

from cendat import CenDatHelper, CenDatResponse

from test_hotfix_failure_visibility import (
    ACS5,
    ACS5_URL,
    FAKE_KEY,
    FakeAPI,
    acs5_helper,
    assert_failures_clean,
    data_reply,
    rows,
)

ACS5_2022_URL = "https://api.census.gov/data/2022/acs/acs5"
ACS5_URLS = (ACS5_2022_URL, ACS5_URL)
PUMS = r"/acs/acs1/pums\)$"
PUMS_URL = "https://api.census.gov/data/2022/acs/acs1/pums"
DE = {"state": "10"}
RI = {"state": "44"}
PUMA = "public use microdata area"


# --- Helpers ------------------------------------------------------------------------


def is_data(base, params, urls=ACS5_URLS):
    return base in urls and "get" in params and params.get("get") != "NAME"


def answer_data(base, params):
    return data_reply(params) if is_data(base, params) else None


def data_calls(api, urls=ACS5_URLS):
    return [(b, p) for b, p, _ in api.sent if is_data(b, p, urls)]


def two_vintage_helper(geos="050", variables="B01001_001E", group=None):
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=[2022, 2023], patterns=ACS5)
    cdh.set_products()
    assert len(cdh.products) == 2
    cdh.set_geos(geos)
    if group is not None:
        cdh.set_groups(group)
    else:
        cdh.set_variables(variables)
    return cdh


def vintages_with_rows(response):
    return sorted({item["vintage"][0] for item in response._data if item.get("data")})


def planning(response, kind=None):
    return [
        f for f in response.failures
        if f["stage"] == "planning" and (kind is None or f["kind"] == kind)
    ]


class Switch:
    """A route that fails one metadata endpoint while `on` is true."""

    def __init__(self, url, reply=(503, "Service Unavailable"), on=True):
        self.url = url
        self.reply = reply
        self.on = on

    def __call__(self, base, params):
        if self.on and base == self.url:
            return self.reply
        return answer_data(base, params)


# --- R2: metadata failures survive into the run ---------------------------------------


@pytest.mark.parametrize(
    "endpoint, group",
    [("variables", None), ("geography", None), ("groups", "B01001")],
    ids=["variables", "geography", "groups-in-group-mode"],
)
def test_failed_metadata_for_one_vintage_is_recorded(monkeypatch, capsys, endpoint, group):
    switch = Switch(f"{ACS5_2022_URL}/{endpoint}.json")
    api = FakeAPI(monkeypatch, switch)
    cdh = two_vintage_helper(group=group)
    response = cdh.get_data(within=DE)

    assert vintages_with_rows(response) == [2023]
    assert not [b for b, _ in data_calls(api) if b == ACS5_2022_URL]
    assert response.complete is False
    [failure] = planning(response, "product_not_covered")
    assert failure["vintage"] == [2022]
    assert "2022/acs/acs5" in failure["product"]
    assert endpoint in failure["reason"] or endpoint in (failure["url"] or "")
    assert cdh.failures == response.failures
    assert_failures_clean(response.failures)

    # Cleared once that endpoint is fetched successfully for that product.
    switch.on = False
    if endpoint == "geography":
        cdh.set_geos("050")
    elif endpoint == "groups":
        cdh.set_groups(group)
    else:
        cdh.set_variables("B01001_001E")
    again = cdh.get_data(within=DE)
    assert vintages_with_rows(again) == [2022, 2023]
    assert again.complete is True


def test_failed_metadata_is_cleared_by_set_products(monkeypatch, capsys):
    FakeAPI(monkeypatch, Switch(f"{ACS5_2022_URL}/variables.json"))
    cdh = two_vintage_helper()
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within=DE)
    assert vintages_with_rows(response) == [2023]
    assert response.complete is True


def test_group_mode_with_a_failed_variables_fetch_is_recorded(monkeypatch, capsys):
    switch = Switch(f"{ACS5_2022_URL}/variables.json", on=False)
    FakeAPI(monkeypatch, switch)
    cdh = two_vintage_helper(group="B01001")  # variables.json not fetched yet
    switch.on = True
    response = cdh.get_data(within=DE)  # IndexError before the fix

    assert vintages_with_rows(response) == [2023]
    assert response.complete is False
    [failure] = planning(response, "product_not_covered")
    assert failure["vintage"] == [2022]
    for item in response._data:
        assert item["vintage"] == [int(item["url"].split("/")[4])]
        assert all(name.startswith("B01001") for name in item["names"])


def test_group_mode_does_not_reuse_metadata_from_an_earlier_run(monkeypatch, capsys):
    switch = Switch(f"{ACS5_URL}/variables.json", on=False)
    api = FakeAPI(monkeypatch, switch)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_groups("B19013")
    preview = cdh.get_data(within=DE, preview_only=True)
    assert preview.complete is True and cdh.n_calls == 1

    switch.on = True
    response = cdh.get_data(within=DE)
    assert data_calls(api) == []
    assert rows(response) == []
    assert response.complete is False
    assert planning(response, "product_not_covered")


def test_variables_that_are_a_list_are_treated_as_unavailable(monkeypatch, capsys):
    FakeAPI(monkeypatch, Switch(f"{ACS5_2022_URL}/variables.json", reply=(200, {"variables": []})))
    cdh = two_vintage_helper()  # AttributeError before the fix
    response = cdh.get_data(within=DE)
    assert vintages_with_rows(response) == [2023]
    assert response.complete is False
    [failure] = planning(response, "product_not_covered")
    assert failure["vintage"] == [2022]
    assert "variables" in failure["reason"]


@pytest.mark.parametrize(
    "endpoint, body",
    [("geography", {"nope": []}), ("groups", {"groups": "B01001"})],
)
def test_metadata_without_its_list_is_treated_as_unavailable(monkeypatch, capsys, endpoint, body):
    FakeAPI(monkeypatch, Switch(f"{ACS5_2022_URL}/{endpoint}.json", reply=(200, body)))
    cdh = two_vintage_helper(group="B01001" if endpoint == "groups" else None)
    response = cdh.get_data(within=DE)
    assert vintages_with_rows(response) == [2023]
    [failure] = planning(response, "product_not_covered")
    assert failure["vintage"] == [2022]


@pytest.mark.parametrize(
    "setter, given, clean, unknown",
    [
        ("set_variables", ["B01001_001E", "NOSUCH_001E"], "B01001_001E", "NOSUCH_001E"),
        ("set_geos", ["050", "999"], "050", "999"),
        ("set_groups", ["B19013", "NOSUCHGROUP"], "B19013", "NOSUCHGROUP"),
    ],
)
def test_unknown_names_are_carried_into_the_run(monkeypatch, capsys, setter, given, clean, unknown):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    getattr(cdh, setter)(given)
    response = cdh.get_data(within=DE)

    assert len(rows(response)) == 1
    assert response.complete is False
    [failure] = planning(response, "unknown_name")
    assert unknown in failure["reason"]
    assert setter in failure["reason"]
    assert_failures_clean(response.failures)

    getattr(cdh, setter)(clean)
    assert cdh.get_data(within=DE).complete is True


def test_unknown_variable_names_are_cleared_by_set_products(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050", variables=["B01001_001E", "NOSUCH_001E"])
    cdh.set_products(cdh.products[0]["title"])
    cdh.set_geos("050")
    cdh.set_groups("B19013")
    assert cdh.get_data(within=DE).complete is True


# --- R4: scope codes -----------------------------------------------------------------


@pytest.mark.parametrize(
    "geos, within, expected_in, bad_key",
    [
        ("050", {"state": "10", "county": ""}, [], "county"),
        ("050", {"state": "10", "county": None}, [], "county"),
        ("040", {"state": ""}, [], "state"),
        ("040", {"state": None}, [], "state"),
        ("050", [DE, {"state": "44", "county": []}], ["state:10"], "county"),
        ("050", [DE, {"state": "44", "county": ()}], ["state:10"], "county"),
        ("050", {"state": "10", "county": ["001", ""]}, [], "county"),
        ("050", {"state": "10", "county": [None]}, [], "county"),
        ("050", {"state": ["10", []]}, [], "state"),
        ("050", {"state": "  "}, [], "state"),
    ],
    ids=[
        "empty-county", "none-county", "empty-state", "none-state", "empty-list",
        "empty-tuple", "list-with-empty", "list-with-none", "list-with-list", "blank",
    ],
)
def test_empty_or_missing_codes_are_rejected(monkeypatch, capsys, geos, within, expected_in, bad_key):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(geos)
    capsys.readouterr()
    response = cdh.get_data(within=within)
    out = capsys.readouterr().out

    sent = data_calls(api)
    assert sorted(p.get("in") for _, p in sent) == expected_in
    assert all(not p["for"].endswith("*") or p.get("in") for _, p in sent)  # nothing nationwide
    assert response.complete is False
    [bad] = planning(response, "invalid_scope")
    assert repr(bad_key) in bad["reason"]
    assert "❌" in out
    assert_failures_clean(response.failures)


@pytest.mark.parametrize("geometry", [False, True])
def test_an_empty_within_list_is_rejected(monkeypatch, capsys, geometry):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("040")
    response = cdh.get_data(within=[], include_geometry=geometry)
    assert data_calls(api) == []
    assert response.complete is False
    assert planning(response, "invalid_scope")


def _counties_by_code(base, params):
    """Delaware counties: every county, or the ones asked for, each with its
    own population, so a county is the same row whichever call returns it."""
    if not is_data(base, params):
        return None
    population = {"001": "181851", "003": "570719", "005": "253302"}
    level, code = params["for"].split(":")
    codes = sorted(population) if code == "*" else code.split(",")
    header = params["get"].split(",") + ["state", "county"]
    return 200, [header] + [[population[c], "10", c] for c in codes]


def test_overlapping_clauses_return_each_aggregate_row_once(monkeypatch, capsys):
    FakeAPI(monkeypatch, _counties_by_code)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=[DE, {"state": "10", "county": "003"}])
    out = capsys.readouterr().out

    assert sorted(row[-1] for row in rows(response)) == ["001", "003", "005"]
    assert sum(int(row[0]) for row in rows(response)) == 1005872
    assert response.complete is True
    lines = [line for line in out.splitlines() if "duplicate" in line]
    assert len(lines) == 1 and "1 duplicate" in lines[0]


def test_a_single_clause_is_not_deduplicated(monkeypatch, capsys):
    def route(base, params):
        if not is_data(base, params):
            return None
        header = params["get"].split(",") + ["state", "county"]
        return 200, [header, ["5", "10", "001"], ["5", "10", "001"]]

    FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    capsys.readouterr()
    response = cdh.get_data(within=DE)
    out = capsys.readouterr().out
    assert len(rows(response)) == 2
    assert "duplicate" not in out


def test_microdata_is_never_deduplicated(monkeypatch, capsys):
    def route(base, params):
        if base != PUMS_URL or "for" not in params:
            return None
        header = params["get"].split(",") + ["state", PUMA]
        return 200, [header, ["30", "1"][: len(header) - 2] + ["10", "00101"]]

    api = FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2022, patterns=PUMS)
    cdh.set_products()
    cdh.set_geos("795")
    cdh.set_variables(["AGEP", "SEX"])
    capsys.readouterr()
    response = cdh.get_data(
        within=[{"state": "10", PUMA: "*"}, {"state": "10", PUMA: "00101"}]
    )
    out = capsys.readouterr().out
    assert len(data_calls(api, (PUMS_URL,))) == 2
    assert len(rows(response)) == 2
    assert "duplicate" not in out
    assert response.complete is True


# --- R5: stale selection holes ------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_listing",
    [
        lambda cdh: cdh.list_products(years=2022, patterns="["),
        lambda cdh: cdh.list_products(years=2022, patterns="acs", match_in="nope"),
    ],
    ids=["invalid-pattern", "invalid-match_in"],
)
def test_failed_list_products_then_set_products_is_refused(monkeypatch, capsys, bad_listing):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    bad_listing(cdh)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within=DE)

    assert data_calls(api) == []
    assert rows(response) == []
    assert response.complete is False
    assert any(
        f["kind"] == "failed_selection" and "set_products" in f["reason"]
        for f in response.failures
    )


PRIME = {"set_geos": "list_geos", "set_groups": "list_groups", "set_variables": "list_variables"}


@pytest.mark.parametrize(
    "setter, bad_listing",
    [
        ("set_geos", lambda cdh: cdh.list_geos(patterns="[")),
        ("set_groups", lambda cdh: cdh.list_groups(match_in="nope")),
        ("set_groups", lambda cdh: cdh.list_groups(patterns="[")),
        ("set_variables", lambda cdh: cdh.list_variables(patterns="[")),
        ("set_variables", lambda cdh: cdh.list_variables(match_in="nope")),
    ],
)
def test_failed_listing_leaves_nothing_for_an_argumentless_setter(monkeypatch, capsys, setter, bad_listing):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    assert getattr(cdh, PRIME[setter])()  # a full listing first
    bad_listing(cdh)
    getattr(cdh, setter)()
    assert setter in cdh._failed_setters


def test_listing_without_products_leaves_nothing_behind(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.list_variables()
    cdh.set_products("No such product (2099/none/none)")  # fails: no products
    assert cdh.list_variables() == []
    cdh.set_variables()
    assert cdh.variables == []


def test_setter_that_raises_blocks_get_data(monkeypatch, capsys):
    switch = Switch(f"{ACS5_URL}/variables.json", reply=RuntimeError("boom"), on=False)
    api = FakeAPI(monkeypatch, switch)
    cdh = acs5_helper("050")
    switch.on = True
    with pytest.raises(RuntimeError):
        cdh.set_variables("B19013_001E")
    switch.on = False
    response = cdh.get_data(within=DE)

    assert data_calls(api) == []
    assert response.complete is False
    [failure] = response.failures
    assert failure["kind"] == "failed_selection"
    assert "set_variables" in failure["reason"]


@pytest.mark.parametrize(
    "setter, bad, attribute",
    [
        ("set_variables", "NOSUCH_001E", "variables"),
        ("set_geos", "999", "geos"),
        ("set_groups", "NOSUCHGROUP", "groups"),
    ],
)
def test_failed_explicit_setter_then_argumentless_setter_sets_nothing(monkeypatch, capsys, setter, bad, attribute):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    getattr(cdh, setter)(bad)
    getattr(cdh, setter)()
    assert getattr(cdh, attribute) == []
    assert setter in cdh._failed_setters


def test_explicit_setter_leaves_nothing_for_an_argumentless_call(monkeypatch, capsys):
    """Only the user's own `list_...` call makes a listing: explicit setters
    leave none behind, so an argument-less call has nothing to set."""
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    capsys.readouterr()
    cdh.set_variables()
    assert "No variables to set. Run `list_variables` first." in capsys.readouterr().out
    assert cdh.variables == []
    cdh.set_geos()
    assert "No geos to set. Run `list_geos` first." in capsys.readouterr().out
    assert cdh.geos == []


def test_refused_get_data_leaves_no_stale_n_calls(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.get_data(within=[DE, RI], preview_only=True)
    assert cdh.n_calls == 2
    cdh.set_variables("NOSUCH_001E")
    refused = cdh.get_data(within=DE)
    assert refused.complete is False
    assert cdh.n_calls in (None, 0)
    assert cdh.params == []


# --- R8: failed set_groups and a later valid variable query -----------------------------


def test_failed_set_groups_on_a_product_without_groups_does_not_block(monkeypatch, capsys):
    def route(base, params):
        return data_reply(params) if base == PUMS_URL and "for" in params else None

    api = FakeAPI(monkeypatch, route)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2022, patterns=PUMS)
    cdh.set_products()
    assert cdh.list_groups() == []
    cdh.set_groups()  # nothing to set: fails
    cdh.set_variables("AGEP")
    cdh.set_geos("795")
    response = cdh.get_data(within={"state": "10", PUMA: "*"})

    assert len(data_calls(api, (PUMS_URL,))) == 1
    assert len(rows(response)) == 1
    assert response.complete is True


def test_failed_set_groups_two_vintages_two_levels(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=[2022, 2023], patterns=ACS5)
    cdh.set_products()
    assert cdh.list_groups(patterns="no group is described like this") == []
    cdh.set_groups()
    cdh.set_variables("B01001_001E")
    cdh.set_geos(["040", "050"])
    response = cdh.get_data(within=DE)

    assert len(data_calls(api)) == 4
    assert vintages_with_rows(response) == [2022, 2023]
    assert response.complete is True


def test_failed_set_groups_clears_the_group_selection(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.set_groups("B19013")
    cdh.set_groups("NOSUCHGROUP")
    assert cdh.groups == [] and cdh.variables == []
    assert "set_groups" in cdh._failed_setters


# --- R7: one retrieval at a time per helper ------------------------------------------


def _run(results, name, fn):
    def target():
        results[name] = fn()

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def test_overlapping_get_data_on_one_helper_is_serialized(monkeypatch, capsys):
    de_started = threading.Event()
    release = threading.Event()

    def route(base, params):
        if not is_data(base, params):
            return None
        if params.get("in") == "state:10":
            de_started.set()
            assert release.wait(10)
            return data_reply(params)
        return 400, "error: unknown state"

    api = FakeAPI(monkeypatch, route)
    cdh = acs5_helper("050")
    results = {}
    first = _run(results, "de", lambda: cdh.get_data(within=DE))
    assert de_started.wait(10)
    second_called = threading.Event()

    def second_call():
        second_called.set()
        return cdh.get_data(within=RI)

    second = _run(results, "ri", second_call)
    try:
        assert second_called.wait(10)
        second.join(0.5)
        assert second.is_alive()  # waiting for the first
        assert not [p for _, p in data_calls(api) if p.get("in") == "state:44"]
    finally:
        release.set()
    first.join(10)
    second.join(10)
    assert not first.is_alive() and not second.is_alive()

    de, ri = results["de"], results["ri"]
    assert [row[-2] for row in rows(de)] == ["10"]
    assert de.complete is True and de.failures == []
    assert rows(ri) == []
    [failure] = ri.failures
    assert failure["status"] == 400 and failure["params"]["in"] == "state:44"


def test_two_helpers_do_not_block_each_other(monkeypatch, capsys):
    de_started = threading.Event()
    release = threading.Event()

    def route(base, params):
        if not is_data(base, params):
            return None
        if params.get("in") == "state:10":
            de_started.set()
            assert release.wait(10)
        return data_reply(params)

    FakeAPI(monkeypatch, route)
    one = acs5_helper("050")
    two = acs5_helper("050")
    results = {}
    first = _run(results, "one", lambda: one.get_data(within=DE))
    assert de_started.wait(10)
    second = _run(results, "two", lambda: two.get_data(within=RI))
    second.join(10)
    try:
        assert not second.is_alive()
        assert [row[-2] for row in rows(results["two"])] == ["44"]
    finally:
        release.set()
        first.join(10)
    assert [row[-2] for row in rows(results["one"])] == ["10"]


def test_helper_can_be_copied_and_pickled(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.get_data(within=DE)
    clone = copy.deepcopy(cdh)
    assert clone.get_data(within=DE).complete is True
    restored = pickle.loads(pickle.dumps(cdh))
    assert restored.get_data(within=DE).complete is True
    assert len(rows(restored.get_data(within=RI))) == 1


# --- Compatibility: the response constructor ----------------------------------------


def test_response_constructor_signature_is_unchanged():
    assert list(inspect.signature(CenDatResponse.__init__).parameters) == ["self", "data"]
    response = CenDatResponse([{"schema": ["X"], "data": [["1"]]}])
    assert response.failures == []
    assert response.complete is True


def test_get_data_still_attaches_failures(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    cdh.set_variables("NOSUCH_001E")
    response = cdh.get_data(within=DE)
    assert response.failures and response.complete is False


# --- Selection and scope integrity: follow-ups ----------------------------------------


def test_groups_problem_does_not_mark_a_named_variables_run(monkeypatch, capsys):
    """R2: a failed groups.json from browsing does not make a query for named
    variables incomplete, since nothing is missing from it."""
    FakeAPI(monkeypatch, Switch(f"{ACS5_2022_URL}/groups.json"))
    cdh = two_vintage_helper()
    cdh.list_groups()
    cdh.describe_groups("B01001")
    response = cdh.get_data(within=DE)
    assert vintages_with_rows(response) == [2022, 2023]
    assert response.complete is True


def test_groups_problem_marks_a_group_mode_run(monkeypatch, capsys):
    switch = Switch(f"{ACS5_2022_URL}/groups.json")
    FakeAPI(monkeypatch, switch)
    cdh = two_vintage_helper()
    cdh.list_groups()  # 2022 fails
    switch.on = False
    cdh.set_groups("B01001")  # 2022 listed now: the problem is forgotten
    assert cdh.get_data(within=DE).complete is True
    switch.on = True
    cdh.set_groups("B01001")  # 2022 fails again: group mode depends on it
    response = cdh.get_data(within=DE)
    assert vintages_with_rows(response) == [2023]
    [failure] = planning(response, "product_not_covered")
    assert failure["vintage"] == [2022]
    # Back to named variables: the groups problem no longer counts.
    cdh.set_variables("B01001_001E")
    assert cdh.get_data(within=DE).complete is True


def test_set_products_empties_the_downstream_listings(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = CenDatHelper(key=FAKE_KEY)
    cdh.list_products(years=2022, patterns=PUMS)
    cdh.set_products()
    assert cdh.list_geos()
    cdh.list_groups()
    cdh.list_variables()
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    capsys.readouterr()
    cdh.set_geos()
    assert "made under a different product or group selection" in capsys.readouterr().out
    assert cdh.geos == [] and "set_geos" in cdh._failed_setters
    cdh.set_variables()
    assert cdh.variables == []
    cdh.set_groups()
    assert cdh.groups == []

    cdh.list_geos()
    cdh.set_geos()
    assert cdh.geos and {g["url"] for g in cdh.geos} == {ACS5_URL}


@pytest.mark.parametrize(
    "geos, as_list, as_tuple",
    [
        ("040", {"state": ["10", "44"]}, {"state": ("10", "44")}),
        ("050", {"state": "10", "county": ["001", "003"]}, {"state": "10", "county": ("001", "003")}),
        ("050", [{"state": ["10", "10"]}, RI], [{"state": ("10", "10")}, RI]),
    ],
    ids=["states", "counties", "repeated"],
)
@pytest.mark.parametrize("geometry", [False, True])
def test_a_tuple_of_codes_plans_what_the_list_plans(monkeypatch, capsys, geos, as_list, as_tuple, geometry):
    planned = {}
    real_data = CenDatHelper._data_fetching
    real_geometry = CenDatHelper._geometry_fetching

    def data_fetching(self, tasks=None, *args, **kwargs):
        planned.setdefault("data", []).extend(
            sorted((u, sorted(p.items())) for u, p, _ in tasks)
        )
        for param in self.params:
            param["data"] = []

    def geometry_fetching(self, tasks, *args, **kwargs):
        planned.setdefault("geometry", []).extend(
            sorted(sorted(t.items()) for t in tasks)
        )

    FakeAPI(monkeypatch, answer_data)
    monkeypatch.setattr(CenDatHelper, "_data_fetching", data_fetching)
    monkeypatch.setattr(CenDatHelper, "_geometry_fetching", geometry_fetching)
    results = []
    for within in (as_list, as_tuple):
        planned.clear()
        response = acs5_helper(geos).get_data(within=within, include_geometry=geometry)
        results.append((dict(planned), [f["kind"] for f in response.failures]))
    assert results[0][0].get("data")
    assert all("(" not in value for _, p in results[1][0]["data"] for _, value in p)
    assert results[0] == results[1]
    assert real_data and real_geometry


def test_an_unhashable_helper_can_still_get_data(monkeypatch, capsys):
    class Unhashable(CenDatHelper):
        def __eq__(self, other):
            return self is other

    assert Unhashable.__hash__ is None
    FakeAPI(monkeypatch, answer_data)
    cdh = Unhashable(key=FAKE_KEY)
    cdh.list_products(years=2023, patterns=ACS5)
    cdh.set_products()
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within=DE)
    assert len(rows(response)) == 1 and response.complete is True
    assert copy.deepcopy(cdh).get_data(within=RI).complete is True


def test_unknown_product_titles_are_carried_into_the_run(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    title = cdh.products[0]["title"]
    unknown = "No such product (2099/none/none)"
    cdh.set_products([title, unknown])
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within=DE)
    assert len(rows(response)) == 1
    assert response.complete is False
    [failure] = planning(response, "unknown_name")
    assert unknown in failure["reason"] and "set_products" in failure["reason"]

    cdh.set_products(title)
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    assert cdh.get_data(within=DE).complete is True
