"""The engine runs from :mod:`cendat.engine` alone: a metadata source, a
catalog and a transport written here, and nothing of the test kit."""

import ast
from pathlib import Path

import pytest

from cendat.contracts import (
    Clause,
    Column,
    LevelRecord,
    LevelRef,
    Options,
    ProductRef,
    Query,
    Reply,
    ReplyTable,
    Target,
    Variables,
)
from cendat.contracts.transport import UNTHROTTLED
from cendat.engine import RunState
from cendat.engine.core import CoreEngine
from cendat.engine.metadata import QueryFacts, TargetFacts, unknown_query

PRODUCT = ProductRef(dataset="acs/acs5", vintage=2023)
STATE = LevelRef(name="state", sumlev="040", requires=())
QUERY = Query(
    targets=(Target(product=PRODUCT, level=STATE, measures=Variables(names=("B01001_001E",))),),
    scope=(Clause(where={"state": ["10", "44"]}),),
    options=Options(names=False, geoids=False, geometry=False),
)
COLUMNS = (
    Column(index=0, name="B01001_001E", role="measure", declared_type="int", effective_type="int"),
    Column(index=1, name="state", role="geography"),
)


class Metadata:
    """What the metadata says, written by hand."""

    capability_version = 1
    requires_key = False
    products = ()  # a product it holds no record of is taken as aggregate

    def facts(self, query, *, cancel=None):
        if query.digest() != QUERY.digest():
            raise unknown_query(query)
        target = TargetFacts(columns=COLUMNS, level=LevelRecord(product=PRODUCT, level=STATE))
        return QueryFacts(query=query, targets=(target,))


class Catalog:
    """Only what a run reads: the generation."""

    generation = 1

    def __getattr__(self, name):
        raise AssertionError(f"a run of this query does not read the catalog's {name}")


class Transport:
    """One metadata read, then one data request answered with one table."""

    def __init__(self):
        self.requests = []

    def send(self, request, context):
        self.requests.append(request)
        if request.endpoint == "geography":
            return Reply(outcome="document", status=200, document={"fips": []})
        assert request.endpoint == "data" and request.for_ == ("state", ("10", "44")), request
        table = ReplyTable(header=("B01001_001E", "state"), rows=(("100", "10"), ("200", "44")))
        return Reply(outcome="table", status=200, table=table, bytes=40)

    def on_throttle(self, callback):
        return lambda: None

    def throttle(self, host):
        return UNTHROTTLED

    def close(self):
        pass


def test_an_engine_made_from_the_engine_package_alone_runs_a_query_to_a_complete_result():
    transport = Transport()
    engine = CoreEngine(Metadata(), Catalog(), transport)
    try:
        run = engine.start(QUERY)
        result = run.result(timeout=10)
        assert run.state is RunState.COMPLETED and result.complete
        assert [r.endpoint for r in transport.requests] == ["geography", "data"]
        assert result[0].n_rows == 2
        assert result[0].page(0, 2).rows == (("100", "10"), ("200", "44"))
        result.close()
    finally:
        assert engine.close(5) == ()


def test_this_module_imports_nothing_of_the_test_kit():
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
        assert not any(n.startswith("cendat.testing") for n in names), names


def test_facts_of_the_wrong_shape_are_refused():
    level = LevelRecord(product=PRODUCT, level=STATE)
    good = TargetFacts(columns=COLUMNS, level=level)
    assert good.cannot_list("county", [("state", "10")]) is False
    assert TargetFacts(columns=COLUMNS, level=level, unlistable=[("county", [("state", "10")])]).cannot_list("county", (("state", "10"),))
    for bad, error in [
        (lambda: TargetFacts(columns=("B01001_001E",), level=level), TypeError),
        (lambda: TargetFacts(columns=COLUMNS, level=STATE), TypeError),
        (lambda: TargetFacts(columns=COLUMNS, level=level, capability="TIGERweb"), TypeError),
        (lambda: TargetFacts(columns=COLUMNS, level=level, identifiers=("GEOID",)), ValueError),
        (lambda: QueryFacts(query=QUERY, targets=(COLUMNS,)), TypeError),
        (lambda: QueryFacts(query=QUERY, targets=(good, good)), ValueError),
    ]:
        with pytest.raises(error):
            bad()
    assert QueryFacts(query=QUERY, targets=[good]).columns == (COLUMNS,)
