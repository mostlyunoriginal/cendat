"""Result storage: how rows are held, and the readers that implement the
contract's result interfaces.

Internal to engines: segments, encoders, the stored-result classes and
leases may change without notice. Front ends read results through the
interfaces of :mod:`cendat.contracts` (re-exported by
:mod:`cendat.engine`).

Rows are stored by column in :class:`Segment` objects, many replies to a
segment. A run appends each reply's rows to the open segment of its set,
held as UTF-8 text with an end offset per cell (the cheapest form that can
still be read). A segment is sealed when it reaches :data:`SEGMENT_ROWS`
rows or :data:`SEGMENT_BYTES` bytes, and when its result is published; its
columns are then encoded, each on its own, in the smallest of three
layouts (measured by ``benchmarks/storage_layouts.py``), so the encoding is
chosen over many rows:

* :class:`DictColumn`: a table of the distinct values and one small integer
  per row, for columns with few distinct values (codes, annotations,
  sentinels, nulls);
* :class:`IntColumn`: 32- or 64-bit integers, for columns whose every
  non-null cell is an integer written in its one canonical form, so the
  text read back is exactly the text received;
* :class:`TextColumn`: the UTF-8 text of every cell, end to end, with the end
  offset of each cell (a high bit marks a null).

A reply's rows reach a segment through :class:`StagedRows`: written there
a batch at a time, in the open layout, where nothing else can see them,
and made a piece in one step (:meth:`SegmentBuilder.commit`) once every
check of the reply has passed, or let go.

Where a leaf's rows are is an index: a :class:`Piece` per reply (and leaf),
naming a segment and the range of its rows that hold them. A set is its
pieces in the ledger's order of leaves, then the reply's order, whatever
order the replies arrived in. Cells read back are ``str`` or ``None``
exactly as received. The layout is private to this module and to the
archive, which writes the same buffers to disk and reads them back through
memory maps. Everything else reads rows through :class:`StoredSet`,
:class:`StoredView` and :class:`StoredResult`, which implement
:class:`~cendat.contracts.ResultSet`, :class:`~cendat.contracts.TableView`
and :class:`~cendat.contracts.Result`.

A sealed segment never changes, so a retry's result shares the segments
(and pieces) of the partitions its parent had already settled instead of
copying them.
"""

from __future__ import annotations

import abc
import bisect
import contextlib
import itertools
import math
import re
import sys
import threading
from array import array
from typing import Any, Iterator, Optional, Sequence

from cendat.contracts import (
    Column,
    ConversionError,
    Feature,
    IncompleteResultError,
    Issue,
    Page,
    PlanPolicy,
    QueryError,
    RetryEligibility,
    RunStateError,
    fragment_id,
)
from cendat.contracts.ids import is_code
from cendat.contracts.errors import describe_value, quoted, shown_text
from cendat.contracts.convert import not_available
from cendat.contracts.retry import retry_eligibility

NULL32 = 1 << 31
NULL64 = 1 << 63
MASK32 = NULL32 - 1
MASK64 = NULL64 - 1
INT32_NULL = -(1 << 31)
INT64_NULL = -(1 << 63)
INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1
#: A column is dictionary-encoded when it has at most this many distinct
#: values and at most one per four rows (or the segment is small).
DICT_MAX = 65_536
_SMALL = 64

_INT_RE = re.compile(r"[-+]?[0-9]+")
_FLOAT_RE = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?")

CONTEXT_COLUMNS = ("product", "vintage", "sumlev", "desc")


def _bad(message: str, value: Any = None) -> QueryError:
    return QueryError(
        Issue(code="query.bad_value", message=message, value=None if value is None else describe_value(value))
    )


# --------------------------------------------------------------------------
# Parsing and types
# --------------------------------------------------------------------------


#: The most significant digits a 64-bit integer has.
_INT64_DIGITS = 19


def _bounded_int(text: str) -> Optional[int]:
    """The value of ``text`` (an optional sign and digits) when it fits in 64
    bits, else None. Leading zeros are skipped before converting, and at most
    19 digits are ever converted, so a cell of any length is checked in
    linear time and never meets Python's limit on integer conversion."""
    sign = text[:1]
    body = text[1:] if sign in ("+", "-") else text
    digits = body.lstrip("0") or "0"
    if len(digits) > _INT64_DIGITS:
        return None
    value = int(digits)
    if sign == "-":
        value = -value
    return value if INT64_MIN <= value <= INT64_MAX else None


def parses_int(text: str) -> bool:
    """Whether ``text`` is a whole number that fits in 64 bits."""
    if _INT_RE.fullmatch(text) is None:
        return False
    return _bounded_int(text) is not None


def _int_value(text: str) -> int:
    value = _bounded_int(text) if _INT_RE.fullmatch(text) is not None else None
    if value is None:
        raise ValueError("not a 64-bit integer")
    return value


def parses_float(text: str) -> bool:
    """Whether ``text`` is a finite decimal number."""
    return _FLOAT_RE.fullmatch(text) is not None and math.isfinite(float(text))


_PARSERS = {"int": parses_int, "float": parses_float}


def convert(cells: list, kind: str) -> list:
    """Cells of an ``int`` or ``float`` column as numbers; text unchanged."""
    if kind == "int":
        return [None if c is None else _int_value(c) for c in cells]
    if kind == "float":
        return [None if c is None else float(c) for c in cells]
    return cells


# --------------------------------------------------------------------------
# Column encodings
# --------------------------------------------------------------------------


class TextColumn:
    """Every cell's UTF-8 text end to end, and each cell's end offset. A null
    cell has the high bit of its end offset set and takes no bytes."""

    __slots__ = ("ends", "blob", "null_bit")
    kind = "text"

    def __init__(self, ends: Any, blob: Any, null_bit: int) -> None:
        self.ends = ends
        self.blob = blob
        self.null_bit = null_bit

    @classmethod
    def encode(cls, cells: Sequence) -> "TextColumn":
        parts = [b"" if c is None else c.encode("utf-8") for c in cells]
        total = sum(map(len, parts))
        wide = total >= NULL32
        null_bit = NULL64 if wide else NULL32
        ends = array("Q" if wide else "I", itertools.accumulate(map(len, parts)))
        for i in [i for i, c in enumerate(cells) if c is None]:
            ends[i] |= null_bit
        return cls(ends, b"".join(parts), null_bit)

    def __len__(self) -> int:
        return len(self.ends)

    def cells(self, start: int, stop: int) -> list:
        ends, blob, null = self.ends, self.blob, self.null_bit
        mask = null - 1
        prev = (ends[start - 1] & mask) if start else 0
        out = []
        append = out.append
        for e in ends[start:stop]:
            if e & null:
                append(None)
                prev = e & mask
            else:
                append(str(blob[prev:e], "utf-8"))
                prev = e
        return out

    def type_errors(self, kind: str) -> int:
        return len(self.bad_rows(kind))

    def bad_rows(self, kind: str, start: int = 0, stop: Optional[int] = None) -> array:
        """The rows from ``start`` to ``stop`` (the end) whose cell is not
        null and does not parse as ``kind``."""
        check = _PARSERS[kind]
        stop = len(self) if stop is None else stop
        return array("I", (i for i, c in enumerate(self.cells(start, stop), start) if c is not None and not check(c)))

    @property
    def nbytes(self) -> int:
        return len(self.ends) * self.ends.itemsize + len(self.blob)

    def buffers(self) -> tuple:
        return (("ends", self.ends), ("blob", self.blob))


