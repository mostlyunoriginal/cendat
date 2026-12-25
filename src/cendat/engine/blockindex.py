"""An index of blocks, in pages: where the blocks of a file are, and which rows
of them belong to which leaf. Internal to engines.

A page is itself a block (:mod:`cendat.engine.blocks`), so an index has no form
and no check of its own. There are two kinds of leaf page, by their columns:

* :data:`BLOCKS`: one row a block, in the order a file's blocks are numbered:
  its offset in the file, its length, its rows and its SHA-256 (as hexadecimal
  text);
* :data:`PLACES`: one row a range of rows, in the order of the rows of a set:
  the partition they answer, the work that brought them, the block's number,
  the first row in it and how many.

**Nobody needs to hold an index.** The pages are found by pages: those of a
level are listed by :data:`BLOCKS` pages of the level above, up to one page,
the root. Every page but the last of its level is full, so the page of any
entry is found by its number. :class:`IndexWriter` holds at most one page a
level, and :func:`walk` one page a level, whatever they cover: with
:data:`PAGE_ROWS` entries a page, two levels cover 16 million entries and three
68 billion.

A page that is read says what is wrong with itself. What several say together
(that the ranges of a block cover each of its rows once, that the partitions
are leaves) is for whoever walks them all."""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Iterator, NamedTuple, Optional, Sequence

from .blocks import MAX_BLOCK_BYTES, TAIL, BlockDamaged, MemorySource, SealedBlock, SectionSource, encode_block, read_layout
from .store import DictColumn, IntColumn, encode_column, parses_int

#: The most entries of one page.
PAGE_ROWS = 4096
#: The most bytes of one page. Four thousand entries of either kind take a
#: third of it; it bounds the names in them, and so the memory of a page.
MAX_PAGE_BYTES = 512 * 1024
#: The most memory writing or walking an index takes at once, whatever it
#: covers: the page at work, as entries and as bytes, and one page of each
#: level above.
PAGE_MEMORY = 4 * 1024 * 1024
#: The most levels of an index that is read.
MAX_HEIGHT = 5
_HEX = frozenset("0123456789abcdef")


class BlockEntry(NamedTuple):
    """Where one block of a file is."""

    offset: int
    length: int
    n_rows: int
    digest: bytes


class PlaceEntry(NamedTuple):
    """Rows ``first`` to ``first + n_rows`` of block number ``block``."""

    partition: str
    work: str
    block: int
    first: int
    n_rows: int


class PageKind(NamedTuple):
    """A kind of page: its columns of text from its entries, and its entries
    from a page read."""

    name: str
    cells: Callable[[Sequence], tuple]
    entries: Callable[[SealedBlock], list]


class IndexRoot(NamedTuple):
    """All that is kept of an index: where its top page is, how many levels
    it has and how many entries."""

    page: BlockEntry
    height: int
    n_entries: int


# --------------------------------------------------------------------------
# One page
# --------------------------------------------------------------------------


def encode_page(kind: PageKind, entries: Sequence) -> bytes:
    """One page of ``entries``, at most :data:`PAGE_ROWS` of them."""
    if len(entries) > PAGE_ROWS:
        raise ValueError(f"a page of an index holds at most {PAGE_ROWS:,} entries")
    parts, layout = encode_block(map(encode_column, kind.cells(entries)), len(entries))
    if layout.length > MAX_PAGE_BYTES:
        raise ValueError(f"a page of an index holds at most {MAX_PAGE_BYTES:,} bytes")
    return b"".join(parts)


def _texts(page: SealedBlock, j: int) -> list:
    cells = page.column(j).cells(0, page.n_rows)
    if not all(c is not None and c.isascii() for c in cells):
        raise BlockDamaged(f"column {j} of a page of an index has a null, or text no name has")
    return cells


def _numbers(page: SealedBlock, j: int) -> list:
    """A column of whole numbers, none below zero, in whichever form the
    encoder chose for it."""
    column = page.column(j)
    n = page.n_rows
    cells: list = [None]
    if isinstance(column, IntColumn):
        cells = column.ints(0, n)
    elif all(v is not None and parses_int(v) for v in (column.values if isinstance(column, DictColumn) else column.cells(0, n))):
        cells = [int(c) for c in column.cells(0, n)]
    if None in cells or (cells and min(cells) < 0):
        raise BlockDamaged(f"column {j} of a page of an index is not whole numbers from 0")
    return cells


def _shape(page: SealedBlock, width: int) -> None:
    if page.width != width or page.n_rows > PAGE_ROWS:
        raise BlockDamaged("a page of an index has other columns or more entries than one has")


def _block_entries(page: SealedBlock) -> list:
    _shape(page, 4)
    out = []
    for offset, length, n_rows, text in zip(_numbers(page, 0), _numbers(page, 1), _numbers(page, 2), _texts(page, 3)):
        if offset % 8 or length % 8 or not TAIL.size <= length <= MAX_BLOCK_BYTES or n_rows >= 1 << 32:
            raise BlockDamaged("an index gives a block a place or a size no block has")
        if len(text) != 64 or not _HEX.issuperset(text):
            raise BlockDamaged("an index gives a digest that is not one")
        out.append(BlockEntry(offset, length, n_rows, bytes.fromhex(text)))
    return out


