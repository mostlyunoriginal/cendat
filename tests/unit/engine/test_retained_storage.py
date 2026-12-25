"""What a result holds is counted truthfully, and the store can always afford
what it has accepted.

* The account agrees with the storage each builder, staged batch, segment
  and result retains. The full memory estimate also counts the ledger and
  the boundary index.
* Rows are reserved in the plain form they can always keep: committing and
  publishing them never needs more, and sealing never makes a segment
  larger.
* Sealing reads a column a block at a time, and a large reply is sealed a
  bounded segment at a time.
* Nothing is committed over ``retained_bytes``: the transaction that does
  not fit ends ``limit_exceeded`` before it is part of the result, and no
  result is published over the limit.
* Fragments are written from their chunk's batches and counted; the join
  reads its chunks a batch at a time, with an index of a bounded number of
  bytes a row.
* A retry is charged what it carries, from the first moment, and refused
  when its limit is below that.
"""

import gc
import random
import tracemalloc
import weakref

import pytest

from cendat.contracts import (
    Budgets,
    CendatError,
    PlanPolicy,
    RunSettings,
    RunState,
)
from cendat.engine import Credential, load_result
from cendat.engine import budget as B
from cendat.engine import driver as D
from cendat.engine import execute as X
from cendat.engine import ledger as L
from cendat.engine import store as S
from cendat.testing import (
    TEST_KEY,
    Fatal,
    ReferenceEngine,
    ReferenceHarness,
    Retryable,
    Scenario,
    county_case,
    wide_case,
)
from cendat.testing.harness import Fault
from cendat.testing.world import ACS5_2023, COUNTY, SERIES, _target

from . import acceptance as A
from .arrivals import reads_whole
from .big_tables import BodyTransport, header_of, shape
from .catalog_support import until

WAIT = 60
MiB = 1024 * 1024
THREE = {"10": ["001", "003", "005"]}


@pytest.fixture
def accounts(monkeypatch):
    """Every account a run or a preview makes, in order."""
    made = []
    real = B.Account.for_budgets.__func__

    def recording(cls, budgets):
        account = real(cls, budgets)
        made.append(account)
        return account

    monkeypatch.setattr(B.Account, "for_budgets", classmethod(recording))
    return made


def _run_account(accounts):
    """The account of the last run that did any work (else the last made:
    a run cancelled before it planned any)."""
    working = [a for a in accounts if a.used("work")]
    return working[-1] if working else accounts[-1]


@pytest.fixture
def make(key):
    made = []

    def build(*cases):
        engine = ReferenceEngine(Scenario(*cases), key)
        made.append(engine)
        return engine

    yield build
    for engine in made:
        engine.close()


def _failed_join_case(name="failed_join"):
    """Two states of sixty measures, asked for in chunks: state 44's second
    chunk fails (every time it is asked for), so its first is kept as a
    fragment."""
    case = wide_case(60, {"10": ["001", "003"], "44": ["001", "003"]}, name=name)
    case.on("data", *[Fatal()] * 50, where={"state": "44"}, chunk=2)
    return case


def _geometry_case():
    return county_case({"10": ["001", "003", "005"], "44": ["001", "003"]}, geometry=True, name="with_boundaries")


# --------------------------------------------------------------------------
# One way to say what is held
# --------------------------------------------------------------------------


def _expected_retained(result):
    """What :func:`retained_of` must count for a result, part by part."""
    segments = {}
    pieces = 0
    total = 0
    for s in result.sets:
        for p in s.pieces:
            pieces += 1
            segments[id(p.segment)] = p.segment
        for f in s.fragments:
            total += S.FRAGMENT_BYTES
            segments[id(f.segment)] = f.segment
        if s.geometry is not None:
            total += sum(S.feature_bytes(f) for f in s.geometry.features())
    return total + pieces * S.PIECE_BYTES + sum(seg.nbytes for seg in segments.values())


def test_held_bytes_counts_every_part_of_a_result_published_or_loaded(make, tmp_path):
    with_fragments, with_boundaries = _failed_join_case(), _geometry_case()
    engine = make(with_fragments, with_boundaries)
    for case in (with_fragments, with_boundaries):
        result = engine.start(case.query).result(timeout=WAIT)
        assert result.retained_bytes == S.retained_of(result) == _expected_retained(result) > 0
        assert result.held_bytes == S.held_bytes(result) > result.retained_bytes
        parts = (result[0].fragments, result[0].geometry)
        assert any(parts), case.name
        # A reader building an index does not change the storage charge.
        before = result.retained_bytes
        if result[0].geometry is not None:
            for row in range(result[0].n_rows):
                assert row in result[0].geometry.rows(result[0].geoid(row))
        assert len(result[0]._geoids()) == result[0].n_rows
        assert result.retained_bytes == before
        folder = tmp_path / case.name
        result.save(folder)
        result.close()
        assert result.retained_bytes == 0
        loaded = load_result(folder)
        try:
            assert loaded.retained_bytes == S.retained_of(loaded) == _expected_retained(loaded) > 0
            assert loaded.held_bytes == S.held_bytes(loaded) > loaded.retained_bytes
        finally:
            loaded.close()
        assert loaded.retained_bytes == 0


