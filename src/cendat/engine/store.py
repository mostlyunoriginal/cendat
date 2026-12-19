"""Result storage: how rows are held, and the readers that implement the
contract's result interfaces.

Rows are stored by column, one :class:`Segment` per reply (or join) and leaf
partition. Each column of a segment is encoded on its own, choosing the
smallest of three layouts (measured by ``benchmarks/storage_layouts.py``):

* :class:`DictColumn`: a table of the distinct values and one small integer
  per row, for columns with few distinct values (codes, annotations,
  sentinels, nulls);
* :class:`IntColumn`: 32- or 64-bit integers, for columns whose every
  non-null cell is an integer written in its one canonical form, so the
  text read back is exactly the text received;
* :class:`TextColumn`: the UTF-8 text of every cell, end to end, with the end
  offset of each cell (a high bit marks a null).

Cells read back are ``str`` or ``None`` exactly as received. The layout is
private to this module and to the archive, which writes the same buffers to
disk and reads them back through memory maps. Everything else reads rows
through :class:`StoredSet`, :class:`StoredView` and :class:`StoredResult`,
which implement :class:`~cendat.contracts.ResultSet`,
:class:`~cendat.contracts.TableView` and :class:`~cendat.contracts.Result`.

A segment never changes once built, so a retry's result shares the segments
of the partitions its parent had already settled instead of copying them.
"""

from __future__ import annotations

import bisect
import itertools
import math
import re
import sys
from array import array
from typing import Any, Iterator, Optional, Sequence

from cendat.contracts import (
    Column,
    Feature,
    IncompleteResultError,
    Issue,
    Page,
    QueryError,
    RunStateError,
    fragment_id,
)
from cendat.contracts.errors import describe_value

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


def parses_int(text: str) -> bool:
    """Whether ``text`` is a whole number that fits in 64 bits."""
    if _INT_RE.fullmatch(text) is None:
        return False
    return INT64_MIN <= int(text) <= INT64_MAX


def parses_float(text: str) -> bool:
    """Whether ``text`` is a finite decimal number."""
    return _FLOAT_RE.fullmatch(text) is not None and math.isfinite(float(text))


_PARSERS = {"int": parses_int, "float": parses_float}


def convert(cells: list, kind: str) -> list:
    """Cells of an ``int`` or ``float`` column as numbers; text unchanged."""
    if kind == "int":
        return [None if c is None else int(c) for c in cells]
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
        check = _PARSERS[kind]
        return sum(1 for c in self.cells(0, len(self)) if c is not None and not check(c))

    @property
    def nbytes(self) -> int:
        return len(self.ends) * self.ends.itemsize + len(self.blob)

    def buffers(self) -> tuple:
        return (("ends", self.ends), ("blob", self.blob))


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
        check = _PARSERS[kind]
        bad = {i for i, v in enumerate(self.values) if v is not None and not check(v)}
        if not bad:
            return 0
        return sum(1 for c in self.codes if c in bad)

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

    @property
    def nbytes(self) -> int:
        return len(self.data) * self.data.itemsize

    def buffers(self) -> tuple:
        return (("data", self.data),)


def _try_ints(cells: Sequence) -> Any:
    present = [c for c in cells if c is not None]
    if not present:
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
    three layouts."""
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


class Segment:
    """The rows of one reply (or join) for one leaf partition, by column, in
    the set's column order. Immutable once built."""

    __slots__ = ("columns", "n_rows", "partition", "work", "_errors", "holder")

    def __init__(self, columns: tuple, n_rows: int, partition: str, work: str, holder: Any = None) -> None:
        if any(len(c) != n_rows for c in columns):
            raise ValueError("every column of a segment has n_rows cells")
        self.columns = columns
        self.n_rows = n_rows
        self.partition = partition
        self.work = work
        self._errors: dict = {}
        self.holder = holder

    @classmethod
    def from_rows(cls, rows: Sequence, positions: Sequence, *, partition: str, work: str) -> "Segment":
        """Build from reply rows. ``positions[j]`` is where the set's column
        ``j`` is found in a reply row (``None``: not in the reply, all null)."""
        n = len(rows)
        by_position = list(zip(*rows)) if n else []
        columns = []
        for p in positions:
            cells = (None,) * n if p is None else by_position[p] if n else ()
            columns.append(encode_column(cells))
        return cls(tuple(columns), n, partition, work)

    def type_errors(self, j: int, kind: str) -> int:
        """How many non-null cells of column ``j`` do not parse as ``kind``."""
        key = (j, kind)
        if key not in self._errors:
            self._errors[key] = self.columns[j].type_errors(kind)
        return self._errors[key]

    @property
    def nbytes(self) -> int:
        return sum(c.nbytes for c in self.columns)

    def __repr__(self) -> str:
        return f"Segment({self.partition}, {self.work}, rows={self.n_rows})"


def _read(segment: Segment, j: int, a: int, b: int, kind: Optional[str]) -> list:
    column = segment.columns[j]
    if kind == "int" and isinstance(column, IntColumn):
        return column.ints(a, b)
    cells = column.cells(a, b)
    return convert(cells, kind) if kind in ("int", "float") else cells


