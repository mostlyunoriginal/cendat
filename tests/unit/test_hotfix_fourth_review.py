"""Regression tests for fixes from the fourth independent review of this release (0.9.0).

* A variables listing is judged by group name, exactly as ``list_variables``
  filters, so a fresh listing is never refused by its own setter.
* A selection, and a listing, holds each product, level, group and variable
  once: a title given twice no longer doubles the rows.
* Setters do not raise for items that are not text; such an item is a name
  that was not found.
* The shared-name guard looks the level names up when the helper has no
  record of them.
* The note about a ``within`` key that does not restrict a level is decided per
  parameter set, and names a level by its summary level when names collide.
* A ``get_data`` call made from inside a running one never waits for a busy
  helper, so helpers that call each other cannot wait forever.
* Failure records keep only exact numbers; an IntEnum is stored as text.

All tests are offline: ``FakeAPI`` serves the recordings under
``tests/unit/fixtures/`` unless a route answers a request itself.
"""

import enum
import threading

import pytest

from cendat import CenDatHelper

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
    RI,
    answer_data,
    data_calls,
    is_data,
    kinds,
    set_names,
)

METRO_PART = "metropolitan statistical area/micropolitan statistical area (or part)"


def helper(years=2023, cls=CenDatHelper):
    cdh = cls(key=FAKE_KEY)
    assert cdh.list_products(years=years, patterns=ACS5)
    cdh.set_products()
    return cdh


def ready(cls=CenDatHelper):
    cdh = helper(cls=cls)
    cdh.set_geos("050")
    cdh.set_variables("B01001_001E")
    return cdh


# --- A. A variables listing is judged by group name ------------------------------------


