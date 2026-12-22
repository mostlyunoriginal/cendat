"""A failed column chunk leaves other states readable and only valid fragments."""

import pytest

from cendat.contracts import Budgets, RunSettings
from cendat.contracts.plan import REPLY_BATCH_ROWS
from cendat.engine import ledger, load_result
from cendat.testing import Fatal, ReferenceEngine, Rows, Scenario, wide_case


@pytest.fixture
def failed_sibling(key):
    counties = [f"{i:03d}" for i in range(1, REPLY_BATCH_ROWS + 2)]
    case = wide_case(60, {"10": ["001", "003"], "44": counties})
    case.on(
        "data", Fatal(kind="http_error", status=404), where={"state": "44"}, chunk=2
    )
    with ReferenceEngine(Scenario(case), key) as engine:
        plan = engine.plan(case.query)
        first = next(
            w
            for w in plan.work
            if w.kind == "data" and dict(w.expects.path)["state"] == "44"
        )
        yield engine, case, first.expects.columns


def _rows(case, state, columns):
    universe = case.universes[0]
    positions = [universe.position(name) for name in columns]
    return tuple(
        tuple(row[i] for i in positions)
        for row in universe.select([("state", (state,))])
    )


def _check_good_state(result, case):
    assert not result.complete
    assert result[0].n_rows == 2
    assert any(f.kind == "http_error" for f in result.failures)
    names = tuple(c.name for c in case.columns[0])
    records = result.to_records(typed=False, context=False, allow_incomplete=True)
    assert list(records) == [dict(zip(names, row)) for row in _rows(case, "10", names)]


def _check_partial(result, case, expected):
    _check_good_state(result, case)
    (fragment,) = result[0].fragments
    assert tuple(c.name for c in fragment.columns) == expected
    assert fragment.page(0, fragment.n_rows).rows == _rows(case, "44", expected)


@pytest.mark.parametrize("layout", ["ordered", "reordered", "repeated"])
def test_valid_chunk_survives_sibling_failure_and_save_load(
    failed_sibling, tmp_path, layout
):
    engine, case, expected = failed_sibling
    header = expected
    if layout == "reordered":
        header = expected[::-1]
    elif layout == "repeated":
        header = expected[:2] + expected[1:]
    case.on(
        "data", Rows(header, _rows(case, "44", header)), where={"state": "44"}, chunk=1
    )

    folder = tmp_path / "partial"
    with engine.start(case.query, settings=RunSettings(retries=0)).result(
        timeout=60
    ) as result:
        _check_partial(result, case, expected)
        result.save(folder)
    with load_result(folder) as loaded:
        _check_partial(loaded, case, expected)


def test_agreeing_repeat_fits_the_same_fragment_budget(key):
    case = wide_case(60, {"44": ["001", "003"]})
    case.on("data", Fatal(), Fatal(), chunk=2)
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=60) as ordinary:
            (fragment,) = ordinary[0].fragments
            header = tuple(c.name for c in fragment.columns)
            limit = ordinary.retained_bytes
        repeated = header[:2] + header[1:]
        case.on("data", Rows(repeated, _rows(case, "44", repeated)), chunk=1)
        settings = RunSettings(retries=0, budgets=Budgets(retained_bytes=limit))
        with engine.start(case.query, settings=settings).result(timeout=60) as result:
            (fragment,) = result[0].fragments
            assert result.retained_bytes == limit
            assert fragment.page(0, fragment.n_rows).rows == _rows(case, "44", header)


@pytest.mark.parametrize("fault", ["mismatch", "exception"])
def test_closing_provisional_result_preserves_rows_for_reassembly(
    failed_sibling, monkeypatch, fault
):
    engine, case, expected = failed_sibling
    real = ledger.rows_problems
    provisional = []

    def fail_once(result):
        if provisional:
            return real(result)
        provisional.append(result)
        if fault == "exception":
            raise RuntimeError("first check failed")
        return ((result[0].fragments[0].partition, "first check disagreed"),)

    monkeypatch.setattr(ledger, "rows_problems", fail_once)
    with engine.start(case.query).result(timeout=60) as result:
        (first,) = provisional
        assert first.closed and first.retained_bytes == 0
        _check_partial(result, case, expected)
        assert any(n.code == "type.fallback_text" for n in result.notices) == (
            fault == "exception"
        )


def test_wrong_level_in_final_batch_rejects_entire_fragment(failed_sibling):
    engine, case, header = failed_sibling
    rows = _rows(case, "44", header)
    last = list(rows[-1])
    last[header.index("GEO_ID")] = "0400000US44"
    case.on(
        "data", Rows(header, rows[:-1] + (tuple(last),)), where={"state": "44"}, chunk=1
    )
    with engine.start(case.query, settings=RunSettings(retries=0)).result(
        timeout=60
    ) as result:
        _check_good_state(result, case)
        assert result[0].fragments == ()
        assert any(f.kind == "level_mismatch" for f in result.failures)


def test_reordered_header_with_an_agreeing_repeat_preserves_both_leaves(failed_sibling):
    engine, case, expected = failed_sibling
    header = expected[::-1] + (expected[2],)
    case.on("data", Rows(header, _rows(case, "44", header)), where={"state": "44"}, chunk=1)
    with engine.start(case.query, settings=RunSettings(retries=0)).result(timeout=60) as result:
        _check_partial(result, case, expected)
