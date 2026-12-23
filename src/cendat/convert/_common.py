"""What the polars and the pandas conversion share: checking the arguments,
choosing the sets, naming and typing the columns as the result's combined
view does, and reading one column of values at a time.

Standard library and :mod:`cendat.contracts` only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from cendat.contracts.convert import CONCAT, SENTINEL_MODES, column_keys, incomplete_error
from cendat.contracts.errors import (
    CONVERT_FAILED,
    CONVERT_MISSING_PACKAGE,
    CONVERT_TYPE_MISMATCH,
    RUN_BAD_STATE,
    ConversionError,
    Issue,
    RunStateError,
    describe_value,
    quoted,
)
from cendat.contracts.sentinels import sentinels_for

#: The set states whose data is not all there.
INCOMPLETE_STATES = ("partial", "unresolved")
NUMERIC = ("int", "float")


def failed(message: str, value: Any = None, code: str = CONVERT_FAILED) -> ConversionError:
    return ConversionError(Issue(code=code, message=message, value=None if value is None else describe_value(value)))


def mismatch(message: str, value: Any = None) -> ConversionError:
    return failed(message, value, CONVERT_TYPE_MISMATCH)


def missing_package(package: str) -> ConversionError:
    """The error of a conversion whose optional package is not installed."""
    return ConversionError(
        Issue(
            code=CONVERT_MISSING_PACKAGE,
            message=f"This conversion needs {package}, which is not installed. "
            f'Install it with: pip install "cendat[{package}]"',
        )
    )


def closed_error() -> RunStateError:
    return RunStateError(Issue(code=RUN_BAD_STATE, message="This result has been closed; its rows can no longer be read."))


def check_open(result: Any) -> None:
    if bool(getattr(result, "closed", False)):
        raise closed_error()


def _flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise failed(f"{name} is True or False.", value)
    return value


@dataclass
class Source:
    """One chosen set as a frame reads it."""

    index: int  # the set's index in the result
    rows: Any  # the ResultSet
    n_rows: int
    columns: Optional[tuple]  # None: the schema was never learned
    context: tuple  # (dataset path, vintage, sumlev, level name)
    sentinels: frozenset


@dataclass
class OutColumn:
    """One column of a frame: its key, where its cells come from in each
    set of the frame, and its type."""

    key: str
    context: Optional[int]  # 0 to 3 for a context column, else None
    sources: list = field(default_factory=list)  # per set of the frame: its own Column, or None
    kind: str = "string"  # "int", "float" or "string": the column's type without an override
    override: Any = None  # the library's type, or None
    view_index: int = 0  # the column's index in the frame's combined view


@dataclass
class FramePlan:
    sources: list  # of Source, in order
    columns: list  # of OutColumn, in order
    view: Any = None  # the result's combined view of the same sets, in the same order

    @property
    def n_rows(self) -> int:
        return sum(s.n_rows for s in self.sources)


@dataclass
class Request:
    """The checked arguments of one conversion."""

    result: Any
    frames: list  # of FramePlan
    stacked: bool
    typed: bool
    sentinels: str


def _concat(value: Any) -> Any:
    if value is True or value is False:
        return value
    if isinstance(value, str) and value in CONCAT:
        return value
    raise failed(f"concat is one of {', '.join(repr(c) for c in CONCAT)}.", value)


def _frame_plan(view: Any, sources: list, context: bool, typed: bool) -> FramePlan:
    """The columns of a frame of ``sources`` stacked in order, as the
    result's combined ``view`` of the same sets has them: the context
    columns, then the union of the sets' columns, keyed exactly as the
    records of the same sets are, each of the type the view gives it (a
    column whose type differs between sets has the view's type, so the
    frame's cells are the records' cells)."""
    view_columns = tuple(view.columns)
    data = [(j, c) for j, c in enumerate(view_columns) if c.role != "context"]
    ctx = [(j, c) for j, c in enumerate(view_columns) if c.role == "context"]
    chosen = (ctx if context else []) + data
    keys = column_keys([c for _, c in chosen])
    columns = []
    for (j, c), key in zip(chosen, keys):
        if c.role == "context":
            columns.append(OutColumn(key=key, context=len(columns), sources=[None] * len(sources),
                                     kind=c.effective_type if typed else "string", view_index=j))
        else:
            own = dict(view.column_sources(j))
            columns.append(OutColumn(key=key, context=None, sources=[own.get(s.index) for s in sources],
                                     kind=c.effective_type if typed else "string", view_index=j))
    return FramePlan(sources=sources, columns=columns, view=view)


def _strict_check(sources: list, typed: bool, overridden: set) -> None:
    """Stacked with ``concat="strict"``: every set with a schema has the
    same columns, in the same order, of the same types."""
    learned = [s for s in sources if s.columns is not None]
    if not learned:
        return
    base = learned[0]
    for other in learned[1:]:
        a, b = base.columns, other.columns
        for j in range(max(len(a), len(b))):
            ca = a[j] if j < len(a) else None
            cb = b[j] if j < len(b) else None
            if ca is None or cb is None or (ca.name, ca.occurrence) != (cb.name, cb.occurrence):
                where = ca if ca is not None else cb
                raise mismatch(
                    f"concat='strict' stacks only sets with the same columns: sets {base.index:d} and {other.index:d} "
                    f"differ at data column {j + 1:d} ({quoted(ca.name) if ca else 'none'} in set {base.index:d}, "
                    f"{quoted(cb.name) if cb else 'none'} in set {other.index:d}). Use concat=True to stack the union.",
                    where.name,
                )
            if typed and (ca.name, ca.occurrence) not in overridden and ca.effective_type != cb.effective_type:
                raise mismatch(
                    f"concat='strict' stacks only sets whose columns have the same types: column {quoted(ca.name)} "
                    f"is {ca.effective_type} in set {base.index:d} and {cb.effective_type} in set {other.index:d}.",
                    ca.name,
                )


def prepare(result: Any, *, concat: Any, typed: Any, overrides: Any, override_name: str, check_override: Callable,
            context: Any, sentinels: Any, sets: Any, allow_incomplete: Any) -> Request:
    """Check every argument, choose the sets, and plan each frame's columns.
    Nothing is read from storage here except the sets' schemas and counts."""
    concat = _concat(concat)
    typed = _flag(typed, "typed")
    context = _flag(context, "context")
    allow_incomplete = _flag(allow_incomplete, "allow_incomplete")
    if not isinstance(sentinels, str) or sentinels not in SENTINEL_MODES:
        raise failed(f"sentinels is one of {', '.join(repr(s) for s in SENTINEL_MODES)}.", sentinels)
    if overrides is None:
        overrides = {}
    elif not hasattr(overrides, "items") or not hasattr(overrides, "keys"):
        raise failed(f"{override_name} is a mapping from column key to a type.", overrides)
    else:
        overrides = dict(overrides.items())
    for key, kind in overrides.items():
        if not isinstance(key, str):
            raise failed(f"A key of {override_name} is a column key, as text.", key)
        check_override(key, kind)
    check_open(result)
    view = result.view(sets)  # checks ``sets`` and the result's state as the records do
    indices = list(view.set_indices)
    states = list(view.set_states)
    if not allow_incomplete:
        lacking = [i for i, state in zip(indices, states) if state in INCOMPLETE_STATES]
        if lacking:
            raise incomplete_error(result, lacking)
    all_sets = result.sets
    sources = []
    for i in indices:
        rs = all_sets[i]
        t = rs.target
        dataset = t.product.dataset
        sources.append(Source(index=i, rows=rs, n_rows=rs.n_rows, columns=rs.columns,
                              context=(dataset, t.product.vintage, t.level.sumlev, t.level.name),
                              sentinels=sentinels_for(dataset)))
    stacked = concat is not False
    if stacked:
        frames = [_frame_plan(view, sources, context, typed)]
    else:
        frames = [_frame_plan(result.view([s.index]), [s], context, typed) for s in sources]
    known = {c.key for f in frames for c in f.columns}
    for key in overrides:
        if key not in known:
            raise failed(f"{override_name} names column {quoted(key)}, which no frame of this conversion has.", key)
    for f in frames:
        for c in f.columns:
            c.override = overrides.get(c.key)
    if concat == "strict":
        overridden: set = set()
        for f in frames:
            for c in f.columns:
                if c.override is not None and c.context is None:
                    overridden.update((s.name, s.occurrence) for s in c.sources if s is not None)
        _strict_check(sources, typed, overridden)
    for f in frames:
        for c in f.columns:
            if c.override is not None:
                c.kind = "string"  # an override is cast from the text as received
    return Request(result=result, frames=frames, stacked=stacked, typed=typed, sentinels=sentinels)


