"""The volumes a run keeps rows in: appended to by one reply at a time, kept up
to a mark, cut back to it; lent and given back in every order of ending."""

import gc
import itertools
import random
import threading

import pytest

from cendat.contracts import OperationCancelled, RunStateError
from cendat.engine import blocks as K
from cendat.engine import permit as P
from cendat.engine import store as S
from cendat.engine.blockcache import BlockCache
from cendat.engine.storage import RowStorage, StorageFailed

from .storage_kit import SYSTEMS, WAIT, cells_of, columns_of, full, read, system


@pytest.fixture(params=SYSTEMS)
def ops(request):
    with system(request.param) as ops:
        yield ops


@pytest.fixture
def storage(ops, tmp_path):
    made = RowStorage(tmp_path / "rows", ops=ops, cache=BlockCache(1 << 20))
    yield made
    ops.fail_cut = ops.fail_write = None
    made.close()
    assert made.closed and made.open_files == 0


def write(loan, k, n=200):
    return loan.write(columns_of(k, n), n)


# --------------------------------------------------------------------------
# A block written and read
# --------------------------------------------------------------------------


def test_a_block_comes_back_cell_for_cell(storage):
    with storage.lend() as loan:
        blocks = [write(loan, k) for k in range(5)]
        assert [read(b) for b in blocks] == [cells_of(k) for k in range(5)]
        assert loan.commit()
    assert [read(b) for b in blocks] == [cells_of(k) for k in range(5)]


def test_a_block_in_memory_is_copied_as_it_is(storage):
    segment = S.Segment(columns_of(3), 200)
    with storage.lend() as loan:
        copy = loan.copy(segment.sealed_block)
        assert read(copy) == cells_of(3) and copy.layout.directory() == segment.sealed_block.layout.directory()
        assert copy.token != segment.sealed_block.token
        loan.commit()


def test_every_block_is_written_once(storage, ops):
    """Bytes handed to the system over bytes of blocks: 1."""
    with storage.lend() as loan:
        blocks = [write(loan, k, 3000) for k in range(12)]
        size = sum(b.layout.length for b in blocks)
        assert ops.bytes == size == storage.bytes_written == storage.bytes_above and storage.bytes_kept == 0
        loan.commit()
        assert storage.bytes_kept == size and storage.bytes_above == 0 == ops.cuts
        for b in blocks:
            read(b)
    assert ops.bytes == size


def test_a_wide_block_of_small_sections_is_written_in_few_calls(storage, ops):
    columns = [S.encode_column([str(j), None]) for j in range(5000)]
    with storage.lend() as loan:
        block = loan.write(columns, 2)
        assert ops.writes <= 2 + block.layout.length // (128 * 1024)


def test_sections_too_large_to_gather_are_written_in_their_order(storage, ops):
    """Small, middling and large ones, whatever comes after what."""
    sizes = [10, 200_000, 100_000, 90_000, 300_000, 5, 260_000, 200_000]
    cells = [[chr(97 + j) * size] for j, size in enumerate(sizes)]
    with storage.lend() as loan:
        write(loan, 1)
        block = loan.write([S.encode_column(c) for c in cells], 1)
        assert read(block) == cells and block.source.read(block.offset + block.layout.length - 1, 1)


def test_a_large_block_is_copied_from_one_volume_to_another(storage, ops):
    cells = [[chr(97 + j) * 1_500_000] for j in range(3)]
    with storage.lend() as one, storage.lend() as two:
        block = one.write([S.encode_column(c) for c in cells], 1)
        before = ops.writes
        copy = two.copy(block)
        assert read(copy) == cells and copy.source is not block.source
        assert ops.writes - before <= 2 + block.layout.length // 200_000  # in large pieces


def test_a_write_takes_columns_one_at_a_time(storage):
    """They may be made as they are asked for, and none is kept."""
    alive = []

    class Column:
        def __init__(self, inner):
            self.inner = inner

    def made():
        for k, column in enumerate(columns_of(1)):
            alive.append(k)
            yield column

    with storage.lend() as loan:
        assert read(loan.write(made(), 200)) == cells_of(1) and alive == [0, 1, 2, 3]


# --------------------------------------------------------------------------
# Kept or cut back
# --------------------------------------------------------------------------


