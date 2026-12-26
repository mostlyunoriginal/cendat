"""Blocks: the rows of one sealed segment as bytes complete in themselves.
Internal to engines.

A block holds everything needed to read it (its columns' buffers, the values
of its dictionaries, and the description of both) and names no position
outside itself, so it can be written to a file, copied to another and read
from memory without a byte of it changing.

**What a block is read from** is a :class:`SectionSource`, and nothing more
is asked of it than this::

    in_memory                     whether its bytes are held in memory anyway
    read(offset, length) -> bytes exactly that many bytes, or an exception
    keeps(offset, length) -> bool whether that read gives an object the source
                                  itself holds, and not a copy

:class:`MemorySource` is bytes held in memory, :class:`FileSource` a file read
at an offset. A source knows nothing of blocks, checks no contents and keeps
nothing it read. Where a block is written is a *sink*: any function that takes
the next bytes and has done with them when it returns.

**The bytes**, little-endian, every offset counted from the block's start::

    section, one a column, in column order
        kind          u8    1 dictionary, 2 whole numbers, 3 text
        item          u8    bytes of one code, number or end: 1, 2, 4 or 8
        flags         u16   1: every character of its text is ASCII
        rows          u32
        values        u32   distinct values of a dictionary, else 0
        text          u32   bytes of the dictionary's or the column's text
        dictionary:   an end a value (u32), their text, zeros to a multiple
                      of 8, a code a row (u8 or u16)
        numbers:      a number a row (i32 or i64), the smallest being null
        text:         an end a row (u32), their text
        zeros to a multiple of 8
    directory
        the length of each section (u32), its last zeros included
        the CRC-32 of each 64 KiB of each section, counted from the
        section's own start, the last piece as long as it is (u32)
        the kind of each section (u8)
        zeros to a multiple of 8
    tail, 32 bytes
        b"CDBLOCK\\x01", rows u32, columns u32, the directory's offset u64,
        the directory's CRC-32 u32, zero u32

An end is where a text ends, counted from the start of the texts; its high
bit marks a null, which takes no bytes. A section says how long its parts are;
the zeros after them are never data. The sums cover pieces of a section, so a
part of one can be read, and compared, without the rest.

**Memory.** The sizes below are what each operation takes beyond its input and
its output:

* *Writing one section* (:func:`section_pieces`, :class:`BlockEncoder` with a
  sink): at most :data:`WRITE_SCRATCH` (256 KiB), whatever the section's size
  and kind: nothing is built whole. So a segment can leave memory when there
  is no room to encode it.
* *Writing a whole block* (:func:`write_block`): :func:`write_scratch` of its
  columns and bytes: that, and for its layout (which is what is left at the
  end) 24 bytes a column and 10 for each 64 KiB. For 28,000 columns that is
  0.9 MiB. No call of a sink is given more than :data:`PIECE_BYTES`,
  the directory included.
* *Reading a column whole* (:meth:`SealedBlock.column`,
  :meth:`SealedBlock.reading`): its section, twice while neighbours are read
  in one call; its dictionary's values as text.
* *Reading rows in pieces* (:meth:`SealedBlock.pieces`): the budget the caller
  gives, for the cells as Python text and the bytes they are made from, and
  :meth:`SealedBlock.pieces_scratch` beside it, a sum the caller can set aside
  first. One row larger than the budget is given alone.
* *Checking a block nobody vouches for*: the block and three times its layout
  (:attr:`BlockLayout.nbytes`: thirteen bytes a column); and for the
  column at work, its section again, 384 bytes and seven times its text for
  each value of its dictionary, and 512 KiB.

**Text takes what Python holds it in**: one, two or four bytes a character, by
the widest character of *each* text, and while it is decoded the narrower
text made so far may be there too. So nothing here takes a byte of UTF-8 for a
byte of memory unless the section says that all its text is ASCII. Elsewhere a
byte of UTF-8 is counted as seven: itself, at most four in the text it becomes,
and at most two in the narrower one before it.

**Two ways in.** :meth:`SealedBlock.written` is for a block this process wrote
and nobody else can have changed: its contents are not checked.
:meth:`SealedBlock.checked` is for a block nobody vouches for: every byte is
accounted for before the block exists. Afterwards both read alike, and what
comes back from a file is compared with its sums each time, so bytes changed
behind a reader are an error (:class:`BlockDamaged`), never other cells. That
finds accidents. It is no proof against somebody who also corrects the sums:
whoever needs that compares ``digest``.

**A column** (:meth:`SealedBlock.column`) is one of the store's column classes
over views of immutable bytes, so it stays readable for as long as its caller
holds it, whatever became of the cache or the file. Of a block in a file it is
made for the call that asks, over views of its own: what the cache keeps and
threads share is ``bytes``, ``str`` and tuples of them. A block in memory keeps
the columns it has made and hands the same ones to every reader, views
included, where threads may share a view (``ONE_VIEW`` in
:mod:`cendat.engine.store`); where they run without the interpreter lock it
keeps no view either."""

from __future__ import annotations

import bisect
import codecs
import contextlib
import hashlib
import itertools
import operator
import os
import struct
import sys
import threading
import weakref
import zlib
from array import array
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Optional, Protocol, Sequence

from . import store as _store
from .permit import aside, crossing, step
from .store import (
    DICT_MAX,
    INT32_NULL,
    INT64_NULL,
    MASK32,
    MASK64,
    NULL32,
    NULL64,
    BlockColumn,
    DictColumn,
    IntColumn,
    TextColumn,
    current_pacer,
    text_bytes,
)

MAGIC = b"CDBLOCK\x01"
HEAD = struct.Struct("<BBHIII")
TAIL = struct.Struct("<8sIIQII")
DICT, INT, TEXT = 1, 2, 3
#: The flag of a section whose text is all ASCII.
ASCII = 1
#: How many bytes of a section one CRC-32 covers. Part of the format.
SUM_BYTES = 64 * 1024
#: The longest piece of a section handed to a sink.
PIECE_BYTES = 64 * 1024
#: The most memory that writing one section takes.
WRITE_SCRATCH = 256 * 1024
#: The most bytes a block may have. A segment is sealed at about 2 MiB, so
#: this refuses nothing the store makes; it bounds what is read at once from
#: a file nobody vouches for.
MAX_BLOCK_BYTES = 64 * 1024 * 1024
#: Two wanted sections with at most this many bytes between them are read in
#: one call.
READ_GAP = 64 * 1024
#: What one entry of a cache costs beyond the bytes and values it keeps: its
#: key, its place and the objects around it.
SECTION_FIXED = 512
#: What :meth:`SealedBlock.pieces` counts for a cell read as text, beyond the
#: characters: the text object and its place in a list that may have grown by
#: more than it needed. Text outside ASCII has larger objects.
CELL_FIXED = 72
WIDE_CELL_FIXED = 104
#: ... for a distinct value of a dictionary too large to keep as text: that,
#: and the set, the list and the mapping it is found by.
LOOKUP_FIXED = 256
#: ... and for each byte of text: itself, and a character in the text all are
#: decoded to and in the cell; or, outside ASCII, the most that the module's
#: text says.
ASCII_BYTE = 3
WIDE_BYTE = 7
#: A dictionary whose values take no more than this as text is kept so while
#: its block is read in pieces.
SMALL_TABLE = 64 * 1024
#: How much of a block is copied at once: whole pieces of its sums.
COPY_BYTES = 16 * SUM_BYTES
#: Ends or values worked on at once while a section is written.
_STEP = 2048

