"""A reply's rows are written to private storage, batch by batch, and become
the leaf's piece in one step only when every check has passed; what is held
is counted.

* Nothing a reply holds is visible (to the ledger, the result, a fragment,
  an export) before its last check: a check that fails on the last batch,
  a cancel between batches and an exception inside a batch all leave
  nothing stored and nothing reserved.
* The body of a reply is reserved (``bytes_in_flight``) from its arrival
  until its rows are committed or discarded, the bodies of chunks until
  their join is settled, and the private storage (``retained_bytes``, and
  its ``rows``) before each batch is written. A reply that a limit refuses
  ends its work ``limit_exceeded`` naming the limit; a check's problem
  still comes first.
* Chunks waiting for their join are held as their bodies, and nothing on
  the way from a data reply to the store reads a table's rows whole.

The queries are answered by :class:`big_tables.BodyTransport`, so every
reply goes through the engine's decoder and everything after it is the
engine's own.
"""

import threading

import pytest

from cendat.contracts import Budgets, Reply, ReplyTable, RunSettings, RunState
from cendat.engine import Credential
from cendat.engine import budget as B
from cendat.engine import execute as X
from cendat.engine import replies as R
from cendat.engine import store as S
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario

from .big_tables import JSON, BodyTransport, header_of, shape

WAIT = 60


@pytest.fixture
def accounts(monkeypatch):
    """Every account a run or a preview makes."""
    made = []
    real = B.Account.for_budgets.__func__

    def recording(cls, budgets):
        account = real(cls, budgets)
        made.append(account)
        return account

    monkeypatch.setattr(B.Account, "for_budgets", classmethod(recording))
    return made


@pytest.fixture
def seen(monkeypatch):
    """What the store was asked to do: every commit of staged rows (with the
    staged rows' size), every batch written to private storage, every
    discard."""
    out = {"commits": [], "writes": 0, "discards": 0}
    commit, write, discard = S.SegmentBuilder.commit, S.StagedRows.write, S.StagedRows.discard

    def counted_commit(self, staged, **kw):
        out["commits"].append(staged.n_rows)
        return commit(self, staged, **kw)

    def counted_write(self, batch):
        out["writes"] += 1
        return write(self, batch)

    def counted_discard(self):
        out["discards"] += self.segment is not None
        return discard(self)

    monkeypatch.setattr(S.SegmentBuilder, "commit", counted_commit)
    monkeypatch.setattr(S.StagedRows, "write", counted_write)
    monkeypatch.setattr(S.StagedRows, "discard", counted_discard)
    return out


def _engine(name="tract", *, rows=600, change=None, answer=None):
    """An engine whose every data request is answered with ``rows`` rows of
    the shape, ``change(rows)`` applied to the rows' lists first."""
    case, write = shape(name)

    def make(request):
        header = header_of(request)
        body, _ = write(header, rows=rows)
        if change is None:
            return body
        table = [list(row) for batch in R.table_batches(body) for row in batch]
        change(header, table)
        return ("[" + ",\n".join(_json(r) for r in [header] + table) + "]").encode()

    transport = BodyTransport(make=make, answer=answer)
    return ReferenceEngine(Scenario(case), Credential(TEST_KEY), transport=transport), case


def _json(row):
    import json

    return json.dumps(row)


def _nothing_held(result, accounts, seen):
    assert result[0].n_rows == 0 and not result[0].pieces and not result[0].fragments
    assert not seen["commits"]
    assert accounts and all(a.outstanding() == {} for a in accounts), [a.outstanding() for a in accounts]
    assert all(a.used("retained_bytes") == 0 and a.used("rows") == 0 for a in accounts)


# --------------------------------------------------------------------------
# Nothing visible before the last check
# --------------------------------------------------------------------------


