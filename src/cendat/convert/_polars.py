"""A result as polars frames (:func:`to_polars`)."""

from __future__ import annotations

from typing import Any, Optional, Sequence

from . import _common as C


def _polars() -> Any:
    try:
        import polars
    except ImportError:
        raise C.missing_package("polars") from None
    return polars


def _is_type(pl: Any, kind: Any) -> bool:
    if isinstance(kind, pl.DataType):
        return True
    return isinstance(kind, type) and issubclass(kind, pl.DataType)


def _dtype(pl: Any, kind: str) -> Any:
    return {"int": pl.Int64, "float": pl.Float64, "string": pl.String}[kind]


def _series(pl: Any, frame: C.FramePlan, col: C.OutColumn, typed: bool, sentinels: str) -> Any:
    cells = C.values(frame, col, typed)
    if col.override is not None:
        text = pl.Series(col.key, cells, dtype=pl.String)
        del cells
        out = _cast(pl, frame, col, text)
    else:
        try:
            out = pl.Series(col.key, cells, dtype=_dtype(pl, col.kind))
        except (TypeError, OverflowError, pl.exceptions.PolarsError):
            if col.kind == "int":
                raise C.too_large(col) from None
            raise  # pragma: no cover - a typed read gives values of the column's kind
        del cells
    if sentinels == "null" and col.context is None and out.dtype.is_numeric():
        out = _null_sentinels(pl, frame, col, out)
    return out


def _cast(pl: Any, frame: C.FramePlan, col: C.OutColumn, text: Any) -> Any:
    try:
        return text.cast(col.override, strict=True)
    except pl.exceptions.PolarsError:
        pass
    try:
        loose = text.cast(col.override, strict=False)
    except pl.exceptions.PolarsError:
        raise C.mismatch(f"Column {C.quoted(col.key)} cannot be converted to {col.override}.", col.key) from None
    bad = (text.is_not_null() & loose.is_null()).arg_true()
    if len(bad) == 0:  # refused as a whole, with no one cell to blame
        raise C.mismatch(f"Column {C.quoted(col.key)} cannot be converted to {col.override}.", col.key)
    row = int(bad[0])
    raise C.cell_error(frame, col, row, text[row], col.override)


def _null_sentinels(pl: Any, frame: C.FramePlan, col: C.OutColumn, series: Any) -> Any:
    ranges = C.sentinel_ranges(frame, col)
    if not ranges:
        return series
    n = len(series)
    groups: dict = {}
    for a, b, values in ranges:
        groups.setdefault(values, []).append((a, b))
    # Compared as 64-bit floats, which hold every sentinel exactly, so that
    # a column of any numeric type (an override's too) is compared alike.
    numbers = series.cast(pl.Float64)
    for values, spans in groups.items():
        hit = None
        for v in sorted(values):
            equal = numbers == float(v)
            hit = equal if hit is None else hit | equal
        hit = hit.fill_null(False)
        if spans != [(0, n)]:
            parts = []
            at = 0
            for a, b in spans:
                if a > at:
                    parts.append(pl.repeat(False, a - at, dtype=pl.Boolean, eager=True))
                parts.append(pl.repeat(True, b - a, dtype=pl.Boolean, eager=True))
                at = b
            if n > at:
                parts.append(pl.repeat(False, n - at, dtype=pl.Boolean, eager=True))
            hit = hit & pl.concat(parts)
        series = pl.select(pl.when(pl.lit(hit)).then(None).otherwise(pl.lit(series)).alias(col.key)).to_series()
    return series


def _frame(pl: Any, req: C.Request, frame: C.FramePlan) -> Any:
    columns = [_series(pl, frame, col, req.typed, req.sentinels) for col in frame.columns]
    return pl.DataFrame(columns)


def to_polars(result: Any, *, concat: Any = False, typed: bool = True, schema_overrides: Any = None,
              context: bool = True, sentinels: str = "keep", sets: Optional[Sequence[int]] = None,
              allow_incomplete: bool = False) -> Any:
    """A result as polars frames: a list with one frame per chosen set
    (``concat=False``), or one frame of the sets stacked (``concat=True`` or
    ``"union"``: the union of their columns, null where a set lacks one;
    ``"strict"``: only sets with the same columns, in the same order, of the
    same types).

    Each data column has its effective type: ``Int64`` (nullable 64-bit
    integers), ``Float64`` or ``String``; with ``typed=False`` every data
    column is ``String``, the text as received. A text column is never
    parsed, so codes such as ``"01"`` keep their zeros. The context columns
    (``product``, ``vintage``, ``sumlev``, ``desc``, renamed ``..._ctx``
    beside a data column of that name) come first unless ``context=False``;
    ``vintage`` is ``Int64`` (text with ``typed=False``). Column names are
    the keys :meth:`to_records` uses for the same arguments.

    ``schema_overrides`` maps a column key to a polars type, which wins:
    the column's text as received is cast to it, strictly. A key that names
    no column, a type polars cannot cast text to, and a cell that does not
    convert are each a ``ConversionError``.

    A stacked column has the type the result's combined view
    (``result.view(sets)``) gives it, so a column whose type differs between
    the sets is what the view makes of it (text, as received, where it holds
    numbers in one set and text in another), and the frame's cells are
    those of ``to_records`` for the same sets. ``concat="strict"`` refuses
    such sets instead. An integer that does not fit in 64 bits is a
    ``ConversionError``, never a float.

    ``sentinels="null"`` replaces the Bureau's "no figure" codes
    (:mod:`cendat.contracts.sentinels`) with null in numeric data columns,
    in the rows of sets whose product has them; ``"keep"`` leaves them.

    A chosen set without all its data raises ``IncompleteResultError``
    unless ``allow_incomplete=True``; a result closed before or during the
    conversion raises ``RunStateError``. The result is only read. Needs
    polars (``pip install "cendat[polars]"``)."""
    pl = _polars()

    def check(key: str, kind: Any) -> None:
        if not _is_type(pl, kind):
            raise C.failed(f"schema_overrides gives column {C.quoted(key)} a value that is not a polars type.", kind)

    req = C.prepare(result, concat=concat, typed=typed, overrides=schema_overrides, override_name="schema_overrides",
                    check_override=check, context=context, sentinels=sentinels, sets=sets,
                    allow_incomplete=allow_incomplete)
    frames = [_frame(pl, req, f) for f in req.frames]
    C.check_open(result)
    return frames[0] if req.stacked else frames
