"""The cache of what was read from blocks: its count, what is in use while
others come and go, keys that are never used twice, and many threads."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from cendat.engine import blocks as K
from cendat.engine import store as S
from cendat.engine.blockcache import BlockCache

from . import block_readers
from .traced_memory import left_by, within


def block_of(columns, cache, n):
    parts, layout = K.encode_block(map(S.encode_column, columns), n)
    # One run of bytes: a read of a section is then a copy of its own.
    return K.SealedBlock.written(K.MemorySource(b"".join(parts)), 0, layout, cache=cache)


def test_the_least_recently_used_goes_first_and_the_count_is_kept():
    cache = BlockCache(30)
    for key in "abc":
        assert cache.pin(key) is None
        assert cache.add(key, key.upper(), 10) == key.upper()
        cache.unpin(key)
    assert cache.pin("a") == "A"
    cache.unpin("a")
    cache.add("d", "D", 10)
    cache.unpin("d")
    assert [cache.pin(k) for k in "abcd"] == ["A", None, "C", "D"] and cache.held == 30 and len(cache) == 3
    with pytest.raises(ValueError):
        BlockCache(-1)


def test_what_is_in_use_is_counted_and_not_let_go():
    cache = BlockCache(25)
    cache.add("a", "A", 20)  # in use from here on
    for k in range(5):
        cache.add(k, k, 20)
        cache.unpin(k)
        assert cache.held == 20 and len(cache) == 1  # each went as soon as nobody used it: "a" could not
    assert cache.pin("a") == "A"
    cache.unpin("a")
    assert cache.held == 20 and cache.pin("a") == "A"  # one use is not over
    cache.unpin("a")
    cache.unpin("a")
    cache.add("b", "B", 20)
    assert cache.pin("a") is None and cache.held == 20


def test_a_limit_smaller_than_a_value_keeps_nothing_and_refuses_nothing():
    for limit in (0, 19):
        cache = BlockCache(limit)
        assert cache.add("a", "A", 20) == "A" and cache.held == 20
        cache.unpin("a")
        assert cache.held == 0 and cache.pin("a") is None and len(cache) == 0


def test_two_readers_that_read_the_same_at_once_share_one_value():
    cache = BlockCache(100)
    first, second = object(), object()
    assert cache.add("a", first, 40) is first
    assert cache.add("a", second, 40) is first and cache.held == 40
    cache.unpin("a")
    cache.unpin("a")
    assert cache.pin("a") is first


def test_what_is_forgotten_goes_when_its_last_use_ends():
    cache = BlockCache(100)
    cache.add("a", "A", 10)
    cache.add("b", "B", 10)
    cache.unpin("b")
    cache.forget(["a", "b", "never there"])
    assert cache.held == 10 and cache.pin("b") is None
    cache.unpin("a")
    assert cache.held == 0 and cache.pin("a") is None


def test_one_block_and_two_readers_of_a_cache_that_holds_less_than_it():
    n = 400
    columns = [[f"{i}x{j}" for i in range(n)] for j in range(4)]
    cache = BlockCache(1)
    block = block_of(columns, cache, n)
    with block.reading([0, 1]) as mine:
        size = cache.held
        assert size > cache.limit and len(cache) == 2
        with block.reading([1, 2, 3]) as theirs:
            assert len(cache) == 4 and cache.held == 2 * size
            assert [c.cells(0, n) for c in theirs] == columns[1:]
        # The other reader is gone; what this one uses is still held.
        assert len(cache) == 2 and cache.held == size
        assert [c.cells(0, n) for c in mine] == columns[:2]
        block.forget()
        assert [c.cells(0, n) for c in mine] == columns[:2] and cache.held == size
        kept = mine
    assert cache.held == 0 and len(cache) == 0
    assert [c.cells(0, n) for c in kept] == columns[:2], "a column outlives its place in the cache"


def test_a_reader_that_fails_leaves_nothing_in_use():
    cache = BlockCache(10**6)
    block = block_of([["a", "b"], ["c", "d"]], cache, 2)
    with pytest.raises(KeyError):
        with block.reading([0]):
            raise KeyError
    source = block.source
    block.source = K.MemorySource(b"")
    with pytest.raises(K.BlockDamaged):
        block.column(1)
    with pytest.raises(K.BlockDamaged):
        with block.reading([0, 1]):
            pass
    block.source = source
    block.forget()
    assert cache.held == 0 and len(cache) == 0


def test_a_block_never_reads_what_was_kept_of_another():
    """Blocks made and let go one after another, as columns made on demand
    are: an ``id()`` is used again at once, and a cache keyed by it would give
    one block another's cells."""
    cache = BlockCache(10**9)
    tokens, ids = set(), []
    for k in range(200):
        block = block_of([[f"{k}", None, "z"]], cache, 3)
        assert block.column(0).cells(0, 3) == [f"{k}", None, "z"]
        tokens.add(block.token)
        ids.append(id(block.column(0)))
    assert len(tokens) == 200 and len(cache) == 200
    assert len(set(ids)) < 200  # what a key made of it would have met


