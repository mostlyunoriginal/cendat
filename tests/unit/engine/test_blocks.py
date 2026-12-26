"""Blocks: every form a sealed segment has, written and read back; a block
nobody vouches for; what blocks are read from; and the bytes themselves."""

import hashlib
import os
import random
import struct
import sys
import zlib
from array import array

import pytest

from cendat.contracts import OperationCancelled
from cendat.engine import CancelToken
from cendat.engine import blocks as K
from cendat.engine import store as S
from cendat.engine.blockcache import BlockCache

from .fixtures.blocks import make_blocks as M


def rows_of(kind, width, n):
    """``repeat``: few texts a column; ``ints``: whole numbers, all different;
    ``texts``: texts, all different."""
    if kind == "repeat":
        return [tuple(f"v{(i * 7 + j) % (50 + j % 200):05d}" for j in range(width)) for i in range(n)]
    if kind == "ints":
        return [tuple(str(1 + (i * 7919 + j * 104729) % 99999989) for j in range(width)) for i in range(n)]
    return [tuple(f"{(i * 7919 + j * 104729) % 99999989}x" for j in range(width)) for i in range(n)]


def staged(rows, width, *, plain=False, batch=256):
    """A sealed segment of ``rows``, encoded or kept as blocks of rows."""
    segment = S.Segment.open(width)
    for a in range(0, len(rows), batch):
        columns = list(zip(*rows[a:a + batch]))
        segment.add(S.Block.of(len(rows[a:a + batch]), columns, [[b"" if c is None else c.encode() for c in col] for col in columns]))
    segment.seal_plain() if plain else segment.seal()
    return segment


def block_of(columns, n, **options):
    parts, layout = K.encode_block(columns, n)
    return b"".join(parts), K.SealedBlock.written(K.MemorySource(parts), 0, layout, **options)


def all_cells(block):
    return [block.column(j).cells(0, block.n_rows) for j in range(block.width)]


def in_pieces(block, columns, budget, start=0, stop=None):
    """The cells of ``columns``, read in pieces and put together again."""
    out = [[] for _ in columns]
    at = start
    for first, n, cells in block.pieces(columns, start, stop, budget=budget):
        assert first == at and n >= 1 and all(len(c) == n for c in cells)
        for whole, part in zip(out, cells):
            whole.extend(part)
        at += n
    return out


@pytest.fixture
def file(tmp_path):
    """``file(data)``: a source over a file that holds ``data``."""
    fds = []

    def make(data):
        path = tmp_path / f"{len(fds)}.bin"
        path.write_bytes(data)
        fds.append(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)))
        return K.FileSource(fds[-1])

    yield make
    for fd in fds:
        os.close(fd)


# --------------------------------------------------------------------------
# Round trips
# --------------------------------------------------------------------------


@pytest.mark.parametrize("plain", [False, True], ids=["encoded", "plain"])
@pytest.mark.parametrize("width", [20, 110])
@pytest.mark.parametrize("kind", ["repeat", "ints", "texts"])
def test_a_sealed_segment_comes_back_cell_for_cell(kind, width, plain, file):
    n = 2500  # enough that a dictionary of 249 texts is the smallest form
    segment = staged(rows_of(kind, width, n), width, plain=plain)
    form = {"repeat": S.DictColumn, "ints": S.IntColumn, "texts": S.TextColumn}[kind]
    assert all(type(c) is (S.BlockColumn if plain else form) for c in segment.columns)
    want = [c.cells(0, n) for c in segment.columns]
    data, block = block_of(segment.columns, n)
    source = file(b"before" * 4 + data)
    for one in (block, K.SealedBlock.checked(source, 24, len(data)), K.SealedBlock.written(source, 24, block.layout)):
        assert all_cells(one) == want
        assert all(type(one.column(j)) is (S.TextColumn if plain else form) for j in range(width))
        assert [one.is_int(j) for j in range(width)] == [kind == "ints" and not plain] * width
        with one.reading([width - 1, 0, 0, -1]) as columns:
            assert [c.cells(5, 90) for c in columns] == [want[-1][5:90], want[0][5:90], want[0][5:90], want[-1][5:90]]
        some = [3, 0, width - 1]
        assert in_pieces(one, some, 9_000, 100, 650) == [want[j][100:650] for j in some]