def test_held_bytes_of_staged_rows_a_builder_and_a_segment_are_one_count():
    rows = [(str(i), f"name {i}", "10", f"{i % 7:03d}") for i in range(700)]
    staged = S.StagedRows(4, range(4))
    for a in range(0, 700, 256):
        staged.write(staged.prepare(rows[a:a + 256]))
    (segment,) = staged.segments
    assert staged.nbytes == S.held_bytes(staged) == segment.nbytes + S.PIECE_BYTES
    open_bytes = segment.nbytes
    assert open_bytes == S.SEGMENT_FIXED + 4 * S.COLUMN_BYTES + sum(b.nbytes for b in segment.blocks)
    builder = S.SegmentBuilder(4)
    (piece,) = builder.commit(staged, partition="p000001", work="w000001")
    assert builder.nbytes == S.held_bytes(builder) == S.held_bytes([piece]) == open_bytes + S.PIECE_BYTES
    builder.seal()
    assert builder.nbytes == S.held_bytes(piece) == segment.nbytes + S.PIECE_BYTES < open_bytes + S.PIECE_BYTES
    # a segment shared by two pieces is counted once, a piece once however often it is named
    assert S.held_bytes([piece, piece, segment]) == S.held_bytes(piece)


def _agreement_hooks(monkeypatch, seen):
    """After every commit, sealing at publication, fragment kept and
    boundary merged: the run's account holds what the execution holds."""

    def check(execution, when):
        seen.append((when, execution.account.used("retained_bytes"), execution.held()))

    def after(name):
        real = getattr(X._Execution, name)

        def wrapped(self, *args, **kwargs):
            out = real(self, *args, **kwargs)
            check(self, name)
            return out

        monkeypatch.setattr(X._Execution, name, wrapped)

    for name in ("_store", "_keep_fragments", "_geometry", "_drop_fragments"):
        after(name)
    build = X._Execution._build

    def built(self, *args, **kwargs):
        result = build(self, *args, **kwargs)
        check(self, "_build")
        return result

    monkeypatch.setattr(X._Execution, "_build", built)


@pytest.mark.parametrize("which", ["rows", "fragments", "boundaries", "retry"])
def test_the_account_and_the_count_agree_after_each_commit_seal_publication_and_close(make, accounts, monkeypatch, which):
    seen = []
    _agreement_hooks(monkeypatch, seen)
    case = {"rows": county_case(THREE), "fragments": _failed_join_case(), "boundaries": _geometry_case(),
            "retry": county_case({"10": ["001", "003", "005"], "44": ["001", "003"]}, name="retried")}[which]
    if which == "retry":
        case.on("data", *[Retryable()] * 4, where={"state": "44"})
    engine = make(case)
    result = engine.start(case.query).result(timeout=WAIT)
    if which == "retry":
        parent = result
        result = engine.retry(parent).result(timeout=WAIT)
        assert any(p.segment is q.segment for p in result[0].pieces for q in parent[0].pieces)
    account = _run_account(accounts)
    assert seen and all(used == held for _when, used, held in seen), seen
    assert {"_store", "_build"} <= {when for when, _, _ in seen}
    # The account holds only the result's storage charge.
    assert account.used("retained_bytes") == result.retained_bytes == S.retained_of(result) > 0
    assert all(a.outstanding() == {} for a in accounts)
    result.close()
    # Closing releases that charge. The ledger is still readable.
    assert result.retained_bytes == 0 and account.used("retained_bytes") == 0
    if which == "retry":
        assert parent.retained_bytes > 0
        parent.close()


# --------------------------------------------------------------------------
# A form the store can always afford
# --------------------------------------------------------------------------


def _no_growth_after_the_fact(monkeypatch):
    """Record any growth during reconciliation after a commit or seal."""
    grown = []
    real = X._Execution._held_changed

    def reconcile(self, delta):
        if delta > 0:
            grown.append(delta)
        return real(self, delta)

    monkeypatch.setattr(X._Execution, "_held_changed", reconcile)
    return grown


def test_committing_and_publishing_rows_never_need_more_than_was_reserved(make, monkeypatch):
    grown = _no_growth_after_the_fact(monkeypatch)
    big = county_case({"10": [f"{i:03d}" for i in range(1, 400, 2)]}, name="two_hundred")
    cases = (county_case(THREE), _failed_join_case(), _geometry_case(), big)
    engine = make(*cases)
    for case in cases:
        result = engine.start(case.query).result(timeout=WAIT)
        assert result._account.used("retained_bytes") == result.retained_bytes > 0
        result.close()
    assert grown == []