def test_what_is_discarded_makes_room_and_what_was_kept_stays(storage, ops):
    kept = []
    for k in range(6):
        with storage.lend() as loan:
            first = write(loan, 10 * k)
            assert loan.commit()
            kept.append((10 * k, first))
            write(loan, 10 * k + 1)
            write(loan, 10 * k + 2)
            loan.discard()
            again = write(loan, 10 * k + 3)
            assert again.offset == first.offset + first.layout.length  # over what was discarded
            assert loan.commit()
            kept.append((10 * k + 3, again))
            write(loan, 10 * k + 4)
        assert [read(b) for _, b in kept] == [cells_of(n) for n, _ in kept]
    assert ops.volumes == 1 == storage.open_files  # given back each time, and lent again
    assert storage.bytes_above == 0 and storage.bytes_kept == sum(b.layout.length for _, b in kept)
    places = sorted((b.offset, b.offset + b.layout.length) for _, b in kept)
    assert all(a <= b for (_, a), (b, _) in itertools.pairwise(places)) and places[-1][1] == storage.bytes_kept


def test_what_is_not_kept_is_cut_back_as_it_is_given_back(storage, ops):
    loan = storage.lend()
    write(loan, 1)
    assert storage.bytes_above > 0
    loan.give_back()
    assert storage.bytes_above == storage.bytes_kept == 0 and ops.cuts == 1


def test_a_loan_that_wrote_nothing_opens_no_file(storage, ops, tmp_path):
    for end in ("commit", "discard", "cancel"):
        loan = storage.lend()
        getattr(loan, end)()
        loan.give_back()
    assert ops.volumes == ops.cuts == 0 and storage.open_files == 0 and not (tmp_path / "rows").exists()


def test_replies_that_overlap_have_a_file_each_and_no_more(storage, ops):
    loans = [storage.lend() for _ in range(5)]
    blocks = [write(loan, k) for k, loan in enumerate(loans)]
    assert ops.volumes == storage.open_files == 5
    for k, loan in enumerate(loans):
        assert loan.commit() is True
        loan.give_back()
    for k in range(5, 30):
        with storage.lend() as loan:
            blocks.append(write(loan, k))
            loan.commit()
    assert ops.volumes == storage.open_files == 5
    assert [read(b) for b in blocks] == [cells_of(k) for k in range(30)]


def test_many_replies_ending_in_any_order_leave_every_kept_row_whole(storage):
    """A random run of replies: live ranges never overlap and always read
    back, whatever was cut or written over around them."""
    rng = random.Random(20270101)
    kept, out = [], []
    for n in range(300):
        if out and (len(out) > 6 or rng.random() < 0.55):
            loan, mine = out.pop(rng.randrange(len(out)))
            how = rng.choice(["commit", "commit", "discard", "cancel", "nothing"])
            if how == "commit":
                assert loan.commit()
                kept += mine
            elif how != "nothing":
                getattr(loan, how)()
            loan.give_back()
        else:
            loan = storage.lend()
            out.append((loan, []))
        for loan, mine in out:
            if rng.random() < 0.4:
                k = len(kept) * 1000 + n
                mine.append((k, write(loan, k, 20)))
        if n % 25 == 0:
            assert all(read(b) == cells_of(k, 20) for k, b in kept)
    assert len(kept) > 50 and all(read(b) == cells_of(k, 20) for k, b in kept)
    by_file = {}
    for _, b in kept:
        by_file.setdefault(id(b.source), []).append((b.offset, b.offset + b.layout.length))
    for places in by_file.values():
        places.sort()
        assert all(stop <= start for (_, stop), (start, _) in itertools.pairwise(places))
    for loan, _ in out:
        loan.give_back()
    assert storage.bytes_above == 0 and storage.bytes_kept == sum(b.layout.length for _, b in kept)


# --------------------------------------------------------------------------
# Every order of ending
# --------------------------------------------------------------------------


