"""What the seam between the engine and its metadata gained for a source
that reads the catalog: parent levels that cannot be listed under any path,
the generation the facts were read from, and a cancel token for ``facts``.
Every existing source and caller keeps working unchanged."""

import inspect

import pytest

from cendat.contracts import Clause, Column, LevelRecord, LevelRef, ProductRef, Query, Target, Variables
from cendat.engine.credential import CancelToken
from cendat.engine.metadata import MetadataSource, QueryFacts, TargetFacts
from cendat.testing import Scenario
from cendat.testing.builders import county_case
from cendat.testing.metadata import ScenarioMetadata

PRODUCT = ProductRef(dataset="acs/acs5", vintage=2023)
TRACT = LevelRef(name="tract", sumlev="140", requires=("state", "county"))
LEVEL = LevelRecord(product=PRODUCT, level=TRACT, wildcard=("county",))
COLUMNS = (Column(index=0, name="B01001_001E", declared_type="int", effective_type="int"),
           Column(index=1, name="state", role="geography"), Column(index=2, name="county", role="geography"),
           Column(index=3, name="tract", role="geography"))
QUERY = Query(targets=(Target(product=PRODUCT, level=TRACT, measures=Variables(names=("B01001_001E",))),),
              scope=(Clause(where={"state": "44"}),))


def test_a_level_that_cannot_be_listed_cannot_be_listed_under_any_path():
    facts = TargetFacts(columns=COLUMNS, level=LEVEL, unlistable_levels={"county"})
    assert facts.unlistable_levels == frozenset({"county"})
    assert facts.cannot_list("county", (("state", "44"),)) and facts.cannot_list("county", [("state", "10")])
    assert not facts.cannot_list("state", ())


def test_listings_named_one_path_at_a_time_still_work_beside_levels():
    facts = TargetFacts(columns=COLUMNS, level=LEVEL, unlistable=[("county", [("state", "44")])],
                        unlistable_levels=frozenset({"state"}))
    assert facts.cannot_list("county", (("state", "44"),)) and not facts.cannot_list("county", (("state", "10"),))
    assert facts.cannot_list("state", ())
    plain = TargetFacts(columns=COLUMNS, level=LEVEL)
    assert plain.unlistable_levels == frozenset() and not plain.cannot_list("county", (("state", "44"),))


def test_unlistable_levels_are_names():
    for bad in ("county", [("county", ())], [3]):
        with pytest.raises(TypeError):
            TargetFacts(columns=COLUMNS, level=LEVEL, unlistable_levels=bad)


def test_facts_record_the_generation_they_were_read_from():
    target = TargetFacts(columns=COLUMNS, level=LEVEL)
    assert QueryFacts(query=QUERY, targets=(target,)).generation is None
    assert QueryFacts(query=QUERY, targets=(target,), generation=3).generation == 3
    for bad in (0, -1, True, "1", 1.0):
        with pytest.raises(ValueError):
            QueryFacts(query=QUERY, targets=(target,), generation=bad)


def test_facts_take_a_cancel_token_and_the_scripted_source_accepts_and_ignores_it():
    assert "cancel" in inspect.signature(MetadataSource.facts).parameters
    assert inspect.signature(MetadataSource.facts).parameters["cancel"].default is None
    case = county_case()
    source = ScenarioMetadata(Scenario(case))
    query = case.query
    token = CancelToken()
    token.cancel()
    assert source.facts(query, cancel=token) == source.facts(query)
    assert source.facts(query).generation is None
