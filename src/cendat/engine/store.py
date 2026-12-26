"""Result storage: how rows are held, and the readers that implement the
contract's result interfaces.

Internal to engines: segments, encoders, the stored-result classes and
leases may change without notice. Front ends read results through the
interfaces of :mod:`cendat.contracts` (re-exported by
:mod:`cendat.engine`).

Rows are stored by column in :class:`Segment` objects, many replies to a
segment. A reply's rows are written a batch at a time as :class:`Block`
objects, every column's UTF-8 text with an end offset per cell, each block
exactly as large as its rows: the plain form, which needs no workspace
beyond the rows themselves, and the form rows are reserved in before they
are written. Blocks go to segments of at most :data:`SEGMENT_ROWS` rows
and :data:`SEGMENT_BYTES` bytes; a full segment is sealed (and so is every
open one when its result is published): each column is then encoded, read
:data:`SEAL_ROWS` rows at a time, in the smallest of three layouts
(measured by ``benchmarks/storage_layouts.py``), when the workspace for it
is free and the encoded segment is no larger, else the blocks stay as they
are, read-only. An encoded segment is one block of bytes complete in itself
(:mod:`cendat.engine.blocks`), its columns one after another:

* :class:`DictColumn`: a table of the distinct values and one small integer
  per row, for columns with few distinct values (codes, annotations,
  sentinels, nulls);
* :class:`IntColumn`: 32- or 64-bit integers, for columns whose every
  non-null cell is an integer written in its one canonical form, so the
  text read back is exactly the text received;
* :class:`TextColumn`: the UTF-8 text of every cell, end to end, with the end
  offset of each cell (a high bit marks a null).

A reply's rows reach a segment through :class:`StagedRows`: written there
a batch at a time, where nothing else can see them, and made pieces in one
step (:meth:`SegmentBuilder.commit`) once every check of the reply has
passed, or let go. :func:`retained_of` counts the storage charged to the
run, from staged rows to a result loaded from disk. :func:`held_bytes` uses
the same count and adds the ledger, notices and indexes built on demand.

Where a leaf's rows are is an index: a :class:`Piece` per reply (and leaf)
and segment, naming a segment and the range of its rows that hold them. A
set is its pieces in the ledger's order of leaves, then the reply's order,
whatever order the replies arrived in. Cells read back are ``str`` or
``None`` exactly as received. The archive writes the same blocks to disk and
reads them back, into memory or from the file each time they are asked for;
a reader cannot tell which. Everything else reads rows through :class:`StoredSet`,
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
import contextvars
import dataclasses
import functools
import itertools
import math
import random
import re
import sys
import threading
import time
from array import array
from collections.abc import Mapping
from typing import Any, Callable, Iterable, Iterator, Optional, Sequence

from cendat.contracts import (
    MAX_POSITIONS,
    Column,
    ConversionError,
    Feature,
    IncompleteResultError,
    Issue,
    OperationCancelled,
    OrderKey,
    Page,
    PlanPolicy,
    PositionPage,
    QueryError,
    QueryFileError,
    RetryEligibility,
    RunStateError,
    fragment_id,
)
from cendat.contracts.ids import is_code
from cendat.contracts.errors import describe_value, quoted, shown_text
from cendat.contracts.convert import not_available
from cendat.contracts.retry import retry_eligibility

from . import backend as _backend
from .blockcache import BlockCache
from .permit import aside, step, stepped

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
# What storage costs
# --------------------------------------------------------------------------


#: What one block of rows (:class:`Block`) costs beyond its text and end
#: offsets: the block, the headers of its two buffers, and its place in its
#: segment's lists of blocks and of first rows.
BLOCK_BYTES = 160
#: What one column of a segment costs beyond its buffers, whatever its form:
#: the column, the headers of its buffers and the read-only view of each.
COLUMN_BYTES = 384
#: What a segment costs beyond its columns: the segment and its tuple of
#: columns.
SEGMENT_FIXED = 256
#: The memory one :class:`Piece` of the index takes: the piece, its place in
#: its set's tuple of pieces and in the index of spans the set reads by
#: (:class:`_Rows`). The optional partition lookup is counted separately.
PIECE_BYTES = 256
#: What a fragment costs beyond its segment: the fragment and its columns.
FRAGMENT_BYTES = 256
#: What one boundary feature costs beyond its two texts: the
#: feature, its bounds, its entry in its set's map of features and the two
#: text objects.
FEATURE_BYTES = 384
#: The scratch of encoding one block of one column (its cells as Python
#: text, and a block of numbers or codes), whatever the table.
SEAL_SCRATCH = 1024 * 1024
#: A block whose text reaches this many bytes has 64-bit end offsets, so a
#: segment of blocks of 32-bit offsets never holds 2 GiB of text in a column.
_BLOCK_WIDE = 1 << 30


#: What one distinct value of a dictionary column costs beyond its text:
#: its place in the tuple of values (8 bytes) and a text object (56).
VALUE_BYTES = 64


def _text_bytes(text: str) -> int:
    """One, two or four bytes per character of a Python string, determined
    by its widest character. Dictionary sizing calls this once per distinct
    text per sizing pass. Packed text buffers count their actual bytes."""
    if text.isascii():
        return len(text)
    widest = ord(max(text))
    width = 1 if widest <= 0xff else 2 if widest <= 0xffff else 4
    return len(text) * width


def _value_bytes(value: Any) -> int:
    """What one distinct value of a dictionary column takes: its place in
    the tuple of values alone for null, else :data:`VALUE_BYTES` plus the
    character data.
    A function of the data alone, the same on every Python and platform."""
    return 8 if value is None else VALUE_BYTES + _text_bytes(value)


def feature_bytes(feature: Any) -> int:
    """What one boundary feature held by a result takes: a fixed
    :data:`FEATURE_BYTES` and the characters of its identifier and GeoJSON.
    A function of the data alone, the same on every Python and platform."""
    return FEATURE_BYTES + _text_bytes(feature.geoid) + _text_bytes(feature.geojson)


# --------------------------------------------------------------------------
# Column encodings
# --------------------------------------------------------------------------


def _bad_count(column: Any, kind: str, start: int, stop: int) -> int:
    """How many non-null cells of rows ``start`` to ``stop`` of ``column``
    do not parse as ``kind``, read :data:`SEAL_ROWS` rows at a time."""
    check = _PARSERS[kind]
    bad = 0
    for a in stepped(range(start, stop, SEAL_ROWS), STEP_ROWS // SEAL_ROWS):
        bad += sum(1 for c in column.cells(a, min(stop, a + SEAL_ROWS)) if c is not None and not check(c))
    return bad


#: What :func:`_misfit` says of a cell that is not a 64-bit whole number:
#: a finite decimal number (it has a fractional part or an exponent), a
#: whole number too large for 64 bits, or not a number at all.
_DECIMAL, _OVERSIZED, _NOT_A_NUMBER = 0, 1, 2


def _misfit(text: str) -> int:
    """Which of :data:`_DECIMAL`, :data:`_OVERSIZED` or
    :data:`_NOT_A_NUMBER` a cell that is not a 64-bit whole number is."""
    if _INT_RE.fullmatch(text) is not None:
        return _OVERSIZED
    return _DECIMAL if parses_float(text) else _NOT_A_NUMBER


def _tally(misfits: Iterable, counts: list) -> None:
    for c in misfits:
        counts[_misfit(c)] += 1


#: A whole number written with at most this many characters is read
#: exactly as a float (it is below 2**53 in magnitude).
_EXACT_CHARS = 15


def _inexact(text: str) -> bool:
    """Whether ``text`` is a 64-bit whole number that a float does not hold
    exactly (``float(n) != n``)."""
    if len(text) <= _EXACT_CHARS or not parses_int(text):
        return False
    value = _int_value(text)
    return float(value) != value


def _inexact_count(column: Any, start: int, stop: int) -> int:
    """How many cells of rows ``start`` to ``stop`` of ``column`` are 64-bit
    whole numbers that a float does not hold exactly, read
    :data:`SEAL_ROWS` rows at a time."""
    n = 0
    for a in stepped(range(start, stop, SEAL_ROWS), STEP_ROWS // SEAL_ROWS):
        n += sum(1 for c in column.cells(a, min(stop, a + SEAL_ROWS)) if c is not None and _inexact(c))
    return n


def _misfit_count(column: Any, start: int, stop: int) -> tuple:
    """``(decimal, oversized, not a number)``: how many non-null cells of
    rows ``start`` to ``stop`` of ``column`` are not 64-bit whole numbers,
    by what they are (:func:`_misfit`), read :data:`SEAL_ROWS` rows at a
    time. Each cell is checked as a whole number once, as
    :func:`_bad_count` does; only a cell that fails is looked at again."""
    check = parses_int
    counts = [0, 0, 0]
    for a in stepped(range(start, stop, SEAL_ROWS), STEP_ROWS // SEAL_ROWS):
        misfits = [c for c in column.cells(a, min(stop, a + SEAL_ROWS)) if c is not None and not check(c)]
        if misfits:
            _tally(misfits, counts)
    return tuple(counts)


#: Whether several threads may read a sealed buffer through one view of it.
#: Not where the interpreter runs without its lock: there, threads that slice
#: the same view at the same time can leave it released, so that the column can
#: never be read again, or worse. (The lock may be turned on after the start,
#: never off.)
ONE_VIEW = bool(getattr(sys, "_is_gil_enabled", lambda: True)())


class Shared:
    """A sealed buffer of a column where one view will not do for every
    thread (:data:`ONE_VIEW`): :meth:`view` makes a read-only one for whoever
    asks. A column gives such a view each time it is asked for a buffer, so a
    method that uses one more than once takes it once."""

    __slots__ = ("_held",)

    def __init__(self, held: Any) -> None:
        self._held = held

    def view(self) -> memoryview:
        return memoryview(self._held).toreadonly()


class TextColumn:
    """Every cell's UTF-8 text end to end, and each cell's end offset. A null
    cell has the high bit of its end offset set and takes no bytes."""

    __slots__ = ("_ends", "_blob", "null_bit")
    kind = "text"

    def __init__(self, ends: Any, blob: Any, null_bit: int) -> None:
        self._ends = ends
        self._blob = blob
        self.null_bit = null_bit

    @property
    def ends(self) -> Any:
        held = self._ends
        return held.view() if isinstance(held, Shared) else held

    @property
    def blob(self) -> Any:
        held = self._blob
        return held.view() if isinstance(held, Shared) else held

    @classmethod
    def encode(cls, cells: Sequence) -> "TextColumn":
        """The cells as text and offsets (whatever form would be smaller)."""
        column = _encode_blocks(_one_column_blocks(cells), 0, len(cells), forms=("text",))
        return cls(column.ends, column.blob, column.null_bit)

    def __len__(self) -> int:
        return len(self.ends)

    def cells(self, start: int, stop: int) -> list:
        ends, blob, null = self.ends, self.blob, self.null_bit
        mask = null - 1
        prev = (ends[start - 1] & mask) if start else 0
        out = []
        append = out.append
        if stop - start > 8:
            # Decoded once; when every character is one byte (ASCII) the
            # offsets are character offsets, and each cell is a slice.
            last = ends[stop - 1] & mask
            text = str(blob[prev:last], "utf-8")
            if len(text) == last - prev:
                base = prev
                for e in ends[start:stop]:
                    if e & null:
                        append(None)
                    else:
                        append(text[prev - base:e - base])
                        prev = e
                return out
        for e in ends[start:stop]:
            if e & null:
                append(None)
                prev = e & mask
            else:
                append(str(blob[prev:e], "utf-8"))
                prev = e
        return out

    def one(self, r: int, kind: Optional[str] = None) -> Any:
        """The cell of row ``r``, as text (``kind`` is only for integers)."""
        ends = self.ends
        e = ends[r]
        if e & self.null_bit:
            return None
        return str(self.blob[(ends[r - 1] & (self.null_bit - 1)) if r else 0:e], "utf-8")

    def at(self, rows: Sequence) -> list:
        """The cells of ``rows`` (row numbers in any order), in that order."""
        ends, blob, null = self.ends, self.blob, self.null_bit
        mask = null - 1
        out = []
        append = out.append
        for r in rows:
            e = ends[r]
            if e & null:
                append(None)
            else:
                append(str(blob[(ends[r - 1] & mask) if r else 0:e], "utf-8"))
        return out

    def type_errors(self, kind: str, start: int = 0, stop: Optional[int] = None) -> int:
        return _bad_count(self, kind, start, len(self) if stop is None else stop)

    def int_misfits(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        return _misfit_count(self, start, len(self) if stop is None else stop)

    def inexact_ints(self, start: int = 0, stop: Optional[int] = None) -> int:
        return _inexact_count(self, start, len(self) if stop is None else stop)

    def bad_rows(self, kind: str, start: int = 0, stop: Optional[int] = None) -> array:
        """The rows from ``start`` to ``stop`` (the end) whose cell is not
        null and does not parse as ``kind``."""
        check = _PARSERS[kind]
        stop = len(self) if stop is None else stop
        return array("I", (i for i, c in enumerate(self.cells(start, stop), start) if c is not None and not check(c)))

    @property
    def nbytes(self) -> int:
        ends = self.ends
        return len(ends) * ends.itemsize + len(self.blob)

    def buffers(self) -> tuple:
        return (("ends", self.ends), ("blob", self.blob))


class DictColumn:
    """The distinct values (``None`` included when present) and, per row, the
    position of its value."""

    __slots__ = ("values", "_codes")
    kind = "dict"

    def __init__(self, values: tuple, codes: Any) -> None:
        self.values = values
        self._codes = codes

    @property
    def codes(self) -> Any:
        held = self._codes
        return held.view() if isinstance(held, Shared) else held

    def __len__(self) -> int:
        return len(self.codes)

    def cells(self, start: int, stop: int) -> list:
        values = self.values
        return [values[c] for c in self.codes[start:stop]]

    def at(self, rows: Sequence) -> list:
        values, codes = self.values, self.codes
        return [values[codes[r]] for r in rows]

    def one(self, r: int, kind: Optional[str] = None) -> Any:
        return self.values[self.codes[r]]

    def _bad_values(self, kind: str) -> set:
        check = _PARSERS[kind]
        return {i for i, v in enumerate(self.values) if v is not None and not check(v)}

    def type_errors(self, kind: str, start: int = 0, stop: Optional[int] = None) -> int:
        bad = self._bad_values(kind)
        if not bad:
            return 0
        return sum(1 for c in self.codes[start:stop] if c in bad)

    def int_misfits(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        values = self.values
        kinds = {i: _misfit(values[i]) for i in self._bad_values("int")}
        counts = [0, 0, 0]
        if kinds:
            for c in self.codes[start:stop]:
                k = kinds.get(c)
                if k is not None:
                    counts[k] += 1
        return tuple(counts)

    def inexact_ints(self, start: int = 0, stop: Optional[int] = None) -> int:
        values = self.values
        inexact = {i for i, v in enumerate(values) if v is not None and _inexact(v)}
        if not inexact:
            return 0
        return sum(1 for c in self.codes[start:stop] if c in inexact)

    def bad_rows(self, kind: str, start: int = 0, stop: Optional[int] = None) -> array:
        bad = self._bad_values(kind)
        if not bad:
            return array("I")
        return array("I", (i for i, c in enumerate(self.codes[start:stop], start) if c in bad))

    @property
    def nbytes(self) -> int:
        codes = self.codes
        return len(codes) * codes.itemsize + sum(map(_value_bytes, self.values))

    def buffers(self) -> tuple:
        return (("codes", self.codes),)


class IntColumn:
    """Integers whose text is canonical (``str(int(text)) == text``); the
    smallest value of the integer type stands for null."""

    __slots__ = ("_data", "null")
    kind = "int"

    def __init__(self, data: Any, null: int) -> None:
        self._data = data
        self.null = null

    @property
    def data(self) -> Any:
        held = self._data
        return held.view() if isinstance(held, Shared) else held

    def __len__(self) -> int:
        return len(self.data)

    def cells(self, start: int, stop: int) -> list:
        null = self.null
        return [None if v == null else str(v) for v in self.data[start:stop]]

    def ints(self, start: int, stop: int) -> list:
        null = self.null
        return [None if v == null else v for v in self.data[start:stop]]

    def at(self, rows: Sequence) -> list:
        null, data = self.null, self.data
        return [None if v == null else str(v) for v in map(data.__getitem__, rows)]

    def one(self, r: int, kind: Optional[str] = None) -> Any:
        """The cell of row ``r``: an int when ``kind`` is ``"int"``, else text."""
        v = self.data[r]
        if v == self.null:
            return None
        return v if kind == "int" else str(v)

    def ints_at(self, rows: Sequence) -> list:
        null, data = self.null, self.data
        return [None if v == null else v for v in map(data.__getitem__, rows)]

    def type_errors(self, kind: str, start: int = 0, stop: Optional[int] = None) -> int:
        return 0

    def int_misfits(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        return (0, 0, 0)

    def inexact_ints(self, start: int = 0, stop: Optional[int] = None) -> int:
        """How many values (rows ``start`` to ``stop``) a float does not
        hold exactly; 32-bit values always fit."""
        data = self.data
        if data.itemsize <= 4:
            return 0
        null = self.null
        return sum(1 for v in data[start:stop] if v != null and float(v) != v)

    def bad_rows(self, kind: str, start: int = 0, stop: Optional[int] = None) -> array:
        return array("I")

    @property
    def nbytes(self) -> int:
        data = self.data
        return len(data) * data.itemsize

    def buffers(self) -> tuple:
        return (("data", self.data),)


class Block:
    """One batch of rows of every column of a segment, in the plain form:
    the UTF-8 text of every cell, column after column, as one ``bytes``,
    and the end offset of each cell in that text (``n_rows * width`` of
    them, column after column) as the ``bytes`` of 32-bit unsigned integers
    (64-bit when the block's text reaches 1 GiB); a null's end has the high
    bit set and takes no text. Immutable, and exactly as large as its rows:
    rows are written a block at a time, so nothing grows by doubling."""

    __slots__ = ("n_rows", "width", "wide", "ends", "blob")

    def __init__(self, n_rows: int, width: int, wide: bool, ends: bytes, blob: bytes) -> None:
        self.n_rows = n_rows
        self.width = width
        self.wide = wide
        self.ends = ends
        self.blob = blob

    @staticmethod
    def size(n_rows: int, width: int, text: int) -> int:
        """The memory a block of ``n_rows`` rows of ``width`` columns and
        ``text`` bytes of text takes (:attr:`nbytes`)."""
        return text + n_rows * width * (8 if text >= _BLOCK_WIDE else 4) + BLOCK_BYTES

    @classmethod
    def of(cls, n_rows: int, cells: Sequence, parts: Sequence) -> "Block":
        """A block of ``n_rows`` rows: ``cells[j]`` is column ``j``'s cells
        (text or ``None``) and ``parts[j]`` their UTF-8 (``b""`` for a
        null)."""
        text = sum(sum(map(len, p)) for p in parts)
        wide = text >= _BLOCK_WIDE
        code, null = ("Q", NULL64) if wide else ("I", NULL32)
        offsets = array(code)
        base = 0
        for column, p in zip(cells, parts):
            start = len(offsets)
            offsets.extend(itertools.islice(itertools.accumulate(map(len, p), initial=base), 1, None))
            if n_rows:
                base = offsets[-1]
            if None in column:
                for i, c in enumerate(column):
                    if c is None:
                        offsets[start + i] |= null
        return cls(n_rows, len(parts), wide, offsets.tobytes(), b"".join(itertools.chain.from_iterable(parts)))

    @property
    def nbytes(self) -> int:
        return len(self.ends) + len(self.blob) + BLOCK_BYTES

    def _view(self) -> tuple:
        null = NULL64 if self.wide else NULL32
        return memoryview(self.ends).cast("Q" if self.wide else "I"), null

    def span(self, j: int) -> tuple:
        """``(start, stop)`` of column ``j``'s text in the block's text."""
        view, null = self._view()
        n = self.n_rows
        mask = null - 1
        start = (view[j * n - 1] & mask) if j else 0
        stop = (view[(j + 1) * n - 1] & mask) if n else start
        return start, stop

    def cells(self, j: int, a: int, b: int) -> list:
        """Rows ``a`` to ``b`` of column ``j``."""
        view, null = self._view()
        mask = null - 1
        lo = j * self.n_rows + a
        prev = (view[lo - 1] & mask) if lo else 0
        blob = self.blob
        out = []
        append = out.append
        for e in view[lo:j * self.n_rows + b]:
            if e & null:
                append(None)
                prev = e & mask
            else:
                append(str(blob[prev:e], "utf-8"))
                prev = e
        return out


class BlockColumn:
    """Column ``j`` of a segment held as blocks (:class:`Block`): the form a
    segment's rows are written in, and the plain form it keeps when no
    workspace is free to encode it. Reads as a :class:`TextColumn`."""

    __slots__ = ("blocks", "starts", "j")
    kind = "text"

    def __init__(self, blocks: Sequence, starts: Any, j: int) -> None:
        self.blocks = blocks
        self.starts = starts
        self.j = j

    def __len__(self) -> int:
        return self.starts[-1]

    def cells(self, start: int, stop: int) -> list:
        blocks, starts, j = self.blocks, self.starts, self.j
        out: list = []
        if start >= stop:
            return out
        k = bisect.bisect_right(starts, start) - 1
        while start < stop:
            base = starts[k]
            end = min(stop, starts[k + 1])
            out.extend(blocks[k].cells(j, start - base, end - base))
            start = end
            k += 1
        return out

    def one(self, r: int, kind: Optional[str] = None) -> Any:
        return self.at((r,))[0]

    def at(self, rows: Sequence) -> list:
        blocks, starts, j = self.blocks, self.starts, self.j
        out = []
        for r in rows:
            k = bisect.bisect_right(starts, r) - 1
            out.append(blocks[k].cells(j, r - starts[k], r - starts[k] + 1)[0])
        return out

    def type_errors(self, kind: str, start: int = 0, stop: Optional[int] = None) -> int:
        return _bad_count(self, kind, start, len(self) if stop is None else stop)

    def int_misfits(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        return _misfit_count(self, start, len(self) if stop is None else stop)

    def inexact_ints(self, start: int = 0, stop: Optional[int] = None) -> int:
        return _inexact_count(self, start, len(self) if stop is None else stop)

    def bad_rows(self, kind: str, start: int = 0, stop: Optional[int] = None) -> array:
        check = _PARSERS[kind]
        stop = len(self) if stop is None else stop
        return array("I", (i for i, c in enumerate(self.cells(start, stop), start) if c is not None and not check(c)))

    @property
    def nbytes(self) -> int:
        """Nothing of its own: the blocks are the segment's (:attr:`Segment.nbytes`)."""
        return 0

    def buffers(self) -> tuple:
        """The first rows of the blocks, and each block's offsets and text
        (``bytes``: immutable)."""
        out: list = [("starts", self.starts)]
        for block in self.blocks:
            out.append(("ends", block.ends))
            out.append(("blob", block.blob))
        return tuple(out)


def _one_column_blocks(cells: Sequence) -> list:
    """``cells`` as blocks of one column, :data:`SEAL_ROWS` rows each."""
    out = []
    for a in range(0, len(cells), SEAL_ROWS):
        part = cells[a:a + SEAL_ROWS]
        out.append(Block.of(len(part), [part], [_utf8(part)]))
    return out


def _utf8(cells: Sequence) -> list:
    """The UTF-8 of each cell (``b""`` for a null)."""
    return [b"" if c is None else c.encode("utf-8") for c in cells]


def _ints(cells: Sequence) -> Optional[tuple]:
    """``(numbers, low, high, any)`` when every non-null cell is a 64-bit
    integer written canonically (a null is :data:`INT64_NULL` in
    ``numbers``), else None."""
    present = [c for c in cells if c is not None]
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
    if not values:
        return array("q", [INT64_NULL]) * len(cells), INT64_MAX, INT64_MIN, False
    low, high = min(values), max(values)
    if low <= INT64_NULL or high > INT64_MAX:
        return None
    it = iter(values)
    return array("q", [INT64_NULL if c is None else next(it) for c in cells]), low, high, True


def _column_chunks(blocks: Sequence, j: int) -> Iterator[list]:
    """Column ``j``'s cells, in order, :data:`SEAL_ROWS` rows at a time or
    the rows of one block when it holds more: small blocks (a reply of a
    few rows each) are read together, so the work of a trial is not paid
    once a block."""
    out: list = []
    for b in blocks:
        out.extend(b.cells(j, 0, b.n_rows))
        if len(out) >= SEAL_ROWS:
            yield out
            out = []
    if out:
        yield out


def _encode_blocks(blocks: Sequence, j: int, n: int, forms: tuple = ("dict", "int", "text"), *,
                   step: Callable[[], None] = step, as_blocks: bool = False) -> Any:
    """Column ``j`` of ``blocks`` (``n`` rows in all) in the smallest of the
    ``forms``, read and written a bounded number of rows at a time
    (:func:`_column_chunks`): no more of the column is ever held as Python
    objects than :data:`SEAL_ROWS` rows, or one block when it holds more.

    A first pass reads the cells once, and builds, while each can
    still win, the dictionary's values and codes and the column as 64-bit
    integers; a trial stops as soon as it cannot be smaller than the text
    (or cannot be at all). The smallest form is then made: the dictionary
    or the integers from what the first pass built, the text and offsets
    by copying each block's text and offsets into place. Ties go to the
    dictionary, then the integers. ``step`` is called every
    :data:`STEP_ROWS` rows or so; what it raises ends the work, and nothing is
    left of it. ``as_blocks``: a column whose text is the smallest is given as
    the blocks it is in, for whoever writes it elsewhere."""
    text = text_bytes(blocks, j)
    wide = text >= NULL32 - 1
    text_size = text + n * (8 if wide else 4)
    values: Optional[dict] = {} if "dict" in forms else None
    cost = 0
    codes: Any = array("H", [0]) * n if values is not None else None
    numbers: Any = array("q", [0]) * n if "int" in forms else None
    low, high, present = INT64_MAX, INT64_MIN, False
    row = since = 0
    for cells in _column_chunks(blocks, j):
        if values is None and numbers is None:
            break
        m = len(cells)
        if values is not None:
            fresh = [v for v in dict.fromkeys(cells) if v not in values]
            for v in fresh:
                values[v] = len(values)
            cost += sum(map(_value_bytes, fresh))
            if len(values) > DICT_MAX or cost + n >= text_size:
                values = codes = None
            else:
                codes[row:row + m] = array("H", map(values.__getitem__, cells))
        if numbers is not None:
            got = _ints(cells)
            if got is None:
                numbers = None
            else:
                numbers[row:row + m] = got[0]
                low, high, present = min(low, got[1]), max(high, got[2]), present or got[3]
        row += m
        since += m
        if since >= STEP_ROWS:
            since = 0
            step()
    candidates = [(text_size, 2, "text")] if "text" in forms or as_blocks else []
    if values is not None:
        candidates.append((n * (1 if len(values) <= 256 else 2) + cost, 0, "dict"))
    if numbers is not None and present:
        candidates.append((n * (4 if INT32_NULL < low and high < (1 << 31) else 8), 1, "int"))
    kind = min(candidates)[2]
    if kind == "dict":
        assert values is not None
        if len(values) <= 256:
            codes = array("B", codes)
        return DictColumn(tuple(values), codes)
    if kind == "int":
        if INT32_NULL < low and high < (1 << 31):
            if INT64_NULL in numbers:
                small = array("i", [0]) * n
                for a in range(0, n, SEAL_ROWS):
                    small[a:a + SEAL_ROWS] = array("i", [INT32_NULL if v == INT64_NULL else v for v in numbers[a:a + SEAL_ROWS]])
                return IntColumn(small, INT32_NULL)
            return IntColumn(array("i", numbers), INT32_NULL)
        return IntColumn(numbers, INT64_NULL)
    values = codes = numbers = None
    if as_blocks:
        return BlockColumn(blocks, (0, *itertools.accumulate(b.n_rows for b in blocks)), j)
    return _text_of_blocks(blocks, j, n, wide)


def text_parts(blocks: Sequence, j: int, wide: bool) -> Iterator[tuple]:
    """Column ``j`` of ``blocks`` as one run of text and offsets, a block at
    a time: ``(offsets, text)`` per block, the offsets (an ``array`` of
    ``"Q"`` when ``wide``, else ``"I"``) continuing from the block before,
    the text a view of the block's. Writing them one after another gives
    the buffers of a :class:`TextColumn`."""
    code, null = ("Q", NULL64) if wide else ("I", NULL32)
    base = 0
    for b in blocks:
        m = b.n_rows
        view, bnull = b._view()
        start, stop = b.span(j)
        mine = view[j * m:(j + 1) * m]
        if bnull == null:
            # The null bit stays as it is when the same amount is added to
            # every offset (none passes the bit).
            ends = array(code, map((base - start).__add__, mine))
        else:
            bmask = bnull - 1
            ends = array(code, [((e & bmask) - start + base) | (null if e & bnull else 0) for e in mine])
        yield ends, memoryview(b.blob)[start:stop]
        base += stop - start


def _text_of_blocks(blocks: Sequence, j: int, n: int, wide: bool) -> TextColumn:
    """Column ``j`` of ``blocks`` as one :class:`TextColumn`, each block's
    text and offsets copied into place."""
    code, null = ("Q", NULL64) if wide else ("I", NULL32)
    ends = array(code, [0]) * n
    parts = []
    row = 0
    for offsets, text in stepped(text_parts(blocks, j, wide), STEP_ROWS // SEAL_ROWS):
        ends[row:row + len(offsets)] = offsets
        row += len(offsets)
        parts.append(text)
    return TextColumn(ends, b"".join(parts), null)


def text_bytes(blocks: Sequence, j: int) -> int:
    """The bytes of text of column ``j`` of ``blocks``."""
    total = 0
    for b in blocks:
        start, stop = b.span(j)
        total += stop - start
    return total


def encode_column(cells: Sequence) -> Any:
    """Encode one column of cells (``str`` or ``None``) in the smallest of the
    three layouts, its buffers read-only (:func:`_read_only`)."""
    return _read_only(_encode_blocks(_one_column_blocks(cells), 0, len(cells)))


def _read_only(column: Any) -> Any:
    """``column`` with every buffer it holds read-only: an encoded column is
    sealed storage that results (a retry's and its parent's) may share, so
    nothing they hand out can write to it. Integers are held as a read-only
    view of their array, or read through one made for each reader
    (:data:`ONE_VIEW`); text is ``bytes`` already."""
    for name, buffer in column.buffers():
        if not isinstance(buffer, bytes):
            setattr(column, "_" + name, memoryview(buffer).toreadonly() if ONE_VIEW else Shared(buffer))
    return column


# --------------------------------------------------------------------------
# Pacing long work: cancel and progress
# --------------------------------------------------------------------------


#: The longest a pacer waits between two calls of its progress function.
PROGRESS_INTERVAL = 0.05
#: Rows read from storage between two steps of a paced operation.
PACE_ROWS = 1024


class _ProgressFailed(BaseException):
    """A caller's progress function raised: carried past every handler that
    turns errors of the work into its own errors, and raised again as it
    was (:func:`unwrapped`)."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error


@contextlib.contextmanager
def unwrapped() -> Iterator[None]:
    """Raise the exception a progress function raised, as it was."""
    try:
        yield
    except _ProgressFailed as failed:
        raise failed.error.with_traceback(failed.error.__traceback__) from None


def _cancelled(what: str) -> OperationCancelled:
    """The error of a cancelled save, load or ordering."""
    if what == "save":
        message = "The save was cancelled."
    elif what == "load":
        message = "The load was cancelled."
    elif what == "order":
        message = "The ordering was cancelled."
    else:
        message = "The operation was cancelled."
    return OperationCancelled(Issue(code="operation.cancelled", message=message))


def check_pacing(cancel: Any, progress: Any) -> None:
    """Refuse a cancel token without ``cancelled`` or a progress that cannot
    be called, before any work."""
    if cancel is not None and not hasattr(cancel, "cancelled"):
        raise _bad("cancel is a token with a 'cancelled' flag (a CancelToken) or None.", type(cancel).__name__)
    if progress is not None and not callable(progress):
        raise _bad("progress is a function of (done, total) or None.", type(progress).__name__)


class Pacer:
    """Paces one long operation on its calling thread: :meth:`step` checks
    the cancel token (``OperationCancelled``) and calls ``progress(done,
    total)`` when :data:`PROGRESS_INTERVAL` has passed since the last call,
    so at most about 20 times a second; :meth:`finish` calls it once more
    with ``done == total``. ``done`` never passes ``total`` and never goes
    back. An exception from ``progress`` ends the operation and is raised as
    it was (through :func:`unwrapped`).

    A step is also a step of the engine's permit for work that holds the
    interpreter, when the calling thread is in a turn of it
    (:mod:`cendat.engine.permit`); ``progress``, a caller's function, is called
    outside it.

    While :meth:`installed`, :func:`current_pacer` gives it to the work on
    this thread that reads stored rows (:func:`geography_problems`, a set's
    identifiers, and the ledger's checks of rows), which steps it every
    :data:`PACE_ROWS` rows or so through :meth:`rows`, adding
    ``row_weight`` for each row read: so that reading is cancellable and
    counted."""

    __slots__ = ("cancel", "progress", "total", "done", "what", "row_weight", "_last", "_reported")

    def __init__(self, cancel: Any = None, progress: Any = None, total: int = 0, what: str = "operation") -> None:
        self.cancel = cancel
        self.progress = progress
        self.total = max(0, int(total))
        self.done = 0.0
        self.what = what
        self.row_weight = 0.0
        self._last = time.monotonic()
        self._reported = -1

    def step(self, amount: float = 0.0) -> None:
        self.done += amount
        cancel = self.cancel
        if cancel is not None and cancel.cancelled:
            raise _cancelled(self.what)
        if self.progress is not None:
            now = time.monotonic()
            if now - self._last >= PROGRESS_INTERVAL:
                self._last = now
                self._report(False)
        step()

    def rows(self, n: int) -> None:
        """A step after reading ``n`` rows."""
        self.step(n * self.row_weight)

    def _report(self, final: bool) -> None:
        done = self.total if final else min(int(self.done), self.total - 1 if self.total else 0)
        done = max(done, self._reported, 0)
        self._reported = done
        try:
            with aside():
                self.progress(done, self.total)
        except BaseException as exc:
            raise _ProgressFailed(exc) from exc

    def start(self) -> None:
        """The first report, ``(0, total)``, and a first check of the token."""
        self.step()
        if self.progress is not None:
            self._last = time.monotonic()
            self._report(False)

    def finish(self) -> None:
        """The last report: ``(total, total)``."""
        if self.progress is not None:
            self._report(True)

    @contextlib.contextmanager
    def installed(self) -> Iterator["Pacer"]:
        token = _PACE.set(self)
        try:
            yield self
        finally:
            _PACE.reset(token)


#: The pacer of the long operation running in this context, if any.
_PACE: contextvars.ContextVar = contextvars.ContextVar("cendat_pacer", default=None)


def current_pacer() -> Optional[Pacer]:
    """The pacer of the save or load running in this context, or None."""
    return _PACE.get()


# --------------------------------------------------------------------------
# Segments
# --------------------------------------------------------------------------


#: A segment is sealed when it holds this many rows: enough that its columns
#: are encoded over many replies, few enough that a dictionary's codes fit
#: in 16 bits and a page touches one or two segments.
SEGMENT_ROWS = 65_536
#: ... or when its blocks hold this many bytes, which bounds the memory
#: sealing a segment takes (its old form, its new form and the scratch of
#: one block), whatever the size of the table. A segment passes it by at
#: most the reply (or, for a reply staged in several segments, the
#: segment) that reached it.
SEGMENT_BYTES = 2 * 1024 * 1024
#: ... or when it holds this many blocks, which bounds what the blocks of
#: many small replies cost before they are sealed.
SEGMENT_BLOCKS = 1024
#: How many rows of a column are read as Python objects at once, at most,
#: when a column is encoded or checked.
SEAL_ROWS = 256
#: How many cells of a column are encoded or tried as numbers between two
#: steps of the permit.
STEP_ROWS = 2048


def staged_bound(nbytes: int, width: int) -> int:
    """The most the rows of a reply of ``nbytes`` bytes can take as they are
    staged and kept, in the plain form (sealing only makes them smaller), for a
    set of ``width`` columns: what a run sets aside for a reply before it has
    read it. A cell takes its text and four bytes, and is at least three bytes
    of the reply (``"",``), so four thirds of the reply; the rest is the fixed
    part of its blocks (one for each 64 KiB read, or 256 rows of at least four
    bytes) and of its segments and pieces."""
    blocks = nbytes // 65536 + nbytes // (4 * SEAL_ROWS) + 2
    held = nbytes * 4 // 3 + blocks * BLOCK_BYTES + nbytes // _BLOCK_WIDE * 4 * SEAL_ROWS * width  # offsets of 64 bits
    segments = held // SEGMENT_BYTES + nbytes // (4 * SEGMENT_ROWS) + blocks // SEGMENT_BLOCKS + 2
    return held + segments * (SEGMENT_FIXED + COLUMN_BYTES * width + PIECE_BYTES)


#: What encoding a segment comes to when its workspace is not free.
NO_WORKSPACE: Any = object()


def _sealed_error() -> RunStateError:
    return RunStateError(Issue(code="run.bad_state", message="A sealed segment does not change."))


#: What was read of sealed segments, for every result and run of the process
#: together (:mod:`cendat.engine.blockcache`): sections read from files, with
#: the values of their dictionaries as text. Beside what results hold, and never
#: more than this but for what is being read. (What is in memory anyway is not
#: kept a second time: :class:`~cendat.engine.blocks.SealedBlock`.)
CACHE_BYTES = 32 * 1024 * 1024
CACHE = BlockCache(CACHE_BYTES)


class Segment:
    """Rows by column, in the set's column order: the rows of many replies
    appended one after another, or (labelled with ``partition`` and
    ``work``) the rows of one reply or chunk.

    A segment made by :meth:`open` is written a block of rows at a time
    (:meth:`add`, :class:`Block`), and reads as text while it grows; it is
    then sealed (:meth:`seal`) and never changes after that. Sealing
    encodes each column in its smallest form (:func:`_encode_blocks`) when
    the workspace for it is free and the result is no larger: the segment is
    then one block complete in itself (:class:`~cendat.engine.blocks.SealedBlock`),
    the same bytes in memory, in a saved result and read back from one.
    Otherwise its blocks of rows stay as they are, read-only, which is a final
    form too (the plain one). A segment of encoded columns is sealed.

    **A column is made for the call that asks** (:meth:`column`,
    :meth:`reading`), unless the block is in memory and its columns can be kept
    and shared (:class:`~cendat.engine.blocks.SealedBlock`): a reader relies on
    neither. :attr:`token` is what an ordering or a check keys what it found of
    a segment by, with the column's number; the ``id()`` of a column would be
    another column's a moment later. It is another when the segment is opened
    again (:meth:`_restore`). It is not the token of its block
    (:attr:`~cendat.engine.blocks.SealedBlock.token`), which what is read from a
    file is kept by."""

    __slots__ = ("n_rows", "partition", "work", "sealed", "blocks", "starts", "sealed_block", "token", "_width", "_held",
                 "_workspace", "encoded_by", "__weakref__")

    def __init__(self, columns: Sequence, n_rows: int, partition: Optional[str] = None, work: Optional[str] = None) -> None:
        if any(len(c) != n_rows for c in columns):
            raise ValueError("every column of a segment has n_rows cells")
        self._new(len(columns), n_rows, partition, work)
        self.sealed = True
        if columns:
            self._hold(_sealed_block(*_blocks.encode_block(columns, n_rows)))

    def _new(self, width: int, n_rows: int, partition: Optional[str], work: Optional[str]) -> None:
        self._width = width
        self.n_rows = n_rows
        self.partition = partition
        self.work = work
        self.sealed = False
        self.blocks: Any = None
        self.starts: Any = None
        #: Its columns, once they are encoded.
        self.sealed_block: Any = None
        self.token = _blocks.new_token()
        #: The bytes of its blocks of rows, kept as they are added; or of its
        #: encoded columns, which never change.
        self._held = 0
        self._workspace: Any = None
        #: The backend that encoded its columns when it was sealed here (None:
        #: none did, or it was read from a file).
        self.encoded_by: Optional[str] = None

    def _hold(self, block: Any) -> None:
        self.sealed_block = block
        self._held = _held_by(block)

    @classmethod
    def of_block(cls, block: Any) -> "Segment":
        """The segment whose rows ``block`` holds."""
        segment = cls.__new__(cls)
        segment._new(block.width, block.n_rows, None, None)
        segment.sealed = True
        segment._hold(block)
        return segment

    @classmethod
    def from_rows(cls, rows: Sequence, positions: Sequence, *, partition: Optional[str] = None,
                  work: Optional[str] = None) -> "Segment":
        """Build from reply rows, sealed and encoded. ``positions[j]`` is
        where the set's column ``j`` is found in a reply row (``None``: not
        in the reply, all null)."""
        if not rows:
            return cls([encode_column(()) for _ in positions], 0, partition, work)
        staged = StagedRows(len(positions), positions, bounded=False)
        for a in range(0, len(rows), SEAL_ROWS):
            staged.write(staged.prepare(rows[a:a + SEAL_ROWS]))
        (segment,) = staged.segments
        segment.seal()
        segment.partition, segment.work = partition, work
        return segment

    @classmethod
    def open(cls, width: int, workspace: Any = None) -> "Segment":
        """An open segment of ``width`` columns and no rows. ``workspace``:
        the account that the workspace of sealing it is reserved in
        (``bytes_in_flight``), or None (no limit)."""
        segment = cls.__new__(cls)
        segment._new(width, 0, None, None)
        segment.blocks = []
        segment.starts = array("q", [0])
        segment._workspace = workspace
        return segment

    @property
    def width(self) -> int:
        return self._width

    def column(self, j: int) -> Any:
        """Column ``j``, made for this call."""
        if self.sealed_block is not None:
            return self.sealed_block.column(j)
        return BlockColumn(self.blocks, self.starts, range(self._width)[j])

    def reading(self, columns: Sequence) -> Any:
        """``with segment.reading(numbers) as columns``: those columns, for that
        block of code, in that order. What must come from a file is read in as
        few calls as it can."""
        if self.sealed_block is None:
            return contextlib.nullcontext([self.column(j) for j in columns])
        direct = self.sealed_block.direct(columns)
        return self.sealed_block.reading(columns) if direct is None else contextlib.nullcontext(direct)

    @property
    def columns(self) -> tuple:
        """Every column, made for whoever asks. A reader of some asks for
        those (:meth:`column`, :meth:`reading`)."""
        return tuple([self.column(j) for j in range(self._width)])

    def is_int(self, j: int) -> bool:
        """Whether column ``j`` is held as whole numbers; nothing is read."""
        return self.sealed_block is not None and self.sealed_block.is_int(j)

    @property
    def parts(self) -> tuple:
        """The segments its rows are in: itself (:class:`SegmentRun`)."""
        return (self,)

    def add(self, block: Block) -> int:
        """Append a block of rows to an open segment; the first of its rows."""
        if self.sealed:
            raise _sealed_error()
        first = self.n_rows
        self.blocks.append(block)
        self.starts.append(first + block.n_rows)
        self.n_rows = first + block.n_rows
        self._held += block.nbytes
        return first

    def take(self, other: "Segment") -> int:
        """Append every block of another open segment of the same columns
        (they are moved, not copied); the first of the rows appended."""
        if self.sealed or other.sealed:
            raise _sealed_error()
        first = self.n_rows
        for block in other.blocks:
            self.add(block)
        return first

    def _checkpoint(self) -> tuple:
        """Remember an open segment before a commit. Blocks only append, so
        their count and the original references suffice even across a seal."""
        return (len(self.blocks), self.blocks, self.starts, self.n_rows, self._held, self._workspace)

    def _restore(self, checkpoint: tuple) -> None:
        """Restore the open layout in place for every piece that shares it."""
        count, self.blocks, starts, self.n_rows, self._held, self._workspace = checkpoint
        self.sealed = False
        self.sealed_block = self.encoded_by = None
        self.token = _blocks.new_token()  # what was found of the sealed form is not this one's
        del self.blocks[count:]
        # A failed plain seal may still hold a read-only view of the array,
        # preventing a resize. Copy the old offsets only on failure.
        self.starts = starts[:count + 1]

    @property
    def full(self) -> bool:
        """Whether an open segment has reached one of its limits: its rows,
        the bytes of its blocks, or their number."""
        return (self.n_rows >= SEGMENT_ROWS or (self.blocks is not None and (self._held >= SEGMENT_BYTES
                                                                              or len(self.blocks) >= SEGMENT_BLOCKS)))

    def seal_workspace(self) -> int:
        """The workspace sealing this segment may take, reserved before it
        starts: the new form (never more than the old), what the trials of
        a column may hold (a dictionary of at most the column's text, and
        the codes and numbers made as they go) and one block's scratch."""
        return 3 * self.nbytes + 10 * self.n_rows + SEAL_SCRATCH

    def seal(self) -> None:
        """Seal an open segment: each column in its smallest form when the
        workspace for it is free (:meth:`seal_workspace`, reserved in the
        account the segment was opened with) and the encoded segment is no
        larger than its blocks; otherwise its blocks, read-only. Safe to
        repeat. If encoding fails (out of memory, say), the segment is left
        open as it was, and sealing again finishes it."""
        self._seal(encode=True)

    def seal_plain(self) -> None:
        """Seal an open segment in the plain form, its blocks read-only,
        with no workspace at all."""
        self._seal(encode=False)

    def sealing(self, step: Callable[[], None] = step) -> Iterator[None]:
        """:meth:`seal` a column at a time: a step of this iterator each, for
        whoever has something else to do between two (a reply to read). The
        workspace is held from the first to the last. Stopped before that
        (closed, or by what ``step`` raises, which is called every few
        thousand cells), the segment is open as it was. When there is no
        workspace it stays open too, for a later seal."""
        if self.sealed:
            return
        block = None
        if self.n_rows:
            block = yield from self._encoding(step)
            if block is NO_WORKSPACE:
                return
        self._sealed_as(block)

    def _seal(self, *, encode: bool) -> None:
        if self.sealed:
            return
        self._sealed_as(self._encoded() if self.n_rows and encode else None)

    def _sealed_as(self, block: Any) -> None:
        if block is None:
            self.blocks, self.starts = tuple(self.blocks), memoryview(self.starts).toreadonly()
        else:
            self._hold(block)  # first: there is never a moment with nothing to read
            self.blocks = self.starts = None
        self._workspace = None
        self.sealed = True

    def _encoded(self) -> Any:
        """The segment as one block, or None: no workspace, or no smaller."""
        steps = self._encoding(step)
        while True:
            try:
                next(steps)
            except StopIteration as done:
                return None if done.value is NO_WORKSPACE else done.value
            step()

    def _encoding(self, step: Callable[[], None]) -> Any:
        """:meth:`_encoded`, stopping after each column; it returns
        :data:`NO_WORKSPACE` when there was none."""
        account, held = self._workspace, None
        if account is not None:
            held = account.reserve({"bytes_in_flight": self.seal_workspace()})
            if not held:
                return NO_WORKSPACE
        try:
            n, blocks, backend = self.n_rows, self.blocks, _backend.PYTHON
            encoder = _blocks.BlockEncoder(n)
            parts: list = []
            for j in range(self._width):
                parts.append(encoder.add_section(backend.column(blocks, j, n, step)))
                yield
            parts.append(encoder.finish())
            layout: Any = encoder.layout
            block = _sealed_block(parts, layout)
            if _held_by(block) > self._held:
                return None
            self.encoded_by = backend.name
            return block
        finally:
            if held:
                held.release()

    def cells(self, j: int) -> list:
        """Every cell of column ``j``."""
        return self.column(j).cells(0, self.n_rows)

    def type_errors(self, j: int, kind: str, start: int = 0, stop: Optional[int] = None) -> int:
        """How many non-null cells of column ``j`` (rows ``start`` to
        ``stop``) do not parse as ``kind``: counted as asked, a bounded
        number of rows at a time, and never kept (a published segment holds
        nothing it did not hold when it was sealed)."""
        return self.column(j).type_errors(kind, start, self.n_rows if stop is None else stop)

    def int_misfits(self, j: int, start: int = 0, stop: Optional[int] = None) -> tuple:
        """``(decimal, oversized, not a number)``: how many non-null cells
        of column ``j`` (rows ``start`` to ``stop``) are not 64-bit whole
        numbers, by what they are: finite decimal numbers (with a
        fractional part or an exponent), whole numbers too large for 64
        bits, and cells that are not numbers. Counted as :meth:`type_errors`
        counts, in one reading of the cells."""
        return self.column(j).int_misfits(start, self.n_rows if stop is None else stop)

    def inexact_ints(self, j: int, start: int = 0, stop: Optional[int] = None) -> int:
        """How many cells of column ``j`` (rows ``start`` to ``stop``) are
        64-bit whole numbers that a float does not hold exactly."""
        return self.column(j).inexact_ints(start, self.n_rows if stop is None else stop)

    @property
    def nbytes(self) -> int:
        """The memory the segment takes: its blocks (or its encoded
        columns), a fixed amount for each column, and its own."""
        return SEGMENT_FIXED + COLUMN_BYTES * self._width + self._held

    def __repr__(self) -> str:
        state = "" if self.sealed else ", open"
        if self.partition is None:
            return f"Segment(rows={self.n_rows}{state})"
        return f"Segment({self.partition}, {self.work}, rows={self.n_rows}{state})"


def _held_by(block: Any) -> int:
    """What the columns of a sealed block count for: their bytes, and a
    dictionary's values as the text they are read as (:data:`VALUE_BYTES` each,
    which the four bytes of its end are part of), whether or not anybody has read
    it yet: what a result holds follows from its rows alone."""
    return block.layout.data_bytes + (VALUE_BYTES - 4) * block.count_values()


def _sealed_block(parts: Sequence, layout: Any) -> Any:
    """A block in memory, as its sections."""
    return _blocks.SealedBlock.written(_blocks.MemorySource(parts), 0, layout, cache=CACHE)


class SegmentRun:
    """Several sealed segments of the same columns read as one: the rows of a
    chunk kept for inspection that took more than one."""

    __slots__ = ("parts", "partition", "work")
    sealed = True

    def __init__(self, parts: Sequence, partition: Optional[str] = None, work: Optional[str] = None) -> None:
        self.parts = tuple(parts)
        self.partition, self.work = partition, work

    @classmethod
    def of(cls, parts: Sequence, partition: Optional[str] = None, work: Optional[str] = None) -> Any:
        """``parts`` as one: the segment itself when there is one."""
        if len(parts) != 1:
            return cls(parts, partition, work)
        (segment,) = parts
        segment.partition, segment.work = partition, work
        return segment

    @property
    def n_rows(self) -> int:
        return sum(s.n_rows for s in self.parts)

    @property
    def width(self) -> int:
        return self.parts[0].width if self.parts else 0

    def cells(self, j: int) -> list:
        """Every cell of column ``j``."""
        return [c for s in self.parts for c in s.cells(j)]

    def page(self, columns: Sequence, start: int, stop: int) -> list:
        """Rows ``start`` to ``stop`` of ``columns``, a list of cells each."""
        return _run_cells(self.parts, columns, start, stop)


def _run_cells(parts: Sequence, columns: Sequence, start: int, stop: int) -> list:
    out: list = [[] for _ in columns]
    first = 0
    for segment in parts:
        a, b = max(start, first) - first, min(stop, first + segment.n_rows) - first
        if a < b:
            with segment.reading(columns) as made:
                for cells, column in zip(out, made):
                    cells.extend(column.cells(a, b))
        first += segment.n_rows
    return out


class Piece:
    """Where one leaf's rows from one reply are: rows ``first`` to
    ``first + n_rows`` of a segment. A set is its pieces in order; this is
    the index that places every row in exactly one leaf. A piece never
    changes (a retry's result and its parent's may share it)."""

    __slots__ = ("segment", "first", "n_rows", "partition", "work")

    def __init__(self, segment: Segment, first: int, n_rows: int, partition: str, work: str) -> None:
        setattr_ = object.__setattr__
        setattr_(self, "segment", segment)
        setattr_(self, "first", first)
        setattr_(self, "n_rows", n_rows)
        setattr_(self, "partition", partition)
        setattr_(self, "work", work)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("a piece does not change")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("a piece does not change")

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
        return self.segment.column(j).cells(self.first, self.first + self.n_rows)

    def type_errors(self, j: int, kind: str) -> int:
        return self.segment.type_errors(j, kind, self.first, self.first + self.n_rows)

    def int_misfits(self, j: int) -> tuple:
        return self.segment.int_misfits(j, self.first, self.first + self.n_rows)

    def inexact_ints(self, j: int) -> int:
        return self.segment.inexact_ints(j, self.first, self.first + self.n_rows)

    def __repr__(self) -> str:
        return f"Piece({self.partition}, {self.work}, rows {self.first} to {self.first + self.n_rows} of {self.segment!r})"


class StagedBatch:
    """One batch of rows made ready for :class:`StagedRows`: each column's
    cells and their UTF-8, and :attr:`nbytes`, what writing it adds (its
    block, and a new segment when it starts one)."""

    __slots__ = ("n_rows", "cells", "parts", "nbytes", "new_segment")

    def __init__(self, n_rows: int, cells: list, parts: list, nbytes: int, new_segment: bool = False) -> None:
        self.n_rows, self.cells, self.parts, self.nbytes = n_rows, cells, parts, nbytes
        self.new_segment = new_segment


class StagedRows:
    """One reply's rows (or a join's, or a chunk kept for inspection),
    written a batch at a time to storage that nothing else can see, until
    :meth:`SegmentBuilder.commit` makes them pieces in one step, or
    :meth:`discard` lets them go.

    Each batch is one :class:`Block` in the plain form (text and offsets),
    the form the rows can always keep: what is reserved for it is all they
    will ever hold. The blocks go to segments of at most
    :data:`SEGMENT_ROWS` rows, :data:`SEGMENT_BYTES` bytes and
    :data:`SEGMENT_BLOCKS` blocks (``bounded``; else one segment); when one
    is full it is sealed before the next is started (:meth:`Segment.seal`,
    which encodes it only when its workspace is free in ``account``), so a
    reply of many rows is sealed a bounded segment at a time and never as
    one piece of work.

    A batch is made ready first (:meth:`prepare`, which says how many bytes
    writing it adds, :meth:`nbytes` counting a segment's piece-to-be), so
    its storage can be reserved before it is written (:meth:`write`).
    ``positions[j]`` is where the set's column ``j`` is in a reply row
    (``None``: not in the reply, all null), as for :meth:`Segment.from_rows`."""

    __slots__ = ("width", "positions", "segments", "account", "bounded", "unsealed")

    def __init__(self, width: int, positions: Sequence, account: Any = None, *, bounded: bool = True,
                 later: bool = False) -> None:
        self.width = width
        self.positions = list(positions)
        self.segments: Optional[list] = []
        self.account = account
        self.bounded = bounded
        #: With ``later``, the full segments nobody has sealed yet, oldest
        #: first: :meth:`write` leaves them to its caller.
        self.unsealed: Optional[list] = [] if later else None

    @property
    def n_rows(self) -> int:
        return sum(s.n_rows for s in self.segments) if self.segments is not None else 0

    @property
    def segment(self) -> Optional[Segment]:
        """The segment being written (None before the first batch, and once
        the rows were committed or discarded)."""
        return self.segments[-1] if self.segments else None

    @property
    def nbytes(self) -> int:
        """What the staged rows hold, and the pieces committing them makes:
        :func:`held_bytes` of them."""
        return held_bytes(self)

    def _segment_cost(self) -> int:
        return SEGMENT_FIXED + COLUMN_BYTES * self.width + PIECE_BYTES

    def prepare(self, rows: Sequence) -> StagedBatch:
        """A batch of reply rows made ready to write, and what writing it
        adds to :attr:`nbytes`."""
        if self.segments is None:
            raise ValueError("these staged rows were already committed or discarded")
        n = len(rows)
        by_position = list(zip(*rows)) if n else []
        nulls = (None,) * n
        cells = [nulls if p is None else by_position[p] for p in self.positions]
        parts = [_utf8(c) for c in cells]
        text = sum(sum(map(len, p)) for p in parts)
        current = self.segment
        new = current is None or (self.bounded and current.full)
        nbytes = Block.size(n, self.width, text) + (self._segment_cost() if new else 0)
        return StagedBatch(n, cells, parts, nbytes, new)

    def write(self, batch: StagedBatch) -> int:
        """Write a batch made ready by :meth:`prepare` (the next, in order).
        When it starts a new segment, the full one is sealed first; what
        sealing gave back (bytes no longer held) is returned."""
        if self.segments is None:
            raise ValueError("these staged rows were already committed or discarded")
        freed = 0
        if batch.new_segment:
            current = self.segment
            if current is not None and self.unsealed is not None:
                self.unsealed.append(current)
            elif current is not None:
                before = current.nbytes
                current.seal()
                freed = before - current.nbytes
            self.segments.append(Segment.open(self.width, self.account))
        if batch.n_rows:
            self.segment.add(Block.of(batch.n_rows, batch.cells, batch.parts))
        return freed

    def discard(self) -> None:
        """Let the staged rows go (safe to repeat; nothing after a commit)."""
        self.segments = None
        if self.unsealed is not None:
            self.unsealed = []

    def unsealed_ones(self) -> list:
        """The full segments that are not sealed: one that is still being
        written is not among them."""
        return [s for s in (self.segments or [])[:-1] if not s.sealed]

    def starts(self) -> list:
        """The first row of each segment, and the number of rows."""
        return [0, *itertools.accumulate(s.n_rows for s in self.segments or ())]

    def batches(self, count: int = SEAL_ROWS, columns: Optional[Sequence] = None) -> Iterator[list]:
        """The rows, in order, at most ``count`` at a time, as tuples; of
        some ``columns`` when given."""
        for segment in list(self.segments or ()):
            yield from segment_rows(segment, count, columns)

    def at(self, rows: Sequence) -> list:
        """The rows numbered ``rows``, in that order, as tuples."""
        starts = self.starts()
        where: dict = {}
        for n, r in enumerate(rows):
            k = bisect.bisect_right(starts, r) - 1
            where.setdefault(k, []).append((n, r - starts[k]))
        out: list = [None] * len(rows)
        for k, some in where.items():
            segment = (self.segments or [])[k]
            mine = [r for _, r in some]
            with segment.reading(range(segment.width)) as made:
                for (n, _), row in zip(some, zip(*[c.at(mine) for c in made])):
                    out[n] = row
        return out


def segment_rows(segment: Segment, count: int = SEAL_ROWS, columns: Optional[Sequence] = None) -> Iterator[list]:
    """The rows of one segment, in order, at most ``count`` at a time."""
    with segment.reading(range(segment.width) if columns is None else columns) as which:
        for a in range(0, segment.n_rows, count):
            b = min(segment.n_rows, a + count)
            yield list(zip(*[c.cells(a, b) for c in which]))


class ProvisionalStore:
    """One reply's checked rows while the reply arrives, and until they are
    committed: written where nothing else can see them, a batch at a time,
    published only by :meth:`SegmentBuilder.commit` of :attr:`staged`, and let go
    whole by :meth:`discard`. In memory here; the interface leaves room for
    one that keeps most of it in a private file, so **only rows that were
    checked, and searched for every held key, may be given to it**.

    **Who may call what.** One owner at a time: the reply's own thread until its
    finding is posted, then whoever has the finding, then the run.

    ==================  ===========================  ==============================
    :meth:`add`         in a turn of the permit      reserves first, never waits
    :meth:`seal_step`   in a turn                    one column of one segment
    :meth:`flush`       **outside** a turn           where a file would be written:
                                                     at most one segment; it may
                                                     take its time, never syncs
    :meth:`settled`     either                       nothing is pending any more:
                                                     everything can be read
    :meth:`batches`     where :meth:`flush` is       what was added, in order
    :meth:`discard`     anywhere                     safe to repeat
    ==================  ===========================  ==============================

    **Its account.** Rows are reserved before they are written, in the plain
    form, as ``rows`` (when ``counted``) and ``retained_bytes``. The rows of a
    chunk of columns count instead as ``bytes_in_flight``, as its body would, for
    as long as ``beside(n_rows, more)`` allows ``more`` bytes there with that
    many rows in all; what does not go there is ``retained_bytes``; and what has
    no room in the one goes to the other, if that has.

    **What it is sure of** (:meth:`secure`): room for at least the largest batch it
    accepts, with a segment of its own and its place in the index, set aside
    before the first batch and used by it.

    **Of a short reply**, all here, whose rows are one batch, :meth:`add` is all
    that is called before the commit: nothing is set aside first, and nothing is
    pending after it.

    :meth:`add` that is refused changed nothing: the caller calls it again with
    the same batch, whose rows are counted once."""

    __slots__ = ("staged", "storage", "counted", "beside", "in_flight", "_spare", "_sealing", "_before", "widest", "owed")

    def __init__(self, width: int, positions: Sequence, account: Any, *, workspace: Any = None, counted: bool = True,
                 beside: Optional[Callable[[int, int], bool]] = None) -> None:
        self.staged = StagedRows(width, positions, workspace if workspace is not None else account, later=True)
        self.storage = account.reserve({})
        self.counted, self.beside = counted, beside
        self.in_flight = 0  # of its bytes, those that count as bytes in flight
        self._spare = 0  # reserved as retained_bytes, and no row's yet
        self._sealing: Any = None
        self._before = 0
        #: The most text one of its rows holds (measured for a chunk).
        self.widest = 0
        #: Full segments that found no workspace: they stay open.
        self.owed = 0

    @property
    def n_rows(self) -> int:
        return self.staged.n_rows

    @property
    def nbytes(self) -> int:
        """What is reserved for the rows written."""
        left = self.storage.left
        return left.get("retained_bytes", 0) + left.get("bytes_in_flight", 0) - self._spare

    def secure(self) -> bool:
        """Set aside the room of the largest batch, or as much of it as there
        is: whether it was all there."""
        need = staged_bound(_backend.MAX_ROW_BYTES, self.staged.width) - self._spare
        if need <= 0 or self.beside is not None or self.n_rows:
            return True
        left = self.storage._account.left("retained_bytes")
        got = need if left is None else min(need, left)
        if self.storage.add({"retained_bytes": got}) is not None:
            return False  # somebody took of it meanwhile
        self._spare += got
        return got == need

    def _release_spare(self) -> None:
        if not self._spare:
            return
        spare, self._spare = self._spare, 0
        self.storage.release({"retained_bytes": spare})

    def add(self, rows: Sequence) -> Any:
        """Write a batch: None, or the :class:`~cendat.engine.budget.Refused`
        of the limit that has no room for it now."""
        batch = self.staged.prepare(rows)
        amounts: dict = {"rows": batch.n_rows} if self.counted else {}
        where = ["retained_bytes"]
        if self.beside is not None:
            self.widest = max([self.widest, *map(sum, zip(*[map(len, p) for p in batch.parts]))])
            first = self.beside(self.n_rows + batch.n_rows, self.in_flight + batch.nbytes)
            where.insert(0 if first else 1, "bytes_in_flight")
        refused = None
        for quantity in where:
            spare = min(self._spare, batch.nbytes) if quantity == "retained_bytes" else 0  # set aside already
            lacks = self.storage.add({**amounts, quantity: batch.nbytes - spare})
            if lacks is None:
                self._spare -= spare
                self.in_flight += batch.nbytes if quantity == "bytes_in_flight" else 0
                self.staged.write(batch)
                return None
            if refused is None or quantity == "retained_bytes":
                refused = lacks
        return refused

    @property
    def pending(self) -> bool:
        """Whether a full segment waits to be sealed, or is being."""
        return self._sealing is not None or bool(self.staged.unsealed)

    @property
    def behind(self) -> bool:
        """Whether a second segment is full before the first is sealed."""
        return len(self.staged.unsealed or ()) > 1

    def seal_step(self, step: Callable[[], None] = step) -> None:
        """Seal one more column of the oldest full segment. When its last is
        done, what sealing gave back is no longer held."""
        if self._sealing is None:
            if not self.staged.unsealed:
                return
            segment = self.staged.unsealed[0]
            self._before = segment.nbytes
            self._sealing = segment.sealing(step)
        try:
            next(self._sealing)
            return
        except StopIteration:
            pass
        except BaseException:
            self._sealing = None  # it is open as it was
            raise
        self._sealing = None
        segment = (self.staged.unsealed or [None]).pop(0)
        if segment is None:
            return
        if not segment.sealed:
            self.owed += 1
            return
        self._give_back(self._before - segment.nbytes)

    def drop_first(self) -> None:
        """Let the first segment go, whose rows were read for the last time."""
        segment = (self.staged.segments or []).pop(0)
        self._give_back(segment.nbytes + PIECE_BYTES)

    def _give_back(self, freed: int) -> None:
        if freed <= 0:
            return
        first = min(freed, self.storage.left.get("retained_bytes", 0) - self._spare)
        self.storage.release({"retained_bytes": first, "bytes_in_flight": min(freed - first, self.in_flight)})
        self.in_flight -= min(freed - first, self.in_flight)

    def flush(self) -> None:
        """Outside a turn: write what may leave memory. Nothing here."""

    def settled(self) -> None:
        """After the last batch and the last seal: what was set aside and not
        used is free. Everything added can be read back from here."""
        self._release_spare()

    def batches(self, columns: Optional[Sequence] = None) -> Iterator[list]:
        """The rows, a bounded number at a time (of some ``columns``)."""
        return self.staged.batches(columns=columns)

    def discard(self) -> None:
        """Let everything go, a seal under way included."""
        sealing, self._sealing = self._sealing, None
        if sealing is not None:
            sealing.close()
        self.staged.discard()
        self.storage.release()
        self._spare = self.in_flight = 0


class SegmentBuilder:
    """Where a run stores one set's rows: each reply's staged rows
    (:class:`StagedRows`) are committed to the open segment, which is
    sealed once it is full (:attr:`Segment.full`; a block is never split,
    so a segment passes the limits by at most one block), and by
    :meth:`seal`. The segments a reply's rows filled while they were staged
    are pieces of their own. ``account``: where the workspace of sealing is
    reserved (``bytes_in_flight``); None for no limit."""

    __slots__ = ("width", "open", "segments", "pieces", "account", "_sealed")

    def __init__(self, width: int, account: Any = None) -> None:
        self.width = width
        self.open: Optional[Segment] = None
        #: Every segment the builder's pieces use, in order.
        self.segments: list = []
        #: How many pieces it made.
        self.pieces = 0
        self.account = account
        #: The bytes of its sealed segments (which never change), kept as
        #: they are sealed.
        self._sealed = 0

    @property
    def nbytes(self) -> int:
        """The memory the builder's segments and pieces take now: what
        :func:`held_bytes` counts of it, kept as a running total (its
        sealed segments never change) so a commit costs the same however
        many segments came before."""
        held = self.open.nbytes if self.open is not None else 0
        return self._sealed + held + PIECE_BYTES * self.pieces

    def growth(self, staged: StagedRows) -> int:
        """What committing ``staged`` would add to :attr:`nbytes`, before
        any segment it fills is sealed: never more than ``staged.nbytes``."""
        segments = staged.segments
        if segments is None:
            raise ValueError("these staged rows were already committed or discarded")
        if not segments:
            return 0
        added = staged.nbytes
        if self._merges(segments[-1]):
            added -= SEGMENT_FIXED + COLUMN_BYTES * self.width
        return added

    def _merges(self, last: Segment) -> bool:
        """Whether a reply's last staged segment joins the open segment: the
        open segment is not full, and their rows (which a dictionary's
        16-bit codes must hold) and blocks together stay within the limits."""
        segment = self.open
        if segment is None or last.sealed or segment.full:
            return False
        return (segment.n_rows + last.n_rows <= SEGMENT_ROWS
                and len(segment.blocks) + len(last.blocks) <= SEGMENT_BLOCKS)

    def append(self, rows: Sequence, positions: Sequence, *, partition: str, work: str,
               room: Optional[int] = None) -> Any:
        """Stage and commit one reply's rows (:meth:`commit`): the piece
        that holds them (a tuple of pieces when they filled more than one
        segment), or None, and nothing stored, when the builder would then
        take more than ``room`` bytes."""
        staged = StagedRows(self.width, positions, self.account)
        for a in range(0, len(rows), SEAL_ROWS):
            staged.write(staged.prepare(rows[a:a + SEAL_ROWS]))
        pieces = self.commit(staged, partition=partition, work=work, room=room)
        if pieces is None:
            staged.discard()
            return None
        return pieces[0] if len(pieces) == 1 else pieces

    def _checkpoint(self) -> tuple:
        """Only the open segment can change under an earlier piece."""
        layout = self.open._checkpoint() if self.open is not None else None
        return len(self.segments), self.pieces, self._sealed, self.open, layout

    def _restore(self, checkpoint: tuple) -> None:
        """Drop a new tail, including any blocks appended to a shared segment."""
        count, self.pieces, self._sealed, self.open, layout = checkpoint
        del self.segments[count:]
        if self.open is not None:
            self.open._restore(layout)

    def commit(self, staged: StagedRows, *, partition: str, work: str, room: Optional[int] = None,
               publish: Any = None) -> Optional[tuple]:
        """Make one reply's staged rows the pieces of ``partition``, in one
        step: each segment the rows filled while staged is a piece of its
        own (sealed already); the segment still being written joins the
        open segment by its blocks (or becomes the open segment, the open
        one sealed first when the two would pass a limit). The pieces, in
        row order; or None, and nothing stored, when the builder would then
        take more than ``room`` bytes (the staged rows are then the
        caller's to discard). Committing never needs more memory than the
        staged rows hold (:meth:`growth`). When supplied, ``publish(pieces)``
        installs the pieces in the run. If it fails, the previous open
        segment is restored just as for a seal failure."""
        segments = staged.segments
        if segments is None:
            raise ValueError("these staged rows were already committed or discarded")
        if room is not None and self.nbytes + self.growth(staged) > room:
            return None
        checkpoint = self._checkpoint()
        try:
            committed = self._commit(segments, partition, work)
            if publish is not None:
                publish(committed)
        except BaseException:
            self._restore(checkpoint)
            raise
        staged.segments = None
        return committed

    def _commit(self, segments: list, partition: str, work: str) -> tuple:
        pieces = []
        last = segments[-1] if segments else None
        for segment in segments[:-1]:
            segment.seal()
            self.segments.append(segment)
            self._sealed += segment.nbytes
            pieces.append(Piece(segment, 0, segment.n_rows, partition, work))
        if last is not None:
            if self._merges(last):
                first = self.open.take(last)
            else:
                if self.open is not None:
                    self.seal()
                last._workspace = self.account
                self.open = last
                self.segments.append(last)
                first = 0
            pieces.append(Piece(self.open, first, last.n_rows, partition, work))
        self.pieces += len(pieces)
        if self.open is not None and self.open.full:
            self.seal()
        return tuple(pieces)

    def seal(self) -> None:
        """Seal the open segment, if any. The builder keeps hold of it until
        it is sealed: if sealing fails (out of memory, say), the segment is
        still the builder's open segment, and sealing again finishes it, so
        the pieces that point at it are never left pointing at a segment
        nobody will seal."""
        segment = self.open
        if segment is None:
            return
        segment.seal()
        self.open = None
        self._sealed += segment.nbytes


def copy_rows(segment: Segment, ranges: Sequence) -> Segment:
    """A sealed segment of rows ``ranges`` (``(first, stop)`` pairs) of
    ``segment``, in order: read and written :data:`SEAL_ROWS` rows at a
    time, then encoded (no limit on its workspace)."""
    width = segment.width
    staged = StagedRows(width, range(width), bounded=False)
    for first, stop in ranges:
        for a in range(first, stop, SEAL_ROWS):
            b = min(stop, a + SEAL_ROWS)
            with segment.reading(range(width)) as made:
                rows = list(zip(*[c.cells(a, b) for c in made])) if width else [()] * (b - a)
            staged.write(staged.prepare(rows))
    if not staged.segments:
        return Segment([encode_column([]) for _ in range(width)], 0)
    (out,) = staged.segments
    out.seal()
    return out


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
            if f.segment is not None and not all(segment.sealed for segment in f.segment.parts):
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
    share it; any other column a bounded number of cells at a time."""
    codes_only: dict = {}  # a dictionary column, by its segment: whether all its values are codes
    pacer = _PACE.get()

    def bad(segment: Segment, j: int, first: int, stop: int) -> bool:
        if pacer is not None:
            pacer.rows(stop - first)
        column = segment.column(j)
        if isinstance(column, DictColumn):
            known = codes_only.get((segment.token, j))
            if known is None:
                known = codes_only[segment.token, j] = all(is_code(v) for v in column.values)
            if known:
                return False
        for a in range(first, stop, SEAL_ROWS):
            if (a - first) % PACE_ROWS == 0:
                if pacer is not None:
                    pacer.step()
                else:
                    step()
            if not all(is_code(c) for c in column.cells(a, min(stop, a + SEAL_ROWS))):
                return True
        return False

    out = []
    for s in sets:
        geo = [c.index for c in s.columns or () if c.role == "geography"]
        for piece in s.pieces:
            j = next((j for j in geo if bad(piece.segment, j, piece.first, piece.first + piece.n_rows)), None)
            if j is not None:
                out.append((piece.partition, f"a {s.columns[j].name} cell of {piece.partition} is not a geography code"))
        for f in s.fragments:
            c = next((c for c in f.columns if c.role == "geography"
                      and any(bad(segment, c.index, 0, segment.n_rows) for segment in f.segment.parts)), None)
            if c is not None:
                out.append((f.partition, f"a {c.name} cell of fragment {f.id} is not a geography code"))
    return out


def _ledger_bytes(result: "StoredResult") -> int:
    """Measure immutable result metadata, including history and columns.

    Walk only the metadata roots. Rows, boundary payloads and dynamic
    indexes have their own storage counts. A record referenced by both
    query and work, or a text shared by many records, is held only once.
    Record headers, fixed fields and container slots use estimates.
    """
    stack = [result.run_id, result.parent_run_id, result.plan_digest, result.query,
             result.policy, result.resolution, result.coverage, result.failures, result.notices]
    for table in result.sets:
        stack.extend((table.target, table.columns))
        for fragment in table.fragments:
            stack.extend((fragment.id, fragment.partition, fragment.work_id, fragment.columns))
    seen: set = set()
    total = 0
    while stack:
        item = stack.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, str):
            total += _value_bytes(item)
        elif isinstance(item, (tuple, list, frozenset)):
            total += 48 + 8 * len(item)
            stack.extend(item)
        elif dataclasses.is_dataclass(item):
            # FailureRecord is also a mapping. Its fields hold the actual
            # data, including identifiers outside the mapping interface.
            fields = dataclasses.fields(item)
            total += 64 + 8 * len(fields)
            stack.extend(getattr(item, field.name) for field in fields)
        elif isinstance(item, Mapping):
            total += 64 + 48 * len(item)
            stack.extend(item.keys())
            stack.extend(item.values())
        else:
            total += 32
    return total


def held_bytes(*items: Any) -> int:
    """Estimated bytes held by ``items``, including the lazy boundary and
    partition indexes and each result's ledger (:func:`_ledger_bytes`).

    Every segment once, however many pieces use it (:attr:`Segment.nbytes`:
    its blocks or its encoded columns, whatever their form), every piece
    once (:data:`PIECE_BYTES`, including its place in the set's index),
    every fragment (:data:`FRAGMENT_BYTES` and
    its segment) and every boundary feature (:func:`feature_bytes`). An
    item is a :class:`Segment`, :class:`Piece`, :class:`StagedRows` (its
    segments, and the piece each will be), :class:`SegmentBuilder`,
    :class:`StoredFragment`, a boundary feature, :class:`StoredSet`,
    :class:`StoredResult` (only its ledger once its storage is released), or
    a mapping or iterable of them."""
    return _count_bytes(items, full=True)


def retained_of(pieces: Any) -> int:
    """Storage charged to ``retained_bytes``, including residual addresses.
    Other ledger fields and lazy indexes are accounted for separately."""
    return _count_bytes((pieces,), full=False)


def _count_bytes(items: Sequence, *, full: bool) -> int:
    segments: set = set()
    seen: set = set()
    total = 0
    stack: list = list(items)
    while stack:
        item = stack.pop()
        if isinstance(item, Segment):
            if id(item) not in segments:
                segments.add(id(item))
                total += item.nbytes
            continue
        if isinstance(item, (Piece, StoredFragment, StagedRows, StoredSet, StoredResult, SegmentBuilder)):
            if id(item) in seen:
                continue
            seen.add(id(item))
        if isinstance(item, Piece):
            total += PIECE_BYTES
            stack.append(item.segment)
        elif isinstance(item, StoredFragment):
            if item.segment is not None:
                total += FRAGMENT_BYTES
                stack.extend(item.segment.parts)
        elif isinstance(item, StagedRows):
            if item.segments:
                total += PIECE_BYTES * len(item.segments)
                stack.extend(item.segments)
        elif isinstance(item, SegmentBuilder):
            total += PIECE_BYTES * item.pieces
            stack.extend(item.segments)
        elif isinstance(item, StoredSet):
            stack.extend(item._rows.pieces)
            stack.extend(item.fragments)
            geometry = item.geometry
            if geometry is not None and geometry._features is not None:
                stack.extend(geometry._features.values())
                if full:
                    total += geometry._index_bytes()
        elif isinstance(item, StoredResult):
            if not full and not item._released:
                total += sum(w.nbytes for w in item.coverage.witnesses)
            if full:
                total += _ledger_bytes(item) + max(0, getattr(item, "_scratch", 0))
                index = item._segment_index
                if index is not None:
                    # The mapping, one slot and tuple header per partition,
                    # and references to pieces already counted with the sets.
                    total += 64 + sum(80 + 8 * len(pieces) for pieces in index.values())
            if not item._released:
                stack.extend(item.sets)
        elif isinstance(item, Mapping):
            stack.extend(item.values())
        elif isinstance(item, Feature):
            total += feature_bytes(item)
        elif isinstance(item, (str, bytes)) or item is None:
            continue
        else:
            stack.extend(item)
    return total


def _read(segment: Segment, j: int, a: int, b: int, kind: Optional[str]) -> list:
    return _read_column(segment.column(j), j, a, b, kind)


def _read_column(column: Any, j: int, a: int, b: int, kind: Optional[str]) -> list:
    if isinstance(column, IntColumn) and kind in ("int", "float"):
        return column.ints(a, b) if kind == "int" else _floats(column.ints(a, b))
    if isinstance(column, DictColumn) and kind in ("int", "float"):
        return _coded(column, column.codes[a:b], kind, j)
    return _typed(column.cells(a, b), kind, j)


def _coded(column: DictColumn, codes: Any, kind: str, j: int) -> list:
    """The cells of a dictionary column whose codes are ``codes``, as
    ``kind``: each distinct value is converted once, as :func:`convert`
    converts a cell, and every cell is its value's number. Only the values
    that ``codes`` use are converted when they are fewer than the
    dictionary's, so a short read never costs more than converting its
    cells; a value that does not convert is an error only when one of
    ``codes`` uses it, as it is when the cells are converted one by one."""
    values = column.values
    whole = len(codes) >= len(values)
    used: Any = range(len(values)) if whole else list(dict.fromkeys(codes))
    try:
        if whole:
            table: Any = _typed(list(values), kind, j)
        else:
            table = dict(zip(used, _typed([values[i] for i in used], kind, j)))
    except ConversionError:
        table, bad = {}, set()
        for i in used:
            try:
                table[i] = _typed([values[i]], kind, j)[0]
            except ConversionError:
                bad.add(i)
        if not bad.isdisjoint(codes):
            raise _conversion_failed(kind, j) from None
    return list(map(table.__getitem__, codes))


def _floats(ints: list) -> list:
    """Integers (and None) as floats: a view's decimal column read from a
    set that holds it as integers. ``float(int(t)) == float(t)`` for every
    canonical integer text ``t``, both rounded once."""
    return [None if v is None else float(v) for v in ints]


def _conversion_failed(kind: str, j: int) -> ConversionError:
    return ConversionError(Issue(code="convert.failed", message=f"A cell of column {j:d} is not a {shown_text(kind)}, which the column's type says it is."))


#: The longest text of a 64-bit whole number written canonically
#: (``str(INT64_MIN)``).
_INT64_CHARS = 20


def _int_cells(cells: list) -> list:
    """``convert(cells, "int")``, the same values and the same errors, at a
    third of the cost for text written canonically. ``int()`` reads a cell
    of at most :data:`_INT64_CHARS` characters; its value is kept only when
    it is in 64 bits and writes back as exactly the cell's text, which is
    then a whole number in the store's grammar and has that value. Every
    other cell (``"+7"``, ``"007"``, ``"-0"``, a space, an underscore, a
    digit of another script, anything too long) is read by
    :func:`_int_value`, as :func:`convert` reads it."""
    out = []
    append = out.append
    for c in cells:
        if c is None:
            append(None)
            continue
        v = None
        if len(c) <= _INT64_CHARS:
            try:
                v = int(c)
            except ValueError:
                pass
        if v is None or not INT64_MIN <= v <= INT64_MAX or str(v) != c:
            v = _int_value(c)
        append(v)
    return out


def _typed(cells: list, kind: Optional[str], j: int) -> list:
    if kind not in ("int", "float"):
        return cells
    try:
        return _int_cells(cells) if kind == "int" else convert(cells, kind)
    except (ValueError, OverflowError):
        raise _conversion_failed(kind, j) from None


def _read_at(segment: Segment, j: int, rows: Sequence, kind: Optional[str]) -> list:
    """The cells of column ``j`` at segment rows ``rows``, in that order."""
    return _read_column_at(segment.column(j), j, rows, kind)


def _read_column_at(column: Any, j: int, rows: Sequence, kind: Optional[str]) -> list:
    if isinstance(column, IntColumn) and kind in ("int", "float"):
        return column.ints_at(rows) if kind == "int" else _floats(column.ints_at(rows))
    if isinstance(column, DictColumn) and kind in ("int", "float"):
        codes = column.codes
        return _coded(column, [codes[r] for r in rows], kind, j)
    return _typed(column.at(rows), kind, j)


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
        """What the index takes: within :data:`PIECE_BYTES` a piece."""
        return PIECE_BYTES * len(self.pieces)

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

    def group(self, rows: Sequence, offset: int = 0) -> dict:
        """``rows`` (rows of the set, any order) by segment: ``{segment:
        (indices into rows, segment rows)}``, each in the order of
        ``rows``; ``offset`` is added to every index."""
        starts, firsts, segments = self.starts, self.firsts, self.segments
        where = bisect.bisect_right
        out: dict = {}
        for i, row in enumerate(rows, offset):
            k = where(starts, row) - 1
            seg = segments[k]
            entry = out.get(seg)
            if entry is None:
                entry = out[seg] = ([], [])
            entry[0].append(i)
            entry[1].append(firsts[k] + row - starts[k])
        return out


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


def _too_many(what: str, limit: int) -> QueryError:
    return QueryError(Issue(code="query.too_large", message=f"One read takes at most {limit:,} {what}.", value=f"more than {limit:,}"))


_INT_ARRAYS = frozenset("bBhHiIlLqQ")


def _positions(positions: Any, n: int, limit: Optional[int] = None, what: str = "positions") -> list:
    """``positions`` (a sequence or iterable of row positions) as a list,
    every one a whole number from 0 to ``n - 1``; at most ``limit`` of them
    are ever read from it (``query.too_large`` past that), so an endless
    iterable is refused, not consumed."""
    if positions is None or isinstance(positions, (str, bytes, bytearray, Mapping)) or not hasattr(positions, "__iter__"):
        raise _bad(f"{what} is a sequence of row positions.", type(positions).__name__)
    limit = MAX_POSITIONS if limit is None else limit
    out = list(itertools.islice(positions, limit + 1))
    if len(out) > limit:
        raise _too_many(what, limit)
    if not out:
        return out
    if not (isinstance(positions, (array, range)) and getattr(positions, "typecode", "q") in _INT_ARRAYS):
        if set(map(type, out)) != {int}:
            for p in out:
                if not isinstance(p, int) or isinstance(p, bool):
                    raise _bad(f"A row position is a whole number, in {what}.", p)
            out = [int(p) for p in out]
    low, high = min(out), max(out)
    if low < 0:
        raise _bad(f"A row position cannot be negative, in {what}.", low)
    if high >= n:
        raise _bad(f"Row {high:d} is out of range ({n:d} rows), in {what}.", high)
    return out


def _range_rows(start: Any, stop: Any, n: int) -> tuple:
    """Rows ``start`` to ``stop`` clipped as :func:`_clip` clips, at most
    :data:`MAX_POSITIONS` of them."""
    limit = MAX_POSITIONS
    a, b = _clip(start, stop, n)
    if b - a > limit:
        raise _too_many("rows", limit)
    return a, b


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

    def _share(self) -> "StoredFragment":
        """A new handle on the same sealed rows, released independently."""
        return StoredFragment(self.work_id, self.partition, self.columns, self.segment, id=self.id)

    def _bind(self, owner: Any) -> "StoredFragment":
        """This fragment as held by ``owner``: itself when no result holds it
        yet, else a copy sharing the same rows (a retry's result shares its
        parent's fragments, each read under its own result's guard)."""
        if self._owner is None:
            self._owner = owner
            return self
        if self._owner is owner:
            return self
        copy = self._share()
        copy._owner = owner
        return copy

    @property
    def n_rows(self) -> int:
        segment = self.segment
        return segment.n_rows if segment is not None else (self._released_rows or 0)

    def page(self, start: int, stop: int) -> Page:
        with _reading_of(self._owner):
            a, b = _clip(start, stop, self.n_rows)
            cols = _run_cells(self.segment.parts, range(len(self.columns)), a, b)
            return Page._trusted(a, b, self.columns, tuple(zip(*cols)) if cols else ((),) * (b - a))

    def cells(self, name: str) -> list:
        """Every cell of the column called ``name`` (first occurrence)."""
        with _reading_of(self._owner):
            j = next(c.index for c in self.columns if c.name == name)
            return self.segment.cells(j)

    def _contents(self) -> tuple:
        """``(column names, rows)``, unguarded: for an engine that holds a
        lease on the result the fragment belongs to (or built it itself)."""
        n = self.n_rows
        cols = _run_cells(self.segment.parts, range(len(self.columns)), 0, n)
        rows = [tuple(r) for r in zip(*cols)] if cols else [()] * n
        return [c.name for c in self.columns], rows

    def __repr__(self) -> str:
        return f"Fragment({self.id}, {self.work_id}, {self.partition}, rows={self.n_rows})"


class StoredGeometry:
    """The boundaries of one result set, keyed by row identifier. The first
    call to :meth:`rows` indexes all identifiers, including those for which
    no feature arrived. The index lives as long as the set's storage."""

    crs = "EPSG:4326"

    def __init__(self, features: dict, rows_set: "StoredSet") -> None:
        self._set = rows_set
        self._row_index: Optional[tuple] = None
        self._index_lock = threading.Lock()
        used = {}
        matched = 0
        for ids in rows_set._geoid_blocks():
            for g in ids:
                if g is not None and g in features:
                    matched += 1
                    used[g] = features[g]
        self._features: Optional[dict] = used
        #: How many of the features given no row uses (they are dropped).
        self.unused = len(features) - len(used)
        self.n_features = len(used)
        self.matched_rows = matched
        self.unmatched_rows = rows_set.n_rows - matched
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
        with self._set._read():
            return self._held().get(geoid)

    def features(self) -> Iterator[Feature]:
        """Yield one feature at a time. Close refuses the next step."""
        with self._set._read():
            values = iter(self._held().values())
        return self._iterate(values)

    def _iterate(self, values: Iterator[Feature]) -> Iterator[Feature]:
        while True:
            with self._set._read():
                item = next(values, None)
            if item is None:
                return
            yield item

    def _release(self) -> None:
        """Drop the features and index once the last read and lease end.
        Counts and bounds remain available."""
        # A suspended iterator may still reference this private dictionary.
        self._held().clear()
        self._features = None
        self._row_index = None

    def _build_index(self) -> tuple:
        """Group row positions by identifier in set order. Estimate 128 bytes
        for the mapping and its size record, 80 per entry for the dictionary
        slot and tuple header in addition to its key, and 40 per position for
        an integer and its tuple slot."""
        groups: dict = {}
        identifiers = itertools.chain.from_iterable(self._set._geoid_blocks())
        for row, key in enumerate(identifiers):
            groups.setdefault(key, []).append(row)
        size = 128 + 40 * self._set.n_rows
        for key, positions in groups.items():
            groups[key] = tuple(positions)
            size += 80 + _value_bytes(key)
        return groups, size

    def _index_bytes(self) -> int:
        """The extra storage held after a caller asks for row positions."""
        index = self._row_index
        return 0 if index is None else index[1]

    def rows(self, geoid: str) -> tuple:
        """The rows whose identifier is ``geoid``, in set order. The index is
        built holding no lock, for building it takes steps of the caller's
        turn; of two readers that build it at once, the first to finish
        publishes its own, and both use that one."""
        with self._set._read():
            self._held()
            index = self._row_index
            if index is None:
                built = self._build_index()
                with self._index_lock:
                    if self._row_index is None:
                        self._row_index = built
                    index = self._row_index
            return index[0].get(geoid, ())

    def __repr__(self) -> str:
        return f"GeometrySet(features={self.n_features}, matched={self.matched_rows}, unmatched={self.unmatched_rows})"


# --------------------------------------------------------------------------
# Result sets and views
# --------------------------------------------------------------------------


def set_state(coverage: Any, target: int, n_rows: int) -> str:
    """A result set's state, from its target's leaves and listings in
    ``coverage`` and the rows it holds: ``partial`` (rows held, some data
    unresolved), ``unresolved`` (no rows, some data unresolved), ``data`` or
    ``empty``. A listing still owed leaves the data unresolved: the places
    under it are not known to be all there are. Exports decide whether
    anything is missing from it."""
    unresolved = any(pc.is_leaf and pc.data == "unresolved" for pc in coverage.partitions if pc.partition.target == target)
    unresolved = unresolved or any(d.owed and d.target == target for d in getattr(coverage, "discoveries", ()))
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
        if self.geometry is not None:
            self.geometry._release()

    def _read(self) -> Any:
        """Guard one read: the owning result cannot release its storage
        until the read ends, and a closed result refuses it."""
        return _reading_of(self._owner)

    def _check(self) -> None:
        if self.columns is None:
            raise _bad("This result set's columns were never learned; it has no rows to read.")

    def _geoid_blocks(self) -> Iterator[list]:
        """The set's identifiers, in row order, a bounded number at a time
        (``None`` throughout when it has no identifier column). Called during
        construction or under the caller's single read guard. Acquiring
        another guard here could refuse a later block after close()."""
        n = self.n_rows
        pacer = _PACE.get()
        for a in range(0, n, SEAL_ROWS * 16):
            b = min(n, a + SEAL_ROWS * 16)
            if pacer is not None:
                pacer.step()
            else:
                step()
            if self._geoid_column is None:
                yield [None] * (b - a)
                continue
            out: list = []
            for seg, x, y in self._rows.spans(a, b):
                out.extend(seg.column(self._geoid_column).cells(x, y))
            yield out

    def _geoids(self) -> list:
        """Every identifier of the set, built for the caller and not kept."""
        with self._read():
            return [g for ids in self._geoid_blocks() for g in ids]

    def geoid(self, row: int) -> Optional[str]:
        with self._read():
            self._check()
            row = _int_arg(row, "row")
            if row >= self.n_rows:
                raise _bad(f"Row {row:d} is out of range ({self.n_rows:d} rows).", row)
            if self._geoid_column is None:
                return None
            seg, r = self._rows.locate(row)
            return seg.column(self._geoid_column).cells(r, r + 1)[0]

    def geoids(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        """:meth:`geoid` of each row from ``start`` to ``stop``, in order
        (``None`` throughout when the set has no identifier column)."""
        with self._read():
            self._check()
            a, b = _range_rows(start, stop, self.n_rows)
            if self._geoid_column is None:
                return (None,) * (b - a)
            j = self._geoid_column
            out: list = []
            for seg, x, y in self._rows.spans(a, b):
                out.extend(seg.column(j).cells(x, y))
            return tuple(out)

    def geoids_at(self, positions: Sequence) -> tuple:
        """:meth:`geoid` of each of ``positions``, in order."""
        with self._read():
            self._check()
            rows = _positions(positions, self.n_rows)
            if self._geoid_column is None:
                return (None,) * len(rows)
            out: list = [None] * len(rows)
            for seg, (where, at) in self._rows.group(rows).items():
                for i, cell in zip(where, seg.column(self._geoid_column).at(at)):
                    out[i] = cell
            return tuple(out)

    def take(self, positions: Sequence, *, columns: Any = None, typed: bool = False) -> PositionPage:
        """The rows at ``positions``, in that order (see
        :meth:`cendat.contracts.TableView.take`)."""
        with self._read():
            self._check()
            rows = _positions(positions, self.n_rows)
            chosen = _select(self.columns, columns)
            kinds = self._kinds(chosen, typed)
            groups = self._rows.group(rows)
            data: list = [[None] * len(rows) for _ in chosen]
            for seg, (where, at) in groups.items():
                with seg.reading(chosen) as made:
                    for out, column, j, kind in zip(data, made, chosen, kinds):
                        for i, cell in zip(where, _read_column_at(column, j, at, kind)):
                            out[i] = cell
            table = tuple(zip(*data)) if chosen else ((),) * len(rows)
            return PositionPage._trusted(tuple(rows), tuple(self.columns[j] for j in chosen), table, (None,) * len(chosen))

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
                with seg.reading(chosen) as made:
                    for out, column, j, kind in zip(data, made, chosen, kinds):
                        out.extend(_read_column(column, j, x, y, kind))
            rows = tuple(zip(*data)) if chosen else ((),) * (b - a)
            return Page._trusted(a, b, tuple(self.columns[j] for j in chosen), rows)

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
        """Read one page per step. Close refuses the next page."""
        with self._read():
            self._check()
        size = _batch_size(size)
        columns = _columns_arg(columns)
        _select(self.columns, columns)
        for start in range(0, self.n_rows, size):
            yield self.page(start, start + size, columns=columns, typed=typed)


def _stacked_type(kinds: set) -> str:
    """The effective type of a view's column from its sets' effective
    types: the one type they share; a decimal for integers with decimals;
    otherwise text."""
    if len(kinds) == 1:
        return next(iter(kinds))
    return "float" if kinds == {"int", "float"} else "string"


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
    a decimal (``float``) here when it is an integer in some sets and a
    decimal in the others, and text otherwise; a set that lacks a column
    reads as ``None`` in it.

    Every typed read of the view (:meth:`page`, :meth:`column`,
    :meth:`batches`, :meth:`take`, :meth:`to_records`, :meth:`to_csv`, and
    the keys :meth:`order` compares) gives such a column's cells as floats,
    the integer sets' rows too; an integer beyond 2**53 becomes the nearest
    float, like any other (read ``typed=False`` for its digits). Untyped
    reads give the text received, and each set's own reads keep its own
    type. The column's ``conflicts`` still names ``declared_type``.

    Telling things apart: a ``None`` cell is a genuine null where
    :meth:`present` is True and an absent column where it is False; a set
    whose schema was never learned contributes no rows and is listed in
    :attr:`unlearned_sets`; a set with a schema and no rows contributes no
    rows and is not. Where the stacked sets disagree about a column's
    metadata (label, concept, group, declared type, attribute, value
    labels, role), the view's column names the fields in ``conflicts`` and
    leaves them empty; :meth:`column_sources` gives each set's own column.
    """

    def __init__(self, sets: Sequence[StoredSet], indices: Sequence[int], *, owner: Any = None) -> None:
        self._sets = [s for s in sets]
        self._owners = tuple(dict.fromkeys(s._owner for s in sets if s._owner is not None))
        if not self._owners and owner is not None:
            self._owners = (owner,)  # even an empty selection belongs to its result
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
            effective = _stacked_type(types[key])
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
        #: The data columns some stacked set lacks (their cells can be absent).
        self._lacking = frozenset(4 + j for j in range(len(keys)) if any(m[j] is None for m in self._maps))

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

    def _check_open(self) -> None:
        for owner in self._owners:
            owner._check_open()

    def _exported(self, rows: Any) -> Any:
        """The view an export reads: this one, or the rows ``rows`` of it
        (:class:`_ChosenRows`), every position checked first."""
        if rows is None:
            return self
        return _ChosenRows(self, rows)

    def to_records(self, *, typed: bool = True, context: bool = True, allow_incomplete: bool = False,
                   rows: Optional[Sequence[int]] = None) -> Iterator[dict]:
        """Yield dictionaries until close, which refuses the next record.
        ``rows``: only those rows of the view, in that order."""
        from .export import records

        self._check_open()
        owner = self._sets[0]._owner if self._sets else None
        return records(owner, self._exported(rows), typed=typed, context=context, allow_incomplete=allow_incomplete)

    def to_csv(self, path: Any, *, typed: bool = True, context: bool = True, spreadsheet_safe: bool = False,
               allow_incomplete: bool = False, cancel: Any = None, rows: Optional[Sequence[int]] = None) -> Any:
        """Write CSV atomically. Close stops the export at the next row.
        ``rows``: only those rows of the view, in that order."""
        from .export import write_csv

        self._check_open()
        owner = self._sets[0]._owner if self._sets else None
        return write_csv(owner, self._exported(rows), path, typed=typed, context=context, spreadsheet_safe=spreadsheet_safe,
                         allow_incomplete=allow_incomplete, cancel=cancel)

    def row_id(self, row: int) -> tuple:
        self._check_open()
        row = _int_arg(row, "row")
        if row >= self.n_rows:
            raise _bad(f"Row {row:d} is out of range ({self.n_rows:d} rows).", row)
        k = bisect.bisect_right(self._starts, row) - 1
        return (self._indices[k], row - self._starts[k])

    @contextlib.contextmanager
    def _guarded(self) -> Iterator[None]:
        """One read of the view: every owner's read guard (a close after
        admission must not refuse a later set; a view may stack sets of
        distinct owners)."""
        with contextlib.ExitStack() as guards:
            for owner in self._owners:
                guards.enter_context(_reading_of(owner))
            yield

    def row_ids(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        """:meth:`row_id` of each row from ``start`` to ``stop``, in order."""
        with self._guarded():
            a, b = _range_rows(start, stop, self.n_rows)
            out: list = []
            k = bisect.bisect_right(self._starts, a) - 1 if a < self.n_rows else len(self._sets)
            row = a
            while row < b and k < len(self._sets):
                base = self._starts[k]
                y = min(b, self._starts[k + 1])
                out.extend(zip(itertools.repeat(self._indices[k]), range(row - base, y - base)))
                row = y
                k += 1
            return tuple(out)

    def row_ids_at(self, positions: Sequence) -> tuple:
        """:meth:`row_id` of each of ``positions``, in order."""
        with self._guarded():
            rows = _positions(positions, self.n_rows)
            starts, indices = self._starts, self._indices
            where = bisect.bisect_right
            out = []
            for p in rows:
                k = where(starts, p) - 1
                out.append((indices[k], p - starts[k]))
            return tuple(out)

    def take(self, positions: Sequence, *, columns: Any = None, typed: bool = False) -> PositionPage:
        """The rows at ``positions`` (any order, repeats allowed), in that
        order, in one read (see :meth:`cendat.contracts.TableView.take`)."""
        with self._guarded():
            return self._take(positions, columns, typed)

    def _take(self, positions: Any, columns: Any, typed: bool) -> PositionPage:
        rows = _positions(positions, self.n_rows)
        chosen = _select(self.columns, columns)
        m = len(rows)
        starts = self._starts
        where = bisect.bisect_right
        # The set of each position, then each set's rows grouped by segment.
        sets = [where(starts, p) - 1 for p in rows] if len(self._sets) > 1 else [0] * m
        by_set: dict = {}
        for i, (k, p) in enumerate(zip(sets, rows)):
            entry = by_set.get(k)
            if entry is None:
                entry = by_set[k] = ([], [])
            entry[0].append(i)
            entry[1].append(p - starts[k])
        groups = []  # (set position, segment, indices, segment rows)
        for k, (where_i, set_rows) in by_set.items():
            for seg, (idx, at) in self._sets[k]._rows.group(set_rows).items():
                groups.append((k, seg, [where_i[x] for x in idx], at))
        data: list = []
        kinds = []
        for j in chosen:
            if j < 4:
                values = [c[j] for c in self._context]
                if j == 1 and not typed:
                    values = [str(v) for v in values]
                data.append([values[k] for k in sets])
            else:
                data.append([None] * m)
            kinds.append(self.columns[j].effective_type if typed and j >= 4 else None)
        # Per stacked set: (output column, the set's own column, type) for
        # each chosen data column the set has.
        wanted = {k: [(data[c], self._maps[k][j - 4], kinds[c]) for c, j in enumerate(chosen)
                      if j >= 4 and self._maps[k][j - 4] is not None] for k in by_set}
        for k, seg, idx, at in groups:
            with seg.reading([src for _, src, _ in wanted[k]]) as made:
                if len(idx) == 1:
                    # The common case of a scattered read: one row of this
                    # segment. One call per cell, no list per column.
                    i, r = idx[0], at[0]
                    for column, (out, src, kind) in zip(made, wanted[k]):
                        if kind is None or (kind == "int" and type(column) is IntColumn):
                            out[i] = column.one(r, kind)
                        else:
                            out[i] = _read_column_at(column, src, at, kind)[0]
                    continue
                for column, (out, src, kind) in zip(made, wanted[k]):
                    for i, cell in zip(idx, _read_column_at(column, src, at, kind)):
                        out[i] = cell
        present = []
        for j in chosen:
            if j in self._lacking:
                has = [m_[j - 4] is not None for m_ in self._maps]
                present.append(tuple([has[k] for k in sets]))
            else:
                present.append(None)
        table = tuple(zip(*data)) if chosen else ((),) * m
        return PositionPage._trusted(tuple(rows), tuple(self.columns[j] for j in chosen), table, tuple(present))

    def order(self, keys: Sequence, *, rows: Optional[Sequence] = None, cancel: Any = None, progress: Any = None) -> array:
        """The positions of the view's rows (or of ``rows``) ordered by
        ``keys`` (see :meth:`cendat.contracts.TableView.order` and
        :func:`order_view`)."""
        return order_view(self, keys, rows=rows, cancel=cancel, progress=progress)

    def _add_cells(self, data: list, k: int, chosen: Sequence, a: int, b: int, typed: bool) -> None:
        """Rows ``a`` to ``b`` of view columns ``chosen`` from set position
        ``k``, added to each of ``data``."""
        s = self._sets[k]
        held = []  # (where the cells go, the set's own column, its type)
        for out, j in zip(data, chosen):
            src = None if j < 4 else self._maps[k][j - 4]
            if j < 4:
                value = self._context[k][j]
                if j == 1 and not typed:
                    value = str(value)
                out.extend([value] * (b - a))
            elif src is None:
                out.extend([None] * (b - a))
            else:
                held.append((out, src, self.columns[j].effective_type if typed else None))
        if not held:
            return
        wanted = [src for _, src, _ in held]
        for seg, x, y in s._rows.spans(a, b):
            with seg.reading(wanted) as made:
                for column, (out, src, kind) in zip(made, held):
                    out.extend(_read_column(column, src, x, y, kind))

    def page(self, start: int, stop: int, *, columns: Any = None, typed: bool = False) -> Page:
        with contextlib.ExitStack() as guards:
            # A close after admission must not reject a later set of the
            # same result. A view can also stack sets from distinct owners.
            for owner in self._owners:
                guards.enter_context(_reading_of(owner))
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
                self._add_cells(data, k, chosen, x, y, typed)
            row = base + y
            k += 1
        rows = tuple(zip(*data)) if chosen else ((),) * (b - a)
        return Page._trusted(a, b, tuple(self.columns[j] for j in chosen), rows)

    def column(self, which: Any, start: int = 0, stop: Optional[int] = None, *, typed: bool = False) -> tuple:
        j = _one_column(self.columns, which)
        page = self.page(start, stop, columns=[j], typed=typed)
        return tuple(r[0] for r in page.rows)

    def column_sources(self, which: Any) -> tuple:
        """For a data column: ``(set index, that set's own column or None)``
        per stacked set, None where the set lacks the column. A context
        column is every set's own: ``(set index, None)`` throughout."""
        self._check_open()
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
        self._check_open()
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
        """Read one stacked page per step. Close refuses the next page."""
        self._check_open()
        size = _batch_size(size)
        columns = _columns_arg(columns)
        _select(self.columns, columns)
        for start in range(0, self.n_rows, size):
            yield self.page(start, start + size, columns=columns, typed=typed)


class _ChosenRows:
    """Rows ``rows`` of a view, in that order, read as an export reads a
    view: the view's columns, sets and states, and :meth:`batches` of
    :class:`~cendat.contracts.PositionPage` read through
    :meth:`StoredView.take`, so every read is guarded as the view's own.
    Every position is checked when it is made, before anything is read."""

    def __init__(self, view: "StoredView", rows: Any) -> None:
        if (isinstance(rows, (str, bytes, bytearray, Mapping)) or not hasattr(rows, "__len__")
                or not hasattr(rows, "__getitem__")):
            raise _bad("rows is a sequence of row positions (a list, a tuple, a range or an array).", type(rows).__name__)
        for a in range(0, len(rows), MAX_POSITIONS):
            _positions(rows[a:a + MAX_POSITIONS], view.n_rows, what="rows")
        self._view = view
        self._rows = rows
        self.columns = view.columns
        self.n_rows = len(rows)

    @property
    def set_indices(self) -> tuple:
        return self._view.set_indices

    @property
    def set_states(self) -> tuple:
        return self._view.set_states

    def batches(self, size: int = 10_000, *, columns: Any = None, typed: bool = False) -> Iterator[PositionPage]:
        size = _batch_size(size)
        rows = self._rows
        for a in range(0, len(rows), size):
            yield self._view.take(rows[a:a + size], columns=columns, typed=typed)


# --------------------------------------------------------------------------
# Ordering a view
# --------------------------------------------------------------------------


#: Rows one step of an ordering reads, splits, sorts or copies; each step
#: holds the interpreter for at most a few milliseconds in one call.
ORDER_STEP = 16_384
#: The most keys one ordering takes.
MAX_ORDER_KEYS = 64
#: What the ordering of one row holds while it runs (its position in the
#: lists of positions, and the lists that sort it), and what one key value
#: of a row holds (its slot, and a number or a text's header); counted in
#: the result's ``held_bytes`` while the ordering runs.
ORDER_ROW_BYTES = 72
ORDER_VALUE_BYTES = 40
ORDER_TEXT_BYTES = 64


class _Missing:
    """The key of a row whose set lacks the column: after every null."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "ABSENT"


_ABSENT = _Missing()


def _order_keys(view: "StoredView", keys: Any) -> list:
    """``keys`` as ``[(view column, descending)]``, most significant first."""
    if isinstance(keys, (str, int, OrderKey)):
        keys = (keys,)
    if keys is None or isinstance(keys, (bytes, bytearray, Mapping)) or not hasattr(keys, "__iter__"):
        raise _bad("keys is a sequence of columns or OrderKey values.", type(keys).__name__)
    items = list(itertools.islice(keys, MAX_ORDER_KEYS + 1))
    if len(items) > MAX_ORDER_KEYS:
        raise _too_many("keys", MAX_ORDER_KEYS)
    out = []
    for item in items:
        if isinstance(item, OrderKey):
            out.append((_one_column(view.columns, item.column), item.descending))
        else:
            out.append((_one_column(view.columns, item), False))
    return out


class _Ordering:
    """One run of :func:`order_view`: its steps, each checking the cancel
    token and the result's state, and the working storage it holds,
    counted in the first owner's ``held_bytes``."""

    def __init__(self, view: "StoredView", pacer: Pacer) -> None:
        self.view = view
        self.pacer = pacer
        self.owner = view._owners[0] if view._owners else None
        self.held = 0

    def step(self, rows: int = 0) -> None:
        self.view._check_open()
        self.pacer.step(rows)

    def hold(self, nbytes: int) -> None:
        """Count ``nbytes`` more (or, negative, fewer) held."""
        self.held += nbytes
        if self.owner is not None:
            self.owner._scratch_add(nbytes)

    def release(self) -> None:
        if self.owner is not None and self.held:
            self.owner._scratch_add(-self.held)
        self.held = 0

    def drop(self, items: list) -> None:
        """Empty a large list a step at a time: freeing a million values
        at once is one long call."""
        while items:
            del items[-ORDER_STEP:]
            self.step()


def _key_cells(segment: Segment, j: int, a: int, b: int, kind: Optional[str], cache: dict) -> tuple:
    """Rows ``a`` to ``b`` of column ``j`` of ``segment`` as key values
    (numbers for a numeric column, text otherwise, None for a null), and
    what they hold beyond their slots."""
    column = segment.column(j)
    numeric = kind in ("int", "float")
    if isinstance(column, IntColumn) and numeric:
        values = column.data[a:b].tolist()
        if kind == "float":  # a view's decimal column: compared as the floats it hands out
            null = column.null
            values = [None if v == null else float(v) for v in values]
        elif column.null in values:
            null = column.null
            values = [None if v == null else v for v in values]
        return values, (b - a) * ORDER_VALUE_BYTES
    if isinstance(column, DictColumn):
        codes = column.codes[a:b]
        if not numeric:
            return list(map(column.values.__getitem__, codes)), 0
        table = cache.get((segment.token, j))
        if table is None:
            # Every value converted once for the whole ordering; a value
            # that does not convert may belong to rows outside the set, so
            # then each span converts only what its codes use (:func:`_coded`).
            try:
                table = _typed(list(column.values), kind, j)
            except ConversionError:
                table = False
            cache[segment.token, j] = table
        if table is False:
            return _coded(column, codes, kind, j), 0
        return list(map(table.__getitem__, codes)), 0
    cells = _typed(column.cells(a, b), kind, j)
    rows = max(1, len(column))
    return cells, (b - a) * (ORDER_VALUE_BYTES if numeric else ORDER_TEXT_BYTES + column.nbytes // rows)


def _key_values(view: "StoredView", j: int, run: _Ordering) -> tuple:
    """Every row's key value of view column ``j``, in the view's order, read
    a step at a time under the view's read guard; and whether any is a null
    or absent."""
    out: list = []
    kind = view.columns[j].effective_type
    cache: dict = {}
    missing = False
    for k, s in enumerate(view._sets):
        n = s.n_rows
        if j < 4:
            value = view._context[k][j]
            for a in range(0, n, ORDER_STEP):
                out.extend(itertools.repeat(value, min(n, a + ORDER_STEP) - a))
                run.step(min(n, a + ORDER_STEP) - a)
            continue
        src = view._maps[k][j - 4]
        if src is None:
            missing = missing or n > 0
            for a in range(0, n, ORDER_STEP):
                out.extend(itertools.repeat(_ABSENT, min(n, a + ORDER_STEP) - a))
                run.step(min(n, a + ORDER_STEP) - a)
            continue
        for a in range(0, n, ORDER_STEP):
            b = min(n, a + ORDER_STEP)
            with view._guarded():
                for seg, x, y in s._rows.spans(a, b):
                    cells, nbytes = _key_cells(seg, src, x, y, kind, cache)
                    missing = missing or None in cells
                    out.extend(cells)
                    run.hold(nbytes + 8 * (y - x))
            run.step(b - a)
    return out, missing


def _sample_sort(rows: list, key: Any, run: _Ordering) -> list:
    """``rows`` stably sorted by ``key`` (ascending), no one call sorting or
    copying more than about :data:`ORDER_STEP` rows.

    A sample of the keys chooses splitters; the rows are taken a step at a
    time, each step sorted and cut at the splitters into buckets (between
    two splitters, or equal to one); each bucket between splitters is then
    sorted (a bucket still too large is sorted the same way again), and the
    buckets are joined in order. A bucket of rows equal to one splitter
    needs no sort: its rows arrive in order. Every sort is stable, and the
    steps are taken in order, so rows with equal keys keep their order."""
    m = len(rows)
    if m <= ORDER_STEP:
        rows = sorted(rows, key=key)
        run.step(2 * m)
        return rows
    wanted = 2 * -(-m // ORDER_STEP)
    rng = random.Random(m)
    sample = sorted(key(rows[i]) for i in rng.sample(range(m), min(m, 32 * wanted)))
    every = max(1, len(sample) // wanted)
    splitters: list = []
    for v in sample[every::every]:
        if not splitters or splitters[-1] < v:
            splitters.append(v)
    del sample
    run.step()
    buckets: list = [[] for _ in range(2 * len(splitters) + 1)]
    left, right = bisect.bisect_left, bisect.bisect_right
    for a in range(0, m, ORDER_STEP):
        part = sorted(rows[a:a + ORDER_STEP], key=key)
        keys = list(map(key, part))
        lo = 0
        end = len(part)
        first = left(splitters, keys[0])  # splitters below every key of the part take nothing
        for s in range(first, len(splitters)):
            if lo >= end:
                break
            v = splitters[s]
            eq = left(keys, v, lo)
            gt = right(keys, v, eq)
            if eq > lo:
                buckets[2 * s].extend(part[lo:eq])
            if gt > eq:
                buckets[2 * s + 1].extend(part[eq:gt])
            lo = gt
        if lo < end:
            buckets[-1].extend(part[lo:])
        run.step(len(part))
    out: list = []
    for b, bucket in enumerate(buckets):
        if b % 2 == 0 and len(bucket) > 1:
            if len(bucket) > 2 * ORDER_STEP:
                bucket = _sample_sort(bucket, key, run)
            else:
                bucket.sort(key=key)
        for a in range(0, len(bucket), ORDER_STEP):
            out.extend(bucket[a:a + ORDER_STEP])
            run.step(min(len(bucket), a + ORDER_STEP) - a)
        buckets[b] = None
    return out


def _order_by(perm: list, values: list, descending: bool, missing: bool, run: _Ordering) -> list:
    """``perm`` stably ordered by ``values``: the values in order (or in
    reverse), then the nulls, then the absent cells, each in the order of
    ``perm``."""
    if missing:
        valued: list = []
        nulls: list = []
        absent: list = []
        for a in range(0, len(perm), ORDER_STEP):
            for i in perm[a:a + ORDER_STEP]:
                v = values[i]
                if v is None:
                    nulls.append(i)
                elif v is _ABSENT:
                    absent.append(i)
                else:
                    valued.append(i)
            run.step(min(len(perm), a + ORDER_STEP) - a)
    else:
        valued, nulls, absent = perm, [], []
        run.step(len(perm))
    key = values.__getitem__
    if descending:
        # Reversed, sorted stably, reversed again: the values descending,
        # and rows with equal values still in their order.
        valued.reverse()
        valued = _sample_sort(valued, key, run)
        valued.reverse()
    else:
        valued = _sample_sort(valued, key, run)
    for tail in (nulls, absent):
        for a in range(0, len(tail), ORDER_STEP):
            valued.extend(tail[a:a + ORDER_STEP])
        run.step()
    return valued


def order_view(view: "StoredView", keys: Any, *, rows: Any = None, cancel: Any = None, progress: Any = None) -> array:
    """The positions of ``view``'s rows (or of ``rows``) ordered by
    ``keys`` (see :meth:`cendat.contracts.TableView.order`).

    How: for each key, least significant first, every row's key value is
    read (:func:`_key_values`: a numeric column's integers are copied out of
    their buffer, a dictionary column's values are shared, not copied, text
    is decoded once), and the rows are stably sorted by it
    (:func:`_sample_sort`); so a sort by several keys is a sort by the last,
    then by each key before it. Every step handles at most
    :data:`ORDER_STEP` rows in one call; the longest single call is the
    sort of one bucket (about :data:`ORDER_STEP` rows, at most twice that)
    or of one step's rows. ``cancel`` and ``close()`` are seen between
    steps. While it runs, the values and positions it holds are counted in
    the first owning result's ``held_bytes`` (estimated:
    :data:`ORDER_ROW_BYTES` a row ordered, :data:`ORDER_VALUE_BYTES` a
    number read and :data:`ORDER_TEXT_BYTES` and the text of a cell read);
    the array returned is the caller's and is not counted."""
    check_pacing(cancel, progress)
    with view._guarded():
        order_keys = _order_keys(view, keys)
        n = view.n_rows
        if rows is not None:
            if (isinstance(rows, (str, bytes, bytearray, Mapping)) or not hasattr(rows, "__len__")
                    or not hasattr(rows, "__getitem__")):
                raise _bad("rows is a sequence of row positions (a list, a tuple, a range or an array).", type(rows).__name__)
            if len(rows) > n:
                raise _too_many("rows (more than the view has)", n)
    m = n if rows is None else len(rows)
    total = len(order_keys) * (n + 3 * m) + 2 * m
    pacer = Pacer(cancel, progress, total, "order")
    run = _Ordering(view, pacer)
    with unwrapped():
        try:
            pacer.start()
            run.step()
            perm: list = []
            for a in range(0, m, ORDER_STEP):
                b = min(m, a + ORDER_STEP)
                if rows is None:
                    perm.extend(range(a, b))
                else:
                    perm.extend(_positions(rows[a:b], n, ORDER_STEP, "rows"))
                run.step(b - a)
            run.hold(ORDER_ROW_BYTES * m)
            for j, descending in reversed(order_keys):
                before = run.held
                values, missing = _key_values(view, j, run)
                perm = _order_by(perm, values, descending, missing, run)
                run.drop(values)
                run.hold(before - run.held)
            out = array("I" if n <= 0xFFFFFFFF else "Q")
            for a in range(0, len(perm), ORDER_STEP):
                out.extend(perm[a:a + ORDER_STEP])
                run.step(min(len(perm), a + ORDER_STEP) - a)
            run.drop(perm)
            pacer.finish()
            return out
        finally:
            run.release()


# --------------------------------------------------------------------------
# Effective types
# --------------------------------------------------------------------------


def _is_int_column(item: Any, j: int) -> bool:
    """Whether column ``j`` of a piece's (or segment's) rows is held as
    integers, whose cells are all numbers."""
    segment = item.segment if isinstance(item, Piece) else item
    return isinstance(segment, Segment) and segment.is_int(j)


def whole_number_type(segments: Sequence, j: int) -> tuple:
    """How the measure in column ``j`` of ``segments``, declared ``int``, is
    read: ``(effective type, decimal cells, cells that are not numbers,
    whole numbers too large to read exactly)``, the counts of non-null
    cells over every segment.

    ``"int"`` when every cell is a whole number that fits in 64 bits.
    Else ``"float"`` when every cell is a finite decimal number, at least
    one has a fractional part or an exponent, and every whole number is
    read back from a float as the same number (none is too large for 64
    bits, and ``float(n) == n``): no digit is lost. Else ``"string"``.
    Whether a float holds each whole number exactly is checked only for a
    column that would otherwise be ``"float"``.
    """
    decimal = oversized = other = 0
    for seg in segments:
        if not _is_int_column(seg, j):
            d, o, x = seg.int_misfits(j)
            decimal, oversized, other = decimal + d, oversized + o, other + x
    if oversized or other:
        return "string", decimal, other, oversized
    if not decimal:
        return "int", 0, 0, 0
    inexact = sum(seg.inexact_ints(j) for seg in segments)
    if inexact:
        return "string", decimal, 0, inexact
    return "float", decimal, 0, 0


def effective_columns(columns: tuple, segments: Sequence, widened: Optional[list] = None) -> tuple:
    """The columns with their effective types, and the notices for columns
    that fell back to text: ``(columns, ((name, cells that are not
    numbers, whole numbers too large to read exactly), ...))``.
    ``widened``, when given, is a list to which ``(name, cells with a
    fractional part or an exponent)`` is appended for each measure
    declared ``int`` that is read as ``float``.

    A declared ``float`` measure in which some non-null cell does not parse
    as a finite decimal number is text for the set. A declared ``int``
    measure is read as :func:`whole_number_type` decides, over every
    segment of the set. No cell changes: only how the column is read.
    Geography codes, ``NAME`` and ``GEO_ID`` are always text.
    """
    out = []
    fallbacks = []
    for c in columns:
        declared = c.declared_type
        effective = "string"
        if c.role == "measure" and declared == "int":
            effective, decimal, other, too_large = whole_number_type(segments, c.index)
            if effective == "string":
                fallbacks.append((c.name, other, too_large))
            elif effective == "float" and widened is not None:
                widened.append((c.name, decimal))
        elif c.role == "measure" and declared == "float":
            bad = sum(seg.type_errors(c.index, declared) for seg in segments if not _is_int_column(seg, c.index))
            if bad:
                fallbacks.append((c.name, bad, 0))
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
        self._active = True  # changed under the result's lock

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
        with self._result._reading(leased=True):
            return dict(geometry._held())

    @property
    def holders(self) -> tuple:
        """What keeps the result's storage alive; a result that shares these
        rows takes its own hold on each."""
        return self._check().holders

    def release(self) -> None:
        """End the lease: it is counted once, whatever fails around it. While
        it is still :attr:`active` it has not been, and may be released again;
        afterwards that does nothing, also when freeing what it held last raised
        an error (a file that could not be closed)."""
        self._result._end_use("_leases", self)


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
    archive holds its rows in memory, or reads them from the archive's files,
    which stay open until :meth:`close` or, without it, until the result is
    collected (:func:`~cendat.engine.load_result`).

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
        #: The pieces of each leaf partition, built on first use and then
        #: counted by held_bytes until the last reader and lease finish.
        self._segment_index: Optional[dict] = None
        #: The run's account and the bytes it holds for this result
        #: (:meth:`_charged`), given back when the storage is released.
        self._account: Any = None
        self._charge = 0
        #: Working storage of readers in progress that build something of
        #: their own (an ordering), counted in :attr:`held_bytes`.
        self._scratch = 0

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

    def _end_use(self, counter: str, lease: Optional[ResultLease] = None) -> None:
        """One use fewer, and what the last one frees. ``lease``: the one that
        ends, if it has not yet: it is inactive from the moment it is counted and
        not before, so an error raised earlier leaves it to be released again,
        and one raised later does not."""
        with self._lock:
            if lease is not None:
                if not lease._active:
                    return
                lease._active = False
            setattr(self, counter, getattr(self, counter) - 1)
            last = self._take_last()
        self._free(last)

    def _take_last(self) -> tuple:
        """Called with the lock held: what to free now (:meth:`_free`), if the
        result is closed and nothing reads or leases it any more. Whoever is
        given it is the only one who is."""
        if not self._closed or self._released or self._readers or self._leases:
            return ()
        self._released = True
        holders, self._holders = self._holders, []
        # Release the rows and lazy indexes. The closed result keeps
        # its ledger in held_bytes even when retained_bytes is zero.
        # A retry's pieces still hold any rows shared with the retry.
        self._segment_index = None
        account, charge = self._account, self._charge
        self._account, self._charge = None, 0
        steps = [s._release for s in self.sets]
        if account is not None and charge:
            steps.append(functools.partial(account.reduce, {"retained_bytes": charge}))
        return (*steps, *(h.release for h in holders))

    @staticmethod
    def _free(steps: tuple) -> None:
        """Take every step, whatever one of them raises; then raise the first
        error."""
        failed: Optional[BaseException] = None
        for take in steps:
            try:
                take()
            except BaseException as exc:  # noqa: BLE001 - raised below, when all has been freed
                failed = failed or exc
        if failed is not None:
            raise failed

    def _charged(self, account: Any) -> int:
        """Make ``account`` (the run's) hold exactly what this result
        retains (:func:`retained_of`) as ``retained_bytes``, from what it
        held before, and give it back when the result's storage is
        released. The bytes held."""
        held = retained_of(self)
        used = account.used("retained_bytes")
        if held > used:
            raise ValueError("Cannot publish unreserved storage")
        if held < used:
            account.reduce({"retained_bytes": used - held})
        with self._lock:
            if self._released:  # pragma: no cover - a result is charged before anyone can close it
                account.reduce({"retained_bytes": held})
                return 0
            self._account, self._charge = account, held
        return held

    def _scratch_add(self, nbytes: int) -> None:
        with self._lock:
            self._scratch += nbytes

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
            last = self._take_last()
        self._free(last)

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
            if summary.discoveries_owed:
                parts.append(f"{summary.discoveries_owed} listing(s) of places that could not be read")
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
        """Yield sets while open. Close refuses the next step."""
        for table in self.sets:
            self._check_open()
            yield table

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
        return StoredView([self.sets[i] for i in indices], indices, owner=self)

    def segments_of(self, partition: str) -> tuple:
        """The pieces holding one leaf partition's rows, in row order."""
        with self._reading():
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
        with self._reading():
            return tuple(f for s in self.sets for f in s.fragments if f.partition == partition)

    @property
    def holders(self) -> tuple:
        """What keeps the storage alive, until it is released."""
        with self._lock:
            return tuple(self._holders)

    @property
    def retained_bytes(self) -> int:
        """Storage subject to the run's limit, including shared rows and
        storage a lease keeps alive, zero once released."""
        return self._measure(retained_of)

    @property
    def held_bytes(self) -> int:
        """Estimated bytes including notices, work history and lazy indexes.
        The ledger remains accessible after the storage is released."""
        return self._measure(held_bytes)

    def _measure(self, count: Any) -> int:
        """Keep storage alive for a count even when already closed. After
        release only the immutable ledger can contribute to the count."""
        with self._lock:
            self._readers += 1
        try:
            return count(self)
        finally:
            self._end_use("_readers")

    # -- conversions and exports -------------------------------------------

    def to_records(self, *, typed: bool = True, context: bool = True, sets: Optional[Sequence[int]] = None,
                   allow_incomplete: bool = False) -> Iterator[dict]:
        """Yield dictionaries until close, which refuses the next record."""
        from .export import records

        return records(self, self.view(sets), typed=typed, context=context, allow_incomplete=allow_incomplete)

    def to_csv(self, path: Any, *, typed: bool = True, context: bool = True, sets: Optional[Sequence[int]] = None,
               spreadsheet_safe: bool = False, allow_incomplete: bool = False, cancel: Any = None) -> Any:
        """Write CSV atomically. Close stops the export at the next row."""
        from .export import write_csv

        return write_csv(self, self.view(sets), path, typed=typed, context=context, spreadsheet_safe=spreadsheet_safe,
                         allow_incomplete=allow_incomplete, cancel=cancel)

    def to_polars(self, *, concat: Any = False, typed: bool = True, schema_overrides: Any = None, context: bool = True,
                  sentinels: str = "keep", sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False) -> Any:
        """Polars frames of the rows (:func:`cendat.convert.to_polars`)."""
        from cendat.convert import to_polars

        return to_polars(self, concat=concat, typed=typed, schema_overrides=schema_overrides, context=context,
                         sentinels=sentinels, sets=sets, allow_incomplete=allow_incomplete)

    def to_pandas(self, *, concat: Any = False, typed: bool = True, dtypes: Any = None, context: bool = True,
                  sentinels: str = "keep", sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False) -> Any:
        """pandas frames of the rows (:func:`cendat.convert.to_pandas`)."""
        from cendat.convert import to_pandas

        return to_pandas(self, concat=concat, typed=typed, dtypes=dtypes, context=context, sentinels=sentinels,
                         sets=sets, allow_incomplete=allow_incomplete)

    def to_geopandas(self, *, concat: Any = True, how: str = "left", typed: bool = True, dtypes: Any = None,
                     context: bool = True, sentinels: str = "keep", sets: Optional[Sequence[int]] = None,
                     allow_incomplete: bool = False) -> Any:
        raise not_available("Result.to_geopandas()")

    def tabulate(self, *variables: str, strat_by: Optional[str] = None, weight_var: Optional[str] = None,
                 weight_div: Optional[float] = None, where: Any = None, logic: Any = "all", digits: int = 1,
                 sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False, cancel: Any = None,
                 progress: Optional[Callable[[int, int], Any]] = None) -> Any:
        """A frequency table of ``variables`` (:func:`cendat.tabulate.tabulate`)."""
        from cendat.tabulate import tabulate

        return tabulate(self, *variables, strat_by=strat_by, weight_var=weight_var, weight_div=weight_div, where=where,
                        logic=logic, digits=digits, sets=sets, allow_incomplete=allow_incomplete, cancel=cancel,
                        progress=progress)

    # -- saving --------------------------------------------------------------

    def save(self, folder: Any, *, overwrite: bool = False, app_files: Any = None, cancel: Any = None,
             progress: Any = None) -> Any:
        """Save the result (:func:`cendat.engine.archive.save_result`);
        ``app_files`` are a front end's own files, never interpreted and
        never searched for a key. ``cancel`` and ``progress`` as
        :meth:`cendat.contracts.Result.save` says."""
        from .archive import save_result

        return save_result(self, folder, overwrite=overwrite, app_files=app_files, cancel=cancel, progress=progress)

    def estimate_archive_bytes(self) -> int:
        from .archive import estimate_archive_bytes

        return estimate_archive_bytes(self)

    def __repr__(self) -> str:
        s = self.coverage.summary()
        state = "complete" if self.complete else "incomplete"
        rows = sum(x.n_rows for x in self.sets)
        return f"Result({self.run_id}, {len(self.sets)} set(s), {rows} row(s), {state}, {s.unresolved} unresolved)"


# What a segment is made of once it is sealed. Imported last: it reads and makes
# the columns above.
from . import blocks as _blocks  # noqa: E402
