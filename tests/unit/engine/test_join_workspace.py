"""A join must cover the rows it holds and release its reservation on every exit."""

import gc
import json
import random
import tracemalloc
import weakref

import pytest

from cendat.contracts import Budgets, ReplyTable, RunSettings
from cendat.engine import execute as X
from cendat.engine import replies as R
from cendat.engine.replies import table_batches
from cendat.testing import ReferenceEngine, Scenario, wide_case
from cendat.testing.world import ACS5_2023, COUNTY, _target

from .arrivals import reads_whole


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
            assert {f.work_id for f in result[0].fragments} == set(join.work.depends_on)
            assert all(f.n_rows == 3 for f in result[0].fragments)


@pytest.mark.parametrize("reordered", [False, True], ids=["ordered", "reordered"])
def test_the_reservation_covers_decoded_cells_across_all_chunks(reordered):
    """Count only the ASCII payload of distinct cells still alive at delivery.
    Even this lower bound must fit, before counting indexes and containers."""
    class Cell(str):
        """A decoded value we can observe without keeping it alive."""

    live = weakref.WeakSet()

    def read(body):
        for batch in table_batches(body):
            rows = tuple((Cell(value), state, county) for value, state, county in batch)
            live.update(row[0] for row in rows)
            yield rows

    n, width = 900, 1024
    chunks = []
    for k in range(13):
        header = (f"M{k}", "state", "county")
        rows = [(f"{k}/{i}".ljust(width), "10", f"{i:03d}") for i in range(1, n + 1)]
        if reordered and k:
            rows.reverse()
        body = json.dumps([header, *rows]).encode()
        table = ReplyTable.from_body(header=header, n_rows=n, body=body, read=read)
        chunks.append((f"w{k}", X._Chunk(header, table)))

    reserved = X._join_workspace(chunks)
    decoded_bytes = []
    counts = []

    def feed(batch):
        gc.collect()
        decoded_bytes.append(len(live) * width)
        counts.append(len(batch))

    assert X._join_tables(chunks, _target(ACS5_2023, COUNTY), feed) is None
    assert sum(counts) == n
    assert 0 < max(decoded_bytes) <= reserved


def _chunks(n, count, order, width=6):
    """Each chunk has 47 measures. Keep the bodies and drop all decoded cells."""
    rng = random.Random(85)
    chunks = []
    for k in range(count):
        header = ["state", "county"] + [f"M{k}_{j}" for j in range(47)]
        places = list(range(n))
        if k and order == "reverse":
            places.reverse()
        if k and order == "shuffle":
            rng.shuffle(places)
        rows = (["01", str(i)] + [str(i).zfill(width)] * 47 for i in places)
        body = json.dumps([header, *rows], separators=(",", ":")).encode()
        table = R.decode_reply(status=200, body=body).table
        chunks.append((str(k), X._Chunk(header, table)))
    return chunks


@pytest.mark.parametrize("order", ["ordered", "reverse", "shuffle", "large"])
def test_join_peak_including_its_output_fits_the_reserved_workspace(order):
    n, count, width = (256, 2, 1000) if order == "large" else (3000, 6, 6)
    chunks = _chunks(n, count, "reverse" if order == "large" else order, width)
    target = _target(ACS5_2023, COUNTY)
    seen = 0

    def check(rows):
        nonlocal seen
        for row in rows:
            assert row[:2] == ("01", str(seen))
            assert row[2:] == (str(seen).zfill(width),) * (47 * count)
            seen += 1

    reserved = X._join_workspace(chunks)
    gc.collect()
    tracemalloc.start()
    try:
        problem = X._join_tables(chunks, target, check)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert problem is None and seen == n
    assert peak <= reserved, (peak, reserved)