CELLS = {
    "one byte codes": ["a", None, "b", "a"] * 9,
    "two byte codes": [f"value {i % 300}" for i in range(1500)],
    "32-bit numbers": [str(i) for i in range(101)],
    "32-bit numbers with nulls": [None if i % 3 else str(-i) for i in range(101)],
    "64-bit numbers": [str(i * 10**12) for i in range(101)],
    "the smallest and largest numbers": [str(v) for v in (-(2**63) + 1, 2**63 - 1, 0, -1)] * 5 + [str(i) for i in range(99)],
    "text": [f"{i}, x" for i in range(101)],
    "text with nulls": [None if i % 4 == 0 else f"{i}, x" for i in range(101)],
    "text beyond ASCII": [f"{i} é 日本 \U0001f600" for i in range(101)],
    "a dictionary beyond ASCII": ["é", "日本", None, "", "\U0001f600"] * 30,
    "all null": [None] * 33,
    "all empty": [""] * 33,
    "one row": ["x"],
    "no rows": [],
    "a long cell": ["x" * 300_000, "y", None, "é" * 90_000],
}


@pytest.mark.parametrize("name", CELLS)
def test_every_encoding_is_written_and_read_back(name, file):
    cells = CELLS[name]
    column = S.encode_column(cells)
    text = S.TextColumn.encode(cells)
    data, block = block_of([column, text], len(cells))
    kinds = {S.DictColumn: K.DICT, S.IntColumn: K.INT, S.TextColumn: K.TEXT}
    assert block.layout.kinds == bytes([kinds[type(column)], K.TEXT])
    assert not len(data) % 8 and len(data) == block.layout.length
    for one in (block, K.SealedBlock.checked(file(data), 0, len(data)), K.SealedBlock.written(file(data), 0, block.layout)):
        for j in (0, 1):
            back = one.column(j)
            # Its own length, not the padding's: an odd count of small items
            # is where the two part.
            assert len(back) == len(cells) and back.cells(0, len(cells)) == cells
            assert back.at(range(len(cells))) == cells
            if len(cells) > 1:
                assert back.cells(1, len(cells)) == cells[1:] and back.one(len(cells) - 1) == cells[-1]
        assert one.column(0).nbytes == column.nbytes and one.column(1).nbytes == text.nbytes
        for budget in (1, 5_000, 10**9):
            assert in_pieces(one, [0, 1], budget) == [cells, cells]


def test_what_is_read_can_be_written_again_to_the_same_bytes():
    n, columns = M.cells()["every_kind"]
    data, block = block_of(map(S.encode_column, columns), n)
    assert block_of([block.column(j) for j in range(block.width)], n)[0] == data


def test_ends_of_64_bits_are_written_as_32():
    cells = ["ab", None, "", "日本", None] * 900
    plain = S.TextColumn.encode(cells)
    wide = S.TextColumn(array("Q", [(e & S.MASK32) | (S.NULL64 if e & S.NULL32 else 0) for e in plain.ends]), plain.blob, S.NULL64)
    assert K.encode_section(wide, len(cells)) == K.encode_section(plain, len(cells))
    batch = S.Block.of(len(cells), [cells, cells], [[b"" if c is None else c.encode() for c in cells]] * 2)
    ends = array("Q", [(e & S.MASK32) | (S.NULL64 if e & S.NULL32 else 0) for e in memoryview(batch.ends).cast("I")])
    batch = S.Block(len(cells), 2, True, ends.tobytes(), batch.blob)
    column = S.BlockColumn([batch], array("q", [0, len(cells)]), 1)
    assert K.encode_section(column, len(cells)) == K.encode_section(plain, len(cells))


def test_random_tables_read_alike_however_they_are_read(file):
    rng = random.Random(7)
    pool = [None, "", "0", "7", "-3", "007", "é", "日本", "\U0001f600", "x" * 70, "12345678901234567890", "a/b"]
    for _ in range(60):
        n, width = rng.randrange(1, 900), rng.randrange(1, 5)
        columns = [[rng.choice(pool[:rng.choice([1, 4, 5, 12])]) if rng.random() < 0.9 else str(rng.random()) for _ in range(n)]
                   for _ in range(width)]
        segment = staged(list(zip(*columns)), width, plain=rng.random() < 0.4, batch=rng.randrange(1, 300))
        data, block = block_of(segment.columns, n)
        for one in (block, K.SealedBlock.checked(file(data), 0, len(data), n_rows=n, width=width)):
            assert all_cells(one) == columns
            some = [rng.randrange(width) for _ in range(rng.randrange(1, 4))]
            a = rng.randrange(n)
            b = rng.randrange(a, n + 1)
            assert in_pieces(one, some, rng.choice([1, 900, 40_000]), a, b) == [columns[j][a:b] for j in some]


