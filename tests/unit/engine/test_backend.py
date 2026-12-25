"""The two operations another implementation could take over
(:mod:`cendat.engine.backend`): each is the one its caller uses, does what the
callers did themselves, says who did it, and can be stopped."""

import json
import random

import pytest

from cendat.contracts import RunSettings
from cendat.engine import CancelToken, Credential
from cendat.engine import backend as B
from cendat.engine import replies as R
from cendat.engine import store as S
from cendat.engine.budget import Account
from cendat.engine.credential import reply_echoes
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, wide_case

KEY = Credential(TEST_KEY)
M = 2**20


class Counting(B.PythonBackend):
    """The Python one under another name, which notes its calls."""

    name = "counting"

    def __init__(self):
        self.batches, self.columns, self.saw = 0, 0, []

    def batch(self, data, start, stop, width, keys, final):
        self.batches += 1
        assert keys is None or (keys.shortest == len(TEST_KEY) and TEST_KEY not in repr(keys))
        made = super().batch(data, start, stop, width, keys, final)
        if isinstance(made, B.Batch):
            self.saw += made.suspects
        return made

    def column(self, blocks, j, n_rows, step):
        self.columns += 1
        return super().column(blocks, j, n_rows, step)


def test_each_operation_is_done_by_the_backend_in_use(monkeypatch):
    """A whole run, once with each: the same result, and who made it known."""
    monkeypatch.setattr(S, "SEGMENT_ROWS", 256)
    seen = []
    for backend in (B.PYTHON, Counting()):
        monkeypatch.setattr(B, "PYTHON", backend)
        monkeypatch.setattr(R, "PYTHON", backend)
        case = wide_case(60, {"10": [f"{k:03d}" for k in range(1, 900)]})
        with ReferenceEngine(Scenario(case), KEY) as engine:
            with engine.start(case.query, settings=RunSettings(max_workers=1)).result(timeout=60) as got:
                assert got.complete
                assert {p.segment.encoded_by for p in got[0].pieces} == {backend.name}
                seen.append((got[0].page(0, 900).rows, got.retained_bytes))
    assert seen[0] == seen[1] and backend.batches >= 8 and backend.columns > 60


def test_a_reader_and_a_segment_use_the_backend_they_are_given():
    mine = Counting()
    r = R.Receiver(status=200, pairs=(), credentials=(KEY,), backend=mine)
    r.push(b'[["a"],["1"],["2"]]')
    assert r.step(True) is R.HEADER and r.step(True).rows() == [["1"], ["2"]] and mine.batches == 1
    assert r.rows.backend is mine and R.RowReader().backend is B.PYTHON


def _bodies():
    rng = random.Random(1)
    forms = [TEST_KEY, TEST_KEY.upper(), "".join(f"%{ord(c):02x}" for c in TEST_KEY), "".join(f"&#{ord(c)};" for c in TEST_KEY), TEST_KEY[:-1],
             "0" * 40, "a%b" * 20, "plain"]
    for _ in range(300):
        rows = [[rng.choice([None, "", "7", "x " + rng.choice(forms) + rng.choice(["", " y", "z"])]) for _ in range(2)] for _ in range(3)]
        yield json.dumps([["a", "b"], *rows], ensure_ascii=rng.random() < 0.5).replace("x ", rng.choice(["x ", "\\u0078 "])).encode()


def test_the_verdict_on_a_backends_suspects_is_the_checkers():
    """The way a run takes: the suspects of each batch, judged by the reader's
    caller. Against the search of the whole body and of every cell."""
    found = 0
    for body in _bodies():
        mine = Counting()
        r = R.Receiver(status=200, pairs=(), credentials=(KEY,), backend=mine)
        for at in range(0, len(body), 50):
            r.push(body[at:at + 50])
        while r.step(True) is not None:
            pass
        rows = json.loads(body)
        want = reply_echoes((KEY,), body=body, parsed=rows)
        assert (r.finish().outcome == "final") == want, body
        assert bool(mine.saw) >= want
        found += want
    assert 50 < found < 290