def test_sealing_never_makes_a_segment_larger():
    rng = random.Random(7)
    for _ in range(200):
        n = rng.randint(1, 300)
        width = rng.randint(1, 5)
        pools = [[None, "10", "44", "001", "x", "-1", "007", "ñé"][: rng.randint(1, 8)] for _ in range(width)]
        rows = [tuple(rng.choice(pool) if rng.random() < 0.7 else str(rng.randint(-10**6, 10**6)) for pool in pools)
                for _ in range(n)]
        segment = S.Segment.open(width)
        staged = S.StagedRows(width, range(width))
        for a in range(0, n, 64):
            staged.write(staged.prepare(rows[a:a + 64]))
        (segment,) = staged.segments
        before = segment.nbytes
        cells = [segment.cells(j) for j in range(width)]
        segment.seal()
        assert segment.nbytes <= before
        assert [segment.cells(j) for j in range(width)] == cells


def test_a_segment_sealed_without_workspace_keeps_its_plain_form(accounts):
    account = B.Account({"bytes_in_flight": 1})
    staged = S.StagedRows(2, range(2), account)
    staged.write(staged.prepare([(str(i), "10") for i in range(300)]))
    segment = staged.segment
    before, cells = segment.nbytes, segment.cells(0)
    segment.seal()
    assert segment.sealed and isinstance(segment.columns[0], S.BlockColumn) and segment.nbytes == before
    assert segment.cells(0) == cells and account.outstanding() == {}
    roomy = B.Account({"bytes_in_flight": None})
    staged = S.StagedRows(2, range(2), roomy)
    staged.write(staged.prepare([(str(i), "10") for i in range(300)]))
    staged.segment.seal()
    assert isinstance(staged.segment.columns[0], S.IntColumn) and roomy.outstanding() == {}


# --------------------------------------------------------------------------
# Sealing in bounded blocks
# --------------------------------------------------------------------------


def test_sealing_reads_a_column_a_block_at_a_time(monkeypatch):
    calls = []
    for cls in (S.Block, S.BlockColumn, S.TextColumn):
        real = cls.cells

        def counted(self, *args, _real=real):
            out = _real(self, *args)
            calls.append(len(out))
            return out

        monkeypatch.setattr(cls, "cells", counted)
    rows = [(str(i), f"County {i % 500}", "10") for i in range(20_000)]
    staged = S.StagedRows(3, range(3), bounded=False)
    for a in range(0, len(rows), S.SEAL_ROWS):
        staged.write(staged.prepare(rows[a:a + S.SEAL_ROWS]))
    calls.clear()
    staged.segment.seal()
    assert calls and max(calls) <= S.SEAL_ROWS, max(calls)
    assert [type(c) for c in staged.segment.columns] == [S.IntColumn, S.DictColumn, S.DictColumn]


def test_a_large_reply_is_written_and_sealed_a_bounded_segment_at_a_time(monkeypatch):
    sealed = []
    real = S.Segment._seal

    def recording(self, **kw):
        if not self.sealed:
            sealed.append((self.n_rows, self._held))
        return real(self, **kw)

    monkeypatch.setattr(S.Segment, "_seal", recording)
    engine, case = _big_engine("tract", 6 * MiB)
    try:
        result = engine.start(case.query).result(timeout=WAIT)
        assert result.complete and len(result[0].pieces) > 1
        assert {p.partition for p in result[0].pieces} == {result.coverage.partitions[0].id}
        # each segment sealed on its own, none more than one block past the limits
        assert len(sealed) == len(result[0].pieces)
        assert all(n <= S.SEGMENT_ROWS + S.SEAL_ROWS for n, _ in sealed)
        assert all(held <= S.SEGMENT_BYTES + S.Block.size(S.SEAL_ROWS, 6, 64 * 1024) for _, held in sealed)
        result.close()
    finally:
        engine.close()


def _big_engine(name, size, *, settings=None):
    case, write = shape(name)
    transport = BodyTransport()
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), transport=transport)
    plan = engine.plan(case.query, settings=settings) if settings is not None else engine.plan(case.query)
    (request,) = [w.request for w in plan.work if w.kind == "data"]
    transport.body, _ = write(header_of(request), size)
    return engine, case


# The memory of storing a table, through the engine to the published
# result, is measured with the memory of decoding it: test_decode_memory.py.


# --------------------------------------------------------------------------
# The limit holds, before commitment
# --------------------------------------------------------------------------


def _data_leaves(result):
    return [r for r in result.coverage.work if r.work.kind in ("data", "join", "confirm")]