@pytest.mark.parametrize("calls", list(itertools.permutations(["commit", "discard", "cancel", "give_back"])), ids="-".join)
def test_a_loan_ends_once_in_whatever_order_it_is_ended(storage, calls):
    loan = storage.lend()
    block = write(loan, 1)
    size = block.layout.length
    kept = False
    for i, call in enumerate(calls):
        said = getattr(loan, call)()
        if call == "commit":
            kept = not {"cancel", "give_back"} & set(calls[:i])  # nothing is committed late
            assert said is kept
    loan.give_back()
    kept_bytes = size if kept and calls.index("commit") < calls.index("discard") else 0
    assert storage.bytes_kept == kept_bytes and storage.bytes_above == 0
    with pytest.raises((OperationCancelled, RunStateError)):
        write(loan, 2)
    with storage.lend() as again:  # the volume is whole, whatever came before
        other = write(again, 7)
        again.commit()
        assert read(other) == cells_of(7) and other.offset == kept_bytes
    if kept_bytes:
        assert read(block) == cells_of(1)


@pytest.mark.parametrize("ending", ["cancel", "give_back"])
def test_a_write_under_way_keeps_its_volume_until_it_returns(storage, ops, ending):
    """The disk is slow and the reply is given up: that is marked. The volume
    is lent until the thread is back, and nothing it wrote is kept."""
    entered, go = threading.Event(), threading.Event()
    loan = storage.lend()
    kept = write(loan, 1)
    assert loan.commit()
    ops.gate = (ops.writes + 1, entered, go)
    said = []

    def writer():
        try:
            write(loan, 2)
        except BaseException as exc:  # noqa: BLE001 - looked at below
            said.append(exc)
        loan.give_back()

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    assert entered.wait(WAIT)
    getattr(loan, ending)()
    assert loan.commit() is False
    with storage.lend() as other:  # it is given another file, not this one
        block = write(other, 3)
        assert block.source is not kept.source
        other.commit()
    storage.close()  # asked for now, done when the loan is back
    assert not storage.closed and storage.open_files == 2
    if K._pread is not None:  # where reading moves the file's position too, it waits for this write
        assert read(kept) == cells_of(1)
    go.set()
    thread.join(WAIT)
    assert not thread.is_alive() and isinstance(said[0], OperationCancelled)
    assert storage.closed and storage.open_files == 0


def held_at_a_write(loan, ops):
    """``(thread, go, what it raised)``: a write of ``loan`` that has begun."""
    entered, go, said = threading.Event(), threading.Event(), []
    ops.gate = (ops.writes + 1, entered, go)

    def writer():
        try:
            write(loan, 2)
        except BaseException as exc:  # noqa: BLE001 - looked at by the test
            said.append(exc)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    assert entered.wait(WAIT)
    return thread, go, said


def test_a_discard_from_elsewhere_during_a_write_gives_the_loan_up(storage, ops):
    """The file is not cut under the write."""
    loan = storage.lend()
    kept = write(loan, 1)
    loan.commit()
    thread, go, said = held_at_a_write(loan, ops)
    loan.discard()
    assert ops.cuts == 0
    go.set()
    thread.join(WAIT)
    assert isinstance(said[0], OperationCancelled) and loan.commit() is False
    with pytest.raises(OperationCancelled):
        write(loan, 3)
    loan.give_back()
    assert ops.cuts == 1 and storage.bytes_above == 0 and read(kept) == cells_of(1)


def test_a_loan_given_back_during_a_write_whose_cut_then_fails(storage, ops):
    """The write ends as given up, not with the disk's error, which is
    remembered; and the volume is not lent again."""
    loan = storage.lend()
    write(loan, 1)
    loan.commit()
    thread, go, said = held_at_a_write(loan, ops)
    loan.give_back()
    ops.fail_cut = OSError(5, "x")
    go.set()
    thread.join(WAIT)
    assert isinstance(said[0], OperationCancelled) and storage.spoiled == 1 and storage._lent == 0


def test_a_block_can_be_read_while_others_are_written_and_cut(storage):
    with storage.lend() as loan:
        block = write(loan, 1, 2000)
        loan.commit()
        stop, wrong, reads = threading.Event(), [], [0]

        def reader():
            while not stop.is_set():
                try:
                    if read(block) != cells_of(1, 2000):
                        wrong.append("other cells")
                except BaseException as exc:  # noqa: BLE001 - every outcome is collected
                    wrong.append(exc)
                reads[0] += 1

        threads = [threading.Thread(target=reader, daemon=True) for _ in range(3)]
        for t in threads:
            t.start()
        before = -1
        for k in range(40):
            write(loan, k + 2, 500)
            while reads[0] == before and not wrong:
                stop.wait(0.001)
            before = reads[0]
            loan.discard()
        stop.set()
        for t in threads:
            t.join(WAIT)
        assert not wrong and reads[0] >= 40


