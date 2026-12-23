"""The engine runs on the metadata of the real catalog.

The engine the test kit builds (:class:`~cendat.engine.core.CoreEngine`),
with :class:`~cendat.engine.catalog_source.CatalogMetadata` over a
:class:`~cendat.engine.catalog.MetadataCatalog` in place of the scripted
source: the catalog reads the fake services' metadata documents through
the same transport the engine sends its requests through, and the results
are checked against the world's expected answers."""

import pytest

from cendat.contracts import Clause, Group, LevelRef, Options, Query, RunSettings, SelectionError, Target, Variables
from cendat.engine import Credential
from cendat.engine.catalog import MetadataCatalog
from cendat.engine.catalog_source import CatalogMetadata
from cendat.engine.clock import VirtualClock
from cendat.engine.core import CoreEngine
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService, document
from cendat.testing.world import ACS5_2023, COUNTY, GROUP, LISTED
from cendat.testing.world_harness import WorldHarness

from . import acceptance as A
from .catalog_support import WAIT, catalog, path_of


def _factory(made):
    def factory(transport, clock, settings, credential):
        catalog = MetadataCatalog(transport, settings=RunSettings(retries=1), clock=clock, credential=credential)
        engine = CoreEngine(CatalogMetadata(catalog), catalog, transport, credential, settings=settings, clock=clock)
        made.append(catalog)
        return engine

    return factory


@pytest.fixture
def harness():
    made = []
    h = WorldHarness(_factory(made))
    h.catalogs = made
    try:
        yield h
    finally:
        A.close_sessions()
        h.close()
        for catalog in made:
            catalog.close()


@pytest.mark.parametrize("name", ["counties", "counties_listed", "tracts", "tracts_open", "tracts_named", "micro",
                                  "two_products", "many"])
def test_a_query_runs_to_its_complete_expected_answer(harness, name):
    session = A.Session(harness)
    result, tracked = A.run_case(session, name, final=True)
    assert result.complete
    # The catalog read the product's documents through the transport.
    assert any(s.kind == "metadata" and s.run == "catalog" for s in harness.sends())


def test_a_group_query_runs_with_the_groups_own_members(harness):
    session = A.Session(harness)
    query = Query(targets=(Target(product=ACS5_2023, level=COUNTY, measures=Group(name=GROUP)),),
                  scope=(Clause(where={"state": "10"}),), options=Options(names=True))
    harness.add_case("group_without_boundaries", query)
    result, _ = A.run_case(session, "group_without_boundaries", final=True)
    assert [c.name for c in result[0].columns] == ["B01001_001E", "B01001_002E", "B01001_003E", "GEO_ID", "NAME", "state",
                                                   "county"]
    assert result[0].columns[0].declared_type == "int"


def test_a_query_the_catalog_refuses_is_refused_before_anything_is_sent(harness):
    query = Query(targets=(Target(product=ACS5_2023, level=COUNTY, measures=Group(name="B99999")),),
                  scope=(Clause(where={"state": "10"}),))
    with pytest.raises(SelectionError) as caught:
        harness.engine.plan(query)
    assert [i.code for i in caught.value.issues] == ["selection.unknown_group"]
    assert not any(s.kind != "metadata" for s in harness.sends())


def test_a_parent_the_catalog_cannot_list_settles_its_branch_without_a_lookup():
    service = MetadataService()
    # The geography of pdb/tract 2015 as the service wrote it: no level of
    # either parent's name exists, so the counties of a state cannot be listed.
    service.serve(path_of(LISTED, "geography.json"),
                  document({"fips": [{"name": "tract", "geoLevelId": "140", "requires": ["state", "county"]}]}))
    cat, _, transport = catalog(service)
    engine = CoreEngine(CatalogMetadata(cat), cat, transport, Credential(TEST_KEY), clock=VirtualClock())
    try:
        level = LevelRef(name="tract", requires=("state", "county"))
        query = Query(targets=(Target(product=LISTED, level=level, measures=Variables(names=("B01001_001E",))),),
                      scope=(Clause(where={"state": "44"}),))
        result = engine.start(query).result(timeout=WAIT)
        try:
            assert not result.complete
            assert [(f.kind, f.attempts) for f in result.failures] == [("parent_not_listable", 0)]
            assert service.count(path_of(LISTED)) == 0  # no lookup, no data request was sent
        finally:
            result.close()
    finally:
        assert engine.close(5) == ()
        cat.close()