@pytest.mark.parametrize("limit", [1, 250, 350, 1200, 4000, 6000, None])
def test_the_three_county_query_is_never_published_over_its_limit_on_retained_bytes(make, accounts, limit):
    case = county_case(THREE)
    budgets = Budgets(retained_bytes=limit) if limit else Budgets()
    run = make(case).start(case.query, settings=RunSettings(retries=0, budgets=budgets))
    result = run.result(timeout=WAIT)
    try:
        assert result.retained_bytes == S.retained_of(result)
        if limit is not None:
            assert result.retained_bytes <= limit
        if result.complete:
            assert run.state == RunState.COMPLETED and result[0].n_rows == 3
        else:
            assert run.state == RunState.INCOMPLETE and result[0].n_rows == 0
            (work,) = _data_leaves(result)
            assert work.state == "limit_exceeded" and work.failure.limit == "retained_bytes"
            assert [n.path for n in result.notices if n.code == "plan.too_large"] == [("budgets", "retained_bytes")]
        assert all(a.outstanding() == {} for a in accounts)
    finally:
        result.close()
    if limit in (1, 250, 350, 1200):
        assert not result.complete


def test_the_smallest_limit_that_completes_the_query_is_what_staging_reserves(make):
    case = county_case(THREE)
    engine = make(case)
    healthy = engine.start(case.query).result(timeout=WAIT)
    needed = S.Block.size(3, len(healthy[0].columns), 0)  # less than any reply of three rows can need
    healthy.close()
    low, high = needed, 100_000
    while low < high:  # the smallest limit under which the run completes
        mid = (low + high) // 2
        r = engine.start(case.query, settings=RunSettings(retries=0, budgets=Budgets(retained_bytes=mid))).result(timeout=WAIT)
        done = r.complete
        assert r.retained_bytes <= mid
        r.close()
        low, high = (low, mid) if done else (mid + 1, high)
    r = engine.start(case.query, settings=RunSettings(retries=0, budgets=Budgets(retained_bytes=low))).result(timeout=WAIT)
    assert r.complete and r.retained_bytes <= low
    r.close()


@pytest.mark.parametrize("limit", [1, 2_000])
def test_a_failed_join_keeps_no_fragment_past_the_limit_and_counts_what_it_keeps(make, accounts, limit):
    case = _failed_join_case()
    engine = make(case)
    healthy = engine.start(case.query).result(timeout=WAIT)
    assert healthy[0].fragments
    healthy.close()
    result = engine.start(case.query, settings=RunSettings(retries=0, budgets=Budgets(retained_bytes=limit))).result(timeout=WAIT)
    try:
        assert result.retained_bytes <= limit and result.retained_bytes == S.retained_of(result)
        assert _run_account(accounts).used("retained_bytes") == result.retained_bytes
        if limit == 1:
            assert result.retained_bytes == 0 and result[0].fragments == () and result[0].n_rows == 0
        assert all(a.outstanding() == {} for a in accounts)
    finally:
        result.close()
    roomy = engine.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
    try:
        assert roomy[0].fragments and roomy.retained_bytes == _expected_retained(roomy)
        assert roomy.retained_bytes > S.held_bytes([p for s in roomy.sets for p in s.pieces])  # the fragments count
    finally:
        roomy.close()


def _parent_and_carried(make):
    case = county_case({"10": ["001", "003", "005"], "44": ["001", "003"]}, geometry=True, name="carried")
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    engine = make(case)
    parent = engine.start(case.query).result(timeout=WAIT)
    assert not parent.complete and parent[0].n_rows == 3
    carried = S.held_bytes([p for s in parent.sets for p in s.pieces],
                           [list(s.geometry.features()) for s in parent.sets if s.geometry is not None])
    return engine, parent, carried


def test_a_retry_whose_limit_is_below_what_it_carries_is_refused_naming_the_smallest_limit(make):
    engine, parent, carried = _parent_and_carried(make)
    try:
        for limit in (1, carried - 1):
            run = engine.retry(parent, settings=RunSettings(budgets=Budgets(retained_bytes=limit)))
            assert run.wait(WAIT) and run.state == RunState.FAILED
            with pytest.raises(CendatError) as info:
                run.result(timeout=WAIT)
            (issue,) = info.value.issues
            assert issue.code == "plan.too_large" and issue.path == ("budgets", "retained_bytes")
            assert f"at least {carried:,}" in issue.message
            assert not [s for s in engine.sent if s.run_id == run.id and s.kind == "data"]
        # at exactly what it carries, it is admitted (what it adds may then not fit)
        run = engine.retry(parent, settings=RunSettings(budgets=Budgets(retained_bytes=carried)))
        result = run.result(timeout=WAIT)
        assert run.state != RunState.FAILED and result.retained_bytes <= carried
        result.close()
    finally:
        parent.close()


# --------------------------------------------------------------------------
# Fragments and the join
# --------------------------------------------------------------------------