class _Rows:
    """Segments read as one run of rows."""

    __slots__ = ("segments", "starts", "n_rows")

    def __init__(self, segments: Sequence[Segment]) -> None:
        self.segments = tuple(segments)
        starts = [0]
        for s in self.segments:
            starts.append(starts[-1] + s.n_rows)
        self.starts = starts
        self.n_rows = starts[-1]

    def spans(self, start: int, stop: int) -> Iterator[tuple]:
        """(segment, start within it, stop within it) covering rows
        ``start`` to ``stop``."""
        if start >= stop:
            return
        k = bisect.bisect_right(self.starts, start) - 1
        while start < stop and k < len(self.segments):
            seg = self.segments[k]
            base = self.starts[k]
            a = start - base
            b = min(stop - base, seg.n_rows)
            if b > a:
                yield seg, a, b
            start = base + b
            k += 1

    def locate(self, row: int) -> tuple:
        k = bisect.bisect_right(self.starts, row) - 1
        return self.segments[k], row - self.starts[k]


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
    start = _int_arg(start, "start")
    stop = n if stop is None else _int_arg(stop, "stop")
    if start > stop:
        raise _bad("start cannot be after stop.", f"{start} > {stop}")
    return min(start, n), min(stop, n)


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
            raise _bad(f"Column index {item} is out of range (0 to {len(columns) - 1}).", item)
        return item
    if isinstance(item, str):
        found = [c.index for c in columns if c.name == item]
        if not found:
            raise _bad(f"No column is named {item!r}.", item)
        if len(found) > 1:
            raise _bad(f"Several columns are named {item!r}; choose one by index ({', '.join(map(str, found))}).", item)
        return found[0]
    raise _bad("A column is chosen by index or by name.", item)


def _batch_size(size: Any) -> int:
    if not isinstance(size, int) or isinstance(size, bool) or size < 1:
        raise _bad("A batch size is a whole number of at least 1.", size)
    return size


# --------------------------------------------------------------------------
# Fragments and geometry
# --------------------------------------------------------------------------


class StoredFragment:
    """A chunk reply that arrived but could not be joined. Never part of
    rows, views or exports."""

    __slots__ = ("id", "work_id", "partition", "columns", "segment")

    def __init__(self, work_id: str, partition: str, columns: tuple, segment: Segment, *, id: Optional[str] = None) -> None:
        self.id = fragment_id(work_id) if id is None else id
        self.work_id = work_id
        self.partition = partition
        self.columns = columns
        self.segment = segment

    @property
    def n_rows(self) -> int:
        return self.segment.n_rows

    def page(self, start: int, stop: int) -> Page:
        a, b = _clip(start, stop, self.n_rows)
        cols = [self.segment.columns[j].cells(a, b) for j in range(len(self.columns))]
        return Page(start=a, stop=b, columns=self.columns, rows=tuple(zip(*cols)) if cols else ((),) * (b - a))

    def cells(self, name: str) -> list:
        """Every cell of the column called ``name`` (first occurrence)."""
        j = next(c.index for c in self.columns if c.name == name)
        return self.segment.columns[j].cells(0, self.n_rows)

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
        self._features = used
        self.n_features = len(used)
        self.matched_rows = matched
        self.unmatched_rows = len(ids) - matched
        if used:
            b = list(zip(*(f.bounds for f in used.values())))
            self.bounds = (min(b[0]), min(b[1]), max(b[2]), max(b[3]))
        else:
            self.bounds = None

    def feature(self, geoid: str) -> Optional[Feature]:
        return self._features.get(geoid)

    def features(self) -> Iterator[Feature]:
        return iter(tuple(self._features.values()))

    def rows(self, geoid: str) -> tuple:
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