def _place_entries(page: SealedBlock) -> list:
    _shape(page, 5)
    out = []
    for entry in map(PlaceEntry, _texts(page, 0), _texts(page, 1), _numbers(page, 2), _numbers(page, 3), _numbers(page, 4)):
        if not entry.n_rows or entry.first + entry.n_rows >= 1 << 32:
            raise BlockDamaged("an index gives a range of rows no block has")
        out.append(entry)
    return out


def _block_cells(entries: Sequence) -> tuple:
    return ([str(e.offset) for e in entries], [str(e.length) for e in entries], [str(e.n_rows) for e in entries],
            [e.digest.hex() for e in entries])


def _place_cells(entries: Sequence) -> tuple:
    return ([e.partition for e in entries], [e.work for e in entries], [str(e.block) for e in entries],
            [str(e.first) for e in entries], [str(e.n_rows) for e in entries])


BLOCKS = PageKind("blocks", _block_cells, _block_entries)
PLACES = PageKind("places", _place_cells, _place_entries)


# --------------------------------------------------------------------------
# The whole index
# --------------------------------------------------------------------------


class IndexWriter:
    """Writes an index as its entries come: :meth:`add` each, then
    :meth:`finish`. ``write(page)`` stores a page's bytes and returns the
    offset they are at (a multiple of 8). Pages are written as they fill, so
    they may lie among other blocks of the same file."""

    def __init__(self, kind: PageKind, write: Callable[[bytes], int]) -> None:
        self._kind = kind
        self._write = write
        self._levels: list = [[]]  # the entries of each level's page to be
        self._n = 0

    def add(self, entry: Any) -> None:
        self._levels[0].append(entry)
        self._n += 1
        level = 0
        while len(self._levels[level]) == PAGE_ROWS:
            self._put(level)
            level += 1

    def _put(self, level: int) -> None:
        entries = self._levels[level]
        page = encode_page(BLOCKS if level else self._kind, entries)
        n = len(entries)
        entries.clear()
        if level + 1 == len(self._levels):
            self._levels.append([])
        self._levels[level + 1].append(BlockEntry(self._write(page), len(page), n, hashlib.sha256(page).digest()))

    def finish(self) -> IndexRoot:
        """Write what is left; the root. An index of nothing has one empty
        page."""
        if not self._n:
            self._put(0)
        level = 0
        while level + 1 < len(self._levels) or len(self._levels[level]) != 1 or not level:
            if self._levels[level]:
                self._put(level)
            level += 1
        return IndexRoot(self._levels[level][0], level, self._n)


def _page(source: SectionSource, entry: BlockEntry, vouched: bool) -> SealedBlock:
    """The page at ``entry``, read once and compared with its digest."""
    if entry.offset < 0 or not TAIL.size <= entry.length <= MAX_PAGE_BYTES:
        raise BlockDamaged("no page of an index has this length or place")
    data = source.read(entry.offset, entry.length)
    if hashlib.sha256(data).digest() != entry.digest:
        raise BlockDamaged("a page of an index does not match its digest")
    held = MemorySource(data)
    if vouched:
        return SealedBlock.written(held, 0, read_layout(held, 0, entry.length))
    return SealedBlock.checked(held, 0, entry.length, n_rows=entry.n_rows)


def walk(source: SectionSource, root: IndexRoot, kind: PageKind, *, vouched: bool = False, first: int = 0,
         visit: Optional[Callable[[BlockEntry], Any]] = None) -> Iterator[list]:
    """The entries of an index from number ``first`` on, a page at a time, for
    the memory of one page a level. ``vouched``: this process wrote it and
    nobody else can have changed it; else what each page holds is checked
    too, and not only its digest. ``visit`` is told where each page is, before
    what it lists is read."""
    if not 1 <= root.height <= MAX_HEIGHT or not 0 <= root.n_entries <= PAGE_ROWS ** root.height:
        raise BlockDamaged("no index has these levels and entries")

    def level(entry: BlockEntry, height: int, at: int) -> Iterator[list]:
        """The leaf pages under ``entry``, whose first leaf entry is number
        ``at``."""
        page = _page(source, entry, vouched)
        if visit is not None:
            visit(entry)
        if height == 1:
            entries = kind.entries(page)
            del page
            stop = min(at + PAGE_ROWS, root.n_entries)
            if len(entries) != stop - at:
                raise BlockDamaged("a page of an index has another number of entries than its place gives it")
            if at < first:
                del entries[:first - at]
            yield entries
            return
        under = PAGE_ROWS ** (height - 1)
        pages = BLOCKS.entries(page)
        del page
        if len(pages) != -(-(min(at + under * PAGE_ROWS, root.n_entries) - at) // under):
            raise BlockDamaged("a page of an index has another number of entries than its place gives it")
        for k, below in enumerate(pages):
            if at + (k + 1) * under > first:
                yield from level(below, height - 1, at + k * under)

    if first < root.n_entries or not root.n_entries:
        yield from level(root.page, root.height, 0)
