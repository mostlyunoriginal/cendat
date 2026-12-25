"""A private place index claims new addresses in order, even when a block is batched."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from random import Random
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from cendat.contracts import ALL, OperationCancelled
from cendat.engine import CancelToken, Credential, load_result
from cendat.engine import ledger as L
from cendat.engine import permit
from cendat.testing import TEST_KEY, ReferenceEngine, Scenario, large_case


def address(n):
    return f"{n % 7:02d}", f"{n % 13:03d}", f"{n:07d}"


def contents(index):
    return index.db.execute("select t,a,flags from places order by t,a").fetchall()


def statements(block, *, limit=None):
    with L._Places.open(None, 5000, 3) as index:
        if limit is not None:
            index.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)
        seen = []
        index.db.set_trace_callback(seen.append)
        with permit.Permit().turn():
            assert index.claim(0, block) is None
        index.db.set_trace_callback(None)
        assert len(contents(index)) == len(block)
    return [sql for sql in seen if sql.lower().startswith(("insert", "select"))]


def test_a_clean_block_takes_only_a_few_statements():
    seen = statements(list(map(address, range(1024))))
    assert len(seen) == 8


def test_a_full_group_is_stored_under_the_requested_target():
    block = list(map(address, range(256)))
    with L._Places.open(None, 5000, 3) as index:
        assert index.claim(7, block) is None
        assert contents(index) == sorted((7, "/".join(a), 2) for a in block)


def test_the_limits_are_read_once_for_the_private_connection(monkeypatch):
    connect = sqlite3.connect
    reads = []

    class Counted(sqlite3.Connection):
        def getlimit(self, category):
            assert not permit.held()
            reads.append(category)
            return super().getlimit(category)

    monkeypatch.setattr(sqlite3, "connect", lambda path: connect(path, factory=Counted))
    with L._Places.open(None, 5000, 3) as index, permit.Permit().turn():
        for target in (1, 2):
            assert index.claim(target, list(map(address, range(1024)))) is None
    assert sorted(reads) == sorted([sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, sqlite3.SQLITE_LIMIT_SQL_LENGTH,
                                    sqlite3.SQLITE_LIMIT_LENGTH])


def test_a_short_sql_limit_allows_the_original_inserts():
    block = list(map(address, range(256)))
    with L._Places.open(None, 5000, 3) as index:
        index.db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 600)
        assert index.claim(0, block) is None
        assert contents(index) == sorted((0, "/".join(a), 2) for a in block)


def test_a_later_oversize_value_cannot_hide_the_first_duplicate():
    block = list(map(address, range(256)))
    block[15] = ("z" * 513,)
    with L._Places.open(None, 5000, 3) as index:
        index.db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 512)
        index.add(0, block[0], 1)
        assert index.claim(0, block) == block[0]
        assert contents(index) == [(0, "/".join(block[0]), 1)]


def test_a_deque_can_be_claimed_across_a_group_boundary():
    block = deque(map(address, range(257)))
    block.append(block[3])
    with L._Places.open(None, 5000, 3) as index:
        assert index.claim(0, block) == block[3]
        assert len(contents(index)) == 257


def test_a_bad_address_after_a_full_group_fails_before_any_write():
    block = list(map(address, range(257))) + [(1, 2)]
    with L._Places.open(None, 5000, 3) as index:
        with pytest.raises(TypeError):
            index.claim(0, block)
        assert contents(index) == []


def test_a_low_variable_limit_or_oversize_keys_use_ordered_inserts():
    assert len(statements(list(map(address, range(1024))), limit=2)) == 1024
    long = [("9" * 20,) * 8 + (str(i),) for i in range(256)]
    assert len(statements(long)) == len(long)


def ordered(index, block):
    """The original single-row statements, stopping at the first collision."""
    before = index.db.total_changes
    try:
        index.db.executemany("insert into places values(?,?,2)", [(0, "/".join(a)) for a in block])
    except sqlite3.IntegrityError:
        return block[index.db.total_changes - before]
    return None


def cases():
    rng = Random(245)
    for n in (0, 1, 255, 256, 257, 511, 512, 513, 1023, 1024):
        positions = sorted({0, 1, 254, 255, 256, 257, 510, 511, 512, n - 1})
        modes = [(None, "clean")]
        modes.extend((i, kind) for i in positions if 0 <= i < n
                     for kind in ("prior", "repeat", "both") if i or kind == "prior")
        for i, kind in modes:
            block = list(map(address, range(n)))
            rng.shuffle(block)
            prior = [address(1100), address(1101)]
            if kind in ("prior", "both"):
                prior.append(block[i])
            if kind == "repeat":
                block[i] = block[0]
            if kind == "both" and i + 1 < n:
                block[i + 1] = block[0]
            yield (n, i, kind), prior, block
    # A repeat within a later group and a collision earlier than that repeat.
    for prior in ([], [address(260)]):
        block = list(map(address, range(1024)))
        block[511] = block[256]
        yield ("second group", prior), prior, block


def test_first_duplicate_and_all_rows_left_behind_match_ordered_inserts():
    for case, prior, block in cases():
        with L._Places.open(None, 5000, 3) as expected, L._Places.open(None, 5000, 3) as actual:
            for index in expected, actual:
                for point in prior:
                    index.add(0, point, 1)
                index.add(1, address(0), 1)
            first = ordered(expected, block)
            with permit.Permit().turn():
                assert actual.claim(0, block) == first, case
            assert contents(actual) == contents(expected), case


def problem(block):
    """An earlier duplicate or a storage failure wins over a later bad row."""
    partition = SimpleNamespace(id="leaf", bases=lambda: (("06", ALL),), codes=ALL)
    points = [("06", str(i)) for i in range(5000)]
    points[block] = points[0]
    points[block + 1] = ("07", "1")
    segment = SimpleNamespace(n_rows=len(points), cells=tuple(zip(*points)).__getitem__)
    return L._rows_in_extent(partition, [segment], (0, 1), 2, unique=True)


def test_duplicate_before_a_row_outside_the_extent():
    assert "holds the place 06 0 twice" in problem(512)


@pytest.mark.parametrize("statement", ["select", "insert"])
def test_a_database_error_is_reported_before_a_later_duplicate_or_extent_error(monkeypatch, statement):
    connect = sqlite3.connect
    attempted = []

    class Broken(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.lower().startswith(statement):
                attempted.append((self.total_changes, permit.held()))
                raise sqlite3.OperationalError("private detail")
            return super().execute(sql, *args)

    monkeypatch.setattr(sqlite3, "connect", lambda path: connect(path, factory=Broken))
    with pytest.raises(L.ComparisonStorageError) as caught, permit.Permit().turn():
        problem(512)
    assert caught.value.codes == ("engine.temporary_storage",)
    assert "private detail" not in str(caught.value)
    assert attempted == [(0, False)]


def test_a_failed_group_insert_discards_the_index_without_retry(monkeypatch):
    connect = sqlite3.connect
    actions = []

    class Partial(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.lower().startswith("insert"):
                actions.append("group")
                # Simulate a write that made a row visible before failing.
                params, = args
                super().execute("insert into places values(?,?,2)", (params[0], params[1]))
                raise sqlite3.IntegrityError("partial write")
            return super().execute(sql, *args)

        def executemany(self, sql, rows):
            actions.append("ordered")
            return super().executemany(sql, rows)

        def close(self):
            actions.append("closed")
            super().close()

    monkeypatch.setattr(sqlite3, "connect", lambda path: connect(path, factory=Partial))
    with pytest.raises(L.ComparisonStorageError), L._Places.open(None, 5000, 3) as index:
        index.claim(0, list(map(address, range(256))))
    assert actions == ["group", "closed"]


def test_a_stalled_insert_leaves_another_connection_free():
    inside, release = threading.Event(), threading.Event()
    block = list(map(address, range(1024)))
    turn = permit.Permit()

    def claim(stall):
        def trace(sql):
            if sql.lower().startswith("insert") and not inside.is_set():
                inside.set()
                release.wait()

        with L._Places.open(None, 5000, 3) as index:
            if stall:
                index.db.set_trace_callback(trace)
            with turn.turn():
                assert index.claim(0, block) is None
            return len(contents(index))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(claim, True)
        try:
            assert inside.wait(15)
            assert pool.submit(claim, False).result(timeout=15) == len(block)
        finally:
            release.set()
        assert first.result(timeout=15) == len(block)


def test_a_load_cancelled_during_the_first_block_stops_at_the_row_checkpoint(tmp_path, monkeypatch):
    case = large_case(6000, n_measures=1, counties=1)
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    folder = tmp_path / "archive"
    try:
        with engine.start(case.query).result(timeout=60) as result:
            result.save(folder)
    finally:
        engine.close()

    token = CancelToken()
    claimed = []
    original = L._Places.claim

    def claim(index, target, addresses):
        reply = original(index, target, addresses)
        claimed.append(len(addresses))
        token.cancel()
        return reply

    monkeypatch.setattr(L._Places, "claim", claim)
    with pytest.raises(OperationCancelled):
        load_result(folder, cancel=token)
    assert claimed == [L.PACE_ROWS]