def test_a_block_with_no_columns_holds_no_rows():
    data, block = block_of([], 0)
    assert len(data) == K.TAIL.size and block.width == 0 and K.SealedBlock.checked(K.MemorySource(data), 0, len(data)).n_rows == 0
    assert list(block.pieces([], budget=1)) == []
    with pytest.raises(ValueError, match="no column"):
        K.encode_block([], 1)


# --------------------------------------------------------------------------
# The bytes
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", M.cells())
def test_the_blocks_kept_with_the_tests_are_what_is_written_and_read_today(name):
    n, columns = M.cells()[name]
    kept = (M.HERE / f"{name}.bin").read_bytes()
    assert M.make()[name] == kept, "the format changed: blocks written before could no longer be read"
    block = K.SealedBlock.checked(K.MemorySource(kept), 0, len(kept), n_rows=n, width=len(columns))
    assert all_cells(block) == columns


def test_the_bytes_are_where_the_module_says():
    """Read without the module: the layout is a promise, not what the
    encoder and the reader happen to agree on."""
    data = (M.HERE / "one_row.bin").read_bytes()
    magic, rows, columns, at, crc, zero = struct.unpack("<8sIIQII", data[-32:])
    assert (magic, rows, columns, zero) == (b"CDBLOCK\x01", 1, 3, 0) and zlib.crc32(data[at:-32]) == crc
    lengths = struct.unpack("<3I", data[at:at + 12])
    sums = struct.unpack("<3I", data[at + 12:at + 24])
    assert data[at + 24:at + 27] == bytes([3, 3, 2]) and data[at + 27:-32] == bytes(5) and sum(lengths) == at
    a = 0
    for length, crc in zip(lengths, sums):
        assert zlib.crc32(data[a:a + length]) == crc
        a += length
    # Each head: kind, item, flags, rows, values, bytes of text.
    assert data[:24] == struct.pack("<BBHIII", 3, 4, 1, 1, 0, 1) + struct.pack("<I", 1) + b"a" + bytes(3)
    assert data[24:48] == struct.pack("<BBHIII", 3, 4, 1, 1, 0, 0) + struct.pack("<I", 1 << 31) + bytes(4)
    assert data[48:72] == struct.pack("<BBHIII", 2, 4, 0, 1, 0, 0) + struct.pack("<i", 7) + bytes(4)
    codes = S.DictColumn(("a", None, "é"), array("B", [2, 1, 0]))
    assert K.encode_section(codes, 3) == (struct.pack("<BBHIII", 1, 1, 0, 3, 3, 3) + struct.pack("<3I", 1, 1 | 1 << 31, 3)
                                          + "aé".encode() + bytes(1) + b"\x02\x01\x00" + bytes(5))


def test_a_block_can_be_moved_unchanged(file):
    parts, layout = K.encode_block([S.encode_column(["a", "b", None])], 3)
    data = b"".join(parts)
    source = file(b"\xff" * 80 + data + b"\xff" * 9)
    assert K.read_layout(source, 80, len(data)).directory() == layout.directory()
    assert all_cells(K.SealedBlock.checked(source, 80, len(data))) == [["a", "b", None]]


def test_the_layout_can_be_let_go_and_read_again(file):
    data, block = block_of([S.encode_column(CELLS["a long cell"]), S.encode_column(["1", "2", "3", "4"])], 4)
    assert len(block.layout.sums) == 9  # one for each 64 KiB begun, of each section
    again = K.read_layout(file(data), 0, len(data))
    for name in ("n_rows", "starts", "kinds", "sums", "first_sums", "length", "nbytes"):
        assert getattr(again, name) == getattr(block.layout, name)
    assert K.SealedBlock.written(block.source, 0, again, token=block.token).token == block.token
    assert K.new_token() > block.token


