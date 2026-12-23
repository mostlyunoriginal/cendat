"""The order and the filter of a table, as packed row positions. No Qt here.

A :class:`RowIndex` maps a display row to a row of a
:class:`~cendat.contracts.TableView`: an array of unsigned 4-byte integers
(4 bytes a row), or nothing at all for the view's own order. It is not a
copy of the data.

A view of the engine orders itself (``TableView.order``: compact arrays
read straight from storage, in bounded steps, cancellable):
:func:`build_index` hands it the sort and the rows the filters kept. A view
without ``order`` (a test's stand-in) is sorted here, as follows.

:func:`build_index` makes one on a worker thread from the view's columns,
read in bounded pieces (``piece`` rows at a time), and checks its cancel
token between pieces and between the steps of the sort, so a cancel is
answered within one piece's work. The sort is stable (rows that compare
equal keep the view's order, and a sort on several keys is a sort by the
first, then the second ...), and missing values come last whatever the
direction: a null first, then an **absent** cell (the row's result set does
not have the column at all), which a filter sees as :data:`ABSENT`, never as
``None``.
"""

from __future__ import annotations

import bisect
import random
from array import array
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional, Sequence

#: Rows read from the view at a time.
PIECE_ROWS = 32_768
#: Rows a step of the sort handles (the cancel token is checked between
#: steps).
SORT_RUN_ROWS = 32_768
#: A display index holds at most this many rows (4-byte positions).
MAX_ROWS = 2**32 - 1


class _Absent:
    """The cell of a column the row's result set does not have."""

    _instance = None

    def __new__(cls) -> "_Absent":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "ABSENT"

    def __bool__(self) -> bool:
        return False


ABSENT = _Absent()


class IndexCancelled(Exception):
    """The build was cancelled; nothing was made."""


@dataclass(frozen=True, slots=True)
class SortKey:
    """Sort by ``column`` (an index or a name the view accepts)."""

    column: Any
    descending: bool = False


@dataclass(frozen=True, slots=True)
class RowFilter:
    """Keep the rows for which ``keep(value)`` is true. ``value`` is the
    typed cell: ``None`` for a null, :data:`ABSENT` for an absent cell."""

    column: Any
    keep: Callable[[Any], bool]


class RowIndex:
    """Display row -> view row. ``positions`` is None for the view's own
    order (every row, as stored)."""

    __slots__ = ("positions", "n_rows", "source_rows", "sort", "filters")

    def __init__(self, positions: Optional[array], source_rows: int, *, sort: tuple = (), filters: tuple = ()) -> None:
        if positions is not None and positions.typecode != "I":
            raise TypeError("positions are an array of type 'I'")
        self.positions = positions
        self.source_rows = source_rows
        self.n_rows = source_rows if positions is None else len(positions)
        self.sort = tuple(sort)
        self.filters = tuple(filters)

    @classmethod
    def identity(cls, n_rows: int) -> "RowIndex":
        return cls(None, n_rows)

    @property
    def is_identity(self) -> bool:
        return self.positions is None

    @property
    def nbytes(self) -> int:
        return 0 if self.positions is None else self.positions.itemsize * len(self.positions)

    def __len__(self) -> int:
        return self.n_rows

    def source(self, row: int) -> int:
        if not 0 <= row < self.n_rows:
            raise IndexError(row)
        return row if self.positions is None else self.positions[row]

    def sources(self, start: int, stop: int) -> Sequence[int]:
        """The view rows of display rows ``start`` to ``stop`` (clipped)."""
        start = max(0, start)
        stop = min(self.n_rows, stop)
        if stop <= start:
            return ()
        if self.positions is None:
            return range(start, stop)
        return self.positions[start:stop]


def _check(cancel: Any) -> None:
    if cancel is not None and cancel.cancelled:
        raise IndexCancelled("cancelled")


def _may_be_absent(view: Any, which: Any) -> bool:
    """Whether some row of the view can lack this column (a set without it)."""
    from cendat.contracts import Column

    cols = view.columns
    column = None
    if isinstance(which, int) and not isinstance(which, bool) and 0 <= which < len(cols):
        column = cols[which]
    elif isinstance(which, Column):
        column = which
    else:
        column = next((c for c in cols if c.name == which), None)
    if column is not None and column.role == "context":
        return False
    return any(own is None for _, own in view.column_sources(which))


def read_column(view: Any, which: Any, *, cancel: Any = None, piece: int = PIECE_ROWS,
                rows: Optional[Iterable[int]] = None) -> list:
    """The typed cells of one column, every row, read ``piece`` rows at a
    time; an absent cell is :data:`ABSENT`. Checks ``cancel`` between
    pieces."""
    n = view.n_rows
    absent = _may_be_absent(view, which)
    out: list = []
    for a in range(0, n, piece):
        _check(cancel)
        b = min(n, a + piece)
        cells = view.column(which, a, b, typed=True)
        if absent:
            present = view.present(which, a, b)
            cells = [c if p else ABSENT for c, p in zip(cells, present)]
        out.extend(cells)
    _check(cancel)
    return out


def _number_or_text(values: list, rows: list) -> Callable[[int], Any]:
    """A key function for ``rows`` of ``values``: the value itself when the
    values are all numbers or all text, else (kind, value) so that numbers
    and text never compare with each other."""
    kinds = set()
    for i in rows:
        v = values[i]
        kinds.add(str if isinstance(v, str) else float)
        if len(kinds) > 1:
            break
    if len(kinds) <= 1:
        return values.__getitem__
    return lambda i: (0, values[i], "") if not isinstance(values[i], str) else (1, 0, values[i])