def context_value(source: Source, j: int, typed: bool) -> Any:
    value = source.context[j]
    if j == 1 and not typed:
        value = str(value)
    return value


def values(frame: FramePlan, col: OutColumn, typed: bool) -> Any:
    """Every cell of one column of ``frame``, in row order: of the view's
    type for the column unless the column has an override or ``typed`` is
    False, then the text received. Each set's cells are read from the set
    itself when its own type is the view's (or the view's is text, the
    text as received); otherwise through the view, which converts them.
    One set's column is returned as read; stacked sets are joined in one
    list."""
    as_text = not typed or col.override is not None
    parts = []
    start = 0
    for s, c in zip(frame.sources, col.sources):
        a, start = start, start + s.n_rows
        if col.context is not None:
            parts.append([context_value(s, col.context, not as_text)] * s.n_rows)
            continue
        if c is None or s.n_rows == 0:
            parts.append([None] * s.n_rows)
            continue
        if as_text or col.kind == "string":
            cells = s.rows.column(c.index, typed=False)
        elif col.kind == c.effective_type:
            cells = s.rows.column(c.index, typed=True)
        else:
            cells = frame.view.column(col.view_index, a, start, typed=True)
        if len(cells) != s.n_rows:
            raise failed(f"Set {s.index:d} gave {len(cells):,} cells of column {quoted(col.key)} for {s.n_rows:,} rows.")
        parts.append(cells)
    if len(parts) == 1:
        return parts[0]
    out: list = []
    for p in parts:
        out.extend(p)
    return out


