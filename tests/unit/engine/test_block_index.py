"""The index of blocks in pages: written as its entries come, walked a page at
a time, and refused when a page is not what its place says."""

import hashlib

import pytest

from cendat.engine import blockindex as X
from cendat.engine import blocks as K
from cendat.engine import store as S

from .traced_memory import left_by, measured, within


class Pages:
    """Where an index is written: bytes end to end, and how often read."""

    in_memory = False

    def __init__(self):
        self.data = bytearray(b"\x00" * 16)
        self.reads = 0

    def write(self, page):
        at = len(self.data)
        self.data += page
        return at

    def read(self, offset, length):
        self.reads += 1
        assert offset >= 0 and length <= K.MAX_BLOCK_BYTES, "asked for before it was checked"
        got = bytes(self.data[offset:offset + length])
        if len(got) != length:
            raise K.BlockDamaged("ends")
        return got


def block_entries(n):
    return [X.BlockEntry(i * 4096, 2048 + 8 * (i % 5), 1 + i % 3000, hashlib.sha256(str(i).encode()).digest()) for i in range(n)]


def place_entries(n):
    return [X.PlaceEntry(f"p{i % 7:06d}", f"w{i:06d}", i // 3, 100 * (i % 3), 100) for i in range(n)]


def written(kind, entries):
    pages = Pages()
    writer = X.IndexWriter(kind, pages.write)
    for entry in entries:
        writer.add(entry)
    return pages, writer.finish()


@pytest.fixture
def small_pages(monkeypatch):
    monkeypatch.setattr(X, "PAGE_ROWS", 4)


@pytest.mark.parametrize("vouched", [True, False])
@pytest.mark.parametrize("kind, make", [(X.BLOCKS, block_entries), (X.PLACES, place_entries)], ids=["blocks", "places"])
def test_an_index_comes_back_a_page_at_a_time_from_any_entry(small_pages, kind, make, vouched):
    heights = set()
    for n in (0, 1, 3, 4, 5, 15, 16, 17, 63, 64, 65, 100):
        entries = make(n)
        pages, root = written(kind, entries)
        heights.add(root.height)
        assert root.n_entries == n
        for first in {0, 1, 4, 7, n // 2, max(0, n - 1), n, n + 9}:
            got = list(X.walk(pages, root, kind, vouched=vouched, first=first))
            assert [e for page in got for e in page] == entries[first:]
            assert all(len(page) <= 4 for page in got)
    assert heights == {1, 2, 3, 4}


def test_the_page_of_an_entry_is_found_without_reading_those_before_it(small_pages):
    pages, root = written(X.BLOCKS, block_entries(250))
    pages.reads = 0  # each page is read once
    assert next(X.walk(pages, root, X.BLOCKS, vouched=False, first=201))[0] == block_entries(202)[-1]
    assert pages.reads == root.height == 4


def test_an_index_of_many_blocks_is_written_and_walked_in_the_memory_of_a_page():
    n = 40_000  # two thousand rows of 110 columns each: a result of eighty million
    pages = Pages()
    pages.data = bytearray(12_000_000)  # made before: a file, as far as memory is concerned
    at = 0

    def write(page):
        nonlocal at
        pages.data[at:at + len(page)] = page
        at += len(page)
        return at - len(page)

    def entry(i):
        return X.BlockEntry(i * 4096, 2048, 1 + i % 3000, hashlib.sha256(str(i).encode()).digest())

    def write_all():
        nonlocal at
        at = 0
        writer = X.IndexWriter(X.BLOCKS, write)
        for i in range(n):
            writer.add(entry(i))
        return writer.finish()

    def walk_all(vouched):
        seen = 0
        walker = X.walk(pages, root, X.BLOCKS, vouched=vouched)
        while (page := next(walker, None)) is not None:
            assert page[0] == entry(seen)
            seen += len(page)
            del page
        return seen

    root, taken = measured(write_all)
    within(taken, X.PAGE_MEMORY, "writing an index")
    assert root.height == 2
    for vouched in (True, False):
        seen, taken = measured(lambda vouched=vouched: walk_all(vouched))
        assert seen == n
        within(taken, X.PAGE_MEMORY, f"walking an index, vouched for: {vouched}")
    held, whole = left_by(lambda: [e for page in X.walk(pages, root, X.BLOCKS, vouched=True) for e in page])
    assert len(held) == n
    within(2 * X.PAGE_MEMORY, whole, "twice the memory of a page, beside the whole index")


def test_a_page_of_long_names_is_within_the_memory_of_a_page_or_refused():
    """The memory of a page is a promise only if its text is bounded too."""

    def entries(length):
        return [X.PlaceEntry(f"{i:06d}" + "p" * length, f"{i:06d}" + "w" * length, i, 0, 1) for i in range(X.PAGE_ROWS)]

    pages, root = written(X.PLACES, entries(40))
    assert root.page.length <= X.MAX_PAGE_BYTES
    for vouched in (True, False):
        seen, taken = measured(lambda vouched=vouched: sum(map(len, X.walk(pages, root, X.PLACES, vouched=vouched))))
        assert seen == X.PAGE_ROWS
        within(taken, X.PAGE_MEMORY, "walking a page of long names")
    with pytest.raises(ValueError, match="bytes"):
        X.encode_page(X.PLACES, entries(200))
    # Nor is a page read that somebody else made so.
    long = entries(200)
    parts, layout = K.encode_block(map(S.encode_column, X.PLACES.cells(long)), len(long))
    page = b"".join(parts)
    pages = Pages()
    entry = X.BlockEntry(pages.write(page), len(page), len(long), hashlib.sha256(page).digest())
    with pytest.raises(K.BlockDamaged, match="length"):
        list(X.walk(pages, X.IndexRoot(entry, 1, len(long)), X.PLACES))


def test_numbers_are_read_in_whichever_form_the_encoder_chose():
    forms = set()
    for numbers in (["7"] * 90, [str(i) for i in range(90)], ["12"]):
        parts, layout = K.encode_block([S.encode_column(numbers), S.TextColumn.encode(numbers)], len(numbers))
        page = K.SealedBlock.written(K.MemorySource(parts), 0, layout)
        forms.update(type(page.column(j)) for j in (0, 1))
        assert X._numbers(page, 0) == X._numbers(page, 1) == [int(x) for x in numbers]
    assert forms == {S.DictColumn, S.IntColumn, S.TextColumn}


def test_a_page_that_says_what_no_index_says_is_refused():
    def entries(kind, columns):
        parts, layout = K.encode_block(map(S.encode_column, columns), len(columns[0]))
        return kind.entries(K.SealedBlock.checked(K.MemorySource(b"".join(parts)), 0, layout.length))

    digest = "ab" * 32
    assert entries(X.BLOCKS, [["8"], ["64"], ["3"], [digest]]) == [X.BlockEntry(8, 64, 3, bytes.fromhex(digest))]
    for bad in ([["4"], ["64"], ["3"], [digest]], [["8"], ["24"], ["3"], [digest]], [["8"], [str(2**40)], ["3"], [digest]],
                [["8"], ["64"], [str(2**32)], [digest]], [["8"], ["64"], ["3"], ["AB" * 32]], [["8"], ["64"], ["3"], ["ab"]],
                [["-8"], ["64"], ["3"], [digest]], [["x"], ["64"], ["3"], [digest]], [[None], ["64"], ["3"], [digest]],
                [["8"], ["64"], ["3"], [None]], [["8"], ["64"], ["3"]], [[None, "8"], ["64"] * 2, ["3"] * 2, [digest] * 2]):
        with pytest.raises(K.BlockDamaged):
            entries(X.BLOCKS, bad)
    assert entries(X.PLACES, [["p1"], ["w1"], ["0"], ["5"], ["2"]]) == [X.PlaceEntry("p1", "w1", 0, 5, 2)]
    for bad in ([["p1"], ["w1"], ["0"], ["5"], ["0"]], [["p1"], ["w1"], ["0"], [str(2**32 - 1)], ["1"]], [["p1"], [None], ["0"], ["5"], ["2"]],
                [["p\u00e9"], ["w1"], ["0"], ["5"], ["2"]]):
        with pytest.raises(K.BlockDamaged):
            entries(X.PLACES, bad)
    with pytest.raises(ValueError, match="at most"):
        X.encode_page(X.PLACES, place_entries(X.PAGE_ROWS + 1))


def test_pages_that_do_not_make_the_index_their_root_says_are_refused(small_pages):
    pages, root = written(X.BLOCKS, block_entries(37))
    assert root.height == 3

    def walked(root, source=pages, vouched=False):
        return [e for page in X.walk(source, root, X.BLOCKS, vouched=vouched) for e in page]

    assert walked(root) == block_entries(37)
    for wrong in (root._replace(n_entries=36), root._replace(n_entries=38), root._replace(n_entries=20), root._replace(n_entries=65),
                  root._replace(n_entries=-1), root._replace(height=2), root._replace(height=0), root._replace(height=99),
                  root._replace(page=root.page._replace(digest=bytes(32))), root._replace(page=root.page._replace(n_rows=1)),
                  root._replace(page=root.page._replace(offset=-8)), root._replace(page=root.page._replace(length=K.MAX_BLOCK_BYTES + 8))):
        with pytest.raises(K.BlockDamaged):
            walked(wrong)
    # A byte of any page, changed: never other entries.
    for at in range(16, len(pages.data), 41):
        changed = Pages()
        changed.data = bytearray(pages.data)
        changed.data[at] ^= 1
        with pytest.raises(K.BlockDamaged):
            walked(root, changed)