class StoredSet:
    """The rows answering one target. Implements
    :class:`~cendat.contracts.ResultSet`."""

    def __init__(
        self,
        *,
        target: Any,
        columns: Optional[tuple],
        segments: Sequence[Segment] = (),
        fragments: tuple = (),
        state: str = "data",
        features: Optional[dict] = None,
        guard: Any = None,
    ) -> None:
        self.target = target
        self.columns = columns
        self._rows = _Rows(segments)
        self.fragments = tuple(fragments)
        self.state = state
        self._guard = guard
        self._geoid_column = None
        if columns is not None:
            self._geoid_column = next((c.index for c in columns if c.role == "geoid"), None)
        self._geoid_cache: Optional[list] = None
        self.geometry = None if features is None else StoredGeometry(features, self)

    @property
    def n_rows(self) -> int:
        return self._rows.n_rows

    @property
    def segments(self) -> tuple:
        return self._rows.segments

    def __repr__(self) -> str:
        return f"ResultSet({self.target.product}, {self.target.level.name}, rows={self.n_rows}, state={self.state})"

    def _check(self) -> None:
        if self._guard is not None:
            self._guard()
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
        self._check()
        row = _int_arg(row, "row")
        if row >= self.n_rows:
            raise _bad(f"Row {row} is out of range ({self.n_rows} rows).", row)
        if self._geoid_column is None:
            return None
        seg, r = self._rows.locate(row)
        return seg.columns[self._geoid_column].cells(r, r + 1)[0]

    def _kinds(self, chosen: list, typed: bool) -> list:
        return [self.columns[j].effective_type if typed else None for j in chosen]

    def page(self, start: int, stop: int, *, columns: Any = None, typed: bool = False) -> Page:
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
        self._check()
        j = _one_column(self.columns, which)
        a, b = _clip(start, stop, self.n_rows)
        kind = self.columns[j].effective_type if typed else None
        out: list = []
        for seg, x, y in self._rows.spans(a, b):
            out.extend(_read(seg, j, x, y, kind))
        return tuple(out)

    def batches(self, size: int = 10_000, *, columns: Any = None, typed: bool = False) -> Iterator[Page]:
        self._check()
        size = _batch_size(size)
        _select(self.columns, columns)
        for start in range(0, self.n_rows, size):
            yield self.page(start, start + size, columns=columns, typed=typed)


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
    text here; a set that lacks a column has nulls in it.
    """

    def __init__(self, sets: Sequence[StoredSet], indices: Sequence[int]) -> None:
        self._sets = [s for s in sets]
        self._indices = list(indices)
        keys: list = []
        first: dict = {}
        types: dict = {}
        for s in self._sets:
            for c in s.columns or ():
                key = (c.name, c.occurrence)
                if key not in first:
                    keys.append(key)
                    first[key] = c
                    types[key] = {c.effective_type}
                else:
                    types[key].add(c.effective_type)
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
            cols.append(
                Column(
                    index=len(cols),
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
            )
        self.columns = tuple(cols)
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

    def row_id(self, row: int) -> tuple:
        row = _int_arg(row, "row")
        if row >= self.n_rows:
            raise _bad(f"Row {row} is out of range ({self.n_rows} rows).", row)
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
        for s in self._sets:
            if s._guard is not None:
                s._guard()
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
        page = self.page(start, self.n_rows if stop is None else stop, columns=[j], typed=typed)
        return tuple(r[0] for r in page.rows)

    def batches(self, size: int = 10_000, *, columns: Any = None, typed: bool = False) -> Iterator[Page]:
        size = _batch_size(size)
        _select(self.columns, columns)
        for start in range(0, self.n_rows, size):
            yield self.page(start, start + size, columns=columns, typed=typed)


# --------------------------------------------------------------------------
# Effective types
# --------------------------------------------------------------------------


def effective_columns(columns: tuple, segments: Sequence[Segment]) -> tuple:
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


class StoredResult:
    """What a run returns: one set per target, with its coverage. Implements
    :class:`~cendat.contracts.Result`.

    ``policy_version`` and ``capability_version`` record what made it, so a
    retry by an incompatible engine can be refused. A result loaded from an
    archive reads its rows from the archive's files until :meth:`close`.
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
        self._holders = list(holders)
        self._closed = False
        for s in self.sets:
            s._guard = self._check_open
        for h in self._holders:
            h.acquire()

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
            raise RunStateError(Issue(code="run.bad_state", message="This result has been closed; its rows can no longer be read."))

    def close(self) -> None:
        """Release the files a loaded result reads from (and the files of any
        result whose rows it shares). Reading rows afterwards raises
        ``RunStateError``. Safe to repeat."""
        if self._closed:
            return
        self._closed = True
        holders, self._holders = self._holders, []
        for h in holders:
            h.release()

    def __enter__(self) -> "StoredResult":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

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
                    raise _bad(f"Set index {i!r} is out of range (0 to {len(self.sets) - 1}).", i)
            if len(set(indices)) != len(indices):
                raise _bad("A set appears twice in the view.", indices)
        return StoredView([self.sets[i] for i in indices], indices)

    def segments_of(self, partition: str) -> tuple:
        """The stored segments of one leaf partition, in row order."""
        for s in self.sets:
            found = tuple(seg for seg in s.segments if seg.partition == partition)
            if found:
                return found
        return ()

    def fragments_of(self, partition: str) -> tuple:
        return tuple(f for s in self.sets for f in s.fragments if f.partition == partition)

    @property
    def holders(self) -> tuple:
        return tuple(self._holders)

    @property
    def retained_bytes(self) -> int:
        seen: set = set()
        total = 0
        for s in self.sets:
            for seg in s.segments:
                if id(seg) not in seen:
                    seen.add(id(seg))
                    total += seg.nbytes
        return total

    # -- saving --------------------------------------------------------------

    def save(self, folder: Any, *, overwrite: bool = False) -> Any:
        from .archive import save_result

        return save_result(self, folder, overwrite=overwrite)

    def estimate_archive_bytes(self) -> int:
        from .archive import estimate_archive_bytes

        return estimate_archive_bytes(self)

    def __repr__(self) -> str:
        s = self.coverage.summary()
        state = "complete" if self.complete else "incomplete"
        rows = sum(x.n_rows for x in self.sets)
        return f"Result({self.run_id}, {len(self.sets)} set(s), {rows} row(s), {state}, {s.unresolved} unresolved)"
