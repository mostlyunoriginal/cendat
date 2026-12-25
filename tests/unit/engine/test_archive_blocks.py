"""Results of many blocks, made small enough to have them in kilobytes: saved,
opened, paged, exported and retried; a chunk kept for inspection that takes
several blocks; what a save, an open and the ledger take in memory, which does
not grow with the number of blocks; and what is kept of a segment, which is
never taken for another's."""

import hashlib
import io
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from cendat.contracts import ALL, Attempt, Column, Expectation, Partition, QueryFileError, Resolution, Work, WorkRecord, intents_for
from cendat.engine import archive as A
from cendat.engine import ledger, load_result
from cendat.engine import planner as P
from cendat.engine import store as S
from cendat.engine.blocks import FileSource
from cendat.engine.store import Piece, Segment, SegmentRun, StoredResult, StoredSet
from cendat.testing import Fatal, ReferenceEngine, Scenario, county_case, large_case, wide_case

from .fixtures.archives import make_golden_archives as G
from .test_archive import same
from .traced_memory import measured, within

WHEN = datetime(2027, 1, 2, tzinfo=timezone.utc)
KiB = 1024


@pytest.fixture
def small(monkeypatch):
    """Segments of about 64 rows, and 16 KiB kept of what is read."""
    monkeypatch.setattr(S, "SEGMENT_ROWS", 64)
    monkeypatch.setattr(S.CACHE, "limit", 16 * KiB)


@pytest.fixture
def engine_of(key):
    made = []

    def build(case):
        made.append(ReferenceEngine(Scenario(case), key))
        return made[-1]

    yield build
    for e in made:
        e.close()


def blocks_of(rows_set):
    return len({id(p.segment) for p in rows_set.pieces})


