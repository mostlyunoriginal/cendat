"""What writing a block and reading a part of one take in memory, traced: a
segment must be able to leave memory when there is none to spare, and a reader
of many blocks must be able to say how much each may take."""

import functools
import os
import tracemalloc
from array import array

import pytest

from cendat.engine import blocks as K
from cendat.engine import store as S

from .traced_memory import left_by, measured, within

MiB = 1024 * 1024


def plain(cells, batch=249):
    """A column still held as blocks of rows: the form a segment has when no
    workspace was free to encode it."""
    segment = S.Segment.open(1)
    for a in range(0, len(cells), batch):
        part = cells[a:a + batch]
        segment.add(S.Block.of(len(part), [part], [[b"" if c is None else c.encode() for c in part]]))
    segment.seal_plain()
    return segment.columns[0]


@functools.lru_cache(maxsize=None)
def columns():
    """``{name: column}``, each a section of about 2 MiB."""
    n = 65_536
    distinct = [f"{i:06d}" + "v" * 26 for i in range(n // 4)]
    text = [f"{i:06d}" + "x" * 250 for i in range(8_000)]
    return {
        "plain text": plain(text),
        "plain text in one batch": plain(text, batch=8_000),
        "plain text beyond ASCII": plain([f"{i:06d}" + "é日" * 50 for i in range(8_000)]),
        "plain, thousands of batches": plain([f"{i:06d}" for i in range(6_000)], batch=1),
        "plain, one long cell a batch": plain(["y" * MiB, "z" * MiB], batch=1),
        "text": S.TextColumn.encode(text),
        "short text": S.TextColumn.encode([None if i % 9 == 0 else str(i) for i in range(4 * n)]),
        "integers": S.IntColumn(array("q", range(4 * n)), S.INT64_NULL),
        "dictionary": S.DictColumn(tuple(distinct), array("H", [i % len(distinct) for i in range(12 * n)])),
        "dictionary, two long values": S.DictColumn(("y" * MiB, "é" * (MiB // 2)), array("B", [0, 1] * 50)),
        "dictionary, many values": S.DictColumn((None, *(f"{i}é" for i in range(n - 1))), array("H", range(n))),
    }


@pytest.mark.parametrize("name", columns())
def test_writing_a_section_takes_no_more_than_the_module_says(name):
    column = columns()[name]
    n = len(column)
    whole = K.encode_section(column, n)
    out = bytearray(len(whole) + 100)  # made before: a file, as far as memory is concerned
    at = longest = 0

    def sink(piece):
        nonlocal at, longest
        view = memoryview(piece).cast("B")
        out[at:at + view.nbytes] = view
        at += view.nbytes
        longest = max(longest, view.nbytes)

    def write(encoder):
        nonlocal at
        at = 0
        encoder.add(column, sink)

    _none, taken = measured(write, prepare=lambda: K.BlockEncoder(n))
    within(taken, K.WRITE_SCRATCH, f"{name}, writing a section of {len(whole):,}")
    assert longest <= K.PIECE_BYTES
    assert at == len(whole) and out[:at] == whole
    assert K.BlockEncoder(n).add(column) == whole


@pytest.mark.parametrize("width", [300, 28_000])
def test_writing_a_wide_block_takes_no_more_than_the_module_says(width):
    """The widest group of variables there is has some 28,000: there the
    description of the block is most of what there is to write."""
    n = 1_200 if width == 300 else 1
    segment = S.Segment.open(width)
    for a in range(0, n, 60):
        cells = [[f"{i * j % 9973}." for i in range(a, min(n, a + 60))] for j in range(width)]
        segment.add(S.Block.of(len(cells[0]), cells, [[c.encode() for c in column] for column in cells]))
    segment.seal_plain()
    columns = segment.columns  # made before: they are what is written, not what writing takes
    parts, layout = K.encode_block(columns, n)
    whole = b"".join(parts)
    assert len(whole) > (2 * MiB if n > 1 else 900_000)
    out = bytearray(len(whole))
    at = longest = 0

    def sink(piece):
        nonlocal at, longest
        view = memoryview(piece).cast("B")
        out[at:at + view.nbytes] = view
        at += view.nbytes
        longest = max(longest, view.nbytes)

    def write():
        nonlocal at
        at = 0
        return K.write_block(columns, n, sink)

    written, taken = measured(write)
    within(taken, K.write_scratch(width, len(whole)), "writing")
    assert longest <= K.PIECE_BYTES
    assert out == whole and written.directory() == layout.directory()
    # What the layout says it takes is what stays.
    _layout, left = left_by(write)
    within(left, written.nbytes, "what stays, the layout")


def test_checking_a_very_wide_block_takes_its_layout_beside_it():
    width = 28_000
    parts, layout = K.encode_block([S.TextColumn.encode(["a"])] * width, 1)
    source = K.MemorySource(b"".join(parts))
    block, taken = measured(lambda: K.SealedBlock.checked(source, 0, layout.length))
    assert block.width == width
    within(taken, 3 * layout.nbytes + 256 * 1024, f"checking, the layout being {layout.nbytes:,}")


@pytest.mark.parametrize("name, cells", [
    ("wide text", ["z" * 400_000 + "\U0001f600", "a" * 400_000]),
    ("many rows", [None if i % 5 == 0 else f"{i}\u65e5" for i in range(60_000)]),
    ("dictionary", [f"{i % 9_000}\u00e9" + "d" * 30 for i in range(60_000)]),
    ("numbers", [str(i * 10**10) for i in range(60_000)]),
])
def test_checking_a_block_takes_no_more_than_the_module_says(name, cells):
    column = S.encode_column(cells)
    parts, layout = K.encode_block([column], len(cells))
    source = K.MemorySource(b"".join(parts))
    values = column.values if isinstance(column, S.DictColumn) else ()
    text = sum(len(v.encode()) for v in values if v is not None)
    _block, taken = measured(lambda: K.SealedBlock.checked(source, 0, layout.length))
    within(taken, layout.starts[1] + 384 * len(values) + 7 * text + 512 * 1024, f"checking {name}")


# --------------------------------------------------------------------------
# Reading rows in pieces
# --------------------------------------------------------------------------


@pytest.fixture(params=["memory", "file"])
def reopened(request, tmp_path):
    """``reopened(columns, n)``: a block of them, in memory or in a file."""
    fds = []

    def make(columns, n):
        parts, layout = K.encode_block(columns, n)
        if request.param == "memory":
            return K.SealedBlock.written(K.MemorySource(parts), 0, layout)
        path = tmp_path / str(len(fds))
        path.write_bytes(b"".join(parts))
        fds.append(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)))
        return K.SealedBlock.written(K.FileSource(fds[-1]), 0, layout)

    yield make
    for fd in fds:
        os.close(fd)


def read_within(block, columns, budget, want, start=0, stop=None):
    """Read in pieces, each let go before the next: the cells are ``want``'s,
    and the peak is the budget and the scratch the block says. How many pieces
    it took, and the peak."""

    def read():
        pieces = at = most = 0
        reader = block.pieces(columns, start, stop, budget=budget)
        while (piece := next(reader, None)) is not None:
            most = max(most, tracemalloc.get_traced_memory()[1])
            assert piece.first == start + at
            for cells, whole in zip(piece.columns, want):
                assert cells == whole[start + at:start + at + piece.n_rows]
            at += piece.n_rows
            pieces += 1
            del piece, cells
            tracemalloc.reset_peak()  # what comparing took is not the reader's
        return pieces, at, max(most, tracemalloc.get_traced_memory()[1])

    pieces, at, most = measured(read)[0]
    assert at == (len(want[0]) if stop is None else stop) - start and most
    within(most, budget + block.pieces_scratch(columns), f"{pieces} pieces of at most {budget:,}")
    return pieces, most


@pytest.mark.parametrize("budget", [32 * 1024, 200 * 1024, MiB])
@pytest.mark.parametrize("name", columns())
def test_a_column_read_in_pieces_stays_within_the_budget(name, budget, reopened):
    column = columns()[name]
    # The start of the longest: reading all in small pieces only takes longer.
    n = min(len(column), 4_000 if "dictionary" in name else 14_000)
    want = [column.cells(0, n)]
    block = reopened([column], len(column))
    if "long" in name:
        # One row is larger than these budgets: it is given alone.
        pieces = list(block.pieces([0], budget=budget))
        assert [c for p in pieces for c in p.columns[0]] == want[0]
        assert all(p.n_rows == 1 for p in pieces)
        return
    pieces, _most = read_within(block, [0], budget, [column.cells(0, len(column))], stop=n)
    assert pieces > 1 or 100 * n < budget


@pytest.mark.parametrize("width", [13, 50])
def test_many_columns_share_one_budget(width, reopened):
    n = 3_000
    cells = [[str(10_000 + i * j % 90_000) if j % 3 else f"{i * j % 40}e" if j % 2 else f"{i} é {j}" for i in range(n)] for j in range(width)]
    block = reopened(map(S.encode_column, cells), n)
    assert set(block.layout.kinds) == {K.DICT, K.INT, K.TEXT}
    few, small = read_within(block, range(width), 800 * 1024, cells)
    many, smaller = read_within(block, range(width), 100 * 1024, cells)
    assert many > 4 * few and smaller < small
    # The whole of it, for comparison: what a reader could not ask to be less.
    whole, taken = measured(lambda: [block.column(j).cells(0, n) for j in range(width)])
    assert whole == cells
    within(2 * smaller, taken, "twice the pieces, beside the whole")


def test_a_larger_budget_is_used(reopened):
    """The bound is not kept by reading a row at a time."""
    n = 30_000
    block = reopened([S.encode_column([f"{i:08d}x" for i in range(n)])], n)
    most = MiB // (K.CELL_FIXED + 4 + 9 * K.ASCII_BYTE)
    *sizes, last = [p.n_rows for p in block.pieces([0], budget=MiB)]
    assert sum(sizes) + last == n and sizes and all(most * 7 // 8 <= size <= most for size in sizes)


# --------------------------------------------------------------------------
# Text as Python holds it
# --------------------------------------------------------------------------


@pytest.mark.parametrize("form", ["text", "dictionary"])
@pytest.mark.parametrize("where", ["first", "in the middle", "last"])
@pytest.mark.parametrize("mark", ["a", "\u00e9", "\u65e5", "\U0001f600"], ids=["ascii", "latin", "plane 0", "beyond"])
def test_one_wide_character_among_many_does_not_pass_the_budget(mark, where, form, reopened):
    """Python holds a text at the width of its widest character: one in 32,000
    makes the cell four times as large. And while it is decoded the narrower
    text read so far may be there too, which not every version of Python
    shows: 3.11 does."""
    row = {"first": mark + "z" * 31_999, "in the middle": "z" * 16_000 + mark + "z" * 15_999, "last": "z" * 31_999 + mark}[where]
    for at in (0, 63):
        cells = [f"{i:02d}" + "a" * 31_998 for i in range(64)]
        cells[at] = row
        column = S.TextColumn.encode(cells) if form == "text" else S.DictColumn(tuple(cells), memoryview(bytes(range(64))))
        block = reopened([column], 64)
        for budget in (400_000, 10_246_927):
            read_within(block, [0], budget, [cells])


@pytest.mark.parametrize("form", ["text", "dictionary"])
@pytest.mark.parametrize("where", ["first", "last"])
def test_one_wide_character_in_every_cell_does_not_pass_the_budget(where, form, reopened):
    """The most that a byte of UTF-8 can take: every cell is all but one
    character ASCII, and is held at four bytes a character for that one."""
    cells = [f"\U0001f600{i:03d}" + "a" * 32_000 if where == "first" else f"{i:03d}" + "a" * 32_000 + "\U0001f600" for i in range(100)]
    column = S.TextColumn.encode(cells) if form == "text" else S.DictColumn(tuple(cells), memoryview(bytes(range(100))))
    pieces, _most = read_within(reopened([column], 100), [0], 6_000_000, [cells])
    assert 1 < pieces < 10


def test_every_text_wide_stays_within_the_budget(reopened):
    cells = ["\u65e5" * 9_000 + "\U0001f600" * 5_000 + str(i) for i in range(40)]
    read_within(reopened([S.TextColumn.encode(cells)], 40), [0], 2 * MiB, [cells])


def test_a_row_of_a_very_wide_block_stays_within_the_budget(reopened):
    """With thousands of columns, what each takes beside its cells is most
    of it."""
    width = 3_000
    cells = [[str(j)] * 3 if j % 2 else [f"{j}\u00e9", None, ""] for j in range(width)]
    block = reopened([S.encode_column(c) if j % 3 else S.TextColumn.encode(c) for j, c in enumerate(cells)], 3)
    pieces, _most = read_within(block, range(width), 350_000, cells)
    assert pieces >= 2


# --------------------------------------------------------------------------
# How often codes are looked at
# --------------------------------------------------------------------------


def codes_visited(monkeypatch, column, n, budget):
    """How many codes a read in pieces looks at, and the pieces' sizes."""
    parts, layout = K.encode_block([column], n)
    block = K.SealedBlock.written(K.MemorySource(parts), 0, layout)
    seen = [0]
    real = K._Cells._row_numbers

    def counted(self, a, b):
        seen[0] += b - a
        return real(self, a, b)

    with monkeypatch.context() as patch:
        patch.setattr(K._Cells, "_row_numbers", counted)
        pieces = list(block.pieces([0], budget=budget))
    assert [c for p in pieces for c in p.columns[0]] == column.cells(0, n)
    return seen[0], [p.n_rows for p in pieces]


@pytest.mark.parametrize("n", [2_048, 8_192, 30_000])
def test_finding_how_many_rows_fit_is_linear_whatever_the_piece_before_was(monkeypatch, n):
    big = "y" * 60_000  # one of these to a piece
    shapes = {
        "one large value first": [0] + [1] * n,
        "one in the middle": [1] * (n // 2) + [0] + [1] * (n // 2),
        "one now and again": ([0] + [1] * 700) * (n // 701 + 1),
        "two in turn": [k % 2 * 2 for k in range(64)] + [1] * n,
        "none": [1] * n,
    }
    for name, codes in shapes.items():
        column = S.DictColumn((big, "x", big + "z"), memoryview(bytes(codes)))
        visited, sizes = codes_visited(monkeypatch, column, len(codes), 262_144)
        assert visited <= 12 * len(codes) + 20_000, f"{name}: {visited:,} codes looked at for {len(codes):,} rows in pieces of {sizes[:9]}"


def test_a_piece_is_close_to_the_most_that_fits_after_a_small_one(monkeypatch):
    big, budget = "y" * 87_200, 262_144
    _visited, sizes = codes_visited(monkeypatch, S.DictColumn((big, "x"), memoryview(bytes([0] + [1] * 8_192))), 8_193, budget)
    assert sizes == [1, 8_192]
    n = 60_000
    _visited, sizes = codes_visited(monkeypatch, S.DictColumn((big, "x"), memoryview(bytes([0] + [1] * n))), n + 1, budget)
    most = (budget - K.LOOKUP_FIXED - K.ASCII_BYTE) // 17
    assert sizes[0] == 1 and all(most * 7 // 8 <= size <= most for size in sizes[1:-1]) and len(sizes) > 4