def test_a_check_that_fails_on_the_last_batch_leaves_nothing_visible_and_nothing_reserved(accounts, seen):
    def last_row_elsewhere(header, rows):
        rows[-1][header.index("county")] = "003"  # a county that was not asked for

    engine, case = _engine(change=last_row_elsewhere)
    try:
        result = engine.start(case.query).result(timeout=WAIT)
        assert not seen["commits"], "rows were committed before the last check"
        (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
        assert work.state == "failed" and work.failure.kind == "schema_mismatch"
        assert seen["writes"] >= 2 and seen["discards"] == 1  # the rows were staged, then let go
        _nothing_held(result, accounts, seen)
        result.close()
    finally:
        engine.close()


def test_a_malformed_last_batch_is_discarded_at_every_attempt(accounts, seen):
    def blank_tract(header, rows):
        rows[-1][header.index("tract")] = " "

    engine, case = _engine(change=blank_tract)
    try:
        result = engine.start(case.query).result(timeout=WAIT)
        assert not seen["commits"], "rows were committed before the last check"
        (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
        assert work.state == "failed" and work.failure.kind == "malformed_reply" and len(work.attempts) == 4
        assert seen["discards"] == 4
        _nothing_held(result, accounts, seen)
        result.close()
    finally:
        engine.close()


def _answering(hook):
    """A transport answer whose table calls ``hook(i)`` before giving batch
    ``i``."""
    def answer(request, body, context):
        reply = R.decode_reply(status=200, headers=JSON, body=body, expects="table", credentials=context.credentials)

        def read(held):
            for i, batch in enumerate(R.table_batches(held)):
                hook(i)
                yield batch

        table = ReplyTable.from_body(header=reply.table.header, n_rows=reply.table.n_rows, body=body, read=read)
        return Reply(outcome="table", status=200, table=table, bytes=reply.bytes)
    return answer


def test_a_cancel_between_batches_leaves_nothing_visible_and_nothing_reserved(accounts, seen):
    started = threading.Event()
    handle = []

    def hook(i):
        if i == 2:
            started.wait(10)
            handle[0].cancel()

    engine, case = _engine(answer=_answering(hook))
    try:
        run = engine.start(case.query)
        handle.append(run)
        started.set()
        result = run.result(timeout=WAIT)
        assert run.state == RunState.CANCELLED
        assert seen["writes"] >= 2 and seen["discards"] == 1
        _nothing_held(result, accounts, seen)
        result.close()
    finally:
        engine.close()


def test_an_exception_inside_a_batch_leaves_nothing_visible_and_nothing_reserved(accounts, seen):
    def hook(i):
        if i == 2:
            raise RuntimeError("a defect while a batch was read")

    engine, case = _engine(answer=_answering(hook))
    try:
        result = engine.start(case.query).result(timeout=WAIT)
        (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
        assert work.state == "failed" and work.failure.kind == "exception"
        assert seen["writes"] >= 2 and seen["discards"] == 1
        _nothing_held(result, accounts, seen)
        result.close()
    finally:
        engine.close()


def test_rows_that_pass_are_committed_once_as_the_leafs_piece(accounts, seen):
    engine, case = _engine(rows=600)
    try:
        result = engine.start(case.query).result(timeout=WAIT)
        assert result.complete and result[0].n_rows == 600 and seen["commits"] == [600] and seen["discards"] == 0
        assert [(p.partition, p.n_rows) for p in result[0].pieces] == [(result.coverage.partitions[0].id, 600)]
        assert all(a.outstanding() == {} for a in accounts)
        used = [a for a in accounts if a.used("rows")]
        assert len(used) == 1 and used[0].used("rows") == 600 and used[0].used("retained_bytes") > 0
        result.close()
    finally:
        engine.close()


def test_nothing_on_the_way_from_a_data_reply_to_the_store_reads_a_table_whole(monkeypatch):
    real = ReplyTable.rows

    def guarded(self):
        if self.body_backed:
            raise AssertionError("a table backed by its body was read whole")
        return real.fget(self)

    monkeypatch.setattr(ReplyTable, "rows", property(guarded))
    for name in ("tract", "chunked"):
        engine, case = _engine(name, rows=700)
        try:
            result = engine.start(case.query).result(timeout=WAIT)
            assert result.complete and result[0].n_rows == 700, name
            result.close()
        finally:
            engine.close()


# --------------------------------------------------------------------------
# What is held is counted
# --------------------------------------------------------------------------


def _limited(result):
    (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
    assert work.state == "limit_exceeded", work.state
    return work.failure.reason, [n for n in result.notices if n.code == "plan.too_large"]


@pytest.mark.parametrize("limit,amount", [("bytes_in_flight", lambda size: size - 1), ("retained_bytes", lambda size: 2000),
                                          ("rows", lambda size: 100)])
def test_a_reply_a_limit_refuses_ends_its_work_naming_the_limit(accounts, seen, limit, amount):
    engine, case = _engine(rows=600)
    try:
        plan = engine.plan(case.query)
        (request,) = [w.request for w in plan.work if w.kind == "data"]
        size = len(engine._transport.make(request))
        settings = RunSettings(budgets=Budgets(**{limit: amount(size)}))
        result = engine.start(plan, settings=settings).result(timeout=WAIT)
        reason, notices = _limited(result)
        assert f"budgets.{limit}" in reason and [n.path for n in notices] == [("budgets", limit)]
        _nothing_held(result, accounts, seen)
        if limit != "bytes_in_flight":
            assert seen["discards"] == 1  # staging began and was let go at the batch that did not fit
        result.close()
    finally:
        engine.close()


def test_a_checks_problem_still_comes_before_a_limit(accounts, seen):
    def last_row_elsewhere(header, rows):
        rows[-1][header.index("county")] = "003"

    engine, case = _engine(change=last_row_elsewhere)
    try:
        result = engine.start(case.query, settings=RunSettings(budgets=Budgets(retained_bytes=2000, rows=100))).result(timeout=WAIT)
        (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
        assert work.state == "failed" and work.failure.kind == "schema_mismatch"
        _nothing_held(result, accounts, seen)
        result.close()
    finally:
        engine.close()


def test_the_rows_limit_comes_before_the_retained_bytes_limit_as_it_did(accounts, seen):
    engine, case = _engine(rows=600)
    try:
        result = engine.start(case.query, settings=RunSettings(budgets=Budgets(retained_bytes=2000, rows=500))).result(timeout=WAIT)
        reason, _ = _limited(result)
        assert "budgets.rows" in reason  # retained_bytes refused a batch first; the whole reply does not fit rows
        _nothing_held(result, accounts, seen)
        result.close()
    finally:
        engine.close()


def test_chunks_wait_for_their_join_as_their_bodies_and_are_counted(accounts, monkeypatch):
    held = []
    join = X._Execution._join

    def watched(self, ws):
        chunks = [self.chunks[d] for d in ws.work.depends_on if d in self.chunks]
        held.append(([c.table.body_backed for c in chunks], sum(c.table.body_bytes for c in chunks),
                     self.account.reserved("bytes_in_flight")))
        return join(self, ws)

    monkeypatch.setattr(X._Execution, "_join", watched)
    engine, case = _engine("chunked", rows=900)
    try:
        result = engine.start(case.query).result(timeout=WAIT)
        assert result.complete and result[0].n_rows == 900
        ((backed, bodies, reserved),) = held
        assert backed == [True, True] and bodies > 0 and reserved == bodies
        assert all(a.outstanding() == {} for a in accounts)
        result.close()
        # A limit on bodies held between one chunk's and both: the second
        # chunk cannot be held while the first waits.
        plan = engine.plan(case.query)
        sizes = [len(engine._transport.make(w.request)) for w in plan.work if w.kind == "data"]
        assert len(sizes) == 2
        settings = RunSettings(budgets=Budgets(bytes_in_flight=max(sizes) + 10))
        limited = engine.start(plan, settings=settings).result(timeout=WAIT)
        states = sorted(w.state for w in limited.coverage.work)
        assert states == ["answered", "limit_exceeded", "not_attempted"], states
        assert "budgets.bytes_in_flight" in [w for w in limited.coverage.work if w.state == "limit_exceeded"][0].failure.reason
        assert all(a.outstanding() == {} for a in accounts)
        limited.close()
    finally:
        engine.close()


# --------------------------------------------------------------------------
# The store's private storage
# --------------------------------------------------------------------------


def _staged(rows, width=3, positions=(0, 1, 2)):
    staged = S.StagedRows(width, positions)
    for i in range(0, len(rows), 256):
        batch = staged.prepare(rows[i:i + 256])
        before = staged.nbytes
        staged.write(batch)
        assert staged.nbytes - before == batch.nbytes  # what is reserved is what writing adds
    return staged


def _rows(n, offset=0):
    return [(f"n{i}", None if i % 5 == 0 else str(i), f"{i:05d}") for i in range(offset, offset + n)]


def test_staged_rows_are_nowhere_until_committed_then_read_as_appended_rows():
    builder = S.SegmentBuilder(3)
    first = _staged(_rows(300))
    assert builder.open is None and builder.nbytes == 0
    piece = builder.commit(first, partition="p000001", work="w000001")
    assert builder.open is piece.segment and first.segment is None  # the first becomes the open segment
    second = _staged(_rows(200, 300))
    piece2 = builder.commit(second, partition="p000002", work="w000002")
    assert piece2.segment is piece.segment and (piece2.first, piece2.n_rows) == (300, 200)
    reference = S.Segment.open(3)
    reference.append(_rows(500), [0, 1, 2])
    for j in range(3):
        assert piece.segment.cells(j) == reference.cells(j)
        assert bytes(piece.segment.columns[j].blob) == bytes(reference.columns[j].blob)
        assert list(piece.segment.columns[j].ends) == list(reference.columns[j].ends)
    with pytest.raises(ValueError):
        builder.commit(first, partition="p", work="w")
    big = builder.commit(_staged(_rows(S.DIRECT_ROWS)), partition="p000003", work="w000003")
    assert big.segment.sealed and big.n_rows == S.DIRECT_ROWS and big.segment is not piece.segment
    assert big.segment.cells(2) == S.Segment.from_rows(_rows(S.DIRECT_ROWS), [0, 1, 2]).cells(2)


def test_a_commit_the_room_refuses_leaves_the_builder_as_it_was():
    builder = S.SegmentBuilder(3)
    builder.commit(_staged(_rows(100)), partition="p1", work="w1")
    before = (builder.nbytes, builder.open.n_rows, builder.pieces)
    staged = _staged(_rows(100, 100))
    assert builder.commit(staged, partition="p2", work="w2", room=before[0] + 10) is None
    assert (builder.nbytes, builder.open.n_rows, builder.pieces) == before and staged.segment is not None
    fresh = S.SegmentBuilder(3)
    lone = _staged(_rows(10))
    assert fresh.commit(lone, partition="p", work="w", room=1) is None and fresh.open is None and fresh.nbytes == 0
    direct = _staged(_rows(S.DIRECT_ROWS))
    assert fresh.commit(direct, partition="p", work="w", room=1) is None and fresh.nbytes == 0
    staged.discard()
    staged.discard()
    assert staged.segment is None and staged.nbytes == 0 and staged.n_rows == 0
    with pytest.raises(ValueError):
        staged.prepare(_rows(1))


def test_a_set_column_not_in_the_reply_is_staged_null():
    staged = _staged(_rows(3), width=4, positions=(2, None, 0, 1))
    assert staged.segment.cells(1) == [None, None, None] and staged.segment.cells(0) == ["00000", "00001", "00002"]


def test_open_columns_append_one_another_by_their_buffers_or_cell_by_cell():
    from array import array

    a, b = S.OpenColumn.empty(), S.OpenColumn.empty()
    a.extend(["x", None, "yz"])
    a.extend_column(S.OpenColumn.empty())  # nothing to append
    b.extend([None, "é", ""])
    wide = S.OpenColumn.empty()
    wide.extend(["p", None])
    wide._widen()  # 64-bit offsets: appended cell by cell
    a.extend_column(b)
    a.extend_column(wide)
    assert a.cells(0, len(a)) == ["x", None, "yz", None, "é", "", "p", None]
    # Near the end of what 32-bit offsets hold, a cost counts every offset widened.
    near = S.OpenColumn(array("I", [S.NULL32 - 10]), bytearray(), S.NULL32)
    parts = S.OpenColumn.encoded(["a" * 20])
    assert near.cost(parts) == 20 + 8 + 4
    near.extend_encoded(["a" * 20], parts)
    assert near.null_bit == S.NULL64 and near.ends.itemsize == 8 and near.ends[-1] == S.NULL32 + 10
    far = S.OpenColumn(array("I", [S.NULL32 - 10]), bytearray(), S.NULL32)
    other = S.OpenColumn.empty()
    other.extend(["b" * 20])
    far.extend_column(other)  # it would pass what 32-bit offsets hold: appended cell by cell, widened
    assert far.null_bit == S.NULL64 and list(far.ends) == [S.NULL32 - 10, S.NULL32 + 10]


def test_a_header_the_checks_refuse_stops_the_reading_and_holds_nothing(accounts, seen):
    case, _ = shape("tract")

    def make(request):
        header = header_of(request)
        header[0] = ""  # a column without a name: the decoder's table, the checks' malformed reply
        return ("[" + _json(header) + "".join(",\n" + _json(["1"] * len(header)) for _ in range(300)) + "]").encode()

    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY), transport=BodyTransport(make=make))
    try:
        result = engine.start(case.query).result(timeout=WAIT)
        (work,) = [w for w in result.coverage.work if w.work.kind == "data"]
        assert work.state == "failed" and work.failure.kind == "malformed_reply"
        assert seen["writes"] == 0
        _nothing_held(result, accounts, seen)
        result.close()
    finally:
        engine.close()
