"""The script ``Query.to_python()`` writes, run as written on the fake
Census services: the helper it imports is made on them, and the query the
engine is started with is the query the script was written from."""

import logging
import runpy

import pytest

import cendat
import cendat.helper as helper_module
from cendat.contracts import Clause, IncompleteResultError, Options, Query, Target, Variables
from cendat.testing import TEST_KEY
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2022, ACS5_2023, COUNTY, STATE, TRACT, case_query

POP = "B01001_001E"
MALE = "B01001_002E"


class _Stop(Exception):
    """Ends a script once its helper is made."""


class Scripted:
    """What stands in for ``cendat.CenDatHelper`` while a script runs: it
    makes the real helper, silent, on an engine over the fake service, and
    records the key each helper was given and each query an engine was
    started with."""

    def __init__(self, fake, stop_without_key=False):
        self.fake = fake
        self.keys = []
        self.started = []
        self.helpers = []
        self.stop_without_key = stop_without_key

    def _engine(self):
        engine = self.fake.engine()
        start = engine.start

        def recording(query, *args, **kwargs):
            self.started.append(query)
            return start(query, *args, **kwargs)

        engine.start = recording
        return engine

    def _made(self, key, make):
        self.keys.append(key)
        if key is None and self.stop_without_key:
            raise _Stop
        helper = make(self._engine())
        self.helpers.append(helper)
        return helper

    def __call__(self, years=None, key=None):
        return self._made(key, lambda engine: helper_module.CenDatHelper(years, key=key, engine=engine, reporter=None))

    def from_query(self, query, key=None):
        return self._made(key, lambda engine: helper_module.CenDatHelper.from_query(query, key=key, engine=engine, reporter=None))

    def close(self):
        for helper in self.helpers:
            helper.close()


@pytest.fixture
def scripted(fake, monkeypatch):
    made = Scripted(fake)
    monkeypatch.setattr(cendat, "CenDatHelper", made)
    monkeypatch.setenv("CENSUS_API_KEY", TEST_KEY)
    yield made
    made.close()


def run(script):
    """Run ``script`` as written; its names afterwards."""
    names = {"__name__": "query_script"}
    exec(compile(script, "query_script.py", "exec"), names)  # noqa: S102
    return names


#: Queries the fake service answers in full: a selection can say each of
#: the first ones; the last two only the engine can run.
EDITABLE = {
    "counties": case_query("counties"),
    "tracts_open": case_query("tracts_open"),
    "micro": case_query("micro"),
    "two_products": case_query("two_products"),
    "two products, different levels and measures": Query(
        targets=(Target(product=ACS5_2023, level=STATE, measures=Variables(names=(POP,))),
                 Target(product=ACS5_2022, level=COUNTY, measures=Variables(names=(MALE,)))),
        scope=(Clause(where={"state": ["10", "44"]}),),
        options=Options(names=True),
    ),
}
ON_THE_ENGINE = {
    "two levels of one product, different variables": Query(
        targets=(Target(product=ACS5_2023, level=STATE, measures=Variables(names=(POP,))),
                 Target(product=ACS5_2023, level=COUNTY, measures=Variables(names=(MALE,)))),
        scope=(Clause(where={"state": "10"}),),
    ),
    "three levels, each its own variables": Query(
        targets=(Target(product=ACS5_2023, level=TRACT, measures=Variables(names=(POP, MALE))),
                 Target(product=ACS5_2023, level=STATE, measures=Variables(names=(MALE,))),
                 Target(product=ACS5_2022, level=COUNTY, measures=Variables(names=(POP,)))),
        scope=(Clause(where={"state": "44"}),),
        options=Options(geoids=True),
    ),
}


def _form(script):
    return "engine" if "helper.engine.start(query)" in script else "editable"


@pytest.mark.parametrize("name", sorted(EDITABLE) + sorted(ON_THE_ENGINE))
def test_the_script_runs_the_query_it_was_written_from(scripted, name):
    query = {**EDITABLE, **ON_THE_ENGINE}[name]
    script = query.to_python()
    assert _form(script) == ("editable" if name in EDITABLE else "engine")
    names = run(script)
    result = names["result"]
    try:
        assert [q.digest() for q in scripted.started] == [query.digest()]
        assert result.complete and result.query.digest() == query.digest()
        assert len(result.sets) == len(query.targets) and all(s.n_rows > 0 for s in result.sets)
        assert scripted.keys == [TEST_KEY]
        # The script closed its helper; the result outlives it.
        assert names["helper"].closed and [h.closed for h in scripted.helpers] == [True]
        assert all(len(s.page(0, s.n_rows).rows) == s.n_rows for s in result.sets)
        assert len(list(result.to_records())) == sum(s.n_rows for s in result.sets)
    finally:
        result.close()


def test_the_script_written_to_a_file_runs_from_it(scripted, tmp_path):
    query = ON_THE_ENGINE["two levels of one product, different variables"]
    path = tmp_path / "query.py"
    path.write_bytes(query.to_python().encode("utf-8"))
    names = runpy.run_path(str(path), run_name="query_script")
    try:
        assert [q.digest() for q in scripted.started] == [query.digest()] and names["result"].complete
        assert names["helper"].closed and list(names["result"].to_records())
    finally:
        names["result"].close()


@pytest.mark.parametrize("name", ["counties", "two levels of one product, different variables"])
def test_an_incomplete_run_raises_from_the_script(scripted, fake, name):
    query = {**EDITABLE, **ON_THE_ENGINE}[name]
    fake.transport.inject(Fault("data", "fail_final"))
    with pytest.raises(IncompleteResultError) as caught:
        run(query.to_python())
    try:
        assert [q.digest() for q in scripted.started] == [query.digest()]
        assert not caught.value.result.data_complete
        assert [h.closed for h in scripted.helpers] == [True]  # closed as the error left the block
    finally:
        caught.value.result.close()


@pytest.mark.parametrize("name", ["counties", "two levels of one product, different variables"])
def test_without_the_variable_the_helper_is_made_without_a_key(scripted, monkeypatch, name):
    monkeypatch.delenv("CENSUS_API_KEY", raising=False)
    scripted.stop_without_key = True
    with pytest.raises(_Stop):
        run({**EDITABLE, **ON_THE_ENGINE}[name].to_python())
    assert scripted.keys == [None] and scripted.started == []


def test_the_key_of_the_helper_that_made_the_query_is_not_in_its_script(helper, caplog):
    caplog.set_level(logging.DEBUG)
    helper.set_products(ACS5_2023).set_geos("050").set_variables([POP, MALE])
    scripts = [helper.query(within={"state": "10"}, include_names=True).to_python(),
               helper.query(within={"state": ["10", "44"]}).to_python()]
    helper.set_products([ACS5_2023, ACS5_2022]).set_geos(["040", "050"]).set_variables([POP, MALE])
    scripts.append(helper.query().to_python())
    found = any(TEST_KEY in text for text in scripts) or TEST_KEY in caplog.text
    assert not found, "the synthetic key is in a script or a log record"
    assert all("CENSUS_API_KEY" in text for text in scripts)