@pytest.mark.parametrize("n", [2000, 8000, 16000])
def test_each_body_is_decoded_at_most_twice_even_in_reverse_order(n, monkeypatch):
    chunks = _chunks(n, 2, "reverse")
    parsed = {}
    original = R._parse

    def counted(body, start, stop):
        rows = original(body, start, stop)
        parsed[id(body)] = parsed.get(id(body), 0) + len(rows)
        return rows

    monkeypatch.setattr(R, "_parse", counted)
    assert X._join_tables(chunks, _target(ACS5_2023, COUNTY), lambda rows: None) is None
    # Include a header per pass when the reader rechecks it.
    assert len(parsed) == 2
    assert all(n <= count <= 2 * (n + 1) for count in parsed.values()), parsed


def test_join_refused_before_a_single_batch_fits_leaves_no_partial_rows(key):
    case = wide_case(60, {"10": ["001", "003", "005"]})
    settings = RunSettings(budgets=Budgets(bytes_in_flight=64 * 1024))
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query, settings=settings).result(timeout=60) as result:
            (join,) = [r for r in result.coverage.work if r.work.kind == "join"]
            assert join.state == "limit_exceeded" and join.failure.limit == "bytes_in_flight"
            assert result[0].n_rows == 0 and result._account.outstanding() == {}


def test_a_smaller_grant_can_still_fit_a_join(key):
    case = wide_case(60, {"10": ["001", "003", "005"]})
    settings = RunSettings(budgets=Budgets(bytes_in_flight=256 * 1024))
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query, settings=settings).result(timeout=60) as result:
            assert result.complete and result[0].n_rows == 3
            assert result._account.outstanding() == {}


def test_an_indexed_body_preserves_quoted_text_and_whitespace(monkeypatch):
    def chunk(name, places):
        header = [name, "state", "county"]
        values = [[f'\\"] [ {place} 😄', "01", place] for place in places]
        body = ("[ " + (" , " + " " * 1000).join(json.dumps(r, ensure_ascii=False) for r in [header, *values]) + "]").encode()
        table = R.decode_reply(status=200, body=bytearray(body)).table
        return name, X._Chunk(header, table)

    chunks = [chunk("A", ["01", "02"]), chunk("B", ["02", "01"])]
    target = _target(ACS5_2023, COUNTY)
    expected = [(f'\\"] [ {i} 😄', "01", i, f'\\"] [ {i} 😄') for i in ("01", "02")]
    for hashed in (hash, lambda key: 1):
        monkeypatch.setattr(X, "_place_hash", hashed)
        out = []
        assert X._join_tables(chunks, target, out.extend) is None
        assert out == expected


def test_a_tight_grant_has_room_for_the_exact_pass(key, monkeypatch):
    case = wide_case(68, {"10": [f"{i:03d}" for i in range(1, 9)]})
    settings = RunSettings(budgets=Budgets(bytes_in_flight=512 * 1024))
    monkeypatch.setattr(X, "_place_hash", lambda key: 1)
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query, settings=settings).result(timeout=60) as result:
            assert result.complete and result[0].n_rows == 8
            assert result._account.outstanding() == {}


@pytest.mark.parametrize("room", [0, -1])
def test_exact_pass_checks_its_keys_before_indexing(room):
    chunks = _chunks(8, 2, "reverse")
    readers = [(wid, X._JoinReader(chunk, 1)) for wid, chunk in chunks]
    needed = sum(X._key_bytes(X._key(["01", str(i)])) for i in range(8))
    rows = []
    problem = X._join_indexed(readers, _target(ACS5_2023, COUNTY), rows.extend, 1, key_room=needed + room)
    if room == 0:
        assert problem is None and len(rows) == 8
    else:
        assert isinstance(problem, X.B.Refused) and problem.limit == "bytes_in_flight"
        assert not rows


@pytest.mark.parametrize("grant", [512 * 1024, 16 * 1024 * 1024])
def test_county_missing_from_one_chunk_is_a_join_failure(key, grant):
    from cendat.testing import Drop

    counties = [f"{i:03d}" for i in range(1, 9)]
    case = wide_case(68, {"10": counties})
    case.on("data", Drop(("007",)), chunk=1)
    settings = RunSettings(budgets=Budgets(bytes_in_flight=grant))
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query, settings=settings).result(timeout=60) as result:
            (join,) = [r for r in result.coverage.work if r.work.kind == "join"]
            assert join.failure.kind == "chunk_join_failed"
            assert sorted(f.n_rows for f in result[0].fragments) == [7, 8]
            assert result._account.outstanding() == {}