# --------------------------------------------------------------------------
# A block nobody vouches for
# --------------------------------------------------------------------------


def small():
    n = 9
    columns = [["a", "é", None] * 3, [None if i == 4 else str(i * 1000) for i in range(n)], [f"{i}ñ;" if i % 4 else None for i in range(n)]]
    first = S.DictColumn(("a", "é", None), array("B", [0, 1, 2] * 3))
    return n, columns, block_of([first, *map(S.encode_column, columns[1:])], n)[0]


def test_a_byte_changed_anywhere_is_refused():
    n, columns, data = small()
    assert all_cells(K.SealedBlock.checked(K.MemorySource(data), 0, len(data))) == columns
    accepted = []
    for at in range(len(data)):
        for change in (0x01, 0x80, 0xFF):
            bad = bytearray(data)
            bad[at] ^= change
            try:
                block = K.SealedBlock.checked(K.MemorySource(bytes(bad)), 0, len(bad))
            except K.BlockDamaged:
                continue
            assert all_cells(block) == columns, f"byte {at} changed by {change:#x} gives other cells"
            accepted.append(at)
    assert accepted == []


def resummed(data):
    """``data`` with every sum corrected: what somebody who knows the format
    would hand over."""
    end = len(data) - K.TAIL.size
    magic, rows, width, at, _crc, zero = K.TAIL.unpack(data[end:])
    out = bytearray(data)
    if at + 5 * width <= end:
        lengths = struct.unpack_from(f"<{width}I", data, at)
        start, k = 0, at + 4 * width
        for length in lengths:
            for a in range(0, min(length, len(data)), K.SUM_BYTES):
                if k + 4 <= end:
                    struct.pack_into("<I", out, k, zlib.crc32(data[start + a:start + min(length, a + K.SUM_BYTES)]))
                k += 4
            start += length
        K.TAIL.pack_into(out, end, magic, rows, width, at, zlib.crc32(out[at:end]), zero)
    return bytes(out)


def test_a_change_with_its_sums_corrected_is_refused_or_reads_as_a_whole_block():
    n, columns, data = small()
    assert resummed(data) == data
    refused, read = set(), 0
    for at in range(len(data)):
        for change in (0x01, 0x02, 0x04, 0x10, 0x40, 0x80, 0xFF):
            bad = bytearray(data)
            bad[at] ^= change
            bad = resummed(bytes(bad))
            try:
                block = K.SealedBlock.checked(K.MemorySource(bad), 0, len(bad))
            except K.BlockDamaged as exc:
                refused.add(str(exc).partition(": ")[2] or str(exc))
                continue
            read += 1
            cells = all_cells(block)
            assert len(cells) == 3 and all(len(c) == n and all(x is None or isinstance(x, str) for x in c) for c in cells)
            assert in_pieces(block, range(3), 1) == cells
    assert read and refused >= {
        "its head names no known form", "it has another number of rows than its block", "its length is not the one its head gives",
        "it has bytes after its data that are not zero", "its text is not valid UTF-8", "its head is wrong about its text being ASCII",
        "its ends go backwards or do not end with the text", "a code points past its dictionary", "its directory gives it another kind",
    }


def test_every_truncation_is_refused(file):
    _n, _columns, data = small()
    for length in range(len(data)):
        cut = K.MemorySource(data[:length])
        for claimed in (length, len(data)):
            with pytest.raises(K.BlockDamaged):
                K.SealedBlock.checked(cut, 0, claimed)
    for length in range(0, len(data), 37):
        with pytest.raises(K.BlockDamaged):
            K.SealedBlock.checked(file(data[:length]), 0, len(data))


def handmade(section, n_rows, *, kinds=None, tail=None):
    """A block of one section given as bytes, every sum right."""
    directory = struct.pack("<II", len(section), zlib.crc32(section)) + (kinds or section[:1]) + bytes(7)
    fields = [K.MAGIC, n_rows, 1, len(section), zlib.crc32(directory), 0]
    for k, value in (tail or {}).items():
        fields[k] = value
    return section + directory + K.TAIL.pack(*fields)