def test_two_blocks_at_one_place_in_a_file_are_two_blocks():
    """Room in a file is used again: the place is no key either."""
    cache = BlockCache(10**6)
    parts, layout = K.encode_block([S.encode_column(["old", "old"])], 2)
    again, other = K.encode_block([S.encode_column(["new", "new"])], 2)
    assert K.SealedBlock.written(K.MemorySource(b"".join(parts)), 0, layout, cache=cache).column(0).cells(0, 2) == ["old"] * 2
    assert K.SealedBlock.written(K.MemorySource(b"".join(again)), 0, other, cache=cache).column(0).cells(0, 2) == ["new"] * 2


@pytest.mark.parametrize("limit", [0, 20_000])
def test_eight_threads_read_one_block_through_a_cache_smaller_than_it(limit):
    every = block_readers.THREADS * block_readers.READS
    if getattr(sys, "_is_gil_enabled", lambda: True)():
        assert block_readers.read_at_once(limit) == (every, 0, [])
        return
    path = os.pathsep.join(p for p in sys.path if p)
    done = subprocess.run([sys.executable, str(Path(block_readers.__file__)), str(limit)], capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PYTHONPATH": path})
    assert done.returncode == 0, f"the readers' process ended with {done.returncode}: {done.stderr[-2000:]}"
    assert done.stdout.strip() == repr((every, 0, []))


def test_pieces_neither_ask_nor_fill_the_cache():
    cache = BlockCache(10**6)
    block = block_of([[str(i) + "z" for i in range(500)]], cache, 500)
    block.column(0)
    held = cache.held
    assert sum(p.n_rows for p in block.pieces([0], budget=5_000)) == 500
    assert cache.held == held and len(cache) == 1


@pytest.mark.parametrize("where", ["parts", "one run", "file"])
def test_a_cache_holds_no_more_than_its_limit_whatever_a_block_is_read_from(where, tmp_path):
    """Counted by the interpreter, not by the cache: what stays when the
    readers and the blocks are gone is what the cache keeps, all of it."""
    n = 4000
    texts = [f"{i:05d}" + "t" * 120 for i in range(n)]
    forms = [S.TextColumn.encode(texts), S.encode_column([f"{i % 900}\u00e9" * 9 for i in range(n)]), S.encode_column([str(i) for i in range(n)]),
             S.DictColumn(tuple(texts[:200]) + ("\U0001f600" + "w" * 5000,), memoryview(bytes(i % 201 for i in range(n))))]
    parts, layout = K.encode_block(forms, n)
    path = tmp_path / "block"
    path.write_bytes(b"".join(parts))
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    make = {"parts": lambda: K.MemorySource(tuple(bytes(bytearray(p)) for p in parts)), "one run": lambda: K.MemorySource(b"".join(parts)),
            "file": lambda: K.FileSource(fd)}[where]
    del forms
    try:
        for limit in (0, 4096, 300_000, 10**8):
            def read(cache):
                for _ in range(4):
                    block = K.SealedBlock.written(make(), 0, layout, cache=cache)
                    for j in (0, 1, 2, 3, 0):
                        assert len(block.column(j)) == n
                    del block
                return cache

            cache, live = left_by(read, prepare=lambda limit=limit: BlockCache(limit))
            assert cache.held <= limit
            # Beyond what it counts: its own tables, which grow in steps.
            within(live, cache.held + 4096, f"what stays at a limit of {limit:,}")
            if where == "parts":
                assert cache.held == 0  # the block keeps its own, and they went with it
            elif limit == 10**8:
                assert cache.held > 100_000
    finally:
        os.close(fd)


def test_many_small_values_are_counted_for_what_they_take():
    # Of two characters: Python has every text of one already, so those would
    # be counted and take nothing, and hide what an entry itself takes.
    parts, layout = K.encode_block([S.DictColumn(("aa", "bb"), memoryview(bytes(8)))] * 200, 8)
    source = K.MemorySource(b"".join(parts))

    def read(cache):
        for _ in range(20):
            block = K.SealedBlock.written(source, 0, layout, cache=cache)
            with block.reading(range(200)):
                pass
        return cache

    cache, live = left_by(read, prepare=lambda: BlockCache(10**8))
    assert len(cache) == 4000
    within(live, cache.held, "what stays of 4,000 small values")
