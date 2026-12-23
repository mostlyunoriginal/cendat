"""The test double's rules come from one statement of them, and its replies
give an engine the variation a real service may.

* Each level's wildcard rules are its record (``World.level_record``): the
  fake services enforce exactly the record, its ``geography.json`` states
  it, and the engines' catalog is made from it.
* Rows come in an order of each request: two requests for one predicate
  (two chunks of columns) are answered in orders independent of each
  other, one request always in the same order.
* A synthetic universe names each code of its first level once.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cendat.contracts import ALL
from cendat.testing import FakeCensusAPI, HttpRequest, ReferenceHarness, World
from cendat.testing.scenario import SyntheticUniverse
from cendat.testing.world import ACS5_2023, LEVELS, LISTED, MICRO
from cendat.testing.world_case import world_scenario

API = "https://api.census.gov/data"
KEY = "&key=0123456789abcdef0123456789abcdef"


def ask(api, product, query):
    return api(HttpRequest(f"{API}/{product.vintage}/{product.dataset}?{query}{KEY}"))


def places_in_order(response, hierarchy):
    assert response.status == 200, response.body[:200]
    table = json.loads(response.body)
    at = [table[0].index(n) for n in hierarchy]
    return [tuple(row[q] for q in at) for row in table[1:]]


def test_every_level_rule_the_fake_enforces_is_its_record():
    world = World()
    api = FakeCensusAPI(world)
    checked = 0
    for product in world.products:
        fips = json.loads(api(HttpRequest(f"{API}/{product.vintage}/{product.dataset}/geography.json")).body)["fips"]
        stated = {x["name"]: tuple(x.get("wildcard", ())) for x in fips}
        for name in world.levels_of(product):
            record = world.level_record(product, name)
            assert stated[name] == record.wildcard and record.level == LEVELS[name]
            if not record.level.requires:
                continue
            # Every parent named but one, which is a wildcard: allowed exactly
            # when the record lets it stay open and it is the innermost (a
            # code named under a wildcard is a mismatch).
            for parent in record.level.requires:
                first = world.places(product, name)[0]
                given = dict(zip(record.level.hierarchy, first))
                inner = " ".join(f"{p}:{'*' if p == parent else given[p]}" for p in record.level.requires)
                column = world.identifiers(product)[0]  # NAME, or GEO_ID where the product has no names
                response = ask(api, product, f"get={column}&for={name}:*&in={inner}")
                allowed = parent in record.wildcard and parent == record.level.requires[-1]
                assert (response.status in (200, 204)) == allowed, (product, name, parent, response.body[:80])
                checked += 1
    assert checked >= 8


def test_the_measured_rule_for_acs_tracts_and_a_product_without_it():
    api = FakeCensusAPI(World())
    assert ask(api, ACS5_2023, "get=NAME&for=tract:*&in=state:44").status == 200
    assert ask(api, ACS5_2023, "get=NAME&for=tract:000100&in=state:44").status == 400
    assert ask(api, LISTED, "get=NAME&for=tract:*&in=state:44").status == 400
    assert ask(api, MICRO, "get=NAME&for=county:*").status == 400


def test_the_engines_catalog_reads_the_same_records():
    world = World()
    scenario = world_scenario(world)
    assert tuple(scenario.levels) == tuple(world.level_record(p, n) for p in world.products for n in world.levels_of(p))


def test_two_requests_for_one_predicate_get_their_rows_in_independent_orders():
    api = FakeCensusAPI(World())
    hierarchy = ("state", "county")
    orders = [places_in_order(ask(api, ACS5_2023, f"get=GEO_ID,B{k:05d}_001E&for=county:*&in=state:44"), hierarchy)
              for k in range(1, 6)]
    assert all(sorted(o) == sorted(orders[0]) for o in orders)
    assert len(set(map(tuple, orders))) > 1
    again = places_in_order(ask(api, ACS5_2023, "get=GEO_ID,B00001_001E&for=county:*&in=state:44"), hierarchy)
    assert again == orders[0]
    reverse = FakeCensusAPI(World(), row_order="reverse")
    assert places_in_order(ask(reverse, ACS5_2023, "get=GEO_ID,B00001_001E&for=county:*&in=state:44"), hierarchy) == orders[0][::-1]
    seeded = [places_in_order(ask(FakeCensusAPI(World(), order_seed=seed), ACS5_2023,
                                  "get=GEO_ID,B00001_001E&for=county:*&in=state:44"), hierarchy) for seed in range(1, 6)]
    assert any(o != orders[0] for o in seeded)
    with pytest.raises(ValueError):
        FakeCensusAPI(World(), order_seed="1")


def test_a_synthetic_universe_names_each_top_code_once():
    with pytest.raises(ValueError):
        SyntheticUniverse(("state", "county"), (2, 3), ("A",), top=("10", "10"))
    with pytest.raises(ValueError):
        SyntheticUniverse(("state", "county"), (2, 3), ("A",), top=("10",))
    u = SyntheticUniverse(("state", "county"), (2, 3), ("A",), top=("10", "44"))
    wild = [r for r in u.select((("state", ALL),)) if r[-2] == "10"]
    named = list(u.select((("state", ("10",)),)))
    assert wild == named and len(named) == 3


# --------------------------------------------------------------------------
# The engine's requests for ACS 5-year tracts, against what was measured
# --------------------------------------------------------------------------

RECORDED = Path(__file__).resolve().parents[1] / "fixtures" / "recorded"


def recorded(suffix):
    (path,) = RECORDED.glob(f"*{suffix}.json")
    return json.loads(path.read_text(encoding="utf-8"))


def recorded_predicate(record):
    """The ``for`` and ``in`` of a recorded request, as the service reads
    them (the fake services' parse of its URL)."""
    query = "&".join(f"{k}={v}" for k, v in record["params"].items())
    got = FakeCensusAPI(World()).receive(HttpRequest(f"{record['url']}?{query}{KEY}"))
    return got.for_, got.in_


def engine_sends(query):
    h = ReferenceHarness()
    try:
        result = h.engine.start(query).result(timeout=30)
        try:
            assert result.complete
        finally:
            result.close()
        return [s for s in h.sends() if s.endpoint == "data"]
    finally:
        h.close()


def test_the_tract_record_is_the_recorded_one():
    """Recorded ACS 5-year 2023 ``geography.json``: tracts require state and
    county and let the county stay a wildcard (``optionalWithWCFor``: it may
    also be left out). The world's record, the fake's metadata and the
    engines' catalog say the same."""
    # The summary levels of the hierarchy state > county > tract (a name may
    # recur under other hierarchies).
    fips = {x["name"]: x for x in recorded("525bb63284")["body"]["fips"] if x.get("geoLevelDisplay") in ("040", "050", "140")}
    record = World().level_record(ACS5_2023, "tract")
    assert tuple(fips["tract"]["requires"]) == record.level.requires
    assert tuple(fips["tract"]["wildcard"]) == record.wildcard
    assert fips["tract"]["optionalWithWCFor"] == record.optional_with_wildcard_for
    assert tuple(fips["county"]["wildcard"]) == World().level_record(ACS5_2023, "county").wildcard


def test_the_engine_lists_counties_as_the_recorded_request_did():
    """Tract 000100 of every county of state 44: a code under a wildcard
    county is refused, so the engine lists the counties first, with the
    predicates of the recorded listing (``for=county:*``, ``in=state:44``)."""
    want = recorded_predicate(recorded("3b4551e9ae"))
    assert want == (("county", ALL), (("state", ("44",)),))
    h_query = ReferenceHarness()
    try:
        query = h_query.query("tracts_named")
    finally:
        h_query.close()
    lookups = [s for s in engine_sends(query) if s.kind == "lookup"]
    assert lookups and all((s.for_, s.in_) == want for s in lookups)


def test_every_tract_of_a_state_asks_in_a_form_the_service_was_measured_to_answer():
    """Every tract of state 44 in ACS 5-year 2023: the engine (which never
    reads ``optional_with_wildcard_for``) writes the county as a wildcard,
    ``for=tract:*&in=state:44 county:*``, one request. Measured against the
    live service, 2026-12-19: ``tract:*`` in a state answers with the county
    written as ``*`` and with it left out; ``tract:*`` under ``state:*`` is
    refused. The fake answers both forms where the record lets the county
    stay open, and refuses both where it does not."""
    h_query = ReferenceHarness()
    try:
        query = h_query.query("tracts_open")
    finally:
        h_query.close()
    sends = engine_sends(query)
    assert [(s.for_, s.in_) for s in sends] == [(("tract", ALL), (("state", ("44",)), ("county", ALL)))]
    world = World()
    api = FakeCensusAPI(world)
    for product in (ACS5_2023, LISTED):
        open_ = "county" in world.level_record(product, "tract").wildcard
        for form in ("in=state:44%20county:*", "in=state:44"):
            assert (ask(api, product, f"get=NAME&for=tract:*&{form}").status == 200) == open_, (product, form)
        assert ask(api, product, "get=NAME&for=tract:*&in=state:*%20county:*").status == 400


def test_every_code_the_world_answers_with_is_a_plain_code():
    """Every geography code a reply of the fake services can hold is
    non-blank, ASCII, without a leading space and at most 20 characters;
    every cell is None or a text of digits (no lone surrogate, no
    non-finite number)."""
    world = World()
    seen = 0
    for product in world.products:
        for level in world.levels_of(product):
            for place in world.places(product, level):
                for code in place:
                    assert code and code.isascii() and code == code.strip() and len(code) <= 20, (product, level, place)
                    seen += 1
                if level == "county" and product.vintage == 2023:
                    for name in world.variables(product)[:3]:
                        cell = world.cell(product, place, name)
                        assert cell is None or cell.isdigit()
    assert seen > 1000