def text_section(ends, text, n_rows=None, flags=1, kind=K.TEXT, item=4, values=0):
    body = array("I", ends).tobytes() + text
    n_rows = len(ends) if n_rows is None else n_rows
    return K.HEAD.pack(kind, item, flags, n_rows, values, len(text)) + body + bytes(-len(body) % 8)


def dict_section(ends, text, codes, flags=1):
    table = array("I", ends).tobytes() + text
    table += bytes(-len(table) % 8)
    return K.HEAD.pack(K.DICT, 1, flags, len(codes), len(ends), len(text)) + table + codes + bytes(-len(codes) % 8)


@pytest.mark.parametrize("why, n, section", [
    ("a null takes bytes", 2, text_section([2, 3 | S.NULL32], b"abc")),
    ("its ends go backwards", 3, text_section([2, 1, 3], b"abc")),
    ("its ends go backwards", 2, text_section([1, 2], b"abc")),
    ("an end falls inside a character", 2, text_section([1, 2], "é".encode(), flags=0)),
    ("not valid UTF-8", 1, text_section([1], b"\xff", flags=0)),
    ("wrong about its text being ASCII", 1, text_section([1], b"a", flags=0)),
    ("it has text and no cell", 0, text_section([], b"abcdefgh")),
    ("counts values or text", 1, text_section([1], b"a", values=1)),
    ("no known form", 1, text_section([1], b"a", item=8)),
    ("no known form", 1, text_section([1], b"a", kind=9)),
    ("no known form", 1, text_section([1], b"a", flags=3)),
    ("lists a value twice", 2, dict_section([1, 2], b"aa", b"\x00\x01")),
    ("lists a value twice", 2, dict_section([S.NULL32, S.NULL32], b"", b"\x00\x01")),
    ("points past its dictionary", 2, dict_section([1, 2], b"ab", b"\x00\x02")),
    ("too many or too few distinct", 2, dict_section([], b"", b"\x00\x00")),
])
def test_what_a_consistent_block_may_not_say(why, n, section):
    data = handmade(section, n)
    with pytest.raises(K.BlockDamaged, match=why):
        K.SealedBlock.checked(K.MemorySource(data), 0, len(data))


def test_a_directory_and_a_tail_that_do_not_fit_are_refused():
    good = text_section([1], b"a")
    data = handmade(good, 1)
    assert all_cells(K.SealedBlock.checked(K.MemorySource(data), 0, len(data))) == [["a"]]
    for bad, why in [
        (handmade(good, 1, tail={3: 8}), "does not match its sum|not as long|do not fill"),
        (handmade(good, 1, tail={3: 2**40}), "not where its tail says"),
        (handmade(good, 1, tail={3: 25}), "not where its tail says"),
        (handmade(good, 1, tail={2: 0}), "no column to hold them"),
        (handmade(good, 1, tail={2: 2**31}), "not where its tail says"),
        (handmade(good, 1, tail={5: 1}), "does not end as a block does"),
        (handmade(good, 1, kinds=b"\x01"), "another kind"),
        (handmade(good, 1, kinds=b"\x03" + bytes(8)), "not as long as"),
    ]:
        with pytest.raises(K.BlockDamaged, match=why):
            K.SealedBlock.checked(K.MemorySource(bad), 0, len(bad))


def test_what_else_is_known_of_a_block_is_compared():
    n, columns, data = small()
    source, digest = K.MemorySource(data), hashlib.sha256(data).digest()
    K.SealedBlock.checked(source, 0, len(data), n_rows=n, width=3, digest=digest)
    for known, why in [({"n_rows": n + 1}, "rows"), ({"width": 4}, "columns"), ({"digest": bytes(32)}, "digest")]:
        with pytest.raises(K.BlockDamaged, match=why):
            K.SealedBlock.checked(source, 0, len(data), **known)
    for offset, length in [(-8, len(data)), (0, 24), (0, K.MAX_BLOCK_BYTES + 8), (0, len(data) - 1)]:
        with pytest.raises(K.BlockDamaged):
            K.SealedBlock.checked(source, offset, length)


def test_checking_can_be_cancelled_between_columns():
    _n, _columns, data = small()
    token = CancelToken()
    token.cancel()
    with S.Pacer(token, None, 1, "load").installed(), pytest.raises(OperationCancelled):
        K.SealedBlock.checked(K.MemorySource(data), 0, len(data))
    with S.Pacer(CancelToken(), None, 1, "load").installed() as pacer:
        K.SealedBlock.checked(K.MemorySource(data), 0, len(data))
    assert 0 < pacer.done < len(data)