@pytest.mark.parametrize("missing", [False, True], ids=["collision", "missing"])
@pytest.mark.parametrize("extra", [-1, 0, 1, 4095, 4096, 256 * 1024])
def test_exact_join_from_the_first_fitting_grant(key, monkeypatch, missing, extra):
    from cendat.testing import Drop

    counties = [f"{i:03d}" for i in range(1, 16, 2)]
    case = wide_case(65, {"04": counties})
    if missing:
        case.on("data", Drop(("013",)), chunk=1)
    else:
        monkeypatch.setattr(X, "_place_hash", lambda key: 0)
    # Measure the actual bodies and the one-row minimum, independent of
    # the transport's JSON encoding.
    minimum = []
    original = X._join_workspace

    def observe(chunks, available=None):
        minimum.append(sum(c.table.body_bytes for _, c in chunks) + sum(X._join_layout(chunks)))
        return original(chunks, available)

    with monkeypatch.context() as patch:
        patch.setattr(X, "_join_workspace", observe)
        with ReferenceEngine(Scenario(case), key) as engine:
            reads_whole(engine.transport)
            with engine.start(case.query).result(timeout=60):
                pass
    case = wide_case(65, {"04": counties})
    if missing:
        case.on("data", Drop(("013",)), chunk=1)
    settings = RunSettings(budgets=Budgets(bytes_in_flight=minimum[0] + extra))
    with ReferenceEngine(Scenario(case), key) as engine:
        reads_whole(engine.transport)
        with engine.start(case.query, settings=settings).result(timeout=60) as result:
            (join,) = [r for r in result.coverage.work if r.work.kind == "join"]
            if extra < 0:
                assert join.state == "limit_exceeded" and join.failure.limit == "bytes_in_flight"
            elif missing:
                assert join.failure.kind == "chunk_join_failed"
            else:
                assert result.complete and result[0].n_rows == 8
            assert result._account.outstanding() == {}


def test_healthy_join_can_use_the_whole_window():
    chunks = []
    for k in range(2):
        cols = ("state", "county", *(f"M{k}_{j}" for j in range(10)))
        rows = [("06", str(i), *("12",) * 10) for i in range(1900)]
        body = json.dumps([cols, *rows], separators=(",", ":")).encode()
        chunks.append((str(k), X._Chunk(cols, R.decode_reply(status=200, body=body).table)))
    batches = []
    grant = X._join_workspace(chunks, 600_000)
    assert X._join_tables(chunks, _target(ACS5_2023, COUNTY), lambda rows: batches.append(len(rows)),
                          workspace_bytes=grant) is None
    assert max(batches) == 44 and sum(batches) == 1900


@pytest.mark.parametrize("grant", [1_650_000, 8 * 1024 * 1024])
def test_deep_exact_keys_fit_or_stop_before_the_grant_is_spent(grant):
    from cendat.contracts import LevelRef

    names = tuple(f"level{i}" for i in range(24))
    level = LevelRef(name=names[-1], requires=names[:-1])
    target = _target(ACS5_2023, level)
    chunks = []
    for k in range(2):
        cols = (*names, f"measure{k}")
        rows = [(str(i + k * 2700).zfill(20), *("a" * 20,) * 23, "4") for i in range(2700)]
        body = json.dumps([cols, *rows], separators=(",", ":")).encode()
        chunks.append((str(k), X._Chunk(cols, R.decode_reply(status=200, body=body).table)))
    gc.collect()
    tracemalloc.start()
    try:
        problem = X._join_tables(chunks, target, pytest.fail, workspace_bytes=grant)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak <= grant
    if isinstance(problem, X.B.Refused):
        assert grant == 1_650_000 and problem.limit == "bytes_in_flight"
    else:
        assert "different geographies" in problem