def test_a_fragment_is_written_from_its_chunks_batches_never_from_all_its_rows(make, monkeypatch):
    def whole(self):
        raise AssertionError("a chunk was read as one list of rows")

    monkeypatch.setattr(X._Chunk, "rows", whole)
    batches = []
    real = X._Chunk.batches

    def counted(self):
        batches.append(self.n_rows)
        return real(self)

    monkeypatch.setattr(X._Chunk, "batches", counted)
    case = _failed_join_case()
    engine = make(case)
    reads_whole(engine.transport)
    result = engine.start(case.query).result(timeout=WAIT)
    try:
        (fragment,) = result[0].fragments
        assert fragment.segment.sealed and fragment.n_rows == 2
        assert isinstance(fragment.segment.columns[0], S.BlockColumn)  # the plain form, no workspace taken
        names, rows = fragment._contents()
        assert len(rows) == 2 and "state" in names and batches
    finally:
        result.close()


def _old_join(replies, target):
    """The join as it was before it read its chunks a batch at a time: the
    rule the join keeps, written plainly."""
    geo = list(target.level.hierarchy)
    ident = [n for n in ("GEO_ID", "NAME") if all(n in h for _, h, _ in replies)]
    keyed = []
    for wid, header, rows in replies:
        if any(g not in header for g in geo):
            return f"Chunk {wid} lacks the geography columns to join on."
        pos = [list(header).index(g) for g in geo]
        keys = [tuple(r[q] for q in pos) for r in rows]
        if any(None in k for k in keys):
            return f"Chunk {wid} has a null geography code."
        if len(set(keys)) != len(keys):
            return f"Chunk {wid} repeats a geography, so its rows cannot be joined."
        keyed.append((header, dict(zip(keys, rows)), keys))
    first_keys = keyed[0][2]
    if any(set(k[2]) != set(first_keys) for k in keyed[1:]):
        return "The chunks hold different geographies."
    for name in ident:
        values = None
        for header, by_key, _ in keyed:
            q = list(header).index(name)
            mine = {k: r[q] for k, r in by_key.items()}
            if values is not None and mine != values:
                return f"The chunks disagree on {name}."
            values = mine
    out_header = []
    sources = []
    for k, (header, _by_key, _) in enumerate(keyed):
        for i, h in enumerate(header):
            if h not in out_header:
                out_header.append(h)
                sources.append((k, i))
    return out_header, [tuple(keyed[k][1][key][i] for k, i in sources) for key in first_keys]


def _random_chunks(rng):
    """Chunks of the same places in random orders, now and then spoiled:
    a place missing, repeated, foreign or null; an identifier that
    disagrees; a chunk without its geography."""
    n = rng.randint(0, 40)
    places = [("10", f"{i:03d}") for i in rng.sample(range(1, 200), n)]
    k = rng.randint(2, 4)
    replies = []
    for c in range(k):
        header = [f"M{c}_{j}" for j in range(rng.randint(1, 3))] + (["GEO_ID"] if rng.random() < 0.8 else []) + \
                 (["NAME"] if rng.random() < 0.5 else []) + ["state", "county"]
        order = list(places)
        if c and rng.random() < 0.6:
            rng.shuffle(order)
        rows = []
        for s, county in order:
            row = {f"M{c}_{j}": str(rng.randint(0, 9)) for j in range(3)}
            row.update(GEO_ID=f"0500000US{s}{county}", NAME=f"County {county}", state=s, county=county)
            rows.append(tuple(row[h] for h in header))
        spoil = rng.random()
        if rows and spoil < 0.08:
            rows.pop(rng.randrange(len(rows)))
        elif rows and spoil < 0.16:
            rows.append(rows[rng.randrange(len(rows))])
        elif spoil < 0.24:
            rows.append(tuple("999" if h == "county" else "10" if h == "state" else "x" for h in header))
        elif rows and spoil < 0.30:
            i = rng.randrange(len(rows))
            rows[i] = tuple(None if h == "county" else v for h, v in zip(header, rows[i]))
        elif rows and spoil < 0.40 and "GEO_ID" in header:
            i = rng.randrange(len(rows))
            rows[i] = tuple("0500000US99999" if h == "GEO_ID" else v for h, v in zip(header, rows[i]))
        elif rows and spoil < 0.46 and "NAME" in header:
            i = rng.randrange(len(rows))
            rows[i] = tuple("Elsewhere" if h == "NAME" else v for h, v in zip(header, rows[i]))
        elif spoil < 0.48:
            header = header[:-1]
            rows = [r[:-1] for r in rows]
        replies.append((f"w{c + 1:06d}", header, rows))
    return replies


