"""What storage does with whole blocks beside reading them: copying one,
finishing one from sections made elsewhere, letting a file go, and giving back
the room of a cache that grew large and is empty."""

import gc
import os
import tracemalloc

import pytest

from cendat.engine import blocks as K
from cendat.engine import store as S
from cendat.engine.blockcache import BlockCache
from cendat.engine.blockindex import BLOCKS, BlockEntry, IndexWriter, walk


def _columns(n):
    return [S.encode_column([str(i * 7) for i in range(n)]), S.encode_column([None if i % 5 == 0 else f"é{i}" for i in range(n)]),
            S.encode_column([("a", "b", None)[i % 3] for i in range(n)])]


@pytest.fixture
def written(tmp_path):
    """A block in the middle of a file, its bytes, and the open file."""
    parts, layout = K.encode_block(_columns(20_000), 20_000)
    data = b"".join(parts)
    path = tmp_path / "blocks.bin"
    path.write_bytes(b"\x01" * 64 + data + b"\x02" * 64)
    source = K.FileSource(os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0)))
    yield K.SealedBlock.written(source, 64, layout), data, path, source
    source.close()


@pytest.mark.parametrize("piece", [K.SUM_BYTES, K.COPY_BYTES])
def test_a_copy_is_the_block_in_pieces(written, monkeypatch, piece):
    block, data, _path, _source = written
    monkeypatch.setattr(K, "COPY_BYTES", piece)
    out = []
    block.copy(lambda b: out.append(bytes(b)))
    assert b"".join(out) == data and max(map(len, out)) <= max(piece, 80_000)
    held = K.SealedBlock.written(K.MemorySource(data), 0, block.layout)
    again = []
    held.copy(lambda b: again.append(bytes(b)))
    assert b"".join(again) == data


def test_a_copy_is_never_made_of_bytes_that_changed(written):
    block, data, path, _source = written
    with open(path, "r+b") as f:
        f.seek(64 + block.layout.starts[1] + 100)
        f.write(b"\x7f\x7f\x7f")
    out = []
    with pytest.raises(K.BlockDamaged):
        block.copy(lambda b: out.append(bytes(b)))
    assert b"".join(out) == data[:block.layout.starts[1]]  # what came before the change, and none of it


def test_a_block_finished_from_sections_is_the_block_of_their_columns():
    columns = _columns(300)
    encoder = K.BlockEncoder(300)
    sections = [K.encode_section(c, 300) for c in columns]
    for section in sections:
        assert encoder.add_section(section) == section
    parts, layout = K.encode_block(columns, 300)
    assert b"".join(sections) + encoder.finish() == b"".join(parts)
    assert encoder.layout.starts == layout.starts and layout.data_bytes == sum(map(len, sections)) - 16 * 3
    with pytest.raises(ValueError):
        encoder.add_section(sections[0])


def test_a_closed_file_is_not_read_under_a_number_that_is_anothers_by_now(written, tmp_path):
    block, _data, _path, source = written
    source.close()
    source.close()
    (tmp_path / "other").write_bytes(b"\x00" * 100_000)
    with open(tmp_path / "other", "rb"):  # it may be given the number the closed one had
        with pytest.raises(K.BlockDamaged, match="could not be read"):
            block.column(0)


def test_a_walk_says_which_pages_it_read(monkeypatch):
    monkeypatch.setattr("cendat.engine.blockindex.PAGE_ROWS", 4)
    out = bytearray()

    def page(data):
        out.extend(data)
        return len(out) - len(data)

    writer = IndexWriter(BLOCKS, page)
    entries = [BlockEntry(8 + 96 * k, 96, k + 1, bytes([k]) * 32) for k in range(20)]
    for e in entries:
        writer.add(e)
    root = writer.finish()
    assert root.height == 3
    seen = []
    assert [e for p in walk(K.MemorySource(bytes(out)), root, BLOCKS, visit=seen.append) for e in p] == entries
    # each page once, and together every byte that was written
    assert sorted(p.offset for p in seen) == sorted({p.offset for p in seen}) and sum(p.length for p in seen) == len(out)


@pytest.mark.parametrize("limit", [0, 4096, 1 << 30], ids=["keeps nothing", "keeps little", "keeps all"])
def test_a_cache_that_is_empty_again_gives_back_the_room_of_a_wide_read(limit):
    """A dictionary keeps its table when its last entry goes: over a megabyte
    after a read of 28,000 columns, about 300 KB after these."""
    width = 6_000
    parts, layout = K.encode_block([S.TextColumn.encode(["a"])] * width, 1)
    source = K.MemorySource(b"".join(parts))
    gc.collect()
    tracemalloc.start()
    try:
        cache = BlockCache(limit)
        for _ in range(2):
            block = K.SealedBlock.written(source, 0, layout, cache=cache)
            with block.reading(range(width)) as columns:
                assert len(columns) == width
            del columns
            block.forget()
            assert len(cache) == cache.held == 0
        del block
        gc.collect()
        assert tracemalloc.get_traced_memory()[0] < 64 * 1024
    finally:
        tracemalloc.stop()