def _stable_sort(rows: list, key: Callable[[int], Any], descending: bool, cancel: Any, run: int,
                 piece: int = PIECE_ROWS) -> list:
    """``rows`` sorted by ``key``, stably, in steps that each take about
    ``run`` rows, the token checked between steps.

    A sample sort: splitters drawn from a sample of the keys cut the rows
    into buckets of about ``run`` rows (rows with equal keys always share a
    bucket, and each bucket keeps the rows' order); each bucket is sorted on
    its own and the buckets are joined in order. Nothing needs merging, so
    no single step handles every row (one sort of a million rows, or a
    merge of sorted runs, takes most of a second and could not be
    interrupted)."""
    n = len(rows)
    if n <= run:
        rows.sort(key=key, reverse=descending)
        _check(cancel)
        return rows
    buckets_wanted = -(-n // run) * 2
    rng = random.Random(n)
    sample = sorted(key(rows[j]) for j in rng.sample(range(n), min(n, 32 * buckets_wanted)))
    step = max(1, len(sample) // buckets_wanted)
    splitters: list = []
    for v in sample[step::step]:
        if not splitters or splitters[-1] < v:
            splitters.append(v)
    _check(cancel)
    buckets: list = [[] for _ in range(len(splitters) + 1)]
    where = bisect.bisect_right
    for a in range(0, n, piece):
        for i in rows[a:a + piece]:
            buckets[where(splitters, key(i))].append(i)
        _check(cancel)
    out: list = []
    for bucket in (reversed(buckets) if descending else buckets):
        bucket.sort(key=key, reverse=descending)
        out.extend(bucket)
        _check(cancel)
    return out


def _sort_by(rows: list, values: list, descending: bool, cancel: Any, run: int) -> list:
    """Stable sort of ``rows`` by ``values``; nulls, then absent cells, last."""
    valued: list = []
    nulls: list = []
    absent: list = []
    for i in rows:
        v = values[i]
        if v is None:
            nulls.append(i)
        elif v is ABSENT:
            absent.append(i)
        else:
            valued.append(i)
    _check(cancel)
    key = _number_or_text(values, valued)
    valued = _stable_sort(valued, key, descending, cancel, run)
    valued.extend(nulls)
    valued.extend(absent)
    return valued


def _engine_order(view: Any, sort: tuple, rows: Optional[list], cancel: Any) -> array:
    """The view's own ordering (``TableView.order``) of ``rows`` (None:
    every row) by ``sort``, as 4-byte positions; a cancel is
    :class:`IndexCancelled`."""
    from cendat.contracts import Column, OperationCancelled, OrderKey

    keys = [OrderKey(column=k.column.index if isinstance(k.column, Column) else k.column, descending=bool(k.descending))
            for k in sort]
    try:
        positions = view.order(keys, rows=rows, cancel=cancel)
    except OperationCancelled:
        raise IndexCancelled("cancelled") from None
    if positions.typecode != "I":  # pragma: no cover - a view of 2**32 rows or more cannot be indexed here
        raise ValueError("a table of more than 2**32 - 1 rows cannot be indexed")
    return positions


def build_index(view: Any, *, sort: Sequence[SortKey] = (), filters: Sequence[RowFilter] = (), cancel: Any = None,
                piece: int = PIECE_ROWS, run: int = SORT_RUN_ROWS) -> RowIndex:
    """The row index of ``view`` sorted by ``sort`` (most significant key
    first) and keeping the rows every filter keeps. Raises
    :class:`IndexCancelled` when ``cancel`` (anything with ``cancelled``) is
    set; the check runs between pieces of ``piece`` rows and between sort
    runs of ``run`` rows. A view that offers ``order`` (the engine's) does
    the sort itself, in its own bounded steps (``piece`` and ``run`` then
    apply to the filters only)."""
    n = view.n_rows
    if n > MAX_ROWS:
        raise ValueError("a table of more than 2**32 - 1 rows cannot be indexed")
    sort = tuple(sort)
    filters = tuple(filters)
    if not sort and not filters:
        return RowIndex.identity(n)
    cache: dict = {}

    def values_of(which: Any) -> list:
        if which not in cache:
            cache[which] = read_column(view, which, cancel=cancel, piece=piece)
        return cache[which]

    if filters:
        keep: Any = None
        for f in filters:
            values = values_of(f.column)
            test = f.keep
            candidates = range(n) if keep is None else keep
            kept = []
            for a in range(0, len(candidates), piece):
                _check(cancel)
                kept.extend(i for i in candidates[a:a + piece] if test(values[i]))
            keep = kept
            if not any(f.column == k.column for k in sort):
                cache.pop(f.column, None)
        rows = list(keep)
    else:
        rows = list(range(n))
    _check(cancel)
    if sort and callable(getattr(view, "order", None)):
        return RowIndex(_engine_order(view, sort, None if not filters else rows, cancel), n, sort=sort, filters=filters)
    for key in reversed(sort):
        rows = _sort_by(rows, values_of(key.column), key.descending, cancel, run)
    cache.clear()
    positions = array("I")
    for a in range(0, len(rows), piece):
        _check(cancel)
        positions.extend(rows[a:a + piece])
    return RowIndex(positions, n, sort=sort, filters=filters)
