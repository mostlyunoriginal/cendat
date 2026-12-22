"""A join must cover the rows it holds and release its reservation on every exit."""

import pytest

from cendat.engine import execute as X
from cendat.testing import ReferenceEngine, Scenario, wide_case


@pytest.mark.parametrize(
    "where",
    ["_joined_header", "_intake", "_join_tables"],
    ids=["header", "intake", "joining"],
)
def test_a_join_exception_leaves_nothing_reserved(key, monkeypatch, where):
    injected = False

    owner = X._Execution if where == "_intake" else X
    original = getattr(owner, where)

    def fail(*args, **kwargs):
        nonlocal injected
        if where == "_intake" and args[3] is not None:
            return original(*args, **kwargs)
        injected = True
        raise MemoryError("injected join failure")

    monkeypatch.setattr(owner, where, fail)
    case = wide_case(60, {"10": ["001", "003", "005"]})
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=60) as result:
            (join,) = [r for r in result.coverage.work if r.work.kind == "join"]
            assert join.state == "failed" and join.failure.kind == "exception"
            assert injected
            assert result._account.outstanding() == {}