def test_a_cache_in_use_keeps_what_it_holds_when_others_go():
    cache = BlockCache(1 << 30)
    parts, layout = K.encode_block([S.TextColumn.encode(["a"])] * 3000, 1)
    data = b"".join(parts)
    wide, other = (K.SealedBlock.written(K.MemorySource(b"\x00" + data), 1, layout, cache=cache) for _ in range(2))
    with other.reading(range(5)) as columns:
        with wide.reading(range(3000)):
            pass
        kept = len(cache)
        wide.forget()
        assert [c.cells(0, 1) for c in columns] == [["a"]] * 5
        assert len(cache) == kept - 3000
    assert len(cache) == 5
    other.forget()
    assert len(cache) == cache.held == 0


@pytest.mark.parametrize("limit", [0, 1 << 20])
def test_a_column_in_memory_is_the_same_however_it_is_kept(limit):
    """As the sections themselves (asked for directly) and as one run of
    bytes (cut out of it), with the values of its dictionary kept or not."""
    columns = _columns(300)
    parts, layout = K.encode_block(columns, 300)
    data = b"".join(parts)
    sections = [data[a:b] for a, b in zip(layout.starts, layout.starts[1:])] + [data[layout.starts[-1]:]]
    for source in (K.MemorySource(sections), K.MemorySource(data)):
        block = K.SealedBlock.written(source, 0, layout, cache=BlockCache(limit))
        for _ in range(2):
            assert [block.column(j).cells(0, 300) for j in range(3)] == [c.cells(0, 300) for c in columns]
            assert block.column(-1).cells(0, 300) == columns[-1].cells(0, 300)
        with pytest.raises(IndexError):
            block.column(3)


def _in_memory(n=300, cache=None):
    """The columns, and their block held in memory as its sections."""
    columns = _columns(n)
    parts, layout = K.encode_block(columns, n)
    data = b"".join(parts)
    sections = [data[a:b] for a, b in zip(layout.starts, layout.starts[1:])] + [data[layout.starts[-1]:]]
    return columns, K.SealedBlock.written(K.MemorySource(sections), 0, layout, cache=cache)


@pytest.mark.parametrize("one", [True, False], ids=["one view", "a view each"])
def test_a_block_in_memory_keeps_its_columns_where_they_can_be_shared(monkeypatch, one):
    """Made once and handed to every reader; where threads run without the
    interpreter lock, a dictionary's values alone. Nothing goes to the cache."""
    monkeypatch.setattr(S, "ONE_VIEW", one)
    cache = BlockCache(1 << 20)
    columns, block = _in_memory(cache=cache)
    for _ in range(2):
        with block.reading(range(3)) as made:
            assert [c.cells(0, 300) for c in made] == [c.cells(0, 300) for c in columns]
    assert {c.kind for c in made} == {"int", "text", "dict"} and len(cache) == 0
    for j, column in enumerate(made):
        again = block.column(j)
        assert (again is column) is one
        assert column.kind != "dict" or again.values is column.values


def test_the_values_of_a_dictionary_in_memory_are_decoded_once_however_many_there_are(monkeypatch):
    """A result in memory whose dictionaries hold more than the cache may: a
    page anywhere in it decodes nothing again."""
    decoded = []
    real = K._texts
    monkeypatch.setattr(K, "_texts", lambda *a: decoded.append(1) or real(*a))
    blocks = [_in_memory(cache=BlockCache(0))[1] for _ in range(20)]
    for _ in range(5):
        for block in blocks:
            with block.reading(range(3)) as made:
                assert made[2].cells(0, 3) == ["a", "b", None]
    assert len(decoded) == 20


@pytest.mark.parametrize("where", ["memory", "file"])
def test_what_a_segment_counts_for_does_not_depend_on_who_has_read_it(tmp_path, where):
    """Its dictionaries' values are counted from the start, and alike for a
    block nobody vouches for, one just written, and one in a file."""
    _columns_, held = _in_memory()
    assert held.count_values() == 3
    expected = S.Segment.of_block(held).nbytes
    parts, layout = K.encode_block(_columns_, 300)
    data = b"".join(parts)
    if where == "memory":
        source = K.MemorySource(data)
    else:
        (tmp_path / "block.bin").write_bytes(data)
        source = K.FileSource(os.open(tmp_path / "block.bin", os.O_RDONLY | getattr(os, "O_BINARY", 0)))
    try:
        for block in (K.SealedBlock.checked(source, 0, len(data)), K.SealedBlock.written(source, 0, layout)):
            segment = S.Segment.of_block(block)
            assert segment.nbytes == expected == S.SEGMENT_FIXED + 3 * S.COLUMN_BYTES + layout.data_bytes + 3 * (S.VALUE_BYTES - 4)
            segment.cells(2)
            assert segment.nbytes == expected
    finally:
        if where == "file":
            source.close()