# --------------------------------------------------------------------------
# In kilobytes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("from_disk", [False, True])
def test_a_result_of_many_blocks_is_saved_opened_paged_and_exported(small, engine_of, tmp_path, from_disk):
    case = large_case(1600, n_measures=5, counties=32)
    result = engine_of(case).start(case.query).result(timeout=30)
    s = result[0]
    assert s.n_rows == 1600 and blocks_of(s) >= 10
    A.save_result(result, tmp_path / "a", created_at=WHEN)
    with load_result(tmp_path / "a", from_disk=from_disk) as loaded:
        same(result, loaded)
        assert blocks_of(loaded[0]) == blocks_of(s) and S.CACHE.held <= S.CACHE.limit
        for start in (0, 63, 64, 65, 777, 1590):  # pages within a block and over the end of one
            assert loaded[0].page(start, start + 100).rows == s.page(start, start + 100).rows
        rows = [1599, 0, 800, 64, 63, 800]
        assert loaded.view().order(["B00001_001E"]) == result.view().order(["B00001_001E"])
        assert [loaded[0].page(r, r + 1).rows for r in rows] == [s.page(r, r + 1).rows for r in rows]
        result.to_csv(tmp_path / "result.csv")
        loaded.to_csv(tmp_path / "loaded.csv")
        assert (tmp_path / "result.csv").read_bytes() == (tmp_path / "loaded.csv").read_bytes()
        A.save_result(loaded, tmp_path / "b", created_at=WHEN)
    for name in ("manifest.json", "ledger.jsonl", "sets/0000.bin"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()
    result.close()


def _incomplete(engine_of, tmp_path):
    """A result with a chunk of 600 rows kept for inspection, saved."""
    counties = [f"{c:03d}" for c in range(1, 601)]
    case = wide_case(60, {"10": ["001", "003"], "44": counties})
    case.on("data", Fatal(), where={"state": "44"}, chunk=2)
    engine = engine_of(case)
    result = engine.start(case.query).result(timeout=30)
    result.save(tmp_path / "a")
    return case, engine, result


@pytest.mark.parametrize("from_disk", [False, True])
def test_a_kept_chunk_of_several_blocks_comes_back_as_one(small, engine_of, tmp_path, from_disk):
    case, engine, result = _incomplete(engine_of, tmp_path)
    (fragment,) = result[0].fragments
    assert isinstance(fragment.segment, SegmentRun) and len(fragment.segment.parts) >= 3 and fragment.n_rows == 600
    loaded = load_result(tmp_path / "a", from_disk=from_disk)
    same(result, loaded)
    (again,) = loaded[0].fragments
    first = fragment.segment.parts[0].n_rows
    for start, stop in ((0, 1), (first - 1, first + 1), (first, 600), (0, 600)):  # over the ends of its blocks
        assert again.page(start, stop).rows == fragment.page(start, stop).rows
        assert len(again.page(start, stop).rows) == stop - start
    run = engine.retry(loaded)
    loaded.close()
    complete = run.result(timeout=30)
    assert complete.complete and complete[0].n_rows == 602 and complete[0].fragments == ()
    complete.close()
    result.close()


def test_what_the_ledger_says_of_a_chunks_blocks_must_be_so(small, engine_of, tmp_path):
    _case, _engine, result = _incomplete(engine_of, tmp_path)
    result.close()
    path, manifest_path = tmp_path / "a" / "ledger.jsonl", tmp_path / "a" / "manifest.json"
    lines, manifest = path.read_bytes().splitlines(), json.loads(manifest_path.read_text(encoding="utf-8"))
    (at,) = [k for k, line in enumerate(lines) if line.startswith(b'{"fragment"')]
    record = json.loads(lines[at])["fragment"]
    assert record["rows"] == 600 and record["blocks"] >= 3
    changes = [{"blocks": record["blocks"] - 1}, {"blocks": record["blocks"] + 1}, {"blocks": 601}, {"rows": 599}, {"columns": record["columns"][:-1]},
               {"set": 1}, {"set": 2**40}]
    for change in changes:
        data = b"".join(line + b"\n" for line in [*lines[:at], json.dumps({"fragment": {**record, **change}}).encode(), *lines[at + 1:]])
        path.write_bytes(data)
        for entry in manifest["files"]:
            if entry["path"] == "ledger.jsonl":
                entry.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        manifest["sets"][0]["fragment_rows"] = change.get("rows", 600)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(QueryFileError) as info:
            load_result(tmp_path / "a")
        assert info.value.codes == ("file.damaged",), change
        assert "rows" not in change or "blocks hold another number of rows" in str(info.value)


@pytest.mark.parametrize("from_disk", [False, True])
def test_indexes_of_several_pages_and_levels_place_every_row(small, engine_of, tmp_path, monkeypatch, from_disk):
    """Pages of four entries: an index of three levels lies among and after
    the blocks. A page exchanged for its neighbour, or left out, is damage."""
    monkeypatch.setattr("cendat.engine.blockindex.PAGE_ROWS", 4)
    case = large_case(1600, n_measures=2, counties=32)
    result = engine_of(case).start(case.query).result(timeout=30)
    result.save(tmp_path / "a")
    path = tmp_path / "a" / "sets" / "0000.bin"
    data = path.read_bytes()
    blocks, places = A.ROOT.iter_unpack(data[-A.TRAILER_BYTES:])
    assert blocks[4] >= 2 and places[4] == 3 and places[5] == 32
    with load_result(tmp_path / "a", from_disk=from_disk) as loaded:
        same(result, loaded)
    # an index that says it ends a page sooner, its trailer's sum made right
    for index, field, value in ((1, 5, 28), (0, 5, blocks[5] - 4), (1, 4, 2)):
        roots = [list(blocks), list(places)]
        roots[index][field] = value
        _with_trailer(tmp_path / "a", data, roots)
        with pytest.raises(QueryFileError) as info:
            load_result(tmp_path / "a", from_disk=from_disk)
        assert info.value.codes == ("file.damaged",)
    result.close()


def _with_trailer(folder, data, roots):
    trailer = b"".join(A.ROOT.pack(*r) for r in roots)
    (folder / "sets" / "0000.bin").write_bytes(data[:-A.TRAILER_BYTES] + trailer)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["path"] == "sets/0000.bin":
            entry["sha256"] = hashlib.sha256(trailer).hexdigest()
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def _crlf(path):
    data = path.read_bytes().replace(b"\r\n", b"\n")
    path.write_bytes(data.replace(b"\n", b"\r\n"))


def test_an_archive_that_a_checkout_gave_other_line_ends(tmp_path):
    """The archives kept with the tests are exempt from it (``.gitattributes``:
    their bytes are what is tested). Where it happens to an archive all the
    same, nothing is read wrongly: a manifest is parsed, whatever ends its
    lines; the other files are what their sums say, or damage."""
    golden = Path(G.__file__).resolve().parent
    for name in G.NAMES:
        folder = tmp_path / name
        shutil.copytree(golden / name, folder)
        assert b"\r\n" not in (folder / "ledger.jsonl").read_bytes()
        manifest = folder / "manifest.json"
        manifest.write_text(json.dumps(json.loads(manifest.read_text(encoding="utf-8")), indent=1), encoding="utf-8")
        _crlf(manifest)
        assert manifest.read_bytes().count(b"\r\n") > 50
        with load_result(golden / name) as expected, load_result(folder) as loaded:
            same(expected, loaded)
        _crlf(folder / "ledger.jsonl")
        with pytest.raises(QueryFileError) as info:
            load_result(folder)
        assert info.value.codes == ("file.damaged",)


# --------------------------------------------------------------------------
# What it takes in memory
# --------------------------------------------------------------------------

COLUMNS = (Column(index=0, name="B01001_001E", declared_type="int", effective_type="int"), Column(index=1, name="NAME", role="name"),
           Column(index=2, name="state", role="geography"), Column(index=3, name="county", role="geography"))
CASE = county_case({"10": ["001", "003", "005"]}, variables=("B01001_001E",), geoids=False, name="blocks")
ROWS = 1000


def _segment(k):
    rows = [(str(10**6 + 7 * i + k), f"Place {k:03d} {i:05d} " + "x" * 40, "10", ("001", "003", "005")[i % 3]) for i in range(ROWS)]
    return Segment.from_rows(rows, range(4))


def _set(pieces):
    return StoredSet(target=CASE.query.targets[0], columns=COLUMNS, segments=pieces)


def _result(n):
    """One leaf answered by one reply, its rows in ``n`` blocks."""
    q = CASE.query
    leaf = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL)
    request = P.data_request(q.targets[0], leaf.path, ALL, ("B01001_001E", "NAME"))
    record = WorkRecord(work=Work(id="w000001", kind="data", partitions=("p000001",), request=request,
                                  expects=Expectation(columns=tuple(c.name for c in COLUMNS), path=leaf.path, codes=ALL)),
                        state="answered", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="ok", rows=n * ROWS),), rows=n * ROWS)
    coverage = ledger.build_coverage(intents_for(q), [leaf], [record], rows={"p000001": n * ROWS})
    pieces = [Piece(_segment(k), 0, ROWS, "p000001", "w000001") for k in range(n)]
    return StoredResult(run_id="r-00000000000000ab", parent_run_id=None, query=q, plan_digest="sha256:" + "0" * 64, catalog_generation=1,
                        started_at=WHEN, finished_at=WHEN, sets=(_set(pieces),), coverage=coverage,
                        resolution=Resolution(wildcards=(("state",),), unique_rows=(False,), geometry=(True,)))