class OpenColumn(TextColumn):
    """A column of a segment still open: text that grows reply by reply, in
    the layout of :class:`TextColumn` (so it reads as one), until the
    segment is sealed and the column encoded."""

    __slots__ = ()

    @classmethod
    def empty(cls) -> "OpenColumn":
        return cls(array("I"), bytearray(), NULL32)

    def extend(self, cells: Sequence) -> None:
        self.extend_encoded(cells, self.encoded(cells))

    @staticmethod
    def encoded(cells: Sequence) -> list:
        """The UTF-8 of each cell (``b""`` for a null): what :meth:`extend`
        appends, made first so its size is known (:meth:`cost`)."""
        return [b"" if c is None else c.encode("utf-8") for c in cells]

    def cost(self, parts: Sequence) -> int:
        """The bytes this column would grow by if ``parts`` were appended:
        their text and one end offset each (and, when the text would pass
        what 32-bit offsets hold, every offset widened to 64 bits)."""
        base = (self.ends[-1] & (self.null_bit - 1)) if len(self.ends) else 0
        text = sum(map(len, parts))
        if self.null_bit == NULL32 and base + text >= NULL32 - 1:
            return text + 8 * len(parts) + 4 * len(self.ends)
        return text + self.ends.itemsize * len(parts)

    def extend_encoded(self, cells: Sequence, parts: Sequence) -> None:
        """Append ``cells``, whose UTF-8 is ``parts`` (:meth:`encoded`)."""
        ends = self.ends
        base = (ends[-1] & (self.null_bit - 1)) if len(ends) else 0
        lengths = list(map(len, parts))
        if base + sum(lengths) >= self.null_bit - 1 and self.null_bit == NULL32:
            self._widen()
            ends = self.ends
        start = len(ends)
        ends.extend(itertools.islice(itertools.accumulate(lengths, initial=base), 1, None))
        null = self.null_bit
        for i, c in enumerate(cells):
            if c is None:
                ends[start + i] |= null
        self.blob += b"".join(parts)

    def extend_column(self, other: "OpenColumn") -> None:
        """Append every cell of another open column, by its buffers: its end
        offsets moved past this column's text, its text after this one's."""
        n = len(other.ends)
        if not n:
            return
        base = (self.ends[-1] & (self.null_bit - 1)) if len(self.ends) else 0
        text = len(other.blob)
        if other.null_bit != self.null_bit or (self.null_bit == NULL32 and base + text >= NULL32 - 1):
            self.extend(other.cells(0, n))  # offsets of another width: cell by cell
            return
        # A null cell's end is the end before it with the null bit set; with
        # the sum below the null bit, adding the base keeps the bit as it is.
        self.ends.extend(map(base.__add__, other.ends))
        self.blob += other.blob

    def _widen(self) -> None:
        self.ends = array("Q", ((e & MASK32) | (NULL64 if e & NULL32 else 0) for e in self.ends))
        self.null_bit = NULL64

    def truncate(self, n: int) -> None:
        """Keep only the first ``n`` cells."""
        del self.ends[n:]
        size = (self.ends[-1] & (self.null_bit - 1)) if n else 0
        del self.blob[size:]


class DictColumn:
    """The distinct values (``None`` included when present) and, per row, the
    position of its value."""

    __slots__ = ("values", "codes")
    kind = "dict"

    def __init__(self, values: tuple, codes: Any) -> None:
        self.values = values
        self.codes = codes

    def __len__(self) -> int:
        return len(self.codes)

    def cells(self, start: int, stop: int) -> list:
        values = self.values
        return [values[c] for c in self.codes[start:stop]]

    def type_errors(self, kind: str) -> int:
        return len(self.bad_rows(kind))

    def bad_rows(self, kind: str, start: int = 0, stop: Optional[int] = None) -> array:
        check = _PARSERS[kind]
        bad = {i for i, v in enumerate(self.values) if v is not None and not check(v)}
        if not bad:
            return array("I")
        return array("I", (i for i, c in enumerate(self.codes[start:stop], start) if c in bad))

    @property
    def nbytes(self) -> int:
        return len(self.codes) * self.codes.itemsize + sum(
            sys.getsizeof(v) for v in self.values if v is not None
        ) + 8 * len(self.values)

    def buffers(self) -> tuple:
        return (("codes", self.codes),)


class IntColumn:
    """Integers whose text is canonical (``str(int(text)) == text``); the
    smallest value of the integer type stands for null."""

    __slots__ = ("data", "null")
    kind = "int"

    def __init__(self, data: Any, null: int) -> None:
        self.data = data
        self.null = null

    def __len__(self) -> int:
        return len(self.data)

    def cells(self, start: int, stop: int) -> list:
        null = self.null
        return [None if v == null else str(v) for v in self.data[start:stop]]

    def ints(self, start: int, stop: int) -> list:
        null = self.null
        return [None if v == null else v for v in self.data[start:stop]]

    def type_errors(self, kind: str) -> int:
        return 0

    def bad_rows(self, kind: str, start: int = 0, stop: Optional[int] = None) -> array:
        return array("I")

    @property
    def nbytes(self) -> int:
        return len(self.data) * self.data.itemsize

    def buffers(self) -> tuple:
        return (("data", self.data),)


def _try_ints(cells: Sequence) -> Any:
    present = [c for c in cells if c is not None]
    if not present:
        return None
    # A canonical 64-bit integer has at most 20 characters (sign included);
    # anything longer is text, and is never handed to int().
    if any(len(c) > 20 for c in present):
        return None
    try:
        values = list(map(int, present))
    except (ValueError, TypeError):
        return None
    if any(map(str.__ne__, map(str, values), present)):
        return None
    low, high = min(values), max(values)
    if INT32_NULL < low and high < (1 << 31):
        code, null = "i", INT32_NULL
    elif INT64_NULL < low and high <= INT64_MAX:
        code, null = "q", INT64_NULL
    else:
        return None
    it = iter(values)
    data = array(code, [null if c is None else next(it) for c in cells])
    return IntColumn(data, null)


def encode_column(cells: Sequence) -> Any:
    """Encode one column of cells (``str`` or ``None``) in the smallest of the
    three layouts, its buffers read-only (:func:`_read_only`)."""
    return _read_only(_encode(cells))


def _read_only(column: Any) -> Any:
    """``column`` with every buffer it holds read-only: an encoded column is
    sealed storage that results (a retry's and its parent's) may share, so
    nothing they hand out can write to it. Integers are held as a read-only
    view of their array; text is ``bytes`` already."""
    for name, buffer in column.buffers():
        if not isinstance(buffer, bytes):
            setattr(column, name, memoryview(buffer).toreadonly())
    return column


def _encode(cells: Sequence) -> Any:
    n = len(cells)
    probe = cells[:2048]
    distinct_probe = len(set(probe))
    if n <= _SMALL or distinct_probe * 2 <= len(probe) or distinct_probe <= 16:
        values = tuple(dict.fromkeys(cells))
        k = len(values)
        if k <= DICT_MAX and (n <= _SMALL or k * 4 <= n):
            position = {v: i for i, v in enumerate(values)}
            code = "B" if k <= 256 else "H"
            return DictColumn(values, array(code, map(position.__getitem__, cells)))
    as_ints = _try_ints(cells)
    if as_ints is not None:
        return as_ints
    return TextColumn.encode(cells)


# --------------------------------------------------------------------------
# Segments
# --------------------------------------------------------------------------


#: A segment is sealed when it holds this many rows: enough that its columns
#: are encoded over many replies, few enough that a dictionary's codes fit
#: in 16 bits and a page touches one or two segments.
SEGMENT_ROWS = 65_536
#: ... or when its open form (text and offsets) holds this many bytes, which
#: bounds the memory a set's open segment takes before it is encoded.
SEGMENT_BYTES = 16 * 1024 * 1024
#: A reply of at least this many rows is a segment of its own, encoded at
#: once: it has rows enough for its encoding to be chosen well, and passing
#: it through the open form would only double the work.
DIRECT_ROWS = 8_192
#: The memory one :class:`Piece` of the index takes, counted in
#: :attr:`StoredResult.retained_bytes`: the object and its place in its
#: set's tuple of pieces and run arrays.
PIECE_BYTES = 96


def _sealed_error() -> RunStateError:
    return RunStateError(Issue(code="run.bad_state", message="A sealed segment does not change."))


