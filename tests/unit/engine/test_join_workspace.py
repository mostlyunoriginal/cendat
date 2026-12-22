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
def test_exact_pass_reserves_its_keys_before_indexing(monkeypatch, room):
    chunks = _chunks(8, 2, "reverse")
    needed = X._exact_workspace(chunks)
    account = X.B.Account({"bytes_in_flight": needed + room})
    monkeypatch.setattr(X, "_place_hash", lambda key: 1)
    original = X._join_indexed
    observed = []

    def check(*args, exact):
        if exact:
            observed.append(account.reserved("bytes_in_flight"))
        return original(*args, exact=exact)

    monkeypatch.setattr(X, "_join_indexed", check)
    rows = []
    problem = X._join_tables(chunks, _target(ACS5_2023, COUNTY), rows.extend,
                             reserve=lambda n: account.reserve({"bytes_in_flight": n}))
    assert account.outstanding() == {}
    if room == 0:
        assert problem is None and len(rows) == 8 and observed == [needed]
    else:
        assert isinstance(problem, X.B.Refused) and problem.limit == "bytes_in_flight"
        assert not rows and not observed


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