@pytest.fixture(scope="module")
def halves():
    """Sets of 16 and of 64 blocks, half of the rows of each held by the
    set: a save writes each as a block made for it."""
    segments = [_segment(k) for k in range(64)]
    return {n: _set([Piece(s, 1, ROWS // 2, "p000001", "w000001") for s in segments[:n]]) for n in (16, 64)}


@pytest.mark.parametrize("what", ["the estimate", "a save"])
def test_a_save_holds_one_block_at_a_time_however_many_there_are(halves, tmp_path, what):
    peaks, sizes = {}, {}
    for n, rows_set in halves.items():
        with open(tmp_path / f"{n}.bin", "wb") as f:
            def write(handle):
                writer = A._Writer(None if what == "the estimate" else handle)
                counts, _digest = A._write_set(rows_set, writer)
                assert counts["segments"] == n
                return writer.pos

            sizes[n], peaks[n] = measured(write, prepare=lambda: f)
    block = sizes[16] // 16
    assert block > 24 * KiB and sizes[64] > 3.9 * sizes[16]
    # an entry of the index and a group of pieces are all that is kept of a block
    within(abs(peaks[64] - peaks[16]), 48 * KiB, "48 more blocks, where one block alone is larger than a half of this")
    within(peaks[64], 16 * block, "the most held at once, of 64 blocks")


def test_a_result_opened_from_disk_costs_less_than_its_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(S.CACHE, "limit", 0)
    held = {}
    for n in (8, 32):
        result = _result(n)
        result.save(tmp_path / str(n))
        size = (tmp_path / str(n) / "sets" / "0000.bin").stat().st_size
        folder = tmp_path / str(n)

        def opened(from_disk):
            with load_result(folder, from_disk=from_disk) as r:
                assert r[0].n_rows == n * ROWS
                rows = r[0].page(n * ROWS - 7, n * ROWS).rows
            return rows

        rows, from_disk = measured(lambda: opened(True))
        assert rows == result[0].page(n * ROWS - 7, n * ROWS).rows
        _rows, in_memory = measured(lambda: opened(False))
        assert in_memory > size
        held[n] = from_disk, size
        result.close()
    more = held[32][1] - held[8][1]
    assert more > 1200 * KiB
    within(held[32][0] - held[8][0], more // 4, f"{more:,} more bytes of rows")


def test_a_ledger_is_read_a_piece_at_a_time(tmp_path, monkeypatch):
    lines = [b'{"k":%d,"text":"%s"}' % (k, b"x" * (k % 3000)) for k in range(5000)]
    data = b"".join(line + b"\n" for line in lines)
    path = tmp_path / "ledger.bin"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    assert len(data) > 6 * KiB * KiB
    source = FileSource(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)))
    try:
        assert list(A._ledger_lines(source, len(data), digest)) == lines
        _none, peak = measured(lambda: [None for _ in A._ledger_lines(source, len(data), digest)])
        within(peak, 4 * KiB * KiB, f"reading {len(data):,} bytes of records and keeping none")
        head = data[:sum(len(line) + 1 for line in lines[:40])]
        for step in (1, 7, 64, len(head)):  # wherever a piece ends
            monkeypatch.setattr(A, "_CHUNK", step)
            assert list(A._ledger_lines(source, len(head), hashlib.sha256(head).hexdigest())) == lines[:40]
        with pytest.raises(QueryFileError, match="changed while it was read"):  # it is compared again as it is read
            list(A._ledger_lines(source, len(head), digest))
    finally:
        source.close()


# --------------------------------------------------------------------------
# What is kept of a segment is that segment's
# --------------------------------------------------------------------------


@pytest.fixture(params=["memory", "file"])
def placed(request, tmp_path):
    """Puts a segment where the test says: as it is, its columns kept; or in
    a file with nothing kept of it, each column made for the read that asks."""
    sources = []

    def place(segment):
        if request.param == "memory":
            return segment
        out = io.BytesIO()
        segment.sealed_block.copy(out.write)
        path = tmp_path / f"{len(sources)}.bin"
        path.write_bytes(out.getvalue())
        sources.append(FileSource(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))))
        return Segment.of_block(A.SealedBlock.checked(sources[-1], 0, len(out.getvalue())))

    yield place
    for source in sources:
        source.close()


@pytest.mark.parametrize("at", [1, 5, 39])
def test_a_wrong_code_is_found_behind_columns_that_were_made_for_a_moment(placed, at):
    """A column may be made for the read that asks for it, and the next then
    has its place in memory: what was found of one is not the other's. Every
    block has a dictionary of codes; one has a blank among them."""
    codes = [["001", "003", "005"][i % 3] for i in range(60)]
    pieces = []
    for k in range(40):
        county = ["  " if k == at and i == 30 else c for i, c in enumerate(codes)]
        segment = placed(Segment.from_rows([("1", "a", "10", c) for c in county], range(4)))
        assert segment.column(3).kind == "dict"
        pieces.append(Piece(segment, 0, 60, f"p{k + 1:06d}", f"w{k + 1:06d}"))
    found = S.geography_problems([_set(pieces)])
    assert [partition for partition, _ in found] == [f"p{at + 1:06d}"]


def test_an_order_by_dictionaries_of_many_segments_is_each_ones_own(placed):
    """Every segment's dictionary holds other numbers behind the same codes."""
    pieces, expected = [], []
    for k in range(40):
        values = [str((40 - k) * 10**12 + i % 3) if i % 7 else None for i in range(60)]
        segment = placed(Segment([S.encode_column(values), S.encode_column(["a"] * 60), S.encode_column(["10"] * 60),
                                  S.encode_column([f"{i:03d}" for i in range(60)])], 60))
        expected += [None if v is None else int(v) for v in values]
        pieces.append(Piece(segment, 0, 60, "p000001", "w000001"))
    assert {p.segment.column(0).kind for p in pieces} == {"dict"}
    result = _result(1)
    try:
        rows_set = _set(pieces)
        assert list(rows_set.column(0, typed=True)) == expected
        converted = {}  # what an ordering keeps of the dictionaries it has converted
        got = [v for p in pieces for v in S._key_cells(p.segment, 0, 0, 60, "int", converted)[0]]
        assert got == expected and len(converted) == 40
    finally:
        result.close()


def test_a_block_that_is_written_again_is_the_same_block():
    """What a save writes of a sealed segment is what the segment holds."""
    segment = _segment(3)
    out = io.BytesIO()
    writer = A._Writer(out)
    entry = writer.block(segment)
    data = out.getvalue()[entry.offset:entry.offset + entry.length]
    assert entry.digest == hashlib.sha256(data).digest() and entry.n_rows == ROWS
    again = io.BytesIO()
    loaded = A._Writer(again).block(Segment.of_block(A.SealedBlock.checked(A.MemorySource(data), 0, len(data))))
    assert again.getvalue() == out.getvalue()[:entry.offset + entry.length] and loaded == entry
