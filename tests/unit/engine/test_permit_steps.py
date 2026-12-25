"""Where the engine's long work steps the permit, and what it lets go of it
for: every long loop has steps, sends decode in turn, and a file or a database
that stalls keeps nobody else waiting.

Steps are counted, never timed."""

import json
import threading

import pytest

from cendat.contracts import Column, RunState
from cendat.engine import CancelToken, Credential, load_result
from cendat.engine import archive as archive_module
from cendat.engine import checks as C
from cendat.engine import execute as X
from cendat.engine import jsonpieces as J
from cendat.engine import ledger as L
from cendat.engine import backend as B
from cendat.engine import permit as P
from cendat.engine import replies as R
from cendat.engine import store as S
from cendat.testing import TEST_KEY, Gate, ReferenceEngine, Scenario, Stall, county_case, wide_case

from .catalog_support import until
from .test_arrival import Caller

WAIT = 15
KEYS = (Credential(TEST_KEY),)
ROWS = 5000


@pytest.fixture(autouse=True)
def at_every_step(monkeypatch):
    monkeypatch.setattr(P, "SLICE", 0.0)


def body(rows, columns=3):
    return json.dumps([[f"X{j}" for j in range(columns)]] + [[f"{i}.{j}" for j in range(columns)] for i in range(rows)],
                      separators=(",", ":")).encode()


def steps(work):
    """How many steps ``work()`` takes inside a turn."""
    counted = []

    class Counting(P.Turn):
        __slots__ = ()

        def _step(self):
            counted.append(1)
            super()._step()

    with Counting(P.Permit(), None, False):
        work()
    return len(counted)


def staged(rows=ROWS, cell=lambda i, j: f"{i}.{j}5"):
    out = S.StagedRows(3, range(3))
    for a in range(0, rows, 256):
        out.write(out.prepare([tuple(cell(i, j) for j in range(3)) for i in range(a, min(rows, a + 256))]))
    return out