# --------------------------------------------------------------------------
# Writing what cannot be a block
# --------------------------------------------------------------------------


def test_what_cannot_be_written_is_refused(monkeypatch):
    column = S.encode_column(["a", "b"])
    encoder = K.BlockEncoder(2)
    with pytest.raises(ValueError, match="as many cells"):
        K.encode_block([column], 3)
    with pytest.raises(TypeError, match="object"):
        list(K.section_pieces(type("object", (), {"__len__": lambda self: 2})(), 2))
    with pytest.raises(ValueError, match="32 bits"):
        K.BlockEncoder(1 << 32)
    encoder.add(column)
    encoder.finish()
    for call in (lambda: encoder.add(column), encoder.finish):
        with pytest.raises(ValueError, match="finished"):
            call()
    monkeypatch.setattr(K, "MAX_BLOCK_BYTES", 100)
    with pytest.raises(ValueError, match="larger than a block"):
        K.encode_section(S.TextColumn.encode(["x" * 90, "y"]), 2)
    with pytest.raises(ValueError, match="together"):
        K.encode_block([column] * 5, 2)
    with pytest.raises(ValueError, match="together"):
        K.encode_block([column] * 3, 2)  # the sections fit; not with their directory
    with pytest.raises(ValueError, match="budget"):
        next(block_of([S.encode_column(["1"])], 1)[1].pieces([0], budget=0))


def test_a_sink_that_fails_leaves_no_layout():
    calls = []

    def sink(piece):
        calls.append(1)
        if len(calls) == 3:
            raise OSError("full")

    encoder = K.BlockEncoder(2)
    with pytest.raises(OSError, match="full"):
        encoder.add(S.encode_column(["a", "b"]), sink)
    assert encoder.layout is None


# --------------------------------------------------------------------------
# What blocks are read from
# --------------------------------------------------------------------------


@pytest.mark.parametrize("at_offset", [True, False], ids=["pread", "seek"])
def test_a_file_gives_exactly_what_is_asked_or_says_it_ends(file, monkeypatch, at_offset):
    if not at_offset:
        monkeypatch.setattr(K, "_pread", None)
    data = bytes(range(256)) * 10
    source = file(data)
    assert not source.in_memory
    assert source.read(0, len(data)) == data and source.read(300, 7) == data[300:307] and source.read(5, 0) == b""
    for offset, length in [(0, len(data) + 1), (len(data), 1), (10**6, 4)]:
        with pytest.raises(K.BlockDamaged, match="ends"):
            source.read(offset, length)
    # A system may give less than was asked for at a time.
    whole = source._some
    monkeypatch.setattr(K.FileSource, "_some", lambda self, offset, length: whole(offset, min(length, 100)))
    assert source.read(3, 1000) == data[3:1003]


def test_memory_gives_a_part_itself_and_any_other_run_of_bytes():
    parts = (b"abcdefgh", b"", b"ijkl", b"mnop")
    source, whole = K.MemorySource(parts), b"".join(parts)
    assert source.in_memory and source.read(8, 4) is parts[2] and source.read(0, 8) is parts[0]
    for a in range(len(whole) + 1):
        for n in range(len(whole) - a + 1):
            assert source.read(a, n) == whole[a:a + n]
    for a, n in [(0, 17), (16, 1), (-1, 2), (3, -1)]:
        with pytest.raises(K.BlockDamaged):
            source.read(a, n)
    assert K.MemorySource(whole).read(0, 16) is whole and K.MemorySource(()).read(0, 0) == b""