def test_a_backend_says_that_more_is_needed_or_that_the_bytes_are_no_rows():
    row = b'["1","2"]'
    many = b",".join([row] * 20_000)
    p = B.PYTHON
    assert p.batch(many, 0, B.BATCH_BYTES - 1, 2, None, False) is None  # what the rest of a batch is, is not known
    made = p.batch(many, 0, B.BATCH_BYTES, 2, None, False)
    assert made.n_rows == 256 and made.used == 256 * 10 - 1 and made.suspects == [] and list(made.cells(1)) == ["2"] * 256
    assert p.batch(row, 0, len(row), 2, None, True).n_rows == 1
    assert p.batch(row, 0, len(row), 3, None, True) is B.NOT_ROWS
    long = b'["' + b"x" * (B.MAX_ROW_BYTES - 4) + b'"]'
    assert p.batch(long[:-1], 0, len(long) - 1, 1, None, False) is None
    assert p.batch(long, 0, len(long), 1, None, False).used == B.MAX_ROW_BYTES
    assert p.batch(long[:-2] + b'x"]', 0, len(long) + 1, 1, None, False) is B.NOT_ROWS


# -- a segment sealed a column at a time -------------------------------------------


def _staged(rows, account, **kw):
    store = S.ProvisionalStore(3, range(3), account, **kw)
    for a in range(0, len(rows), 256):
        assert store.add(rows[a:a + 256]) is None
    return store


ROWS = [(str(n % 7), f"{n:06d}", "x" * (n % 40)) for n in range(5000)]


def test_a_segment_sealed_in_steps_is_the_segment_sealed_at_once(monkeypatch):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 1000)  # a threshold that the last batch of each crosses
    account = Account({"bytes_in_flight": 64 * M, "retained_bytes": 64 * M, "rows": 10**6})
    whole = S.StagedRows(3, range(3), Account({"bytes_in_flight": 64 * M}))
    for a in range(0, len(ROWS), 256):
        whole.write(whole.prepare(ROWS[a:a + 256]))
    store = _staged(ROWS, account)
    assert store.pending and store.behind
    steps = 0
    while store.pending:
        store.seal_step()
        steps += 1
        assert store.nbytes == account.reserved("retained_bytes") and store.nbytes >= S.held_bytes(store.staged)
    store.settled()
    assert store.nbytes == S.held_bytes(store.staged) == whole.nbytes and steps >= 3 * len(store.staged.segments[:-1])
    assert [s.n_rows for s in store.staged.segments] == [s.n_rows for s in whole.segments] and store.staged.segments[0].n_rows == 1024
    assert [r for b in store.batches() for r in b] == ROWS and store.staged.at([4000, 3, 1024]) == [ROWS[4000], ROWS[3], ROWS[1024]]
    assert account.reserved("bytes_in_flight") == 0
    store.discard()
    assert account.outstanding() == {}


@pytest.mark.parametrize("one", [True, False], ids=["one view", "a view each"])
def test_a_column_sealed_in_steps_gives_its_buffers_as_any_sealed_column_does(monkeypatch, one):
    """Read-only; and where threads run without the interpreter lock, a view of
    its own to each who asks for the column. Rows read back while the reply is
    still private are read through the same."""
    monkeypatch.setattr(S, "ONE_VIEW", one)
    monkeypatch.setattr(S, "SEGMENT_ROWS", 1000)
    rows = [(str(n % 7), f"{n:06d}", str(n * 7919)) for n in range(5000)]
    store = _staged(rows, Account({}))
    while store.pending:
        store.seal_step()
    sealed = [s for s in store.staged.segments if s.sealed]
    assert sealed and {c.kind for s in sealed for c in s.columns} == {"text", "dict", "int"}
    for segment, j in ((s, j) for s in sealed for j in range(3)):
        mine, other = segment.column(j), segment.column(j)
        expected = other.cells(0, 3)
        for (name, first), (_, second) in zip(mine.buffers(), other.buffers()):
            if isinstance(first, memoryview):
                assert first.readonly and second.readonly and (first is second) is one, name
                if not one:
                    first.release()  # nobody else's
        assert other.cells(0, 3) == segment.column(j).cells(0, 3) == expected
    assert [r for b in store.batches() for r in b] == rows and store.staged.at([4000, 3]) == [rows[4000], rows[3]]