def test_nothing_is_read_twice_of_a_block_in_memory(monkeypatch):
    """However often a page or a check asks: what is kept answers."""
    _columns_, block = _in_memory(cache=BlockCache(1 << 20))
    asked = []
    part, read = K.MemorySource.part, K.MemorySource.read
    monkeypatch.setattr(S, "ONE_VIEW", True)
    monkeypatch.setattr(K.MemorySource, "part", lambda self, *a: asked.append(a) or part(self, *a))
    monkeypatch.setattr(K.MemorySource, "read", lambda self, *a: asked.append(a) or read(self, *a))
    with block.reading(range(3)):
        pass
    first = len(asked)
    for _ in range(50):
        with block.reading(range(3)) as made:
            assert len(made) == 3
        block.column(1)
    assert len(asked) == first


def test_a_cache_that_kept_little_of_a_wide_read_takes_no_more_than_it_says():
    """Its tables too: Python leaves a table at its largest size, and few
    large values may be all that is left where thousands of small ones were."""
    width, limit = 6_000, 1 << 20
    parts, layout = K.encode_block([S.TextColumn.encode(["a"])] * width, 1)
    narrow = K.MemorySource(b"".join(parts))
    big, big_layout = K.encode_block([S.TextColumn.encode([chr(65 + j) * 60_000]) for j in range(20)], 1)
    wide = K.MemorySource(b"".join(big))
    gc.collect()
    tracemalloc.start()
    try:
        cache = BlockCache(limit)
        block = K.SealedBlock.written(narrow, 0, layout, cache=cache)
        with block.reading(range(width)):
            pass
        block = K.SealedBlock.written(wide, 0, big_layout, cache=cache)
        for j in range(20):
            block.column(j)
        del block
        gc.collect()
        live = tracemalloc.get_traced_memory()[0]
        assert 0 < len(cache) < 20 and limit // 2 < cache.held <= limit
        assert live <= cache.held + 48 * 1024, (live, cache.held)  # two small tables, as the class says
    finally:
        tracemalloc.stop()


def test_what_was_let_go_of_is_gone_at_the_next_use():
    cache = BlockCache(1 << 20)
    for token in (1, 2, 3):
        for j in range(4):
            cache.add((token, j), "x", 100)
            if token != 3:
                cache.unpin((token, j))
    cache.let_go([1, 3])
    assert len(cache) == 8 and cache.held == 800  # those in use stay until they are not
    assert cache.pin((1, 0)) is None and cache.pin((2, 0)) == "x"
    for j in range(4):
        cache.unpin((3, j))
    cache.unpin((2, 0))
    assert len(cache) == 4 and cache.held == 400


def test_letting_go_never_waits_for_the_cache():
    """It is called when an object is collected, which may be while this very
    thread has the cache's lock."""
    cache = BlockCache(1 << 20)
    cache.add((1, 0), "x", 100)
    cache.unpin((1, 0))
    with cache._lock:
        cache.let_go([1])
    cache.sweep()
    assert not cache._idle and cache.held == 0


def test_a_source_that_owns_its_file_closes_it_when_nothing_reads_from_it(tmp_path):
    (tmp_path / "f").write_bytes(b"0123456789abcdef")
    then = []

    def opened(**kw):
        fd = os.open(tmp_path / "f", os.O_RDONLY | getattr(os, "O_BINARY", 0))
        return fd, K.FileSource(fd, **kw)

    def is_open(fd):
        try:
            os.fstat(fd)
        except OSError:
            return False
        return True

    fd, source = opened(owns=True, then=lambda: then.append(1))
    block = K.SealedBlock.written(source, 0, K.BlockLayout(0, K.array("Q", [0]), b"", K.array("I")))
    del source
    gc.collect()
    assert is_open(fd) and not then
    del block
    gc.collect()
    assert not is_open(fd) and then == [1]
    fd, source = opened(owns=True, then=lambda: then.append(2))
    source.close()
    source.close()
    assert not is_open(fd) and then == [1, 2]
    del source
    gc.collect()
    assert then == [1, 2]
    fd, source = opened()  # its owner's to close
    del source
    gc.collect()
    assert is_open(fd)
    os.close(fd)