# --------------------------------------------------------------------------
# Who holds it
# --------------------------------------------------------------------------


def test_the_files_close_with_the_last_hold(storage):
    storage.acquire()  # the run
    with storage.lend() as loan:
        block = write(loan, 1)
        loan.commit()
    storage.acquire()  # its result
    storage.release()  # the run is over
    assert storage.open_files == 1 and read(block) == cells_of(1)
    storage.acquire()  # a retry's result
    storage.release()
    assert not storage.closed and read(block) == cells_of(1)
    storage.release()
    assert storage.closed and storage.open_files == 0
    with pytest.raises(StorageFailed):
        read(K.SealedBlock.written(block.source, block.offset, block.layout))
    for call in (storage.acquire, storage.lend):
        with pytest.raises(RunStateError):
            call()


def test_a_loan_is_a_hold(storage):
    storage.acquire()
    loan = storage.lend()
    write(loan, 1)
    storage.release()
    assert not storage.closed and storage.open_files == 1
    write(loan, 2)
    loan.give_back()
    loan.give_back()
    assert storage.closed


def test_two_storages_of_one_process_have_nothing_in_common(ops, tmp_path):
    one, two = (RowStorage(tmp_path / "rows", ops=ops, cache=BlockCache(1 << 20)) for _ in range(2))
    with one.lend() as a, two.lend() as b:
        x, y = write(a, 1), write(b, 2)
        a.commit(), b.commit()
    (folder,) = (tmp_path / "rows").iterdir()  # one folder a process
    one.close()
    assert one.closed and read(y) == cells_of(2) and folder.exists()
    with pytest.raises(StorageFailed):
        read(x)
    two.close()
    assert list((tmp_path / "rows").iterdir()) == []


def test_a_dropped_storage_gives_its_files_back(ops, tmp_path):
    made = RowStorage(tmp_path / "rows", ops=ops, cache=BlockCache(1 << 20))
    with made.lend() as loan:
        block = write(loan, 1)
        loan.commit()
    fds = [v.source._fd for v in made._volumes]
    del made, loan
    gc.collect()
    assert is_open(fds[0]) and read(block) == cells_of(1)  # somebody reads from it still
    del block
    gc.collect()
    assert not is_open(fds[0])
    # what is left of its folder goes with the next storage's
    with RowStorage(tmp_path / "rows", ops=ops) as other:
        with other.lend() as loan:
            write(loan, 2)
    assert list((tmp_path / "rows").iterdir()) == []


def is_open(fd):
    import os

    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


# --------------------------------------------------------------------------
# The cache, and what is counted
# --------------------------------------------------------------------------


def test_nothing_of_a_volume_stays_in_the_cache(ops, tmp_path):
    cache = BlockCache(1 << 20)
    one, two = (RowStorage(tmp_path / "rows", ops=ops, cache=cache) for _ in range(2))
    with one.lend() as a, two.lend() as b:
        mine, others = write(a, 1), write(b, 2)
        a.commit(), b.commit()
        read(mine), read(others)
        assert one.cached_bytes > 0 and two.cached_bytes > 0 and one.cached_bytes + two.cached_bytes == cache.held
        dropped = write(a, 3)
        read(dropped)
        with_it = one.cached_bytes
        a.discard()
        assert 0 < one.cached_bytes < with_it
    one.close()
    assert one.cached_bytes == 0 and cache.held == two.cached_bytes > 0
    two.close()
    assert cache.held == 0


def test_the_cache_is_the_processs_unless_another_is_given(tmp_path):
    with RowStorage(tmp_path / "rows") as storage, storage.lend() as loan:
        block = write(loan, 1)
        read(block)
        assert (block.token, 0) in S.CACHE._idle and storage.cached_bytes > 0


# --------------------------------------------------------------------------
# The permit
# --------------------------------------------------------------------------