class Segment:
    """Rows by column, in the set's column order: the rows of many replies
    appended one after another, or (labelled with ``partition`` and
    ``work``) the rows of one reply or chunk. A segment built from rows is
    sealed; one made by :meth:`open` grows by :meth:`append` until
    :meth:`seal` encodes its columns, and never changes after that."""

    __slots__ = ("columns", "n_rows", "partition", "work", "_bad", "holder", "sealed", "__weakref__")

    def __init__(self, columns: tuple, n_rows: int, partition: Optional[str] = None, work: Optional[str] = None,
                 holder: Any = None) -> None:
        if any(len(c) != n_rows for c in columns):
            raise ValueError("every column of a segment has n_rows cells")
        self.columns = columns
        self.n_rows = n_rows
        self.partition = partition
        self.work = work
        #: Per (column, type): the rows counted so far and those of them
        #: whose cell does not parse.
        self._bad: dict = {}
        self.holder = holder
        self.sealed = True

    @classmethod
    def from_rows(cls, rows: Sequence, positions: Sequence, *, partition: Optional[str] = None,
                  work: Optional[str] = None) -> "Segment":
        """Build from reply rows. ``positions[j]`` is where the set's column
        ``j`` is found in a reply row (``None``: not in the reply, all null)."""
        n = len(rows)
        by_position = list(zip(*rows)) if n else []
        columns = []
        for p in positions:
            cells = (None,) * n if p is None else by_position[p] if n else ()
            columns.append(encode_column(cells))
        return cls(tuple(columns), n, partition, work)

    @classmethod
    def open(cls, width: int) -> "Segment":
        """An open segment of ``width`` columns and no rows."""
        segment = cls(tuple(OpenColumn.empty() for _ in range(width)), 0)
        segment.sealed = False
        return segment

    def append(self, rows: Sequence, positions: Sequence) -> int:
        """Append reply rows to an open segment (``positions`` as for
        :meth:`from_rows`); returns the first of the rows appended."""
        if self.sealed:
            raise _sealed_error()
        n = len(rows)
        first = self.n_rows
        if n:
            by_position = list(zip(*rows))
            nulls = (None,) * n
            for column, p in zip(self.columns, positions):
                column.extend(nulls if p is None else by_position[p])
        self.n_rows = first + n
        return first

    def append_segment(self, other: "Segment") -> int:
        """Append every row of another open segment of the same columns, by
        its buffers; returns the first of the rows appended."""
        if self.sealed or other.sealed:
            raise _sealed_error()
        first = self.n_rows
        for column, more in zip(self.columns, other.columns):
            column.extend_column(more)
        self.n_rows = first + other.n_rows
        return first

    def truncate(self, n: int) -> None:
        """Keep the first ``n`` rows of an open segment."""
        if self.sealed:
            raise _sealed_error()
        for column in self.columns:
            column.truncate(n)
        self.n_rows = n
        self._bad.clear()

    def seal(self) -> None:
        """Encode the columns of an open segment, each in its smallest
        layout, chosen over all its rows. Safe to repeat."""
        if self.sealed:
            return
        n = self.n_rows
        self.columns = tuple(encode_column(c.cells(0, n)) for c in self.columns)
        self.sealed = True

    def cells(self, j: int) -> list:
        """Every cell of column ``j``."""
        return self.columns[j].cells(0, self.n_rows)

    def type_errors(self, j: int, kind: str, start: int = 0, stop: Optional[int] = None) -> int:
        """How many non-null cells of column ``j`` (rows ``start`` to
        ``stop``) do not parse as ``kind``. The rows that do not are found
        once per column and type, and only new rows are read as an open
        segment grows.

        Safe to call from several threads: an entry of the cache is a pair
        built in full before one assignment publishes it, and never changed
        afterwards; two threads that compute the same entry compute equal
        ones."""
        n = self.n_rows
        stop = n if stop is None else stop
        key = (j, kind)
        done, bad = self._bad.get(key, (0, None))
        if bad is None or done < n:
            more = self.columns[j].bad_rows(kind, done, n)
            bad = more if bad is None else bad + more  # a new array: the published one never changes
            self._bad[key] = (n, bad)
        if not bad:
            return 0
        return bisect.bisect_left(bad, stop) - bisect.bisect_left(bad, start)

    @property
    def nbytes(self) -> int:
        return sum(c.nbytes for c in self.columns)

    def __repr__(self) -> str:
        state = "" if self.sealed else ", open"
        if self.partition is None:
            return f"Segment(rows={self.n_rows}{state})"
        return f"Segment({self.partition}, {self.work}, rows={self.n_rows}{state})"


class Piece:
    """Where one leaf's rows from one reply are: rows ``first`` to
    ``first + n_rows`` of a segment. A set is its pieces in order; this is
    the index that places every row in exactly one leaf."""

    __slots__ = ("segment", "first", "n_rows", "partition", "work")

    def __init__(self, segment: Segment, first: int, n_rows: int, partition: str, work: str) -> None:
        self.segment = segment
        self.first = first
        self.n_rows = n_rows
        self.partition = partition
        self.work = work

    @classmethod
    def of(cls, item: Any) -> "Piece":
        """``item`` as a piece: a piece itself, or a labelled segment as the
        one piece that holds all its rows."""
        if isinstance(item, Piece):
            return item
        if isinstance(item, Segment):
            return cls(item, 0, item.n_rows, item.partition, item.work)
        raise TypeError(f"a set holds pieces or segments, not {type(item).__name__}")

    @property
    def stop(self) -> int:
        return self.first + self.n_rows

    def cells(self, j: int) -> list:
        """Every cell of column ``j`` in this piece."""
        return self.segment.columns[j].cells(self.first, self.first + self.n_rows)

    def type_errors(self, j: int, kind: str) -> int:
        return self.segment.type_errors(j, kind, self.first, self.first + self.n_rows)

    def __repr__(self) -> str:
        return f"Piece({self.partition}, {self.work}, rows {self.first} to {self.first + self.n_rows} of {self.segment!r})"


class StagedBatch:
    """One batch of rows made ready for :class:`StagedRows`: each column's
    cells and their UTF-8, and :attr:`nbytes`, what writing it adds."""

    __slots__ = ("n_rows", "cells", "parts", "nbytes")

    def __init__(self, n_rows: int, cells: list, parts: list, nbytes: int) -> None:
        self.n_rows, self.cells, self.parts, self.nbytes = n_rows, cells, parts, nbytes


class StagedRows:
    """One reply's rows, written a batch at a time to storage that nothing
    else can see: an open segment of the set's columns that no ledger,
    result, fragment or export holds, until :meth:`SegmentBuilder.commit`
    makes it a piece in one step, or :meth:`discard` lets it go.

    A batch is made ready first (:meth:`prepare`, which says how many bytes
    writing it adds), so its storage can be reserved before it is written
    (:meth:`write`). ``positions[j]`` is where the set's column ``j`` is in
    a reply row (``None``: not in the reply, all null), as for
    :meth:`Segment.from_rows`."""

    __slots__ = ("segment", "positions")

    def __init__(self, width: int, positions: Sequence) -> None:
        self.segment: Optional[Segment] = Segment.open(width)
        self.positions = list(positions)

    @property
    def n_rows(self) -> int:
        return self.segment.n_rows if self.segment is not None else 0

    @property
    def nbytes(self) -> int:
        """The memory the staged rows take now."""
        return self.segment.nbytes if self.segment is not None else 0

    def prepare(self, rows: Sequence) -> StagedBatch:
        """A batch of reply rows made ready to write, and what writing it
        adds to :attr:`nbytes`."""
        if self.segment is None:
            raise ValueError("these staged rows were already committed or discarded")
        n = len(rows)
        by_position = list(zip(*rows)) if n else []
        nulls = (None,) * n
        cells = [nulls if p is None else by_position[p] for p in self.positions]
        parts = [OpenColumn.encoded(c) for c in cells]
        nbytes = sum(column.cost(p) for column, p in zip(self.segment.columns, parts))
        return StagedBatch(n, cells, parts, nbytes)

    def write(self, batch: StagedBatch) -> None:
        """Write a batch made ready by :meth:`prepare` (the next, in order)."""
        segment = self.segment
        if segment is None:
            raise ValueError("these staged rows were already committed or discarded")
        for column, cells, parts in zip(segment.columns, batch.cells, batch.parts):
            column.extend_encoded(cells, parts)
        segment.n_rows += batch.n_rows

    def discard(self) -> None:
        """Let the staged rows go (safe to repeat; nothing after a commit)."""
        self.segment = None