_ZEROS = tuple(bytes(k) for k in range(8))
_CODES = {(DICT, 1): "B", (DICT, 2): "H", (INT, 4): "i", (INT, 8): "q", (TEXT, 4): "I"}
_tokens = itertools.count(1)

Sink = Callable[[Any], Any]


class BlockDamaged(ValueError):
    """The bytes are not a block, or not the block that was written. The
    message says why, and never holds a cell."""


def new_token() -> int:
    """A number no other block of this process has or will have."""
    return next(_tokens)


def _padding(n: int) -> int:
    """How many zeros take ``n`` bytes to a multiple of 8."""
    return -n % 8


def _sums_of(length: int) -> int:
    """How many sums a section of ``length`` bytes has."""
    return -(-length // SUM_BYTES)


# --------------------------------------------------------------------------
# What a block is read from
# --------------------------------------------------------------------------


class SectionSource(Protocol):
    """Where the bytes of blocks are. See the module docstring."""

    @property
    def in_memory(self) -> bool:
        """Whether the bytes are held in memory anyway: they are then not
        compared with their sums again."""
        ...

    def read(self, offset: int, length: int) -> bytes:
        """Exactly ``length`` bytes from ``offset``: :class:`BlockDamaged`
        when there are not as many, or they cannot be read.
        From any thread, several at once."""
        ...

    def keeps(self, offset: int, length: int) -> bool:
        """Whether that very read gives an object the source holds itself.
        Then it costs nothing to read it again, and a cache keeps nothing of
        it: an entry would keep the bytes alive after the source let them go."""
        ...


class MemorySource:
    """Bytes held in memory: one run of them, or the parts of one, end to
    end. A read of exactly one part gives that part, not a copy, so a block
    kept as its sections is read without copying. Any other read is a copy:
    a slice of one run of bytes too."""

    __slots__ = ("_parts", "_starts")
    in_memory = True

    def __init__(self, parts: Any) -> None:
        self._parts = (parts,) if isinstance(parts, bytes) else tuple(p for p in parts if p)
        #: Where each part starts, and the last one ends.
        self._starts = array("Q", itertools.accumulate(map(len, self._parts), initial=0))

    def read(self, offset: int, length: int) -> bytes:
        if offset < 0 or length < 0 or offset + length > self._starts[-1]:
            raise BlockDamaged("the bytes end inside a block")
        out = []
        k = bisect.bisect_right(self._starts, offset) - 1
        while length:
            part = self._parts[k]
            a = offset - self._starts[k]
            piece = part if not a and length >= len(part) else part[a:a + length]
            out.append(piece)
            offset += len(piece)
            length -= len(piece)
            k += 1
        return out[0] if len(out) == 1 else b"".join(out)

    def keeps(self, offset: int, length: int) -> bool:
        return self.part(offset, length) is not None

    def part(self, offset: int, length: int) -> Optional[bytes]:
        """The part that is those very bytes, or None: read in one step, for
        a column made for every call that asks (:meth:`SealedBlock.column`)."""
        k = bisect.bisect_right(self._starts, offset) - 1
        if 0 <= k < len(self._parts) and offset == self._starts[k] and length == len(self._parts[k]):
            return self._parts[k]
        return None


#: Reading at an offset without moving the file's position. Windows has none.
_pread: Any = getattr(os, "pread", None)


def _give_back(fd: int, then: Optional[Callable[[], Any]]) -> None:
    """Close a file whose source is let go of; once, by :meth:`FileSource.close`
    or :func:`_collected`."""
    try:
        os.close(fd)
    finally:
        if then is not None:
            then()


def _collected(fd: int, then: Optional[Callable[[], Any]]) -> None:
    """:func:`_give_back`, when nobody closed the source and it is collected: at
    any point of any thread's work, so it takes no lock, and says nothing of an
    error, for there is nobody to tell (Python would print it)."""
    try:
        _give_back(fd, then)
    except OSError:
        pass


class FileSource:
    """An open file, read at an offset. The file stays its owner's to close,
    unless ``owns``: then it is this source's, closed by :meth:`close` or, when
    nobody did, once nothing reads from the source any more (it is collected).
    ``then`` is called after either, once; it may not refer to the source.

    :attr:`refuse`, when set, makes the error a reader is given of a block of
    this file whose bytes are not what they were (:class:`BlockDamaged`): one that
    says which file. (A reader far from here could take the bare one, a
    ``ValueError``, for a value it cannot use.)

    Where the system cannot read at an offset in one call (Windows), the file's
    position is moved under a lock: whoever writes through the same handle
    does it under :attr:`lock` too. A read puts the caller's turn of the
    permit aside."""

    __slots__ = ("_fd", "_end", "lock", "refuse", "__weakref__")
    in_memory = False

    def __init__(self, fd: int, *, owns: bool = False, then: Optional[Callable[[], Any]] = None) -> None:
        self._fd = fd
        self.lock = threading.Lock()
        self.refuse: Optional[Callable[[BlockDamaged], BaseException]] = None
        self._end: Any = None
        if owns:
            self._end = weakref.finalize(self, _collected, fd, then)
            self._end.atexit = False  # the system closes what is open when the process ends

    def read(self, offset: int, length: int) -> bytes:
        parts = []
        with aside():
            crossing("a file")
            while length:
                # A read may give less than was asked for before the end.
                try:
                    data = self._some(offset, length)
                except OSError as exc:
                    raise BlockDamaged(f"the file could not be read ({type(exc).__name__})") from None
                if not data:
                    break
                parts.append(data)
                offset += len(data)
                length -= len(data)
        if length:
            raise BlockDamaged("the file ends inside a block")
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def keeps(self, offset: int, length: int) -> bool:
        return False

    @property
    def is_open(self) -> bool:
        """Whether there is a file to read from still."""
        return self._fd >= 0

    def close(self) -> None:
        """Close the file, whose owner this source then is. A later read is
        refused: the number of a closed file may be another file's soon, so it
        is not kept, also when the system reports an error as it closes it (it
        has given the number up all the same). Safe to repeat."""
        with self.lock:
            fd, self._fd = self._fd, -1
        if fd < 0:
            return
        asked = False
        try:
            with aside():
                asked = True
                if self._end is None:
                    os.close(fd)
                else:
                    held = self._end.detach()  # once, whoever else asks at this moment
                    if held is not None:
                        _give_back(*held[2])
        except BaseException:
            if not asked:
                self._fd = fd  # the system was never asked: it is open still
            raise

    def _some(self, offset: int, length: int) -> bytes:
        if _pread is not None:
            return _pread(self._fd, length, offset)
        with self.lock:
            os.lseek(self._fd, offset, os.SEEK_SET)
            return os.read(self._fd, length)


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------


def _little(buffer: Any) -> Any:
    """``buffer`` (numbers) in the order of the file."""
    if sys.byteorder != "little":  # pragma: no cover - little-endian targets
        buffer = array(memoryview(buffer).format, buffer)
        buffer.byteswap()
    return buffer


def _bytes_of(buffer: Any) -> Iterator[Any]:
    """A buffer as views of its bytes, each at most :data:`PIECE_BYTES`."""
    view = memoryview(buffer)
    size = PIECE_BYTES // view.itemsize
    for a in range(0, len(view), size):
        yield memoryview(_little(view[a:a + size])).cast("B")


def _utf8(value: str) -> Iterator[bytes]:
    """The UTF-8 of one text, a bounded number of characters at a time."""
    for a in range(0, len(value), _STEP * 4):
        yield value[a:a + _STEP * 4].encode("utf-8")


def _all_ascii(buffer: Any) -> bool:
    return all(bytes(part).isascii() for part in _bytes_of(buffer))


def _packed(items: Iterable) -> Iterator[bytes]:
    """Short pieces of bytes, gathered a handful at a time: each is an
    object of its own until it is joined."""
    held: list = []
    size = 0
    for item in items:
        held.append(item)
        size += len(item)
        if size >= PIECE_BYTES // 4 or len(held) == _STEP // 4:
            piece = b"".join(held)
            held.clear()
            size = 0
            yield piece
    if held:
        yield b"".join(held)


def _size(value: Optional[str]) -> int:
    """The bytes of one text as UTF-8."""
    if value is None:
        return 0
    return len(value) if value.isascii() else sum(map(len, _utf8(value)))


def _value_ends(values: Sequence) -> Iterator[Any]:
    at = 0
    for a in range(0, len(values), _STEP):
        ends = array("I")
        for value in values[a:a + _STEP]:
            at += _size(value)
            ends.append(at | (NULL32 if value is None else 0))
        yield _little(ends)


def _moved_ends(ends: Any, null: int, by: int) -> Iterator[Any]:
    """Ends of text that starts ``by`` bytes further on, as 32-bit ends."""
    for a in range(0, len(ends), _STEP):
        part = ends[a:a + _STEP]
        if null == NULL32:  # adding below the high bit leaves a null one
            yield _little(array("I", map(by.__add__, part)))
        else:
            yield _little(array("I", [((e & MASK64) + by) | (NULL32 if e & null else 0) for e in part]))


def _batch_texts(column: BlockColumn) -> Iterator[Any]:
    """The column's text in each batch of rows, in order."""
    for b in column.blocks:
        a, z = b.span(column.j)
        yield memoryview(b.blob)[a:z]


def _head(kind: int, item: int, flags: int, n_rows: int, n_values: int, size: int) -> tuple:
    """The head of a section, and the bytes the section has before the last
    zeros."""
    body = 4 * n_values + size
    body += item * n_rows + (_padding(body) if kind == DICT else 0)
    if HEAD.size + body > MAX_BLOCK_BYTES or size > MAX_BLOCK_BYTES:
        raise ValueError(f"a column of {body:,} bytes is larger than a block may be")
    return HEAD.pack(kind, item, flags, n_rows, n_values, size), body


def section_pieces(column: Any, n_rows: int) -> Iterator[Any]:
    """One column of a segment, in the form it has, as a section: its bytes in
    order, in pieces of at most :data:`PIECE_BYTES`, for at most
    :data:`WRITE_SCRATCH` of memory. A piece may be a view of the column's
    own bytes: it is used before the next is asked for. A column still held
    as blocks of rows is written as the text it reads as."""
    if len(column) != n_rows:
        raise ValueError("every column of a block has as many cells as the block has rows")
    if isinstance(column, DictColumn):
        values = column.values
        size = sum(map(_size, values))
        flags = ASCII if all(v is None or v.isascii() for v in values) else 0
        item = memoryview(column.codes).itemsize
        head, body = _head(DICT, item, flags, n_rows, len(values), size)
        yield head
        yield from _value_ends(values)
        yield from _packed(itertools.chain.from_iterable(_utf8(v) for v in values if v is not None))
        yield _ZEROS[_padding(4 * len(values) + size)]
        yield from _bytes_of(column.codes)
    elif isinstance(column, IntColumn):
        head, body = _head(INT, memoryview(column.data).itemsize, 0, n_rows, 0, 0)
        yield head
        yield from _bytes_of(column.data)
    elif isinstance(column, BlockColumn):
        size = text_bytes(column.blocks, column.j)
        # Walked three times and never listed: there may be a thousand batches.
        ascii_ = all(map(_all_ascii, _batch_texts(column)))
        head, body = _head(TEXT, 4, ASCII if ascii_ else 0, n_rows, 0, size)
        yield head
        at = 0
        for b in column.blocks:
            a, z = b.span(column.j)
            ends = memoryview(b.ends).cast("Q" if b.wide else "I")[column.j * b.n_rows:(column.j + 1) * b.n_rows]
            yield from _moved_ends(ends, NULL64 if b.wide else NULL32, at - a)
            at += z - a
        for text in _batch_texts(column):
            yield from _bytes_of(text)
    elif isinstance(column, TextColumn):
        ascii_ = _all_ascii(column.blob)
        head, body = _head(TEXT, 4, ASCII if ascii_ else 0, n_rows, 0, len(column.blob))
        yield head
        if column.null_bit == NULL32:
            yield from _bytes_of(column.ends)
        else:
            yield from _moved_ends(column.ends, column.null_bit, 0)
        yield from _bytes_of(column.blob)
    else:
        raise TypeError(f"cannot write a column of type {type(column).__name__}")
    yield _ZEROS[_padding(body)]


def encode_section(column: Any, n_rows: int) -> bytes:
    """The same section as one ``bytes``, for a block that stays in memory."""
    return b"".join(section_pieces(column, n_rows))


class BlockLayout:
    """What is needed of a block to read any part of it, about thirteen bytes
    a column: its rows, where each section starts (and the last one ends),
    its kinds and its sums. Never changes. It is also in the block itself
    (:func:`read_layout`), so it need not be kept."""

    __slots__ = ("n_rows", "starts", "kinds", "sums", "first_sums")

    def __init__(self, n_rows: int, starts: array, kinds: bytes, sums: array) -> None:
        self.n_rows = n_rows
        self.starts = starts
        self.kinds = kinds
        self.sums = sums
        #: The number of each section's first sum.
        self.first_sums = array("I", [0]) * len(starts)
        for j in range(len(kinds)):
            self.first_sums[j + 1] = self.first_sums[j] + _sums_of(starts[j + 1] - starts[j])

    @property
    def width(self) -> int:
        return len(self.kinds)

    def directory_pieces(self) -> Iterator[bytes]:
        """The block's directory, in pieces of at most :data:`PIECE_BYTES`."""
        starts, width = self.starts, self.width
        for a in range(0, width, _STEP):
            ends = starts[a + 1:a + _STEP + 1]
            yield memoryview(_little(array("I", map(operator.sub, ends, starts[a:a + _STEP])))).tobytes()
        for part in (self.sums, self.kinds):
            for piece in _bytes_of(part):
                yield bytes(piece)
        yield _ZEROS[_padding(5 * width + 4 * len(self.sums))]

    def directory(self) -> bytes:
        return b"".join(self.directory_pieces())

    def ending(self) -> Iterator[bytes]:
        """What follows the sections: the directory in pieces, and the tail."""
        crc = 0
        for piece in self.directory_pieces():
            crc = zlib.crc32(piece, crc)
            yield piece
        yield TAIL.pack(MAGIC, self.n_rows, self.width, self.starts[-1], crc, 0)

    @property
    def length(self) -> int:
        """The bytes of the whole block, its directory and tail included."""
        size = 5 * self.width + 4 * len(self.sums)
        return self.starts[-1] + size + _padding(size) + TAIL.size

    @property
    def data_bytes(self) -> int:
        """The bytes of the columns themselves: the block without its heads,
        directory and tail."""
        return self.starts[-1] - HEAD.size * self.width

    @property
    def nbytes(self) -> int:
        """The memory the layout takes, by its data alone."""
        return 9 * self.width + 4 * len(self.sums) + 768


class BlockEncoder:
    """Writes a block a column at a time: :meth:`add` for each column in
    order, then :meth:`finish`; :attr:`layout` then describes the block. With
    a ``sink`` the bytes go to it in pieces and nothing is built whole; without
    one they are returned. After an exception the block is not finished, and
    what was written of it means nothing."""

    def __init__(self, n_rows: int) -> None:
        if not 0 <= n_rows < 1 << 32:
            raise ValueError("a block's rows are counted in 32 bits")
        self._n_rows = n_rows
        self._starts = array("I", [0])
        self._kinds = bytearray()
        self._sums = array("I")
        self.layout: Optional[BlockLayout] = None

    def add(self, column: Any, sink: Optional[Sink] = None) -> Optional[bytes]:
        if self.layout is not None:
            raise ValueError("the block is finished")
        if sink is None:
            return self.add_section(encode_section(column, self._n_rows))
        self._add(section_pieces(column, self._n_rows), sink)
        return None

    def add_section(self, section: bytes) -> bytes:
        """The next column, a section already (:func:`encode_section`, or what
        another implementation made of the same bytes): it is given back."""
        if self.layout is not None:
            raise ValueError("the block is finished")
        self._add((section,), _nowhere)
        return section

    def _add(self, pieces: Iterable, write: Sink) -> None:
        sums = array("I")
        crc = length = 0
        kind = None
        for piece in pieces:
            view = memoryview(piece).cast("B")
            if not view.nbytes:
                continue
            if kind is None:
                kind = view[0]
            at = 0
            while at < view.nbytes:
                take = view[at:at + SUM_BYTES - length % SUM_BYTES]
                crc = zlib.crc32(take, crc)
                length += take.nbytes
                at += take.nbytes
                if not length % SUM_BYTES:
                    sums.append(crc)
                    crc = 0
            write(piece)
        if length % SUM_BYTES:
            sums.append(crc)
        if self._starts[-1] + length > MAX_BLOCK_BYTES:
            raise ValueError("the columns together are larger than a block may be")
        self._starts.append(self._starts[-1] + length)
        self._kinds.append(kind or 0)
        self._sums.extend(sums)
        step()

    def finish(self, sink: Optional[Sink] = None) -> Optional[bytes]:
        """The directory and the tail."""
        if self.layout is not None:
            raise ValueError("the block is finished")
        if self._n_rows and not self._kinds:
            raise ValueError("a block with no column holds no rows")
        # What grew an item at a time has room to grow on: the layout keeps
        # copies without it, made one after another.
        self._starts = self._starts[:]
        self._sums = self._sums[:]
        kinds = bytes(self._kinds)
        self._kinds = bytearray()
        layout = BlockLayout(self._n_rows, self._starts, kinds, self._sums)
        if layout.length > MAX_BLOCK_BYTES:
            raise ValueError("the columns together are larger than a block may be")
        kept: list = []
        write = kept.append if sink is None else sink
        for piece in layout.ending():
            write(piece)
        self.layout = layout
        return b"".join(kept) if sink is None else None


def _nowhere(piece: Any) -> None:
    """The sink of what is kept as it is."""


def write_scratch(width: int, nbytes: int) -> int:
    """The most memory :func:`write_block` takes for a block of ``width``
    columns and ``nbytes`` bytes, the layout it returns included."""
    return WRITE_SCRATCH + 24 * width + 10 * _sums_of(nbytes)


def write_block(columns: Iterable, n_rows: int, sink: Sink) -> BlockLayout:
    """A whole block, handed to ``sink`` in pieces. ``columns`` is walked
    once, and none is kept."""
    encoder = BlockEncoder(n_rows)
    for column in columns:
        encoder.add(column, sink)
    encoder.finish(sink)
    assert encoder.layout is not None
    return encoder.layout


def encode_block(columns: Iterable, n_rows: int) -> tuple:
    """``(parts, layout)`` of a whole block kept in memory: its sections and
    its directory and tail, end to end, as :class:`MemorySource` takes them."""
    encoder = BlockEncoder(n_rows)
    parts = [encoder.add(column) for column in columns]
    parts.append(encoder.finish())
    return tuple(parts), encoder.layout


# --------------------------------------------------------------------------
# One section
# --------------------------------------------------------------------------


_SIZES = {code: struct.calcsize("=" + code) for code in "BHIiq"}


def _view(data: bytes, start: int, count: int, code: Any) -> Any:
    """``count`` numbers of ``data`` from byte ``start``: a new view."""
    part = memoryview(data)[start:start + count * _SIZES[code]].cast(code)
    return part if sys.byteorder == "little" else _little(part)


def _texts(ends: Iterable, base: int, raw: Any, flags: int) -> list:
    """The texts that end at ``ends``, the first one starting at ``base``;
    ``raw`` is their UTF-8, from there on, and ``flags`` their section's. Only
    ASCII is decoded as one text and cut: one wide character would make all of
    it four times as large."""
    out: list = []
    append = out.append
    prev = 0
    if flags & ASCII:  # one byte a character: ends count characters
        text = str(raw, "ascii")
        for e in ends:
            if e & NULL32:
                append(None)
            else:
                e -= base
                append(text[prev:e])
                prev = e
        return out
    for e in ends:
        if e & NULL32:
            append(None)
        else:
            e -= base
            append(str(raw[prev:e], "utf-8"))
            prev = e
    return out


class Section:
    """One section as it is kept between calls: its immutable bytes, and the
    distinct values of a dictionary as text (decoded here, unless ``values``
    brings them). Threads share it; :meth:`column` makes each of them views of
    its own."""

    __slots__ = ("data", "values")

    def __init__(self, data: bytes, values: Optional[tuple] = None) -> None:
        self.data = data
        self.values = values
        kind, _item, flags, _n_rows, n_values, size = HEAD.unpack_from(data)
        if kind == DICT and values is None:
            at = HEAD.size + 4 * n_values
            self.values = tuple(_texts(_view(data, HEAD.size, n_values, "I"), 0, memoryview(data)[at:at + size], flags))

    @property
    def values_bytes(self) -> int:
        """The memory the values take beside the bytes, as the interpreter
        counts it."""
        return 0 if self.values is None else sys.getsizeof(self.values) + sum(map(sys.getsizeof, self.values))

    def column(self) -> Any:
        """The column, made for the caller."""
        return _column(self.data, self.values)


def _column(data: bytes, values: Optional[tuple]) -> Any:
    """The column of a section; ``values``: a dictionary's, decoded."""
    kind, item, _flags, n_rows, n_values, size = HEAD.unpack_from(data)
    at = HEAD.size
    if kind == DICT:
        at += 4 * n_values + size
        return DictColumn(values or (), _view(data, at + _padding(at), n_rows, _CODES[kind, item]))
    numbers = _view(data, at, n_rows, _CODES[kind, item])
    if kind == INT:
        return IntColumn(numbers, INT32_NULL if item == 4 else INT64_NULL)
    at += 4 * n_rows
    return TextColumn(numbers, memoryview(data)[at:at + size], NULL32)


# --------------------------------------------------------------------------
# Checking bytes nobody vouches for
# --------------------------------------------------------------------------


def _text_problem(ends: Any, blob: Any, flags: int) -> Optional[str]:
    """Why ends and text do not belong together, or None: the text is UTF-8,
    and all ASCII exactly when it says so; each end is at or after the one
    before, at a character's boundary; a null takes no bytes; the last end is
    the text's. Made of steps over runs of ends: a loop over each costs twice
    as much. Nothing as long as the column is held."""
    size = blob.nbytes
    ascii_ = _all_ascii(blob)
    if not ascii_:
        decoder = codecs.getincrementaldecoder("utf-8")()
        try:
            for a in range(0, size, PIECE_BYTES // 4):
                decoder.decode(blob[a:a + PIECE_BYTES // 4])
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return "its text is not valid UTF-8"
    if ascii_ != bool(flags & ASCII):
        return "its head is wrong about its text being ASCII"
    if not len(ends):
        return "it has text and no cell to hold it" if size else None
    before = 0
    for a in range(0, len(ends), 4 * _STEP):
        part = ends[a:a + 4 * _STEP]
        plain: Any = part
        if max(part) & NULL32:
            plain = [e & MASK32 for e in part]
            if any(e & NULL32 and end != last for e, end, last in zip(part, plain, itertools.chain((before,), plain))):
                return "a null takes bytes"
        if plain[0] < before or plain[-1] > size or not all(map(operator.le, plain, itertools.islice(plain, 1, None))):
            return "its ends go backwards or do not end with the text"
        if not ascii_ and any(0x80 <= blob[e] < 0xC0 for e in plain if e < size):
            return "an end falls inside a character"
        before = plain[-1]
        step()
    return None if before == size else "its ends go backwards or do not end with the text"


def _section_problem(data: bytes, n_rows: int) -> Optional[str]:
    """Why ``data`` is not a section of ``n_rows`` rows, or None."""
    kind, item, flags, rows, n_values, size = HEAD.unpack_from(data)
    if (kind, item) not in _CODES or flags & ~ASCII or (kind == INT and flags):
        return "its head names no known form"
    if rows != n_rows:
        return "it has another number of rows than its block"
    if kind == DICT:
        if n_values > DICT_MAX or bool(n_values) != bool(n_rows):
            return "it has too many or too few distinct values"
        table = HEAD.size + 4 * n_values + size
        exact = table + _padding(table) + item * n_rows
    else:
        if n_values or (kind == INT and size):
            return "its head counts values or text it does not have"
        table = exact = HEAD.size + item * n_rows + size
    if exact + _padding(exact) != len(data):
        return "its length is not the one its head gives"
    if any(data[exact:]) or (kind == DICT and any(data[table:table + _padding(table)])):
        return "it has bytes after its data that are not zero"
    if kind == INT:
        return None
    count = n_values if kind == DICT else n_rows
    start = HEAD.size + 4 * count
    problem = _text_problem(_view(data, HEAD.size, count, "I"), memoryview(data)[start:start + size], flags)
    if problem is not None or kind == TEXT:
        return problem
    section = Section(data)
    if len(set(section.values or ())) != n_values:
        return "its dictionary lists a value twice"
    if n_rows and max(section.column().codes) >= n_values:
        return "a code points past its dictionary"
    return None


def read_layout(source: SectionSource, offset: int, length: int) -> BlockLayout:
    """The layout of the block in ``length`` bytes from ``offset``, from the
    block's own directory: compared with its sum, and consistent with the
    block's length. The sections are not looked at."""
    if not TAIL.size <= length <= MAX_BLOCK_BYTES or length % 8 or offset < 0:
        raise BlockDamaged("no block has this length or place")
    magic, n_rows, width, end, crc, zero = TAIL.unpack(source.read(offset + length - TAIL.size, TAIL.size))
    if magic != MAGIC or zero:
        raise BlockDamaged("it does not end as a block does")
    size = length - TAIL.size - end
    if end % 8 or size < 5 * width:
        raise BlockDamaged("its directory is not where its tail says")
    if n_rows and not width:
        raise BlockDamaged("it has rows and no column to hold them")
    directory = source.read(offset + end, size)
    if zlib.crc32(directory) != crc:
        raise BlockDamaged("its directory does not match its sum")
    lengths = _view(directory, 0, width, "I")
    if any(n < HEAD.size or n % 8 for n in lengths) or sum(lengths) != end:
        raise BlockDamaged("its sections do not fill it")
    n_sums = sum(map(_sums_of, lengths))
    used = 5 * width + 4 * n_sums
    if used + _padding(used) != size or any(directory[used:]):
        raise BlockDamaged("its directory is not as long as its sections make it")
    return BlockLayout(n_rows, array("I", itertools.accumulate(lengths, initial=0)), directory[used - width:used],
                       array("I", _view(directory, 4 * width, n_sums, "I")))


# --------------------------------------------------------------------------
# Reading rows in pieces
# --------------------------------------------------------------------------


class Rows(NamedTuple):
    """Rows ``first`` to ``first + n_rows`` of some columns of a block, each a
    list of cells."""

    first: int
    n_rows: int
    columns: tuple


class _Window:
    """The part of one section that was read last, in whole pieces of its
    sums. One reader's own."""

    __slots__ = ("_block", "_j", "_at", "_data")

    def __init__(self, block: "SealedBlock", j: int) -> None:
        self._block = block
        self._j = j
        self._at = 0
        self._data = b""

    def get(self, a: int, b: int) -> Any:
        """Bytes ``a`` to ``b`` of the section."""
        if not (self._at <= a and b <= self._at + len(self._data)):
            self.drop()
            self._at, self._data = self._block._part(self._j, a, b)
        return memoryview(self._data)[a - self._at:b - self._at]

    def drop(self) -> None:
        self._at = 0
        self._data = b""


class _Cells:
    """One column of a block while it is read in pieces: what rows ``a`` to
    ``b`` would cost, and their cells."""

    def __init__(self, block: "SealedBlock", j: int) -> None:
        self._numbers = _Window(block, j)
        self._text = _Window(block, j)
        self._kind, self._item, flags, self._n_rows, self._n_values, self._size = HEAD.unpack(self._numbers.get(0, HEAD.size))
        self._code = _CODES[self._kind, self._item]
        self._flags = flags
        self._cell = CELL_FIXED if flags & ASCII else WIDE_CELL_FIXED
        self._byte = ASCII_BYTE if flags & ASCII else WIDE_BYTE
        self._start = HEAD.size  # of the numbers, one a row
        self._values: Optional[list] = None
        if self._kind == DICT:
            self._table = _Window(block, j)
            text = HEAD.size + 4 * self._n_values
            table = text + self._size
            self._start = table + _padding(table)
            if self._n_values * self._cell + self._size * self._byte <= SMALL_TABLE:
                self._values = _texts(_little(self._table.get(HEAD.size, text).cast("I")), 0, self._text.get(text, table), flags)
                self._table.drop()
                self._text.drop()

    def _row_numbers(self, a: int, b: int) -> Any:
        return _little(self._numbers.get(self._start + self._item * a, self._start + self._item * b).cast(self._code))

    def _end(self, window: _Window, i: int) -> int:
        """Where the text of value or row ``i`` ends."""
        if i < 0:
            return 0
        at = HEAD.size + 4 * i
        return _little(window.get(at, at + 4).cast("I"))[0] & MASK32

    def cost(self, a: int, b: int, limit: int) -> int:
        """The memory rows ``a`` to ``b`` take as cells, and the bytes they
        are made from; or, once it is more than ``limit``, anything above
        that. More rows never cost less."""
        n = b - a
        if self._kind == INT:
            return n * (self._item + CELL_FIXED + 20)
        if self._kind == TEXT:
            return n * (4 + self._cell) + self._byte * (self._end(self._numbers, b - 1) - self._end(self._numbers, a - 1))
        if self._values is not None:
            return n * (self._item + 16)
        cost = n * (self._item + 16)
        seen: set = set()
        for at in range(a, b, 256):
            # The values are looked up as they first come, so that no more of
            # them are gathered than the limit pays for.
            if cost > limit:
                break
            fresh = sorted(set(self._row_numbers(at, min(b, at + 256))).difference(seen))
            seen.update(fresh)
            cost += len(fresh) * LOOKUP_FIXED
            for c in fresh:
                cost += self._byte * (self._end(self._table, c) - self._end(self._table, c - 1))
        return cost

    def read(self, a: int, b: int) -> list:
        if self._kind == INT:
            numbers = self._row_numbers(a, b)
            return IntColumn(numbers, INT32_NULL if self._item == 4 else INT64_NULL).cells(0, b - a)
        if self._kind == TEXT:
            start = HEAD.size + 4 * self._n_rows
            base = self._end(self._numbers, a - 1)
            stop = self._end(self._numbers, b - 1)
            out = _texts(self._row_numbers(a, b), base, self._text.get(start + base, start + stop), self._flags)
            self._text.drop()
            return out
        codes = self._row_numbers(a, b)
        values: Any = self._values
        if values is None:
            start = HEAD.size + 4 * self._n_values
            values = {}
            for c in sorted(set(codes)):
                base = self._end(self._table, c - 1)
                end = _little(self._table.get(HEAD.size + 4 * c, HEAD.size + 4 * c + 4).cast("I"))[0]
                values[c] = None if end & NULL32 else str(self._text.get(start + base, start + end), "utf-8")
            self._text.drop()
            self._table.drop()
        return [values[c] for c in codes]


# --------------------------------------------------------------------------
# Reading
# --------------------------------------------------------------------------


class SealedBlock:
    """A block that can be read, from ``offset`` of ``source``; made by
    :meth:`written` or :meth:`checked`, never directly. ``cache`` (a
    :class:`~cendat.engine.blockcache.BlockCache`, shared by many blocks)
    keeps between calls what the source does not hold itself: a section that
    is a copy, with its dictionary's values. So whatever a cache keeps alive is
    counted in it. Without one every call reads.

    Of a block in memory as its sections nothing goes to the cache: its columns
    are kept by the block as they are first made, a dictionary's values with
    them, for every page and every check asks for them again. (Whoever counts
    what the block takes counts the values from the start:
    :meth:`count_values`.) Where threads run without the interpreter lock they
    may not share a view (``ONE_VIEW`` in :mod:`cendat.engine.store`): there the
    values alone are kept, and each call makes its column.

    :attr:`token` is a number no other block of the process has: what a
    cache of anything about this block is keyed by. (``id()`` of a column
    would not do: columns are made for a call, and an ``id`` is used again.)"""

    __slots__ = ("source", "offset", "layout", "token", "_cache", "_made", "_n_values", "__weakref__")

    def __init__(self, source: SectionSource, offset: int, layout: BlockLayout, cache: Any, token: Optional[int]) -> None:
        self.source = source
        self.offset = offset
        self.layout = layout
        self.token = new_token() if token is None else token
        self._cache = cache
        #: By number, the columns made of a block in memory (or the values of
        #: its dictionaries alone).
        self._made: Any = None
        self._n_values: Optional[int] = None

    @classmethod
    def written(cls, source: SectionSource, offset: int, layout: BlockLayout, *, cache: Any = None,
                token: Optional[int] = None) -> "SealedBlock":
        """The block this process wrote at ``offset``, described by its
        encoder's ``layout`` or by :func:`read_layout`. Its contents are not
        checked: never for bytes that somebody else could have made.
        ``token``: the one this same block had before, when its layout was
        let go and read again."""
        return cls(source, offset, layout, cache, token)

    @classmethod
    def checked(cls, source: SectionSource, offset: int, length: int, *, n_rows: Optional[int] = None,
                width: Optional[int] = None, digest: Optional[bytes] = None, cache: Any = None) -> "SealedBlock":
        """The block nobody vouches for in ``length`` bytes from ``offset``,
        read whole and checked whole, or :class:`BlockDamaged`. ``n_rows``,
        ``width`` and ``digest`` (SHA-256): what else is known of it."""
        if not TAIL.size <= length <= MAX_BLOCK_BYTES or offset < 0:
            raise BlockDamaged("no block has this length or place")
        data = source.read(offset, length)
        if digest is not None and hashlib.sha256(data).digest() != digest:
            raise BlockDamaged("it does not match its digest")
        layout = read_layout(MemorySource(data), 0, length)
        if n_rows is not None and layout.n_rows != n_rows:
            raise BlockDamaged("it has another number of rows than was said of it")
        if width is not None and layout.width != width:
            raise BlockDamaged("it has another number of columns than was said of it")
        block = cls(source, offset, layout, cache, None)
        block._n_values = 0
        pacer = current_pacer()
        for j, (a, b) in enumerate(zip(layout.starts, layout.starts[1:])):
            section = data[a:b]
            block._compare(j, 0, section)
            problem = _section_problem(section, layout.n_rows)
            if problem is None and section[0] != layout.kinds[j]:
                problem = "its directory gives it another kind"
            if problem is not None:
                raise BlockDamaged(f"column {j}: {problem}")
            block._n_values += HEAD.unpack_from(section)[4]
            if pacer is not None:
                pacer.step(b - a)
            else:
                step()
        return block

    @property
    def n_rows(self) -> int:
        return self.layout.n_rows

    @property
    def width(self) -> int:
        return self.layout.width

    def is_int(self, j: int) -> bool:
        """Whether column ``j`` is held as whole numbers, without reading."""
        return self.layout.kinds[j] == INT

    # -- whole columns -------------------------------------------------------

    def column(self, j: int) -> Any:
        """Column ``j``, one of the store's column classes. It stays readable
        for as long as the caller holds it."""
        column = self._direct(j)
        if column is not None:
            return column
        with self.reading((j,)) as (column,):
            return column

    def direct(self, columns: Sequence) -> Optional[list]:
        """``columns`` as :meth:`reading` gives them, when nothing has to be read
        or decoded for any of them; else None."""
        if not self.source.in_memory:
            return None
        out = []
        for j in columns:
            column = self._direct(j)
            if column is None:
                return None
            out.append(column)
        return out

    def _direct(self, j: int) -> Any:
        """Column ``j`` of a block in memory, or None where its source is not
        memory or would copy."""
        source = self.source
        if type(source) is not MemorySource:
            return None
        made = None if self._made is None else self._made[j]
        if made is not None and type(made) is not tuple:
            return made
        starts = self.layout.starts
        j = range(len(starts) - 1)[j]
        data = source.part(self.offset + starts[j], starts[j + 1] - starts[j])
        if data is None:
            return None
        column = _column(data, Section(data).values if made is None and data[0] == DICT else made)
        keep = column if _store.ONE_VIEW else column.values if data[0] == DICT else None
        if keep is not None:
            if self._made is None:
                self._made = [None] * (len(starts) - 1)
            self._made[j] = keep
        return column

    def count_values(self) -> int:
        """How many values its dictionaries have, all together."""
        if self._n_values is None:
            starts, source = self.layout.starts, self.source
            dictionaries = [j for j, kind in enumerate(self.layout.kinds) if kind == DICT]
            if source.in_memory:
                heads: Iterable = (source.read(self.offset + starts[j], HEAD.size) for j in dictionaries)
            else:  # compared with their sums, like all that is read of a file
                heads = (self._part(j, 0, HEAD.size)[1] for j in dictionaries)
            try:
                self._n_values = sum(HEAD.unpack_from(head)[4] for head in heads)
            except BlockDamaged as exc:
                raise self._refused(exc) from None
        return self._n_values

    @contextlib.contextmanager
    def reading(self, columns: Sequence) -> Iterator[tuple]:
        """``columns`` (numbers) of the block, in that order, their sections
        pinned in the cache meanwhile. What is not there is read from the
        source, neighbours in one call."""
        direct = self.direct(columns)
        if direct is not None:
            yield tuple(direct)
            return
        cache = self._cache
        chosen = self._chosen(columns)
        held: dict = {}
        pinned: list = []
        try:
            if cache is not None:
                for j in dict.fromkeys(chosen):
                    kept = cache.pin((self.token, j))
                    if kept is not None:
                        pinned.append(j)
                        held[j] = kept
            for j, data in self._sections(sorted(set(chosen).difference(held))):
                section = Section(data)
                if cache is not None:
                    section = cache.add((self.token, j), section, SECTION_FIXED + section.values_bytes + sys.getsizeof(data))
                    pinned.append(j)
                held[j] = section
            made = tuple([held[j].column() for j in chosen])
        except BlockDamaged as exc:
            self._unpin(pinned)
            raise self._refused(exc) from None
        except BaseException:
            self._unpin(pinned)
            raise
        try:
            yield made
        finally:
            self._unpin(pinned)

    def _unpin(self, columns: Iterable) -> None:
        for j in columns:
            self._cache.unpin((self.token, j))

    def _refused(self, exc: BlockDamaged) -> BaseException:
        """The error a reader is given (:attr:`FileSource.refuse`)."""
        refuse = getattr(self.source, "refuse", None)
        return exc if refuse is None else refuse(exc)

    def _chosen(self, columns: Sequence) -> list:
        every = range(self.width)
        return [every[j] for j in columns]

    def _sections(self, columns: list) -> Iterator[tuple]:
        """``(column, its section)`` from the source."""
        starts, memory = self.layout.starts, self.source.in_memory
        k = 0
        while k < len(columns):
            stop = k + 1
            if not memory:
                while stop < len(columns) and starts[columns[stop]] - starts[columns[stop - 1] + 1] <= READ_GAP:
                    stop += 1
            first = starts[columns[k]]
            data = self.source.read(self.offset + first, starts[columns[stop - 1] + 1] - first)
            for j in columns[k:stop]:
                section = data[starts[j] - first:starts[j + 1] - first]
                if not memory:
                    self._compare(j, 0, section)
                yield j, section
            k = stop

    def _compare(self, j: int, first: int, data: bytes) -> None:
        """Compare ``data``, whole pieces of section ``j`` from its piece
        ``first`` on, with their sums."""
        view = memoryview(data)
        sums, at = self.layout.sums, self.layout.first_sums[j] + first
        for k in range(_sums_of(len(data))):
            if zlib.crc32(view[k * SUM_BYTES:(k + 1) * SUM_BYTES]) != sums[at + k]:
                raise BlockDamaged(f"column {j}: its bytes are not the ones that were written")

    # -- rows in pieces ------------------------------------------------------

    def _part(self, j: int, a: int, b: int) -> tuple:
        """``(start, bytes)``: the whole pieces of section ``j`` that hold its
        bytes ``a`` to ``b``."""
        start, stop = self.layout.starts[j], self.layout.starts[j + 1]
        first = a // SUM_BYTES
        low, high = first * SUM_BYTES, min(stop - start, _sums_of(b) * SUM_BYTES)
        data = self.source.read(self.offset + start + low, high - low)
        if not self.source.in_memory:
            self._compare(j, first, data)
        return low, data

    def pieces_scratch(self, columns: Sequence) -> int:
        """The most memory :meth:`pieces` of ``columns`` takes beside its
        budget: for each column the end of what was read last of it (two
        pieces of its sums, or the section when that is shorter) and a small
        dictionary's values; and 384 KiB for the column at work."""
        starts = self.layout.starts
        return 384 * 1024 + sum(min(2 * SUM_BYTES, starts[j + 1] - starts[j]) + SMALL_TABLE + 2048 for j in self._chosen(columns))

    def pieces(self, columns: Sequence, start: int = 0, stop: Optional[int] = None, *, budget: int) -> Iterator[Rows]:
        """Rows ``start`` to ``stop`` of ``columns``, as text, in pieces: each
        as many rows as take at most ``budget`` bytes, over all the columns,
        as cells and as the bytes they are made from; and always at least one
        row. The budget is for one piece: a caller lets go of a piece before
        asking for the next, or counts both. :meth:`pieces_scratch` is needed
        beside it.

        No more of a section is read than the rows need, and the cache is
        neither asked nor filled: a long read does not push out what pages
        use."""
        if budget < 1:
            raise ValueError("a budget is at least one byte")
        chosen = self._chosen(columns)
        stop = self.n_rows if stop is None else min(stop, self.n_rows)
        at = max(0, start)
        try:
            cells = [_Cells(self, j) for j in chosen]
        except BlockDamaged as exc:
            raise self._refused(exc) from None
        n = 0
        while at < stop:
            try:
                n = self._fitting(cells, at, stop, budget, n)
                read = []
                for c in cells:
                    read.append(c.read(at, at + n))
                    step()
            except BlockDamaged as exc:
                raise self._refused(exc) from None
            piece = Rows(at, n, tuple(read))
            del read
            yield piece
            del piece
            at += n

    @staticmethod
    def _fitting(cells: list, at: int, stop: int, budget: int, last: int) -> int:
        """How many rows from ``at`` cost no more than ``budget``: at least
        seven eighths of the most, or one. ``last``: how many the piece
        before had, where looking begins. A guess may look at every row it is
        about, so the guesses are such that together they look at a few times
        the rows found and the rows of the piece before, however different the
        two are: up in steps that double, down by halves, and then between
        one that fits and one that does not."""

        def fits(n: int) -> bool:
            left = budget
            for c in cells:
                left -= c.cost(at, at + n, left)
                if left < 0:
                    return False
            return True

        # No row costs less than 16 bytes a column, so no guess looks at (or
        # reads) more rows than the budget could hold.
        most = max(1, min(stop - at, budget // (16 * max(1, len(cells)))))
        n = min(most, last or 64)
        over = most + 1  # the least that is known, or taken, not to fit
        if fits(n):
            step = max(1, n // 8)
            while n < most:
                more = min(most, n + step)
                if not fits(more):
                    over = more
                    break
                n = more
                step *= 2
        else:
            while n > 1:
                over = n
                n //= 2
                if fits(n):
                    break
            else:
                return 1
        while over - n > max(1, n // 8):
            middle = (n + over) // 2
            if fits(middle):
                n = middle
            else:
                over = middle
        return n

    # -- copying ---------------------------------------------------------------

    def copy(self, sink: Sink) -> None:
        """The block's bytes as they are to ``sink``: a section the source
        keeps, and the directory, each in one piece; any other section in pieces
        of at most 1 MiB. What is read from a file is compared with its sums on
        the way: a copy is never made of bytes that changed since."""
        starts = self.layout.starts
        for j in range(self.width):
            length = starts[j + 1] - starts[j]
            if self.source.keeps(self.offset + starts[j], length):
                sink(self.source.read(self.offset + starts[j], length))
                step()
                continue
            for a in range(0, length, COPY_BYTES):
                try:
                    piece = self._part(j, a, min(length, a + COPY_BYTES))[1]
                except BlockDamaged as exc:
                    raise self._refused(exc) from None
                sink(piece)
                step()
        sink(b"".join(self.layout.ending()))

    # -- the cache -----------------------------------------------------------

    def forget(self) -> None:
        """Let the cache go of this block's sections (its rows are gone)."""
        if self._cache is not None:
            self._cache.forget((self.token, j) for j in range(self.width))

    def __repr__(self) -> str:
        return f"SealedBlock({self.token}, rows={self.n_rows}, columns={self.width})"