def test_no_file_is_touched_while_the_permit_is_held(storage, ops):
    """Everything can be called inside a turn: it puts the turn aside itself."""
    permit = P.Permit()
    held = []
    for name in ("write_at", "cut", "make_volume", "make_folder", "open_lock", "remove", "remove_folder", "close"):
        real = getattr(ops._ops, name)
        setattr(ops._ops, name, lambda *a, real=real, **kw: held.append(P.held()) or real(*a, **kw))
    try:
        with permit.turn() as turn:
            loan = storage.lend()
            block = write(loan, 1, 3000)
            loan.commit()
            write(loan, 2)
            loan.discard()
            assert storage.find(lambda data: False, 40) is False
            loan.give_back()
            assert read(block) == cells_of(1, 3000)
            turn.step()
            storage.close()
            assert P.held()
    finally:
        for name in ("write_at", "cut", "make_volume", "make_folder", "open_lock", "remove", "remove_folder", "close"):
            vars(ops._ops).pop(name)
    assert len(held) > 6 and not any(held)


# --------------------------------------------------------------------------
# A key that is given late
# --------------------------------------------------------------------------

KEY = b"0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize("where", ["text", "a dictionary", "over the end of a piece"])
def test_what_is_written_and_not_yet_kept_can_be_searched(storage, where):
    n = 400
    cells = [f"{i:04d}" + "x" * 60 for i in range(n)]
    if where == "a dictionary":
        cells = [f"value {i % 3}" for i in range(n)]
    cells[n // 2] = f"before {KEY.decode()} after"
    column = S.encode_column(cells)
    assert column.kind == ("dict" if where == "a dictionary" else "text")
    seen = []

    def test(data):
        seen.append(len(data))
        return KEY in data

    piece = 1 << 20 if where != "over the end of a piece" else None
    with storage.lend() as loan:
        write(loan, 1)
        assert storage.find(test, len(KEY)) is False
        block = loan.write([column], n)
        if piece is None:
            data = block.source.read(block.offset, block.layout.length)
            for piece in range(block.offset + data.index(KEY) + 1, block.offset + data.index(KEY) + len(KEY)):
                assert storage.find(test, len(KEY), piece=piece), piece
            assert max(seen) <= piece + len(KEY)
        else:
            assert storage.find(test, len(KEY), piece=piece)
        assert loan.commit()
        assert storage.find(test, len(KEY)) is False  # its rows have been kept: checked before that
        assert storage.find(test, len(KEY), kept=True)
        loan.write([column], n)
        loan.discard()
        assert storage.find(test, len(KEY)) is False


@pytest.mark.parametrize("how", ["cut back", "damaged"])
def test_a_search_of_what_is_not_there_any_more(storage, monkeypatch, how):
    """What was discarded meanwhile is not looked for; what should be there
    and cannot be read is an error, never "not found"."""
    with storage.lend() as loan:
        write(loan, 1)
        (volume,) = storage._volumes
        real, first = K.FileSource.read, [True]

        def late(self, offset, length):
            if first:
                first.clear()
                loan.discard() if how == "cut back" else volume.ops.cut(self._fd, 0)
            return real(self, offset, length)

        with monkeypatch.context() as patch:
            patch.setattr(K.FileSource, "read", late)
            if how == "cut back":
                assert storage.find(lambda data: True, 40) is False
            else:
                with pytest.raises(StorageFailed, match="read back"):
                    storage.find(lambda data: False, 40)


def test_a_key_in_a_block_that_was_never_finished_is_found_until_it_is_cut(storage, ops):
    """The write failed and so did the cut: the bytes are in the file, and in
    nobody's block."""
    with storage.lend() as loan:
        ops.fail_write, ops.fail_cut = (2, full(), 0), full()
        with pytest.raises(StorageFailed):
            loan.write([S.TextColumn.encode([KEY.decode() + "x" * 400_000]), S.TextColumn.encode(["y" * 400_000])], 1)
        assert storage.bytes_above == 0 and storage.find(lambda data: KEY in data, len(KEY))
        ops.fail_write = ops.fail_cut = None
        loan.discard()
        assert not storage.find(lambda data: KEY in data, len(KEY))