def test_the_join_keeps_todays_rule_and_order_whatever_the_order_of_its_chunks():
    target = _target(ACS5_2023, COUNTY)
    rng = random.Random(11)
    for _ in range(400):
        replies = _random_chunks(rng)
        expected = _old_join(replies, target)
        assert X._join_rows(replies, target) == expected
        chunks = [(wid, X._Rows(header, rows)) for wid, header, rows in replies]
        out = []
        # Deliver one joined row at a time even when the inputs are reordered.
        problem = X._join_tables(chunks, target, out.extend, window_bytes=1)
        assert (problem if problem is not None else (X._joined_header(chunks), out)) == expected


def test_a_join_takes_its_staged_result_and_a_bounded_index_beyond_its_bodies(monkeypatch):
    measured = {}
    real = X._Execution._join

    def traced(self, ws):
        rows = max(self.chunks[d].n_rows for d in ws.work.depends_on if d in self.chunks)
        gc.collect()
        tracemalloc.start()
        before = tracemalloc.get_traced_memory()[0]
        try:
            real(self, ws)
        finally:
            after, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
        measured[rows] = (peak - before, after - before)

    monkeypatch.setattr(X._Execution, "_join", traced)
    settings = RunSettings(plan=PlanPolicy(max_columns=16))  # sixty measures: four chunks
    for rows in (2_000, 4_000):
        case, write = shape("chunked")
        transport = BodyTransport(make=lambda request, rows=rows: write(header_of(request), rows=rows)[0])
        engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), transport=transport)
        try:
            result = engine.start(case.query, settings=settings).result(timeout=WAIT)
            assert result.complete and result[0].n_rows == rows
            assert len([w for w in result.coverage.work if w.work.kind == "data"]) == 4
            result.close()
        finally:
            engine.close()
    for rows, (peak, staged) in measured.items():
        # beyond what the join leaves staged: its index, a bounded number of bytes a row, and a fixed
        # scratch (a batch of each chunk, and sealing one segment of the joined rows)
        assert peak - staged < X.JOIN_ROW_BYTES * rows + 5 * MiB, (rows, (peak - staged) / MiB, staged / MiB)
    (small, _), (large, _) = measured[2_000], measured[4_000]
    assert large < 2.6 * small


# --------------------------------------------------------------------------
# What a retry carries
# --------------------------------------------------------------------------


def test_a_retry_is_charged_what_it_carries_once_matched_and_not_its_parents_fragments(make, monkeypatch):
    charged = []
    real = D._Driver._charge_carried

    def recording(self, segments, fragments, features):
        assert not fragments
        real(self, segments, fragments, features)
        charged.append((S.held_bytes(segments, features), self.ctx.account.used("retained_bytes"), self.control.state))

    monkeypatch.setattr(D._Driver, "_charge_carried", recording)
    case = wide_case(60, {"10": ["001", "003"], "44": ["001", "003"]}, name="carried_fragments")
    case.on("data", Fatal(), where={"state": "44"}, chunk=2)
    engine = make(case)
    parent = engine.start(case.query).result(timeout=WAIT)
    try:
        assert parent[0].fragments
        child = engine.retry(parent).result(timeout=WAIT)
        ((carried, used, state),) = charged
        pieces = [p for p in parent[0].pieces if p.partition in {q.partition for q in child[0].pieces}]
        # charged while the retry resolves, for what it matched, before it
        # plans anything
        assert carried == used == S.held_bytes(pieces) > 0 and state == RunState.RESOLVING
        assert carried < parent.retained_bytes  # the parent's fragment is not carried, nor charged
        assert child.retained_bytes == S.retained_of(child)
        child.close()
    finally:
        parent.close()


def _collected(ref):
    gc.collect()
    return ref() is None


@pytest.mark.parametrize("parent_first", [True, False])
def test_closing_the_parent_and_the_retry_in_either_order_frees_what_only_it_held(make, parent_first):
    case = county_case({"10": ["001", "003", "005"], "44": ["001", "003"]}, name="freed")
    case.on("data", Retryable(), where={"state": "44"})
    engine = make(case)
    parent = engine.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
    child = engine.retry(parent).result(timeout=WAIT)
    shared = {id(p.segment) for p in child[0].pieces} & {id(p.segment) for p in parent[0].pieces}
    assert shared
    parent_only = [weakref.ref(p.segment) for p in parent[0].pieces if id(p.segment) not in shared]
    child_only = [weakref.ref(p.segment) for p in child[0].pieces if id(p.segment) not in shared]
    both = [weakref.ref(p.segment) for p in parent[0].pieces if id(p.segment) in shared]
    assert child_only and both
    first, second = (parent, child) if parent_first else (child, parent)
    first_only = parent_only if parent_first else child_only
    first.close()
    assert all(_collected(r) for r in first_only)
    assert not any(_collected(r) for r in both) and second.retained_bytes > 0
    second.close()
    assert all(_collected(r) for r in both + parent_only + child_only)


# --------------------------------------------------------------------------
# Random limits and failures over the fixed test world
# --------------------------------------------------------------------------