def sentinel_ranges(frame: FramePlan, col: OutColumn) -> list:
    """Where the sentinels of a numeric column are replaced: ``(start,
    stop, values)`` per set whose own column is numeric and whose product
    has sentinels."""
    out = []
    start = 0
    for s, c in zip(frame.sources, col.sources):
        stop = start + s.n_rows
        if c is not None and c.effective_type in NUMERIC and s.sentinels and stop > start:
            out.append((start, stop, s.sentinels))
        start = stop
    return out


def locate(frame: FramePlan, row: int) -> tuple:
    """The set index and the row within that set of row ``row`` of ``frame``."""
    for s in frame.sources:
        if row < s.n_rows:
            return s.index, row
        row -= s.n_rows
    return frame.sources[-1].index if frame.sources else 0, row  # pragma: no cover - rows are always inside the frame


def cell_error(frame: FramePlan, col: OutColumn, row: int, cell: Any, kind: Any) -> ConversionError:
    index, within = locate(frame, row)
    return mismatch(
        f"Column {quoted(col.key)} cannot be converted to {kind}: the cell in row {within:d} of set {index:d} "
        "does not convert.",
        cell,
    )


def too_large(col: OutColumn) -> ConversionError:
    return mismatch(
        f"Column {quoted(col.key)} holds an integer too large for 64 bits; it is never turned into a float. "
        "Name its type with an override, or pass typed=False.",
        col.key,
    )