def _seal():
    (segment,) = staged().segments
    return segment.seal, 3 * (ROWS // S.STEP_ROWS)


def _types():
    (segment,) = staged().segments
    columns = tuple(Column(index=j, name=f"X{j}", role="measure", declared_type="int") for j in range(3))
    return lambda: S.effective_columns(columns, [segment]), 3 * (ROWS // S.STEP_ROWS)


def _table():
    data = body(ROWS)
    return lambda: R.decode_reply(status=200, body=data, expects="table", credentials=KEYS), ROWS // 256


def _document():
    text = json.dumps({"variables": {f"V{k}": {"label": "x" * 40, "n": [k, k]} for k in range(9000)}})
    assert len(text) > J.PIECEWISE_BYTES
    return lambda: R.decode_reply(status=200, body=text.encode(), expects="document", credentials=KEYS), 9000


def _search():
    data = b"x" * (5 * 1024 * 1024)
    return lambda: R.reply_echoes(KEYS, body=data), 5


def _boundaries():
    ring = [[0, 0], [1, 0], [1, 1], [0, 0]]
    features = [{"properties": {"GEOID": str(k)}, "geometry": {"type": "Polygon", "coordinates": [ring]}} for k in range(40)]
    pairs = X._boundary_pairs({"features": features}, None)

    def work():
        X._boundary_pairs({"features": features}, None)
        C.reconcile_features(None, None, pairs)

    return work, 40 + 40 // X.PACE_FEATURES - 1


def _join():
    case = wide_case(3)
    target = case.query.targets[0]
    geo = list(target.level.hierarchy)
    n = 3000
    chunks = []
    for k in range(2):
        order = range(n) if not k else range(n - 1, -1, -1)
        rows = [[f"{i}", *["01"] * (len(geo) - 1), f"{i:05d}"] for i in order]
        reply = R.decode_reply(status=200, body=json.dumps([[f"X{k}", *geo]] + rows).encode(), expects="table")
        chunks.append((f"w{k}", X._Chunk(reply.table.header, reply.table)))
    made = []

    def work():
        chunks[0][1].largest_row()
        assert X._join_tables(chunks, target, made.extend) is None
        assert len(made) == n

    return work, 3 * (n // X.JOIN_STEP)


def _places():
    segment = staged(cell=lambda i, j: f"{i:05d}").segments[0]
    return lambda: list(L._rows_of([segment], (0, 1))), ROWS // L.ROW_STEP


@pytest.mark.parametrize("site", [_seal, _types, _table, _document, _search, _boundaries, _join, _places],
                         ids=lambda f: f.__name__[1:])
def test_long_work_has_steps(site):
    work, least = site()
    assert steps(work) >= least


def test_the_assembly_of_a_result_and_the_archive_have_steps(tmp_path, monkeypatch):
    case = county_case({"10": [f"{k:03d}" for k in range(1, 900)], "44": ["001"]})
    inside, counted = [], []
    step, assembled = P.Turn._step, X._Execution._assembled

    def assembling(self, *a, **kw):
        assert P.held()
        inside.append(threading.current_thread())
        try:
            return assembled(self, *a, **kw)
        finally:
            inside.pop()

    def counting(self):
        if inside and inside[-1] is threading.current_thread():
            counted.append(1)
        step(self)

    monkeypatch.setattr(X._Execution, "_assembled", assembling)
    monkeypatch.setattr(P.Turn, "_step", counting)
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY)) as engine:
        result = engine.start(case.query).result(WAIT)
        assert len(counted) > 10
        assert steps(lambda: result.save(tmp_path / "a")) > 10
        assert steps(lambda: load_result(tmp_path / "a").close()) > 10
        result.close()


def test_two_replies_decode_in_turn(monkeypatch):
    permit, order = P.Permit(), []
    real = B.parse

    def parse(*a):
        order.append(threading.current_thread())
        return real(*a)

    monkeypatch.setattr(B, "parse", parse)  # what a batch is read by
    monkeypatch.setattr(R, "parse", parse)  # what the header is
    data = body(256 * 6 + 1)

    def decode():
        with permit.turn():
            return R.decode_reply(status=200, body=data, expects="table")

    with permit.turn():
        senders = []
        for k in range(2):
            senders.append(Caller(decode))
            assert until(lambda: permit.waiting == k + 1)
    replies = [s.result() for s in senders]
    # Each reads the header and a batch before its first step; then a batch
    # a turn.
    assert "".join("ab"[senders.index(t)] for t in order) == "aabb" + "ab" * 6
    assert replies[0].table.rows == replies[1].table.rows and len(replies[0].table.rows) == 256 * 6 + 1


class Stalling:
    """A file, or a database, whose first use stalls until it is let go."""

    def __init__(self, real, *names):
        self._real, self._names = real, names
        self.entered, self.go = threading.Event(), threading.Event()

    def __getattr__(self, name):
        found = getattr(self._real, name)
        if name not in self._names:
            return found

        def call(*a):
            if not self.entered.is_set():
                self.entered.set()
                assert self.go.wait(WAIT)
            return found(*a)

        return call


@pytest.mark.parametrize("what", ["write", "fileno"])
def test_a_file_that_stalls_keeps_nobody_waiting(monkeypatch, tmp_path, what):
    """While a write, or its flush to the disk, stalls, the permit is free;
    and the archive is what it is without a turn."""
    case = county_case({"10": [f"{k:03d}" for k in range(1, 900)]})
    with ReferenceEngine(Scenario(case), Credential(TEST_KEY)) as engine:
        result = engine.start(case.query).result(WAIT)
        at = result.finished_at
        result.save(tmp_path / "plain", overwrite=False)
        made = []
        real = open

        def opened(path, mode="r", *a, **kw):
            handle = real(path, mode, *a, **kw)
            if mode != "wb" or made:
                return handle
            made.append(Stalling(handle, what))
            return made[0]

        monkeypatch.setattr(archive_module, "open", opened, raising=False)

        def save():
            with engine.turn() as turn:
                archive_module.save_result(result, tmp_path / "turned", created_at=at)
                turn.step()

        saver = Caller(save)
        assert until(lambda: bool(made)) and made[0].entered.wait(WAIT)
        with engine.turn() as turn:  # it is free, for as long as the disk takes
            turn.step()
        made[0].go.set()
        saver.result()
        for name in ("ledger.jsonl", "sets/0000.bin"):
            assert (tmp_path / "plain" / name).read_bytes() == (tmp_path / "turned" / name).read_bytes()
        load_result(tmp_path / "turned").close()
        result.close()


def test_a_database_that_stalls_keeps_nobody_waiting():
    """The index of places that spills to a disk is asked outside the permit,
    a block of rows at a time."""
    permit, target = P.Permit(), county_case({"10": ["001"]}).query.targets[0]
    names = target.level.hierarchy
    columns = tuple(Column(index=j, name=n, role="geography") for j, n in enumerate(names))
    n = 3000
    cells = [tuple("01" if j < len(names) - 1 else f"{i:05d}" for j in range(len(names))) for i in range(n)]
    new, old = (S.Segment.from_rows(cells, range(len(names)), partition="p000001", work="w000001") for _ in range(2))
    made = []

    def compare():
        with permit.turn():
            with L.ReplacementRows.open(None, 2 * n, len(names)) as rows:
                rows.db = Stalling(rows.db, "execute")
                made.append(rows.db)
                return rows.covers_previous(target, columns, [new], [old], [], None), sorted(rows.missing())

    comparing = Caller(compare)
    assert until(lambda: bool(made)) and made[0].entered.wait(WAIT)
    with permit.turn() as turn:
        turn.step()
    made[0].go.set()
    covers, missing = comparing.result()
    assert covers is True and len(missing) == n and permit._holder is None


@pytest.mark.parametrize("count", [10, 5000], ids=["in memory", "in the database"])
def test_the_first_place_held_twice_is_found(count):
    with L._Places.open(None, count, 2) as index:
        assert bool(index.db) is (count > 1024)
        first = [("01", f"{k:03d}") for k in range(5)]
        assert index.claim(0, first) is None and index.claim(1, first) is None
        assert index.claim(0, [("02", "001"), ("01", "003"), ("01", "001")]) == ("01", "003")
        assert index.claim(0, [("03", "001"), ("03", "002"), ("03", "001")]) == ("03", "001")
        assert index.has(0, ("02", "001")) and index.claim(0, []) is None


def test_a_cancelled_run_ends_behind_a_holder_that_never_gives():
    """What a cancelled run must still do, commit and assemble, it does
    without the permit; and so the engine can be closed."""
    gate = Gate()
    case = county_case({"10": ["001", "003"], "44": ["001"]}).on("data", Stall(gate), where={"state": "44"})
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        run = engine.start(case.query)
        # The first leaf is answered; the second is held on the wire.
        assert until(lambda: any("w000002" in name for name in engine.supervisor.names())), run
        with engine.turn():
            run.cancel()
            other = Caller(lambda: run.result(WAIT))
            result = other.result()
            assert run.state == RunState.CANCELLED and not result.complete and P.held()
            result.close()
    finally:
        gate.release()
        assert engine.close(WAIT) == ()


def test_the_loops_give_what_they_gave():
    """The same encodings, whatever the steps between."""
    (segment,) = staged(cell=lambda i, j: str(i) if j else ("a" if i % 2 else "b")).segments
    before = [segment.cells(j) for j in range(3)]
    with P.Permit().turn(CancelToken()):
        segment.seal()
    assert [segment.cells(j) for j in range(3)] == before
    assert [c.kind for c in segment.columns] == ["dict", "int", "int"]