CASES = {
    "split": (_target(ACS5_2023, COUNTY), {"state": "10", "county": ["001", "003", "005", "999"]}),
    "chunked": (_target(ACS5_2023, COUNTY, SERIES[:60]), {"state": "44", "county": ["001", "003", "005", "007", "999"]}),
    "geometry": (_target(ACS5_2023, COUNTY), {"state": "44", "county": ["001", "003", "005", "007"]}),
}


@pytest.fixture(scope="module")
def world():
    from cendat.contracts import Clause, Options, Query

    harness = ReferenceHarness()
    queries = {}
    for name, (target, where) in CASES.items():
        queries[name] = Query(targets=(target,), scope=(Clause(where=where),),
                              options=Options(names=True, geoids=True, geometry=name == "geometry"))
        harness.add_case(f"stored_{name}", queries[name])
    harness.queries = queries
    yield harness
    harness.close()


def _check(result, account, accounts, limit, expected):
    # A cancelled run does not wait for the thread that was reading a reply, whose
    # room for rows is given back as it ends.
    given_back = lambda: all(a.outstanding() == {} for a in accounts)  # noqa: E731
    cancelled = any(w.state == "cancelled" for w in result.coverage.work)
    assert until(given_back, WAIT) if cancelled else given_back(), [a.outstanding() for a in accounts]
    assert result.retained_bytes == S.retained_of(result) == account.used("retained_bytes")
    if limit is not None:
        assert result.retained_bytes <= limit
    A.check_result(result, expected)
    if result.complete:
        assert result.failures == () and result.data_complete


@pytest.mark.parametrize("seed", range(24))
def test_random_limits_and_failures_never_publish_over_the_limit_or_miscount(world, accounts, seed):
    rng = random.Random(1000 + seed)
    name = rng.choice(sorted(CASES))
    query = world.queries[name]
    faults = []
    if rng.random() < 0.4:  # a chunk refused, or a reply that fails
        faults.append(world.inject(Fault("data", rng.choice(["fail", "fail_final", "malformed"]), times=rng.randint(1, 2),
                                         skip=rng.randint(0, 2))))
    if rng.random() < 0.3:  # a check failing on a later batch
        faults.append(world.inject(Fault("data", "repeat_row", times=1, skip=rng.randint(0, 1))))
    limit = rng.choice([None, rng.randint(1, 3_000), rng.randint(3_000, 40_000)])
    flight = rng.choice([None, None, rng.randint(1_000, 200_000)])
    budgets = {k: v for k, v in (("retained_bytes", limit), ("bytes_in_flight", flight)) if v is not None}
    accounts.clear()
    try:
        run = world.engine.start(query, settings=RunSettings(retries=rng.randint(0, 1), budgets=Budgets(**budgets)))
        if rng.random() < 0.2:
            run.cancel()
        assert run.wait(WAIT)
        if run.state == RunState.FAILED:
            return
        result = run.result(timeout=WAIT)
        try:
            _check(result, _run_account(accounts), accounts, limit, world.expected(f"stored_{name}"))
            if not result.complete and rng.random() < 0.7:
                for f in faults:
                    f.lift()
                again_limit = rng.choice([None, limit, rng.randint(1, 60_000)])
                accounts.clear()
                retry = world.engine.retry(result, settings=RunSettings(
                    budgets=Budgets(**({"retained_bytes": again_limit} if again_limit else {}))))
                assert retry.wait(WAIT)
                if retry.state != RunState.FAILED:
                    child = retry.result(timeout=WAIT)
                    try:
                        _check(child, _run_account(accounts), accounts, again_limit, world.expected(f"stored_{name}"))
                    finally:
                        child.close()
        finally:
            result.close()
    finally:
        for f in faults:
            f.lift()


# --------------------------------------------------------------------------
# One count on every Python
# --------------------------------------------------------------------------


def test_what_a_result_holds_is_a_function_of_its_data_alone():
    """The same bytes on every supported Python and platform: a value of a
    dictionary costs its place (8 bytes) and a fixed 56 bytes for the text
    object, plus one byte per character here. A feature costs a fixed 384
    bytes plus its identifier and GeoJSON. Numbers written out by hand."""
    from array import array

    from cendat.contracts import Feature

    column = S.DictColumn(("ab", None, "é"), array("B", [0, 1, 2, 0]))
    # codes 4 + "ab" (64 + 2) + null 8 + "é" (64 + 1)
    assert column.nbytes == 4 + 66 + 8 + 65 == 143
    feature = Feature(geoid="0500000US10001", geojson='{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]]}',
                      bounds=(0.0, 0.0, 1.0, 1.0))
    assert S.feature_bytes(feature) == 384 + 14 + 60 == 458
    segment = S.Segment((column, S.IntColumn(array("i", [1, 2, 3, 4]), S.INT32_NULL)), 4)
    # In a segment they are a block's bytes: of the dictionary three ends of
    # 4, "ab" and "é" (2 + 2), 4 codes and 4 to fill them up to 8; of the
    # integers 4 of 4. Each value of the dictionary is read as a text object:
    # 64 with the 4 of its end. Beside them 256, and 384 a column.
    assert segment.nbytes == 256 + 2 * 384 + (12 + 4 + 4 + 4) + 3 * 60 + 16 == 1244
    assert S.held_bytes(S.Piece(segment, 0, 4, "p000001", "w000001")) == 1244 + 256


