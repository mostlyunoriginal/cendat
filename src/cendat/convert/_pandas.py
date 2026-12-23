"""A result as pandas frames (:func:`to_pandas`)."""

from __future__ import annotations

from typing import Any, Optional, Sequence

from . import _common as C

def _pandas() -> Any:
    try:
        import pandas
    except ImportError:
        raise C.missing_package("pandas") from None
    return pandas


def _is_numeric(pd: Any, dtype: Any) -> bool:
    return bool(pd.api.types.is_numeric_dtype(dtype)) and not pd.api.types.is_bool_dtype(dtype)


def _array(pd: Any, frame: C.FramePlan, col: C.OutColumn, typed: bool, sentinels: str) -> Any:
    cells = C.values(frame, col, typed)
    if col.override is not None:
        text = pd.array(cells, dtype="string")
        del cells
        out = _cast(pd, frame, col, text)
    else:
        try:
            out = _numbers(pd, cells, col.kind) if col.kind in C.NUMERIC else pd.array(cells, dtype="string")
        except (TypeError, OverflowError, ValueError):
            if col.kind == "int":
                raise C.too_large(col) from None
            raise  # pragma: no cover - a typed read gives values of the column's kind
        del cells
    if sentinels == "null" and col.context is None and _is_numeric(pd, out.dtype):
        out = _null_sentinels(pd, frame, col, out)
    return out


def _numbers(pd: Any, cells: Any, kind: str) -> Any:
    """Numbers and None as a nullable ``Int64`` or ``Float64`` array, built
    through numpy (a few times faster than ``pd.array`` on a long column).
    An integer outside 64 bits raises ``OverflowError``."""
    import numpy as np

    values = np.empty(len(cells), dtype=object)
    values[:] = cells
    missing = np.equal(values, None)
    values[missing] = 0
    if kind == "int":
        return pd.arrays.IntegerArray(values.astype(np.int64), missing)
    return pd.arrays.FloatingArray(values.astype(np.float64), missing)


def _cast(pd: Any, frame: C.FramePlan, col: C.OutColumn, text: Any) -> Any:
    try:
        return pd.Series(text, copy=False).astype(col.override).array
    except (TypeError, ValueError, OverflowError):
        pass
    for row in range(len(text)):
        cell = text[row]
        if cell is pd.NA:
            continue
        try:
            pd.Series(pd.array([cell], dtype="string")).astype(col.override)
        except (TypeError, ValueError, OverflowError):
            raise C.cell_error(frame, col, row, cell, col.override) from None
    raise C.mismatch(f"Column {C.quoted(col.key)} cannot be converted to {col.override}.", col.key)  # pragma: no cover


def _null_sentinels(pd: Any, frame: C.FramePlan, col: C.OutColumn, array: Any) -> Any:
    import numpy as np

    ranges = C.sentinel_ranges(frame, col)
    if not ranges:
        return array
    series = pd.Series(array, copy=False)
    for a, b, values in ranges:
        hit = np.zeros(len(series), dtype=bool)
        hit[a:b] = True
        found = series.isin(sorted(values)).to_numpy(dtype=bool, na_value=False)
        series = series.mask(hit & found)
    return series.array


def _frame(pd: Any, req: C.Request, frame: C.FramePlan) -> Any:
    data = {}
    for col in frame.columns:
        data[col.key] = _array(pd, frame, col, req.typed, req.sentinels)
    return pd.DataFrame(data, copy=False) if data else pd.DataFrame(index=pd.RangeIndex(frame.n_rows))


def to_pandas(result: Any, *, concat: Any = False, typed: bool = True, dtypes: Any = None, context: bool = True,
              sentinels: str = "keep", sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False) -> Any:
    """A result as pandas frames: a list with one frame per chosen set
    (``concat=False``), or one frame of the sets stacked (``concat=True`` or
    ``"union"``: the union of their columns, missing where a set lacks one;
    ``"strict"``: only sets with the same columns, in the same order, of the
    same types).

    Each data column has its effective type as one of pandas' nullable
    extension types, so that a column with a missing value keeps its type:
    ``"Int64"`` (64-bit integers), ``"Float64"`` or ``"string"``
    (``pd.StringDtype``); a missing value is ``pd.NA``. With ``typed=False``
    every data column is ``"string"``, the text as received. A text column
    is never parsed, so codes such as ``"01"`` keep their zeros. The context
    columns (``product``, ``vintage``, ``sumlev``, ``desc``, renamed
    ``..._ctx`` beside a data column of that name) come first unless
    ``context=False``; ``vintage`` is ``"Int64"`` (text with ``typed=False``).
    Column names are the keys :meth:`to_records` uses for the same
    arguments. The index is a plain range.

    ``dtypes`` maps a column key to a pandas type (anything
    ``Series.astype`` takes), which wins: the column's text as received is
    converted to it. A key that names no column and a cell that does not
    convert are each a ``ConversionError``.

    A stacked column has the type the result's combined view
    (``result.view(sets)``) gives it, so a column whose type differs between
    the sets is what the view makes of it (text, as received, where it holds
    numbers in one set and text in another), and the frame's cells are
    those of ``to_records`` for the same sets. ``concat="strict"`` refuses
    such sets instead. An integer that does not fit in 64 bits is a
    ``ConversionError``, never a float.

    ``sentinels="null"`` replaces the Bureau's "no figure" codes
    (:mod:`cendat.contracts.sentinels`) with ``pd.NA`` in numeric data
    columns, in the rows of sets whose product has them; ``"keep"`` leaves
    them.

    A chosen set without all its data raises ``IncompleteResultError``
    unless ``allow_incomplete=True``; a result closed before or during the
    conversion raises ``RunStateError``. The result is only read. Needs
    pandas (``pip install "cendat[pandas]"``)."""
    pd = _pandas()

    def check(key: str, kind: Any) -> None:
        try:
            pd.api.types.pandas_dtype(kind)
        except (TypeError, ValueError):
            raise C.failed(f"dtypes gives column {C.quoted(key)} a value that is not a pandas type.", kind) from None

    req = C.prepare(result, concat=concat, typed=typed, overrides=dtypes, override_name="dtypes", check_override=check,
                    context=context, sentinels=sentinels, sets=sets, allow_incomplete=allow_incomplete)
    frames = [_frame(pd, req, f) for f in req.frames]
    C.check_open(result)
    return frames[0] if req.stacked else frames