def test_bytes_changed_behind_a_reader_are_an_error_never_other_cells(tmp_path):
    n = 40_000  # more than one piece of sums in a section
    columns = [S.encode_column([f"{i:07d}x" for i in range(n)]), S.encode_column([str(i) for i in range(n)])]
    parts, layout = K.encode_block(columns, n)
    data = b"".join(parts)
    path = tmp_path / "block"
    path.write_bytes(data)
    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        block = K.SealedBlock.checked(K.FileSource(fd), 0, len(data))
        at = layout.starts[1] - 100  # the last text of the first column
        os.lseek(fd, at, os.SEEK_SET)
        os.write(fd, b"?")
        with pytest.raises(K.BlockDamaged, match="column 0"):
            block.column(0)
        with pytest.raises(K.BlockDamaged, match="column 0"):
            in_pieces(block, [0], 10**6)
        # What was not changed can still be read: the other column, and the
        # rows of this one that lie elsewhere.
        assert block.column(1).cells(0, 3) == ["0", "1", "2"]
        assert in_pieces(block, [0], 10**5, 0, 5_000)[0][-1] == "0004999x"
        os.ftruncate(fd, 1000)
        with pytest.raises(K.BlockDamaged, match="ends"):
            block.column(1)
    finally:
        os.close(fd)


@pytest.mark.parametrize("how", ["cut short", "the count changed"])
def test_a_count_of_values_that_cannot_be_read_is_the_sources_error(tmp_path, how):
    """The count is read from the file like the rows are, so it is refused like
    them: never another number, and in the words of whoever has the file."""
    class Theirs(Exception):
        pass

    columns = [S.encode_column([f"{i:04d}x" for i in range(300)]), S.encode_column([f"v{i % 7}" for i in range(300)])]
    parts, layout = K.encode_block(columns, 300)
    path = tmp_path / "block"
    path.write_bytes(b"".join(parts))
    fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
    try:
        source = K.FileSource(fd)
        source.refuse = lambda exc: Theirs(str(exc))
        assert layout.kinds[1] == K.DICT and K.SealedBlock.written(source, 0, layout).count_values() == 7
        block = K.SealedBlock.written(source, 0, layout)
        if how == "cut short":
            os.ftruncate(fd, 100)
        else:
            os.lseek(fd, layout.starts[1] + 8, os.SEEK_SET)
            os.write(fd, b"\x06")
        for read in (block.count_values, lambda: S.Segment.of_block(block)):
            with pytest.raises(Theirs):
                read()
    finally:
        os.close(fd)


def test_neighbours_are_read_in_one_call_and_far_columns_apart(file, monkeypatch):
    reads = []
    real = K.FileSource.read
    monkeypatch.setattr(K.FileSource, "read", lambda self, offset, length: (reads.append((offset, length)), real(self, offset, length))[1])
    n = 20_000
    columns = [S.encode_column([f"{i * 31 % 99991}y{j}" for i in range(n)]) for j in range(4)]
    parts, layout = K.encode_block(columns, n)
    block = K.SealedBlock.written(file(b"".join(parts)), 0, layout)
    for wanted, calls in [((0, 1, 2, 3), 1), ((0, 3), 2), ((2, 1), 1)]:
        reads.clear()
        with block.reading(wanted) as got:
            assert [c.one(7) for c in got] == [columns[j].one(7) for j in wanted]
        assert len(reads) == calls
    with pytest.raises(IndexError):
        block.column(4)


def test_a_cache_keeps_of_a_block_only_what_its_source_does_not(file):
    """The parts a block is kept as are read again for nothing, and what is
    made of them stays with the block. A slice of one run of bytes is a copy, as
    what a file gives is."""
    cells = [["aa", "bb"] * 500, [str(i) for i in range(1000)]]
    parts, layout = K.encode_block(map(S.encode_column, cells), 1000)
    values = sum(map(sys.getsizeof, (("aa", "bb"), "aa", "bb")))
    for source, kept in [(K.MemorySource(parts), False), (K.MemorySource(b"".join(parts)), True), (file(b"".join(parts)), True)]:
        cache = BlockCache(10**6)
        block = K.SealedBlock.written(source, 0, layout, cache=cache)
        assert all_cells(block) == all_cells(block) == cells
        assert [source.keeps(layout.starts[j], len(parts[j])) for j in (0, 1)] == [not kept] * 2
        sections = sum(map(sys.getsizeof, parts[:2])) if kept else 0
        assert len(cache) == (2 if kept else 0)
        assert cache.held == (2 * K.SECTION_FIXED + values + sections if kept else 0)
        block.forget()
        assert cache.held == 0
    K.SealedBlock.written(source, 0, layout).forget()  # nothing to forget without a cache
    assert "rows=1000, columns=2" in repr(block)