def test_chunks_not_kept_for_want_of_room_are_named_in_one_notice_a_leaf(make):
    case = _failed_join_case()
    engine = make(case)
    roomy = engine.start(case.query, settings=RunSettings(retries=0)).result(timeout=WAIT)
    ((pid, kept),) = {f.partition: f.work_id for f in roomy[0].fragments}.items()
    roomy_failures = sorted((f.kind, f.reason) for f in roomy.failures if pid in f.partition_ids)
    roomy.close()
    # room for the rows of state 10 and nothing more: the chunk of state 44 cannot be kept
    rows_only = engine.start(case.query, settings=RunSettings(retries=0, budgets=Budgets(retained_bytes=1))).result(timeout=WAIT)
    try:
        assert rows_only[0].fragments == ()
        named = [n for n in rows_only.notices if pid in n.message]
        assert len(named) == 1, [n.message for n in rows_only.notices]
        (notice,) = named
        assert notice.code == "plan.too_large" and notice.path == ("budgets", "retained_bytes")
        assert notice.value == "retained_bytes" and notice.field == "settings" and kept in notice.message
        # the leaf still fails as it did
        assert sorted((f.kind, f.reason) for f in rows_only.failures if pid in f.partition_ids) == roomy_failures
    finally:
        rows_only.close()


def _chunks_of(n, k, *, shuffled):
    rng = random.Random(5)
    places = [("10", f"{i:05d}") for i in range(n)]
    out = []
    for c in range(k):
        order = list(places)
        if c and shuffled:
            rng.shuffle(order)
        header = [f"M{c}", "GEO_ID", "state", "county"]
        rows = [(str(i % 97), f"0500000US{s}{county}", s, county) for i, (s, county) in enumerate(order)]
        out.append((f"w{c + 1:06d}", X._Rows(header, rows)))
    return out


@pytest.mark.parametrize("shuffled", [False, True])
def test_the_joins_index_takes_tens_of_bytes_a_row(shuffled):
    n = 20_000
    chunks = _chunks_of(n, 4, shuffled=shuffled)
    target = _target(ACS5_2023, COUNTY)
    count = []
    gc.collect()
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    try:
        problem = X._join_tables(chunks, target, lambda rows: count.append(len(rows)))
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        tracemalloc.stop()
    assert problem is None and sum(count) == n
    # The packed index, one batch of joined rows and references to rows already held.
    assert peak < 48 * n + 1024 * 1024, (peak / n, peak)
    assert X.JOIN_ROW_BYTES + 3 * X.JOIN_CHUNK_ROW_BYTES < 64


def test_two_places_with_one_hash_are_joined_by_the_exact_rule(monkeypatch):
    target = _target(ACS5_2023, COUNTY)
    rng = random.Random(23)
    cases = [_random_chunks(rng) for _ in range(150)]
    for spoiled in (lambda key: 7, lambda key: len(key) % 3):
        monkeypatch.setattr(X, "_place_hash", spoiled)
        for replies in cases:
            assert X._join_rows(replies, target) == _old_join(replies, target)


def test_a_join_whose_places_share_hashes_completes_through_the_engine(make, monkeypatch):
    case = wide_case(60, {"10": ["001", "003", "005"]}, name="shared_hashes")
    engine = make(case)
    expected = engine.start(case.query).result(timeout=WAIT)
    rows = expected[0].page(0, expected[0].n_rows).rows
    expected.close()
    monkeypatch.setattr(X, "_place_hash", lambda key: 1)
    result = engine.start(case.query).result(timeout=WAIT)
    try:
        assert result.complete and result[0].page(0, result[0].n_rows).rows == rows
    finally:
        result.close()


@pytest.mark.parametrize("stage", ["commit", "publish"])
def test_retained_growth_without_a_reservation_is_an_error(stage):
    from .test_store import make_set, result_of

    account = B.Account({"retained_bytes": 1})
    if stage == "commit":
        execution = object.__new__(X._Execution)
        execution.account = account
        with pytest.raises(ValueError, match="unreserved"):
            execution._held_changed(2)
    else:
        with result_of([make_set()]) as result:
            with pytest.raises(ValueError, match="unreserved"):
                result._charged(account)
    assert not account.used("retained_bytes")