class SegmentBuilder:
    """Where a run stores one set's rows: each reply is appended to the open
    segment, which is sealed once it holds :data:`SEGMENT_ROWS` rows or
    :data:`SEGMENT_BYTES` bytes (a reply is never split: a segment passes
    the limits by at most the reply that reached them), and by
    :meth:`seal`; a reply of :data:`DIRECT_ROWS` rows or more is a sealed
    segment of its own. Its size is kept as a running total."""

    __slots__ = ("width", "open", "sealed_bytes", "pieces")

    def __init__(self, width: int) -> None:
        self.width = width
        self.open: Optional[Segment] = None
        self.sealed_bytes = 0
        self.pieces = 0

    @property
    def nbytes(self) -> int:
        """The memory the builder's segments and pieces take now."""
        held = self.open.nbytes if self.open is not None else 0
        return self.sealed_bytes + held + PIECE_BYTES * self.pieces

    def append(self, rows: Sequence, positions: Sequence, *, partition: str, work: str,
               room: Optional[int] = None) -> Optional[Piece]:
        """Store one reply's rows for ``partition``; the piece that holds
        them, or None (and nothing stored) when the builder would then take
        more than ``room`` bytes."""
        n = len(rows)
        if n >= DIRECT_ROWS:
            segment = Segment.from_rows(rows, positions)
            if room is not None and self.nbytes + segment.nbytes + PIECE_BYTES > room:
                return None
            self.sealed_bytes += segment.nbytes
            self.pieces += 1
            return Piece(segment, 0, n, partition, work)
        if self.open is not None and self.open.n_rows and self.open.n_rows + n > SEGMENT_ROWS:
            self.seal()
        if self.open is None:
            self.open = Segment.open(self.width)
        segment = self.open
        first = segment.append(rows, positions)
        self.pieces += 1
        if room is not None and self.nbytes > room:
            segment.truncate(first)
            self.pieces -= 1
            return None
        piece = Piece(segment, first, n, partition, work)
        if segment.n_rows >= SEGMENT_ROWS or segment.nbytes >= SEGMENT_BYTES:
            self.seal()
        return piece

    def commit(self, staged: "StagedRows", *, partition: str, work: str, room: Optional[int] = None) -> Optional[Piece]:
        """Make one reply's staged rows (:class:`StagedRows`) the piece of
        ``partition``, in one step, as :meth:`append` stores rows: a reply of
        :data:`DIRECT_ROWS` rows or more is a sealed segment of its own,
        encoded from the staged columns; any other is appended to the open
        segment by its buffers (or becomes the open segment when there is
        none). The piece, or None, and nothing stored, when the builder
        would then take more than ``room`` bytes; the staged rows are the
        builder's once a piece is returned, and the caller's to discard
        otherwise."""
        segment = staged.segment
        if segment is None:
            raise ValueError("these staged rows were already committed or discarded")
        n = segment.n_rows
        if n >= DIRECT_ROWS:
            segment.seal()
            if room is not None and self.nbytes + segment.nbytes + PIECE_BYTES > room:
                return None
            staged.segment = None
            self.sealed_bytes += segment.nbytes
            self.pieces += 1
            return Piece(segment, 0, n, partition, work)
        if self.open is not None and self.open.n_rows and self.open.n_rows + n > SEGMENT_ROWS:
            self.seal()
        adopted = self.open is None
        if adopted:
            self.open = segment
            first = 0
        else:
            first = self.open.append_segment(segment)
        self.pieces += 1
        if room is not None and self.nbytes > room:
            self.pieces -= 1
            if adopted:
                self.open = None
            else:
                self.open.truncate(first)
            return None
        staged.segment = None
        piece = Piece(self.open, first, n, partition, work)
        if self.open.n_rows >= SEGMENT_ROWS or self.open.nbytes >= SEGMENT_BYTES:
            self.seal()
        return piece

    def seal(self) -> None:
        """Seal the open segment, if any. The builder keeps hold of it until
        its columns are encoded: if encoding fails (out of memory, say), the
        segment is still the builder's open segment, and sealing again
        finishes it, so the pieces that point at it are never left pointing
        at a segment nobody will seal."""
        segment = self.open
        if segment is None:
            return
        segment.seal()
        self.open = None
        self.sealed_bytes += segment.nbytes


def open_segment_problems(sets: Sequence) -> list:
    """A problem for each piece or fragment of ``sets`` whose segment was
    never sealed: a result that holds one may not be published (its
    storage would still be writable and in the open layout)."""
    out = []
    for i, s in enumerate(sets):
        for p in s.pieces:
            if not p.segment.sealed:
                out.append(f"set {i}: the rows of {p.partition} are in a segment that was never sealed")
        for f in s.fragments:
            if not f.segment.sealed:
                out.append(f"set {i}: fragment {f.id} is in a segment that was never sealed")
    return out


def geography_problems(sets: Sequence) -> list:
    """``(partition id, problem)`` for each piece or fragment of ``sets``
    holding a geography cell that is not a code of the library's grammar
    (:func:`cendat.contracts.ids.is_code`: never null, empty or blank). A
    result holding one is not published with it (its leaf's rows are set
    aside, as for rows that disagree with the ledger) and could not be
    saved: the loader refuses such a cell. A dictionary column whose values
    are all codes is checked by its values alone, once however many pieces
    share it; any other column cell by cell."""
    codes_only: dict = {}  # id of a dictionary column: whether all its values are codes

    def bad(column: Any, first: int, stop: int) -> bool:
        if isinstance(column, DictColumn):
            known = codes_only.get(id(column))
            if known is None:
                known = codes_only[id(column)] = all(is_code(v) for v in column.values)
            if known:
                return False
        return not all(is_code(c) for c in column.cells(first, stop))

    out = []
    for s in sets:
        geo = [c.index for c in s.columns or () if c.role == "geography"]
        for piece in s.pieces:
            j = next((j for j in geo if bad(piece.segment.columns[j], piece.first, piece.first + piece.n_rows)), None)
            if j is not None:
                out.append((piece.partition, f"a {s.columns[j].name} cell of {piece.partition} is not a geography code"))
        for f in s.fragments:
            c = next((c for c in f.columns if c.role == "geography" and bad(f.segment.columns[c.index], 0, f.n_rows)), None)
            if c is not None:
                out.append((f.partition, f"a {c.name} cell of fragment {f.id} is not a geography code"))
    return out


def retained_of(pieces: Any) -> int:
    """The memory ``pieces`` hold: each segment they use once, and the
    pieces themselves."""
    seen: set = set()
    total = 0
    for p in pieces:
        total += PIECE_BYTES
        if id(p.segment) not in seen:
            seen.add(id(p.segment))
            total += p.segment.nbytes
    return total


def _read(segment: Segment, j: int, a: int, b: int, kind: Optional[str]) -> list:
    column = segment.columns[j]
    if kind == "int" and isinstance(column, IntColumn):
        return column.ints(a, b)
    cells = column.cells(a, b)
    if kind not in ("int", "float"):
        return cells
    try:
        return convert(cells, kind)
    except (ValueError, OverflowError):
        raise ConversionError(Issue(code="convert.failed", message=f"A cell of column {j:d} is not a {shown_text(kind)}, which the column's type says it is.")) from None


class _Rows:
    """A set's pieces read as one run of rows. Pieces that follow each other
    in one segment are read as one span, so a page costs a few column reads
    however many replies its rows came in."""

    __slots__ = ("pieces", "segments", "firsts", "starts", "n_rows")

    def __init__(self, pieces: Sequence) -> None:
        self.pieces = tuple(Piece.of(p) for p in pieces)
        segments: list = []
        firsts = array("q")
        starts = array("q", [0])
        for p in self.pieces:
            n = p.n_rows
            if not n:
                continue
            if segments and segments[-1] is p.segment and firsts[-1] + (starts[-1] - starts[-2]) == p.first:
                starts[-1] += n
            else:
                segments.append(p.segment)
                firsts.append(p.first)
                starts.append(starts[-1] + n)
        self.segments = segments
        self.firsts = firsts
        self.starts = starts
        self.n_rows = starts[-1]

    @property
    def nbytes(self) -> int:
        return PIECE_BYTES * len(self.pieces) + 24 * len(self.segments)

    def spans(self, start: int, stop: int) -> Iterator[tuple]:
        """(segment, first row, stop row within it) covering the set's rows
        ``start`` to ``stop``."""
        if start >= stop:
            return
        starts, firsts, segments = self.starts, self.firsts, self.segments
        k = bisect.bisect_right(starts, start) - 1
        while start < stop and k < len(segments):
            base = starts[k]
            a = start - base
            b = min(stop, starts[k + 1]) - base
            if b > a:
                yield segments[k], firsts[k] + a, firsts[k] + b
            start = base + b
            k += 1

    def locate(self, row: int) -> tuple:
        k = bisect.bisect_right(self.starts, row) - 1
        return self.segments[k], self.firsts[k] + row - self.starts[k]


# --------------------------------------------------------------------------
# Reading helpers
# --------------------------------------------------------------------------