def test_the_encoding_of_a_column_can_be_stopped(monkeypatch):
    """Between two of its steps. The segment is open as it was, nothing of the
    workspace stays, and sealing it again finishes it."""
    monkeypatch.setattr(S, "SEGMENT_ROWS", 4096)
    monkeypatch.setattr(S, "STEP_ROWS", 512)
    account = Account({"bytes_in_flight": 64 * M, "retained_bytes": 64 * M, "rows": 10**6})
    store, token, steps = _staged(ROWS, account), CancelToken(), []

    def step():
        steps.append(1)
        if len(steps) == 4:
            token.cancel()
        if token.cancelled:
            raise KeyError("stopped")

    held = store.nbytes
    with pytest.raises(KeyError):
        while True:
            store.seal_step(step)
    (segment, _) = store.staged.segments
    assert len(steps) == 4 and not segment.sealed and store.pending and store.nbytes == held
    assert account.reserved("bytes_in_flight") == 0
    while store.pending:
        store.seal_step()
    assert segment.sealed and segment.encoded_by == "python" and [r for b in store.batches() for r in b] == ROWS


def test_a_batch_that_found_no_room_is_counted_once_when_it_is_offered_again():
    account = Account({"bytes_in_flight": M, "retained_bytes": 40_000, "rows": 1000})
    other = account.reserve({"retained_bytes": 35_000})
    store = S.ProvisionalStore(3, range(3), account)
    assert not store.secure() and store.nbytes == 0  # all there is, and it is not enough for the largest
    refused = store.add(ROWS[:256])
    assert refused.limit == "retained_bytes" and store.n_rows == 0 and account.reserved("rows") == 0
    assert store.add(ROWS[:256]) is not None
    other.close()
    assert store.add(ROWS[:256]) is None and store.n_rows == 256 and account.reserved("rows") == 256
    store.settled()
    assert account.reserved("retained_bytes") == store.nbytes == S.held_bytes(store.staged)
    store.discard()
    assert account.outstanding() == {}


def test_a_store_sets_aside_the_largest_batch_it_may_be_given():
    account = Account({"bytes_in_flight": M, "retained_bytes": 64 * M, "rows": 1000})
    store = S.ProvisionalStore(1, [0], account)
    assert store.secure()
    aside = account.reserved("retained_bytes")
    assert aside == S.staged_bound(B.MAX_ROW_BYTES, 1)
    taken = account.reserve({"retained_bytes": account.left("retained_bytes")})
    assert store.add([("x" * (B.MAX_ROW_BYTES - 4),)]) is None and account.reserved("retained_bytes") == aside + 64 * M - aside
    taken.close()
    store.settled()
    assert account.reserved("retained_bytes") == S.held_bytes(store.staged)
    store.discard()


def test_a_full_segment_without_workspace_stays_open_and_is_sealed_by_the_commit(monkeypatch):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 1024)
    account = Account({"bytes_in_flight": 100, "retained_bytes": 64 * M, "rows": 10**6})
    store = _staged(ROWS[:2000], account)
    while store.pending:
        store.seal_step()
    assert store.owed == 1 and [s.sealed for s in store.staged.segments] == [False, False]
    assert len(store.staged.unsealed_ones()) == 1
    account.set_limit("bytes_in_flight", 64 * M)
    store.settled()
    builder = S.SegmentBuilder(3, account)
    pieces = builder.commit(store.staged, partition="p000001", work="w000001")
    assert pieces[0].segment.encoded_by == "python" and pieces[0].segment.sealed