def test_fresh_variables_listing_under_a_group_of_one_vintage_is_set(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper(years=[2022, 2023])
    cdh.set_geos("050")
    cdh.list_groups(patterns="2023 Inflation")
    cdh.set_groups()
    assert [(g["url"], g["name"]) for g in cdh.groups] == [(ACS5_URL, "B19013")]
    listed = cdh.list_variables(patterns="^B19013_001E$", match_in="name")
    assert sorted(v["url"] for v in listed) == [ACS5_2022_URL, ACS5_URL]
    cdh.set_variables()
    assert "set_variables" not in cdh._failed_setters
    assert sorted(v["url"] for v in cdh.variables) == [ACS5_2022_URL, ACS5_URL]
    response = cdh.get_data(within=DE, preview_only=True)
    assert cdh.n_calls == 2
    assert response.failures == []


def test_listing_of_another_group_name_is_still_refused(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.set_geos("050")
    cdh.set_groups("B01001")
    assert cdh.list_variables()
    cdh.set_groups("B19013")
    capsys.readouterr()
    cdh.set_variables()
    assert "made under a different product or group selection" in capsys.readouterr().out
    assert cdh.variables == []


# --- B. Each thing once ----------------------------------------------------------------


def test_title_given_twice_does_not_double_the_rows(monkeypatch, capsys):
    api = FakeAPI(monkeypatch)
    cdh = helper()
    title = cdh.products[0]["title"]
    cdh.set_products([title, title])
    assert len(cdh.products) == 1
    assert cdh.list_geos(patterns="^tract$") == ["140"]
    assert len(cdh._filtered_geos_cache) == 1
    cdh.set_products(title)
    cdh.set_geos()
    cdh.set_variables("B01001_001E")
    response = cdh.get_data(within={"state": "10", "county": "003"})
    assert cdh.n_calls == 1 and len(data_calls(api)) == 1
    schema = response._data[0]["schema"]
    values = [int(r[schema.index("B01001_001E")]) for r in rows(response)]
    assert response.complete is True
    assert (len(values), sum(values)) == (145, 573030)


def test_a_listing_holds_each_item_once(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    cdh.products = cdh.products * 2  # assigned directly, not through a setter
    geos = cdh.list_geos(to_dicts=True)
    assert len(geos) == len({(g["url"], g["sumlev"]) for g in geos})
    groups = cdh.list_groups()
    assert len(groups) == len({(g["url"], g["name"]) for g in groups})
    variables = cdh.list_variables(patterns="^B01001_00[12]E$", match_in="name")
    assert sorted(v["name"] for v in variables) == ["B01001_001E", "B01001_002E"]


@pytest.mark.parametrize(
    "setter, given, attribute",
    [
        ("set_geos", ["140", "140"], lambda c: [(g["url"], g["sumlev"]) for g in c.geos]),
        ("set_groups", ["B01001", "B01001"], lambda c: [(g["url"], g["name"]) for g in c.groups]),
        ("set_variables", ["B01001_001E", "B01001_001E"], set_names),
    ],
    ids=["geos", "groups", "variables"],
)
def test_a_name_given_twice_is_selected_once(monkeypatch, capsys, setter, given, attribute):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    getattr(cdh, setter)(given)
    assert len(attribute(cdh)) == 1
    assert setter not in cdh._failed_setters
    assert "Warning" not in capsys.readouterr().out


def test_a_product_given_twice_is_selected_once(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    title = cdh.products[0]["title"]
    cdh.set_products([title, title])
    assert [p["url"] for p in cdh.products] == [ACS5_URL]


# --- C. Items that are not text ---------------------------------------------------------


SETTERS = {
    "set_products": (lambda c: c.list_products(years=2023, patterns=ACS5, to_dicts=True),
                     lambda c: c.products[0]["title"], "`list_products(to_dicts=False)`"),
    "set_geos": (lambda c: c.list_geos(to_dicts=True), lambda c: "050", "`list_geos()`"),
    "set_groups": (lambda c: c.list_groups(patterns="^B01001$", match_in="name"),
                   lambda c: "B01001", "`list_groups(to_dicts=False)`"),
    "set_variables": (lambda c: c.list_variables(patterns="^B01001_001E$", match_in="name"),
                      lambda c: "B01001_001E", "`list_variables(to_dicts=False)`"),
}


@pytest.mark.parametrize("setter", list(SETTERS))
def test_a_listings_dicts_are_skipped_not_raised(monkeypatch, capsys, setter):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    listing, _, hint = SETTERS[setter]
    entries = listing(cdh)
    assert entries and isinstance(entries[0], dict)
    capsys.readouterr()
    getattr(cdh, setter)(entries)
    out = capsys.readouterr().out
    assert "are text" in out and hint in out
    assert setter in cdh._failed_setters


@pytest.mark.parametrize("setter", list(SETTERS))
def test_a_number_is_skipped_not_raised(monkeypatch, capsys, setter):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    capsys.readouterr()
    getattr(cdh, setter)(5)
    out = capsys.readouterr().out
    assert "are text" in out and "to_dicts" not in out
    assert setter in cdh._failed_setters


@pytest.mark.parametrize("setter", list(SETTERS))
def test_a_valid_name_beside_a_dict_is_set(monkeypatch, capsys, setter):
    FakeAPI(monkeypatch, answer_data)
    cdh = helper()
    listing, valid, _ = SETTERS[setter]
    entry = listing(cdh)[0]
    getattr(cdh, setter)([valid(cdh), entry])
    assert setter not in cdh._failed_setters
    [unknown] = cdh._unknown_names[setter]
    assert isinstance(unknown, str) and unknown.startswith("{")


def test_a_dict_beside_a_valid_variable_is_an_unknown_name(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("050")
    entry = cdh.list_variables(patterns="^B19013_001E$", match_in="name")[0]
    cdh.set_variables(["B01001_001E", entry])
    response = cdh.get_data(within=DE)
    assert len(rows(response)) == 1
    assert kinds(response.failures) == ["unknown_name"]


# --- D. The shared-name guard looks the names up when unknown -------------------------


def test_assigned_selection_of_a_shared_name_level_is_still_refused(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    source = acs5_helper("322")
    cdh = helper()
    cdh.set_variables("B01001_001E")
    cdh.geos = source["geos"]
    assert ACS5_URL not in cdh._shared_level_names
    response = cdh.get_data(within=[{"state": "10", "county": "*"}, {"state": "44", "county": "*"}])
    assert data_calls(api) == []
    assert kinds(response.failures) == ["invalid_scope", "invalid_scope"]
    assert api.count(f"{ACS5_URL}/geography.json") == 2  # one for each helper's set_geos, one lookup
    assert "county" in cdh._shared_level_names[ACS5_URL]


def test_ordinary_flow_makes_no_extra_metadata_request(monkeypatch, capsys):
    api = FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper("322")
    before = len(api.sent)
    response = cdh.get_data(within={"state": "10", "county": "*"})
    assert kinds(response.failures) == ["invalid_scope"]
    assert [b for b, _, _ in api.sent[before:] if b.endswith(".json")] == []
    assert len(api.sent) == before


def test_failed_lookup_proceeds_as_before(monkeypatch, capsys):
    switch = {"on": False}

    def route(base, params):
        if switch["on"] and base == f"{ACS5_URL}/geography.json":
            return 503, "busy"
        return answer_data(base, params)

    api = FakeAPI(monkeypatch, route)
    source = acs5_helper("050")
    cdh = helper()
    cdh.set_variables("B01001_001E")
    cdh.geos = source["geos"]
    switch["on"] = True
    response = cdh.get_data(within={"state": "10", "county": "*"})
    assert [(p["for"], p["in"]) for p in data_calls(api)] == [("county:*", "state:10")]
    assert response.complete is True


# --- E. The ignored-key note per level ---------------------------------------------------


def notes(out):
    return [line for line in out.splitlines() if "does not restrict" in line]


def test_note_names_the_level_by_its_summary_level_when_names_collide(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(["050", "322"])
    capsys.readouterr()
    cdh.get_data(within={"state": "10", METRO_PART: "20100", "county": "*"}, preview_only=True)
    [note] = notes(capsys.readouterr().out)
    assert f"key '{METRO_PART}' does not restrict county (summary level 050)," in note
    assert "322" not in note
    assert cdh.n_calls == 2


def test_note_keeps_its_wording_when_names_are_unique(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    cdh = acs5_helper(["020", "050"])
    capsys.readouterr()
    cdh.get_data(within=DE, preview_only=True)
    [note] = notes(capsys.readouterr().out)
    assert "the `within` key 'state' does not restrict region, so it is ignored" in note


# --- F. A call from inside a run never waits ---------------------------------------------


def test_helpers_calling_each_other_from_two_threads_finish(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    gate = threading.Barrier(2, timeout=3)
    inner = []

    class Pair(CenDatHelper):
        peer = None

        def _create_params(self):
            if self.peer is not None:
                peer, self.peer = self.peer, None
                try:
                    gate.wait()
                except threading.BrokenBarrierError:
                    pass
                inner.append(kinds(peer.get_data(within=DE, preview_only=True).failures))
            return super()._create_params()

    a, b = ready(Pair), ready(Pair)
    a.peer, b.peer = b, a
    results = {}
    threads = [
        threading.Thread(target=lambda h=h, n=n: results.setdefault(n, h.get_data(within=DE)),
                         daemon=True)
        for n, h in (("a", a), ("b", b))
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert [t.is_alive() for t in threads] == [False, False]
    assert ["reentrant_call"] in inner
    refused = [k for k in inner if k == ["reentrant_call"]]
    assert refused and all(k in ([], ["reentrant_call"]) for k in inner)
    assert all(r.complete for r in results.values())


def test_nested_call_on_an_idle_helper_runs(monkeypatch, capsys):
    inner = {}
    helpers = {}

    def route(base, params):
        if is_data(base, params) and "r" not in inner:
            inner["r"] = helpers["second"].get_data(within=RI, preview_only=True)
        return answer_data(base, params)

    FakeAPI(monkeypatch, route)
    helpers["first"], helpers["second"] = ready(), ready()
    outer = helpers["first"].get_data(within=DE)
    assert inner["r"].failures == [] and helpers["second"].n_calls == 1
    assert outer.complete is True


def test_plain_threads_on_one_helper_still_take_turns(monkeypatch, capsys):
    started = threading.Event()
    release = threading.Event()

    def route(base, params):
        if is_data(base, params) and params.get("in") == "state:10":
            started.set()
            assert release.wait(10)
        return data_reply(params) if is_data(base, params) else None

    FakeAPI(monkeypatch, route)
    cdh = ready()
    results = {}
    first = threading.Thread(target=lambda: results.setdefault("de", cdh.get_data(within=DE)),
                             daemon=True)
    first.start()
    assert started.wait(10)
    second = threading.Thread(target=lambda: results.setdefault("ri", cdh.get_data(within=RI)),
                              daemon=True)
    second.start()
    second.join(0.5)
    assert second.is_alive()  # waits its turn
    release.set()
    first.join(10)
    second.join(10)
    assert not first.is_alive() and not second.is_alive()
    assert results["de"].complete is True and results["ri"].complete is True


# --- Exact numbers only in failure records -----------------------------------------------


class Code(enum.IntEnum):
    DE = 10


def test_an_intenum_code_is_stored_as_text(monkeypatch, capsys):
    FakeAPI(monkeypatch, answer_data)
    response = acs5_helper("050").get_data(within={"state": Code.DE}, preview_only=True)
    assert kinds(response.failures) == ["invalid_scope"]
    stored = response.failures[0]["params"]["within"]["state"]
    assert type(stored) is str and "Code.DE" in stored


# --- Two different levels sharing a summary-level code ------------------------------------

# As in the real 2011 Nonemployer Statistics metadata: two levels, both "07".
SHARED_CODE_FIPS = {
    "fips": [
        {"name": "us", "geoLevelDisplay": "010"},
        {"name": "csa", "geoLevelDisplay": "07", "requires": []},
        {"name": "combined statistical area", "geoLevelDisplay": "07", "requires": []},
    ]
}


def shared_code_route(base, params):
    if base == f"{ACS5_URL}/geography.json":
        return 200, SHARED_CODE_FIPS
    return answer_data(base, params)


def test_two_levels_sharing_a_code_are_both_listed(monkeypatch, capsys):
    FakeAPI(monkeypatch, shared_code_route)
    cdh = helper()
    listed = cdh.list_geos(to_dicts=True)
    assert [(g["sumlev"], g["desc"]) for g in listed] == [
        ("010", "us"), ("07", "csa"), ("07", "combined statistical area"),
    ]


def test_two_levels_sharing_a_code_are_both_set_by_code(monkeypatch, capsys):
    FakeAPI(monkeypatch, shared_code_route)
    cdh = helper()
    cdh.set_geos("07")
    assert [g["desc"] for g in cdh.geos] == ["csa", "combined statistical area"]
    cdh.list_geos(patterns="statistical|csa")
    cdh.set_geos()
    assert [g["desc"] for g in cdh.geos] == ["csa", "combined statistical area"]


def test_one_of_two_levels_sharing_a_code_is_set_by_name(monkeypatch, capsys):
    FakeAPI(monkeypatch, shared_code_route)
    cdh = helper()
    cdh.set_geos("combined statistical area", by="desc")
    assert [(g["sumlev"], g["desc"]) for g in cdh.geos] == [("07", "combined statistical area")]


def test_a_product_selected_twice_still_lists_and_sets_each_level_once(monkeypatch, capsys):
    FakeAPI(monkeypatch, shared_code_route)
    cdh = helper()
    cdh.products = cdh.products * 2  # assigned directly, not through a setter
    listed = cdh.list_geos(to_dicts=True)
    assert [(g["sumlev"], g["desc"]) for g in listed] == [
        ("010", "us"), ("07", "csa"), ("07", "combined statistical area"),
    ]
    cdh.set_geos()
    assert [g["desc"] for g in cdh.geos] == ["us", "csa", "combined statistical area"]