def _int_arg(value: Any, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _bad(f"{what} is a whole number.", value)
    if value < 0:
        raise _bad(f"{what} cannot be negative.", value)
    return value


def _clip(start: Any, stop: Any, n: int) -> tuple:
    """Rows ``start`` to ``stop`` clipped to the ``n`` that exist. With no
    stop, everything from ``start`` on: empty when ``start`` is at or past
    the end. A negative index, or a start after an explicit stop, raises."""
    start = _int_arg(start, "start")
    if stop is None:
        return min(start, n), n
    stop = _int_arg(stop, "stop")
    if start > stop:
        raise _bad("start cannot be after stop.", f"{start} > {stop}")
    return min(start, n), min(stop, n)


def _columns_arg(columns: Any) -> Any:
    """``columns`` as given to a reader, made reusable: None, or a tuple
    (one name or index becomes a tuple of one). Any iterable is read once."""
    if columns is None or isinstance(columns, (str, int)):
        return columns
    if isinstance(columns, (bytes, bytearray)) or not hasattr(columns, "__iter__"):
        raise _bad("columns is a column, or an iterable of columns by index or name.", columns)
    return tuple(columns)


def _select(columns: tuple, which: Any) -> list:
    """Indices of the chosen columns. A name must be unique in the columns;
    a repeated name needs its index."""
    if which is None:
        return list(range(len(columns)))
    if isinstance(which, (str, int)):
        which = (which,)
    out = []
    for item in which:
        out.append(_one_column(columns, item))
    return out


def _one_column(columns: tuple, item: Any) -> int:
    if isinstance(item, bool):
        raise _bad("A column is chosen by index or by name.", item)
    if isinstance(item, int):
        if not 0 <= item < len(columns):
            raise _bad(f"Column index {item:d} is out of range (0 to {len(columns) - 1}).", item)
        return item
    if isinstance(item, str):
        found = [c.index for c in columns if c.name == item]
        if not found:
            raise _bad(f"No column is named {quoted(item)}.", item)
        if len(found) > 1:
            raise _bad(f"Several columns are named {quoted(item)}; choose one by index ({', '.join(f'{k:d}' for k in found)}).", item)
        return found[0]
    raise _bad("A column is chosen by index or by name.", item)


def _batch_size(size: Any) -> int:
    if not isinstance(size, int) or isinstance(size, bool) or size < 1:
        raise _bad("A batch size is a whole number of at least 1.", size)
    return size


# --------------------------------------------------------------------------
# Fragments and geometry
# --------------------------------------------------------------------------


def _reading_of(owner: Any) -> Any:
    """The read guard of the result that owns a set or fragment (nothing for
    one that no result owns yet)."""
    return contextlib.nullcontext() if owner is None else owner._reading()


class StoredFragment:
    """A chunk reply that arrived but could not be joined. Never part of
    rows, views or exports. Once a result holds it, reading it is guarded
    like every other read of that result."""

    __slots__ = ("id", "work_id", "partition", "columns", "segment", "_owner", "_released_rows")

    def __init__(self, work_id: str, partition: str, columns: tuple, segment: Segment, *, id: Optional[str] = None) -> None:
        self.id = fragment_id(work_id) if id is None else id
        self.work_id = work_id
        self.partition = partition
        self.columns = columns
        self.segment: Any = segment
        self._owner: Any = None
        self._released_rows: Optional[int] = None

    def _release(self) -> None:
        """Let go of the rows (the result that holds this fragment was
        closed and released); its row count stays, reading raises."""
        if self.segment is not None:
            self._released_rows = self.segment.n_rows
            self.segment = None

    def _bind(self, owner: Any) -> "StoredFragment":
        """This fragment as held by ``owner``: itself when no result holds it
        yet, else a copy sharing the same rows (a retry's result shares its
        parent's fragments, each read under its own result's guard)."""
        if self._owner is None:
            self._owner = owner
            return self
        if self._owner is owner:
            return self
        copy = StoredFragment(self.work_id, self.partition, self.columns, self.segment, id=self.id)
        copy._owner = owner
        return copy

    @property
    def n_rows(self) -> int:
        segment = self.segment
        return segment.n_rows if segment is not None else (self._released_rows or 0)

    def page(self, start: int, stop: int) -> Page:
        with _reading_of(self._owner):
            a, b = _clip(start, stop, self.n_rows)
            cols = [self.segment.columns[j].cells(a, b) for j in range(len(self.columns))]
            return Page(start=a, stop=b, columns=self.columns, rows=tuple(zip(*cols)) if cols else ((),) * (b - a))

    def cells(self, name: str) -> list:
        """Every cell of the column called ``name`` (first occurrence)."""
        with _reading_of(self._owner):
            j = next(c.index for c in self.columns if c.name == name)
            return self.segment.columns[j].cells(0, self.n_rows)

    def _contents(self) -> tuple:
        """``(column names, rows)``, unguarded: for an engine that holds a
        lease on the result the fragment belongs to (or built it itself)."""
        n = self.n_rows
        cols = [self.segment.columns[j].cells(0, n) for j in range(len(self.columns))]
        rows = [tuple(r) for r in zip(*cols)] if cols else [()] * n
        return [c.name for c in self.columns], rows

    def __repr__(self) -> str:
        return f"Fragment({self.id}, {self.work_id}, {self.partition}, rows={self.n_rows})"


class StoredGeometry:
    """The boundaries of one result set: features held as GeoJSON text, keyed
    by the identifier of the rows they belong to."""

    crs = "EPSG:4326"

    def __init__(self, features: dict, rows_set: "StoredSet") -> None:
        self._set = rows_set
        self._index: Optional[dict] = None
        ids = rows_set._geoids()
        used = {}
        matched = 0
        for g in ids:
            if g is not None and g in features:
                matched += 1
                used[g] = features[g]
        self._features: Optional[dict] = used
        #: How many of the features given no row uses (they are dropped).
        self.unused = len(features) - len(used)
        self.n_features = len(used)
        self.matched_rows = matched
        self.unmatched_rows = len(ids) - matched
        if used:
            b = list(zip(*(f.bounds for f in used.values())))
            self.bounds = (min(b[0]), min(b[1]), max(b[2]), max(b[3]))
        else:
            self.bounds = None

    def _held(self) -> dict:
        features = self._features
        if features is None:
            raise _closed_error()
        return features

    def feature(self, geoid: str) -> Optional[Feature]:
        return self._held().get(geoid)

    def features(self) -> Iterator[Feature]:
        return iter(tuple(self._held().values()))

    def _release(self) -> None:
        """Let go of the features (their result was closed and released);
        the counts and bounds stay, reading a feature raises."""
        self._features = None
        self._index = None

    def rows(self, geoid: str) -> tuple:
        self._held()
        if self._index is None:
            index: dict = {}
            for i, g in enumerate(self._set._geoids()):
                if g is not None:
                    index.setdefault(g, []).append(i)
            self._index = {k: tuple(v) for k, v in index.items()}
        return self._index.get(geoid, ())

    def __repr__(self) -> str:
        return f"GeometrySet(features={self.n_features}, matched={self.matched_rows}, unmatched={self.unmatched_rows})"


# --------------------------------------------------------------------------
# Result sets and views
# --------------------------------------------------------------------------


def set_state(coverage: Any, target: int, n_rows: int) -> str:
    """A result set's state, from its target's leaves in ``coverage`` and the
    rows it holds: ``partial`` (rows held, some data unresolved),
    ``unresolved`` (no rows, some data unresolved), ``data`` or ``empty``.
    Exports decide whether anything is missing from it."""
    unresolved = any(pc.is_leaf and pc.data == "unresolved" for pc in coverage.partitions if pc.partition.target == target)
    if unresolved:
        return "partial" if n_rows else "unresolved"
    return "data" if n_rows else "empty"


class StoredSet:
    """The rows answering one target. Implements
    :class:`~cendat.contracts.ResultSet`."""

    def __init__(
        self,
        *,
        target: Any,
        columns: Optional[tuple],
        segments: Sequence = (),
        fragments: tuple = (),
        state: str = "data",
        features: Optional[dict] = None,
    ) -> None:
        self.target = target
        self.columns = columns
        self._rows = _Rows(segments)
        self.fragments = tuple(fragments)
        #: The state given when the set was built; once a result holds the
        #: set, :attr:`state` is computed from that result's coverage.
        self._given_state = state
        self._owner: Any = None  # the result that holds this set, once one does
        self._geoid_column = None
        if columns is not None:
            self._geoid_column = next((c.index for c in columns if c.role == "geoid"), None)
        self._geoid_cache: Optional[list] = None
        self.geometry = None if features is None else StoredGeometry(features, self)

    @property
    def n_rows(self) -> int:
        return self._rows.n_rows

    @property
    def state(self) -> str:
        """``data``, ``empty``, ``partial`` or ``unresolved``: computed from
        the coverage of the result that holds the set (:func:`set_state`),
        never stored."""
        owner = self._owner
        if owner is None:
            return self._given_state
        target = next((i for i, x in enumerate(owner.sets) if x is self), None)
        return self._given_state if target is None else set_state(owner.coverage, target, self.n_rows)

    @property
    def pieces(self) -> tuple:
        """Where the set's rows are, in order: one :class:`Piece` per reply
        and leaf, each a range of rows of a segment."""
        return self._rows.pieces

    @property
    def segments(self) -> tuple:
        """The set's pieces (the name earlier versions gave them, when each
        reply was a segment of its own)."""
        return self._rows.pieces

    def __repr__(self) -> str:
        return f"ResultSet({self.target.product}, {self.target.level.name}, rows={self.n_rows}, state={self.state})"

    def _release(self) -> None:
        """Let go of the rows, the fragments' rows and the features (the
        result that holds the set was closed and released): the counts
        stay, so the set still says what it held; reading raises through
        the result."""
        n = self._rows.n_rows
        self._rows = _Rows(())
        self._rows.n_rows = n
        for f in self.fragments:
            f._release()
        self._geoid_cache = None
        if self.geometry is not None:
            self.geometry._release()

    def _read(self) -> Any:
        """Guard one read: the owning result cannot release its storage
        until the read ends, and a closed result refuses it."""
        return _reading_of(self._owner)

    def _check(self) -> None:
        if self.columns is None:
            raise _bad("This result set's columns were never learned; it has no rows to read.")

    def _geoids(self) -> list:
        if self._geoid_cache is None:
            if self._geoid_column is None:
                self._geoid_cache = [None] * self.n_rows
            else:
                self._geoid_cache = list(self.column(self._geoid_column))
        return self._geoid_cache

    def geoid(self, row: int) -> Optional[str]:
        with self._read():
            self._check()
            row = _int_arg(row, "row")
            if row >= self.n_rows:
                raise _bad(f"Row {row:d} is out of range ({self.n_rows:d} rows).", row)
            if self._geoid_column is None:
                return None
            seg, r = self._rows.locate(row)
            return seg.columns[self._geoid_column].cells(r, r + 1)[0]

    def _kinds(self, chosen: list, typed: bool) -> list:
        return [self.columns[j].effective_type if typed else None for j in chosen]

    def page(self, start: int, stop: int, *, columns: Any = None, typed: bool = False) -> Page:
        with self._read():
            self._check()
            a, b = _clip(start, stop, self.n_rows)
            chosen = _select(self.columns, columns)
            kinds = self._kinds(chosen, typed)
            data: list = [[] for _ in chosen]
            for seg, x, y in self._rows.spans(a, b):
                for k, j in enumerate(chosen):
                    data[k].extend(_read(seg, j, x, y, kinds[k]))
            rows = tuple(zip(*data)) if chosen else ((),) * (b - a)
            return Page(start=a, stop=b, columns=tuple(self.columns[j] for j in chosen), rows=rows)

    def column(self, which: Any, start: int = 0, stop: Optional[int] = None, *, typed: bool = False) -> tuple:
        with self._read():
            self._check()
            j = _one_column(self.columns, which)
            a, b = _clip(start, stop, self.n_rows)
            kind = self.columns[j].effective_type if typed else None
            out: list = []
            for seg, x, y in self._rows.spans(a, b):
                out.extend(_read(seg, j, x, y, kind))
            return tuple(out)

    @property
    def schema_learned(self) -> bool:
        """False only when the columns were never learned (``columns`` is
        None and every read raises); a learned schema with no rows is True
        with ``n_rows == 0``."""
        return self.columns is not None

    def batches(self, size: int = 10_000, *, columns: Any = None, typed: bool = False) -> Iterator[Page]:
        with self._read():
            self._check()
        size = _batch_size(size)
        columns = _columns_arg(columns)
        _select(self.columns, columns)
        for start in range(0, self.n_rows, size):
            yield self.page(start, start + size, columns=columns, typed=typed)


#: The column metadata a view compares across the sets it stacks.
_METADATA = ("role", "label", "concept", "group", "declared_type", "attribute_of", "value_labels")


def _context_names(data_names: set) -> list:
    out = []
    for name in CONTEXT_COLUMNS:
        candidate = name
        if candidate in data_names:
            candidate = name + "_ctx"
            while candidate in data_names:
                candidate += "_"
        out.append(candidate)
    return out


class StoredView:
    """Several result sets read as one table. Implements
    :class:`~cendat.contracts.TableView`.

    The columns are the context columns ``product``, ``vintage``, ``sumlev``
    and ``desc`` (renamed with ``_ctx`` if a data column already has the
    name), then the union of the sets' columns by name and occurrence, in
    first-seen order. A column whose effective type differs between sets is
    text here; a set that lacks a column reads as ``None`` in it.

    Telling things apart: a ``None`` cell is a genuine null where
    :meth:`present` is True and an absent column where it is False; a set
    whose schema was never learned contributes no rows and is listed in
    :attr:`unlearned_sets`; a set with a schema and no rows contributes no
    rows and is not. Where the stacked sets disagree about a column's
    metadata (label, concept, group, declared type, attribute, value
    labels, role), the view's column names the fields in ``conflicts`` and
    leaves them empty; :meth:`column_sources` gives each set's own column.
    """

    def __init__(self, sets: Sequence[StoredSet], indices: Sequence[int]) -> None:
        self._sets = [s for s in sets]
        self._indices = list(indices)
        keys: list = []
        first: dict = {}
        types: dict = {}
        conflicts: dict = {}
        for s in self._sets:
            for c in s.columns or ():
                key = (c.name, c.occurrence)
                if key not in first:
                    keys.append(key)
                    first[key] = c
                    types[key] = {c.effective_type}
                    conflicts[key] = set()
                else:
                    types[key].add(c.effective_type)
                    f = first[key]
                    conflicts[key].update(name for name in _METADATA if getattr(c, name) != getattr(f, name))
        names = _context_names({k[0] for k in keys})
        cols = [
            Column(index=0, name=names[0], role="context", effective_type="string"),
            Column(index=1, name=names[1], role="context", declared_type="int", effective_type="int"),
            Column(index=2, name=names[2], role="context", effective_type="string"),
            Column(index=3, name=names[3], role="context", effective_type="string"),
        ]
        for key in keys:
            c = first[key]
            effective = c.effective_type if len(types[key]) == 1 else "string"
            differ = conflicts[key]

            def kept(name: str, empty: Any = None) -> Any:
                return empty if name in differ else getattr(c, name)

            cols.append(
                Column(
                    index=len(cols),
                    name=c.name,
                    occurrence=c.occurrence,
                    role=c.role,
                    label=kept("label"),
                    concept=kept("concept"),
                    group=kept("group"),
                    declared_type=kept("declared_type"),
                    effective_type=effective,
                    attribute_of=kept("attribute_of"),
                    value_labels=kept("value_labels", ()),
                    conflicts=tuple(differ),
                )
            )
        self.columns = tuple(cols)
        self.unlearned_sets = tuple(i for i, s in zip(self._indices, self._sets) if s.columns is None)
        # For each set, where each view column is found in it (None: absent).
        self._maps = []
        self._context = []
        for s in self._sets:
            own = {(c.name, c.occurrence): c.index for c in s.columns or ()}
            self._maps.append([own.get(k) for k in keys])
            t = s.target
            self._context.append((t.product.dataset, t.product.vintage, t.level.sumlev, t.level.name))
        starts = [0]
        for s in self._sets:
            starts.append(starts[-1] + s.n_rows)
        self._starts = starts
        self.n_rows = starts[-1]

    def __repr__(self) -> str:
        return f"TableView(sets={self._indices}, rows={self.n_rows}, columns={len(self.columns)})"

    @property
    def set_indices(self) -> tuple:
        """The result sets the view stacks, in order."""
        return tuple(self._indices)

    @property
    def set_states(self) -> tuple:
        """The state of each stacked set (``data``, ``empty``, ``partial``
        or ``unresolved``), in order."""
        return tuple(s.state for s in self._sets)

    def to_records(self, *, typed: bool = True, context: bool = True, allow_incomplete: bool = False) -> Iterator[dict]:
        """One dictionary per row (rules in :mod:`cendat.contracts.convert`)."""
        from .export import records

        owner = self._sets[0]._owner if self._sets else None
        return records(owner, self, typed=typed, context=context, allow_incomplete=allow_incomplete)

    def to_csv(self, path: Any, *, typed: bool = True, context: bool = True, spreadsheet_safe: bool = False,
               allow_incomplete: bool = False, cancel: Any = None) -> Any:
        """Write the rows to ``path`` as CSV, atomically (rules in
        :mod:`cendat.contracts.convert`)."""
        from .export import write_csv

        owner = self._sets[0]._owner if self._sets else None
        return write_csv(owner, self, path, typed=typed, context=context, spreadsheet_safe=spreadsheet_safe,
                         allow_incomplete=allow_incomplete, cancel=cancel)

    def row_id(self, row: int) -> tuple:
        row = _int_arg(row, "row")
        if row >= self.n_rows:
            raise _bad(f"Row {row:d} is out of range ({self.n_rows:d} rows).", row)
        k = bisect.bisect_right(self._starts, row) - 1
        return (self._indices[k], row - self._starts[k])

    def _cells(self, k: int, j: int, a: int, b: int, typed: bool) -> list:
        """Rows ``a`` to ``b`` of view column ``j`` from set position ``k``."""
        if j < 4:
            value = self._context[k][j]
            if j == 1 and not typed:
                value = str(value)
            return [value] * (b - a)
        s = self._sets[k]
        src = self._maps[k][j - 4]
        if src is None:
            return [None] * (b - a)
        kind = self.columns[j].effective_type if typed else None
        out: list = []
        for seg, x, y in s._rows.spans(a, b):
            out.extend(_read(seg, src, x, y, kind))
        return out

    def page(self, start: int, stop: int, *, columns: Any = None, typed: bool = False) -> Page:
        with contextlib.ExitStack() as guards:
            for s in self._sets:
                guards.enter_context(s._read())
            return self._page(start, stop, columns, typed)

    def _page(self, start: int, stop: int, columns: Any, typed: bool) -> Page:
        a, b = _clip(start, stop, self.n_rows)
        chosen = _select(self.columns, columns)
        data: list = [[] for _ in chosen]
        k = bisect.bisect_right(self._starts, a) - 1 if a < self.n_rows else len(self._sets)
        row = a
        while row < b and k < len(self._sets):
            base = self._starts[k]
            x, y = row - base, min(b, self._starts[k + 1]) - base
            if y > x:
                for i, j in enumerate(chosen):
                    data[i].extend(self._cells(k, j, x, y, typed))
            row = base + y
            k += 1
        rows = tuple(zip(*data)) if chosen else ((),) * (b - a)
        return Page(start=a, stop=b, columns=tuple(self.columns[j] for j in chosen), rows=rows)

    def column(self, which: Any, start: int = 0, stop: Optional[int] = None, *, typed: bool = False) -> tuple:
        j = _one_column(self.columns, which)
        page = self.page(start, stop, columns=[j], typed=typed)
        return tuple(r[0] for r in page.rows)

    def column_sources(self, which: Any) -> tuple:
        """For a data column: ``(set index, that set's own column or None)``
        per stacked set, None where the set lacks the column. A context
        column is every set's own: ``(set index, None)`` throughout."""
        j = _one_column(self.columns, which)
        if j < 4:
            return tuple((i, None) for i in self._indices)
        out = []
        for i, s, m in zip(self._indices, self._sets, self._maps):
            src = m[j - 4]
            out.append((i, None if src is None else s.columns[src]))
        return tuple(out)

    def present(self, which: Any, start: int = 0, stop: Optional[int] = None) -> tuple:
        """Per row from ``start`` to ``stop`` (clipped as :meth:`page`
        clips), whether the row's set has the column: a ``None`` cell where
        this is False is an absent column, not a null."""
        j = _one_column(self.columns, which)
        a, b = _clip(start, stop, self.n_rows)
        out: list = []
        k = bisect.bisect_right(self._starts, a) - 1 if a < self.n_rows else len(self._sets)
        row = a
        while row < b and k < len(self._sets):
            y = min(b, self._starts[k + 1])
            has = j < 4 or self._maps[k][j - 4] is not None
            out.extend([has] * (y - row))
            row = y
            k += 1
        return tuple(out)

    def batches(self, size: int = 10_000, *, columns: Any = None, typed: bool = False) -> Iterator[Page]:
        size = _batch_size(size)
        columns = _columns_arg(columns)
        _select(self.columns, columns)
        for start in range(0, self.n_rows, size):
            yield self.page(start, start + size, columns=columns, typed=typed)


# --------------------------------------------------------------------------
# Effective types
# --------------------------------------------------------------------------


def effective_columns(columns: tuple, segments: Sequence) -> tuple:
    """The columns with their effective types, and the notices for columns
    that fell back to text: ``(columns, ((name, bad cells), ...))``.

    A declared ``int`` or ``float`` measure in which some non-null cell does
    not parse (or is not finite, or overflows 64 bits) is text for the set.
    Geography codes, ``NAME`` and ``GEO_ID`` are always text.
    """
    out = []
    fallbacks = []
    for c in columns:
        declared = c.declared_type
        effective = "string"
        if c.role == "measure" and declared in ("int", "float"):
            bad = sum(seg.type_errors(c.index, declared) for seg in segments)
            if bad:
                fallbacks.append((c.name, bad))
            else:
                effective = declared
        if effective != c.effective_type:
            c = Column(
                index=c.index,
                name=c.name,
                occurrence=c.occurrence,
                role=c.role,
                label=c.label,
                concept=c.concept,
                group=c.group,
                declared_type=c.declared_type,
                effective_type=effective,
                attribute_of=c.attribute_of,
                value_labels=c.value_labels,
            )
        out.append(c)
    return tuple(out), tuple(fallbacks)


# --------------------------------------------------------------------------
# Result
# --------------------------------------------------------------------------


def _closed_error(message: str = "This result has been closed; its rows can no longer be read.") -> RunStateError:
    return RunStateError(Issue(code="run.bad_state", message=message))


class ResultLease:
    """A run's hold on the rows of a stored result it reuses (a retry and
    its parent).

    While a lease is held, the result's storage stays valid even if the
    result is closed: :meth:`StoredResult.close` takes effect for its caller
    at once (reads through the result raise), and the storage is released
    when the last lease and the last read in progress have ended. A lease is
    released once, by :meth:`release`; reading through a released lease
    raises ``RunStateError``. This is the only way an engine reads a parent
    result's storage.
    """

    def __init__(self, result: "StoredResult") -> None:
        self._result = result
        self._lock = threading.Lock()
        self._active = True

    def __repr__(self) -> str:
        return f"ResultLease({self._result.run_id}, active={self._active})"

    @property
    def active(self) -> bool:
        return self._active

    def _check(self) -> "StoredResult":
        if not self._active:
            raise _closed_error("This lease on a result has been released.")
        return self._result

    @property
    def run_id(self) -> str:
        return self._result.run_id

    def columns(self, i: int) -> Optional[tuple]:
        """The columns of set ``i`` (None when never learned)."""
        return self._check().sets[i].columns

    def segments_of(self, partition: str) -> tuple:
        """The pieces holding one leaf partition's rows, in row order."""
        return self._check()._segments_of(partition)

    def fragments(self) -> tuple:
        """Every fragment of the result, set by set."""
        result = self._check()
        return tuple(f for s in result.sets for f in s.fragments)

    def fragment_rows(self, fragment: StoredFragment) -> tuple:
        """``(column names, rows)`` of one of the result's fragments."""
        result = self._check()
        with result._reading(leased=True):
            return fragment._contents()

    def features(self, i: int) -> Optional[dict]:
        """Set ``i``'s features by identifier, or None when it holds none."""
        geometry = self._check().sets[i].geometry
        if geometry is None:
            return None
        return {f.geoid: f for f in geometry.features()}

    @property
    def holders(self) -> tuple:
        """What keeps the result's storage alive; a result that shares these
        rows takes its own hold on each."""
        return self._check().holders

    def release(self) -> None:
        """End the lease. Safe to repeat."""
        with self._lock:
            if not self._active:
                return
            self._active = False
        self._result._end_use("_leases")


class Leasable(abc.ABC):
    """What an engine needs of a result in order to retry it: a lease on its
    stored rows. :class:`StoredResult` is one."""

    @abc.abstractmethod
    def lease(self) -> ResultLease:
        """A new lease on the result's rows; ``RunStateError`` once the
        result has been closed."""


def lease_result(result: Any) -> ResultLease:
    """A lease on ``result``'s rows, for a retry. A result that does not
    offer one is refused with ``RunStateError`` (``retry.incompatible``)."""
    if not isinstance(result, Leasable):
        raise RunStateError(
            Issue(
                code="retry.incompatible",
                message="This result does not share its rows with the engine, so it cannot be retried; run its query again instead.",
            )
        )
    lease = result.lease()
    if not isinstance(lease, ResultLease):  # pragma: no cover - a broken Leasable
        raise TypeError("lease() returns a ResultLease")
    return lease


class StoredResult(Leasable):
    """What a run returns: one set per target, with its coverage. Implements
    :class:`~cendat.contracts.Result`.

    ``policy_version`` and ``capability_version`` record what made it, so a
    retry by an incompatible engine can be refused. A result loaded from an
    archive reads its rows from the archive's files until :meth:`close`.

    Reads and :meth:`close` are synchronized: a read in progress keeps the
    storage valid until it returns, and a read that starts after ``close()``
    raises ``RunStateError``. A retry holds a :class:`ResultLease` on its
    parent from before ``retry()`` returns until it ends, so closing the
    parent never breaks it.
    """

    def __init__(
        self,
        *,
        run_id: str,
        parent_run_id: Optional[str],
        query: Any,
        plan_digest: Optional[str],
        catalog_generation: int,
        started_at: Any,
        finished_at: Any,
        sets: tuple,
        coverage: Any,
        failures: tuple = (),
        notices: tuple = (),
        policy_version: int = 1,
        capability_version: int = 0,
        holders: tuple = (),
        policy: Any = None,
        resolution: Any = None,
    ) -> None:
        self.run_id = run_id
        self.parent_run_id = parent_run_id
        self.query = query
        self.plan_digest = plan_digest
        self.catalog_generation = catalog_generation
        self.started_at = started_at
        self.finished_at = finished_at
        self.sets = tuple(sets)
        self.coverage = coverage
        self.failures = tuple(failures)
        self.notices = tuple(notices)
        self.policy_version = policy_version
        self.capability_version = capability_version
        #: The planner policy the result's plan was made by (a retry keeps
        #: it unless given another); its version is ``policy_version``.
        self.policy = policy if policy is not None else PlanPolicy(version=policy_version)
        if self.policy.version != policy_version:
            raise ValueError("a result's policy has the result's policy version")
        #: What the resolver saw (:class:`~cendat.contracts.Resolution`), so
        #: what the query owes can be computed again; None for a result
        #: built without it.
        self.resolution = resolution
        self._lock = threading.Lock()
        self._closed = False  # closed for its callers
        self._released = False  # its storage has been released
        self._readers = 0
        self._leases = 0
        for s in self.sets:
            s._owner = self
            s.fragments = tuple(f._bind(self) for f in s.fragments)
        self._holders = list(holders)
        for h in self._holders:
            h.acquire()
        #: The pieces of each leaf partition, built on first use.
        self._segment_index: Optional[dict] = None

    # -- state ---------------------------------------------------------------

    @property
    def complete(self) -> bool:
        return self.coverage.complete

    @property
    def data_complete(self) -> bool:
        return self.coverage.data_complete

    @property
    def closed(self) -> bool:
        return self._closed

    def _check_open(self) -> None:
        if self._closed:
            raise _closed_error()

    @contextlib.contextmanager
    def _reading(self, *, leased: bool = False) -> Iterator[None]:
        """Guard one read of the stored rows. ``leased``: the reader holds a
        lease, so the caller's ``close()`` does not refuse it."""
        with self._lock:
            if self._released or (self._closed and not leased):
                raise _closed_error()
            self._readers += 1
        try:
            yield
        finally:
            self._end_use("_readers")

    def _end_use(self, counter: str) -> None:
        with self._lock:
            setattr(self, counter, getattr(self, counter) - 1)
            holders = self._take_holders()
        for h in holders:
            h.release()

    def _take_holders(self) -> list:
        """Called with the lock held: the holders to release now, if the
        result is closed and nothing reads or leases it any more."""
        if self._closed and not self._released and self._readers == 0 and self._leases == 0:
            self._released = True
            holders, self._holders = self._holders, []
            # Nothing reads or leases the rows any more: let go of them, so
            # that a closed result kept by the caller holds no memory and
            # ``retained_bytes`` (0) is true. Rows shared with a retry stay
            # alive through the retry's own pieces.
            self._segment_index = None
            for s in self.sets:
                s._release()
            return holders
        return []

    def lease(self) -> ResultLease:
        with self._lock:
            if self._closed or self._released:
                raise _closed_error("This result has been closed; it can no longer be retried.")
            self._leases += 1
        return ResultLease(self)

    def close(self) -> None:
        """Close the result for its callers: reading rows afterwards raises
        ``RunStateError``. The files a loaded result reads from (and the
        files of any result whose rows it shares) are released at once, or,
        while a read is in progress or a retry holds a lease on it, when the
        last of those ends. Safe to repeat and to call from any thread."""
        with self._lock:
            self._closed = True
            holders = self._take_holders()
        for h in holders:
            h.release()

    def __enter__(self) -> "StoredResult":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def retry_eligibility(self) -> RetryEligibility:
        """Whether a retry can help, for each unresolved partition and for
        the result as a whole (:func:`cendat.contracts.retry_eligibility`):
        ``yes``, ``after_new_key`` or ``no`` with the reason. An engine's
        retry acts on this same answer."""
        return retry_eligibility(self.coverage)

    def raise_for_incomplete(self, *, geometry: bool = True) -> "StoredResult":
        """Return the result, or raise ``IncompleteResultError`` (with the
        result on it) when anything is missing: data or, unless
        ``geometry=False``, boundaries."""
        missing = not self.complete if geometry else not self.data_complete
        if missing:
            summary = self.coverage.summary()
            parts = []
            if summary.unresolved:
                parts.append(f"{summary.unresolved} partition(s) without data")
            if geometry and summary.geometry_unresolved:
                parts.append(f"{summary.rows_without_geometry} row(s) without boundaries")
            raise IncompleteResultError(
                Issue(code="result.incomplete", message="The result is incomplete: " + ", ".join(parts or ["something is missing"]) + "."),
                result=self,
            )
        return self

    # -- sets ----------------------------------------------------------------

    def __len__(self) -> int:
        return len(self.sets)

    def __getitem__(self, i: int) -> StoredSet:
        return self.sets[i]

    def __iter__(self) -> Iterator[StoredSet]:
        return iter(self.sets)

    @property
    def column_names(self) -> tuple:
        return tuple(dict.fromkeys(c.name for s in self.sets for c in s.columns or ()))

    def view(self, sets: Optional[Sequence[int]] = None) -> StoredView:
        self._check_open()
        if sets is None:
            indices = list(range(len(self.sets)))
        else:
            if isinstance(sets, (str, bytes)) or not hasattr(sets, "__iter__"):
                raise _bad("sets is a sequence of set indices.", sets)
            indices = list(sets)
            for i in indices:
                if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(self.sets):
                    raise _bad(f"Set index {quoted(i)} is out of range (0 to {len(self.sets) - 1}).", i)
            if len(set(indices)) != len(indices):
                raise _bad("A set appears twice in the view.", indices)
        return StoredView([self.sets[i] for i in indices], indices)

    def segments_of(self, partition: str) -> tuple:
        """The pieces holding one leaf partition's rows, in row order."""
        return self._segments_of(partition)

    def _segments_of(self, partition: str) -> tuple:
        index = self._segment_index
        if index is None:
            index = {}
            for s in self.sets:
                for seg in s.segments:
                    index.setdefault(seg.partition, []).append(seg)
            index = self._segment_index = {k: tuple(v) for k, v in index.items()}
        return index.get(partition, ())

    def fragments_of(self, partition: str) -> tuple:
        return tuple(f for s in self.sets for f in s.fragments if f.partition == partition)

    @property
    def holders(self) -> tuple:
        """What keeps the storage alive, until it is released."""
        with self._lock:
            return tuple(self._holders)

    @property
    def retained_bytes(self) -> int:
        """The bytes of memory the rows hold now: also while a closed result
        is kept by a lease, and 0 once the storage is released. Never
        raises."""
        with self._lock:
            if self._released:
                return 0
            self._readers += 1
        try:
            seen: set = set()
            total = 0
            for s in self.sets:
                total += s._rows.nbytes
                for seg in s._rows.segments:
                    if id(seg) not in seen:
                        seen.add(id(seg))
                        total += seg.nbytes
            return total
        finally:
            self._end_use("_readers")

    # -- conversions and exports -------------------------------------------

    def to_records(self, *, typed: bool = True, context: bool = True, sets: Optional[Sequence[int]] = None,
                   allow_incomplete: bool = False) -> Iterator[dict]:
        """One dictionary per row of the chosen sets (rules in
        :mod:`cendat.contracts.convert`)."""
        from .export import records

        return records(self, self.view(sets), typed=typed, context=context, allow_incomplete=allow_incomplete)

    def to_csv(self, path: Any, *, typed: bool = True, context: bool = True, sets: Optional[Sequence[int]] = None,
               spreadsheet_safe: bool = False, allow_incomplete: bool = False, cancel: Any = None) -> Any:
        """Write the chosen sets' rows to ``path`` as CSV, atomically (rules
        in :mod:`cendat.contracts.convert`)."""
        from .export import write_csv

        return write_csv(self, self.view(sets), path, typed=typed, context=context, spreadsheet_safe=spreadsheet_safe,
                         allow_incomplete=allow_incomplete, cancel=cancel)

    def to_polars(self, *, concat: Any = False, typed: bool = True, schema_overrides: Any = None, context: bool = True,
                  sentinels: str = "keep", sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False) -> Any:
        raise not_available("Result.to_polars()")

    def to_pandas(self, *, concat: Any = False, typed: bool = True, dtypes: Any = None, context: bool = True,
                  sentinels: str = "keep", sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False) -> Any:
        raise not_available("Result.to_pandas()")

    def to_geopandas(self, *, concat: Any = True, how: str = "left", typed: bool = True, dtypes: Any = None,
                     context: bool = True, sentinels: str = "keep", sets: Optional[Sequence[int]] = None,
                     allow_incomplete: bool = False) -> Any:
        raise not_available("Result.to_geopandas()")

    def tabulate(self, *variables: str, strat_by: Optional[str] = None, weight_var: Optional[str] = None,
                 weight_div: Optional[float] = None, where: Any = None, logic: str = "all", digits: int = 1,
                 sets: Optional[Sequence[int]] = None) -> Any:
        raise not_available("Result.tabulate()")

    # -- saving --------------------------------------------------------------

    def save(self, folder: Any, *, overwrite: bool = False, app_files: Any = None) -> Any:
        """Save the result (:func:`cendat.engine.archive.save_result`);
        ``app_files`` are a front end's own files, never interpreted and
        never searched for a key."""
        from .archive import save_result

        return save_result(self, folder, overwrite=overwrite, app_files=app_files)

    def estimate_archive_bytes(self) -> int:
        from .archive import estimate_archive_bytes

        return estimate_archive_bytes(self)

    def __repr__(self) -> str:
        s = self.coverage.summary()
        state = "complete" if self.complete else "incomplete"
        rows = sum(x.n_rows for x in self.sets)
        return f"Result({self.run_id}, {len(self.sets)} set(s), {rows} row(s), {state}, {s.unresolved} unresolved)"
