"""What a result offers user code and the app: records, CSV, data frames,
tabulation; and the values they return.

The signatures are fixed here (:class:`ResultExports` for a result,
:class:`ViewExports` for a combined view). Records and CSV need no optional
package. The data frames are made by :mod:`cendat.convert`
(:func:`cendat.convert.to_polars`, :func:`cendat.convert.to_pandas`) and
the frequency table by :mod:`cendat.tabulate`; a result's methods call
them with the same arguments, and so do :class:`Tabulation`'s. Those
modules are imported only when one is called, so loading the contracts or
an engine loads neither of them, nor polars or pandas; a missing package
raises :class:`~.errors.ConversionError` with ``convert.missing_package``,
naming the extra to install. Frames with boundaries (``to_geopandas``) are
declared and not available yet: they raise ``convert.not_available``
(:func:`not_available`).

**Rules shared by every export.**

* Rows come set by set, in the result's order (or the order of ``sets``),
  each set's rows in row order; fragments never appear.
* ``typed=True`` gives each cell in its column's effective type (int,
  float or text); ``typed=False`` every cell as the text received. A null
  is ``None`` (an empty field in CSV).
* ``context=True`` puts the context columns first: ``product`` (the
  dataset path), ``vintage``, ``sumlev`` and ``desc`` (the level's name).
  A data column with one of those names keeps its name and the context
  column takes ``_ctx``, with more underscores until the name is free.
* Columns are the union of the chosen sets' columns in first-seen order; a
  set that lacks a column gives ``None`` there.
* **Keys.** Every export (records, CSV headings, data frames) keys the
  columns with :func:`column_keys`, which makes them unique: the first
  occurrence of a name keeps the name; the second and later occurrence of
  a repeated name is ``NAME__2``, ``NAME__3``, with an underscore added as
  often as needed while that key is a real column's name or another key.
  So columns ``X``, ``X`` (again) and ``X__2`` are keyed ``X``, ``X__2_``
  and ``X__2``: a real name always wins, and no value is lost.
* **Incomplete results.** A result with unresolved data in a chosen set
  (a set whose state is ``partial`` or ``unresolved``) is exported only
  when the caller passes ``allow_incomplete=True``; otherwise the export
  raises :class:`~.errors.IncompleteResultError` (``result.incomplete``)
  and writes nothing. Missing boundaries alone do not make a records or CSV
  export incomplete.
* Reading follows the result's rules: a result closed before or during the
  export raises ``RunStateError``; the export never changes the result.
  An iterator of records whose result is closed part-way raises
  ``RunStateError`` (``run.bad_state``) at the next record it has not
  yet handed out, even one already read from storage; the records it
  handed out stay valid. A CSV export closed part-way stops the same
  way and leaves ``path`` as it was.

**CSV** (:meth:`ResultExports.to_csv`): UTF-8 without a byte-order mark, a
header row of keys, ``\\r\\n`` line ends, fields quoted only when they must
be. It is written to a temporary file beside ``path`` and moved into place
only when complete, so ``path`` is never left half written; an existing
file at ``path`` is replaced. ``cancel`` is checked between pages; a cancel
raises ``OperationCancelled`` and leaves ``path`` as it was. With
``spreadsheet_safe=True`` (:func:`spreadsheet_cell`): a text cell that a
spreadsheet would run as a formula (one starting with ``=``, ``+``, ``-``,
``@``, a tab or a carriage return, unless it is a plain number) is written
with a leading apostrophe, and a text cell of digits that a spreadsheet
would turn into a number and so lose (a leading zero, or more than fifteen
digits) is written as ``="0123"``, which a spreadsheet shows as that text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional, Protocol, Sequence

from . import errors as E

CONCAT = (False, True, "union", "strict")
#: The values of a conversion's ``sentinels`` argument: keep the Bureau's
#: "no figure" codes, or make them null.
SENTINEL_MODES = ("keep", "null")
JOINS = ("left", "inner")
#: Why rows were left out of a tabulation, as :attr:`Tabulation.excluded`
#: counts them.
EXCLUDED_REASONS = ("null_weight",)
#: The columns of a tabulation after its variables.
TABULATION_COLUMNS = ("n", "pct", "cumn", "cumpct")

_NUMBER = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?")
_DIGITS = re.compile(r"[0-9]+")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def column_keys(columns: Sequence) -> tuple:
    """The keys of ``columns`` in records, CSV headings and data frames,
    in order and all different (see the module docstring). Each column is
    a ``(name, occurrence)`` pair, anything with ``name`` and
    ``occurrence`` attributes, or a bare name (its occurrence counted in
    the list).

    Every first occurrence keeps its real name; then, in order, each
    repeated occurrence ``k`` of ``NAME`` gets ``NAME__k``, with an
    underscore appended until the key is unused."""
    pairs = []
    seen: dict = {}
    for c in columns:
        if isinstance(c, str):
            seen[c] = seen.get(c, 0) + 1
            pairs.append((c, seen[c]))
        elif isinstance(c, tuple):
            pairs.append((c[0], c[1]))
        else:
            pairs.append((c.name, c.occurrence))
    keys: list = [None] * len(pairs)
    used: set = set()
    for i, (name, occurrence) in enumerate(pairs):
        if occurrence == 1 and name not in used:
            keys[i] = name
            used.add(name)
    for i, (name, occurrence) in enumerate(pairs):
        if keys[i] is None:
            key = f"{name}__{occurrence}"
            while key in used:
                key += "_"
            keys[i] = key
            used.add(key)
    return tuple(keys)


def spreadsheet_cell(value: Any) -> Any:
    """``value`` as a spreadsheet-safe CSV field (see the module docstring).
    Numbers and ``None`` are returned as they are."""
    if not isinstance(value, str):
        return value
    if value.startswith(_FORMULA_START) and not _NUMBER.fullmatch(value):
        return "'" + value
    if _DIGITS.fullmatch(value) and ((value.startswith("0") and len(value) > 1) or len(value) > 15):
        return f'="{value}"'
    return value


def not_available(what: str) -> E.ConversionError:
    """The error of a conversion that is declared and not yet built."""
    return E.ConversionError(
        E.Issue(
            code=E.CONVERT_NOT_AVAILABLE,
            message=f"{E.shown_text(what)} is not available in this version; it arrives with its own release. "
            "Use to_records() or to_csv(), which need no optional package.",
        )
    )


def incomplete_error(result: Any, sets: Sequence[int]) -> E.IncompleteResultError:
    return E.IncompleteResultError(
        E.Issue(
            code=E.RESULT_INCOMPLETE,
            message=f"Set(s) {', '.join(f'{i:d}' for i in sets)} lack data that was asked for; pass allow_incomplete=True "
            "to export what arrived.",
        ),
        result=result,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class ExportInfo:
    """What an export to a file wrote: the path, the data rows and the
    bytes of the file."""

    path: str
    rows: int
    bytes: int

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path:
            raise ValueError("ExportInfo.path is non-empty text")
        for name in ("rows", "bytes"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"ExportInfo.{name} is a non-negative int")


@dataclass(frozen=True, slots=True, kw_only=True)
class Tabulation:
    """What ``tabulate`` computes: ``columns`` (the variables, then ``n``,
    ``pct``, ``cumn``, ``cumpct``), ``rows`` (tuples in that order),
    ``notices`` (sets left out, and other remarks), ``excluded`` (``(reason,
    count)`` pairs among :data:`EXCLUDED_REASONS`), ``sets`` (the result
    sets used) and ``digits`` (for display only; values are not rounded).
    Column names are all different. ``str()`` of it is the text table
    :func:`cendat.tabulate.format_tabulation` writes; :meth:`to_polars`
    and :meth:`to_pandas` make a data frame of it. Not to be confused with
    a reply's :class:`~.plan.ReplyTable`."""

    columns: tuple
    rows: tuple
    notices: tuple = ()
    excluded: tuple = ()
    sets: tuple = ()
    digits: int = 1

    def __post_init__(self) -> None:
        columns = tuple(self.columns)
        if not all(isinstance(c, str) for c in columns) or columns[-len(TABULATION_COLUMNS):] != TABULATION_COLUMNS:
            raise ValueError(f"Tabulation.columns are the variables, then {TABULATION_COLUMNS}")
        if len(set(columns)) != len(columns):
            # a frame is made from a mapping of name to column: one would be lost
            raise ValueError("Tabulation.columns are all different")
        rows = tuple(tuple(r) for r in self.rows)
        if any(len(r) != len(columns) for r in rows):
            raise ValueError("every row of a tabulation is as wide as its columns")
        if not all(isinstance(n, E.Issue) for n in self.notices):
            raise ValueError("Tabulation.notices holds Issue")
        excluded = tuple(tuple(p) for p in self.excluded)
        if not all(len(p) == 2 and p[0] in EXCLUDED_REASONS and isinstance(p[1], int) and p[1] >= 0 for p in excluded):
            raise ValueError("Tabulation.excluded holds (reason, count) pairs")
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "rows", rows)
        object.__setattr__(self, "notices", tuple(self.notices))
        object.__setattr__(self, "excluded", excluded)
        object.__setattr__(self, "sets", tuple(self.sets))

    def to_polars(self) -> Any:
        """The table as a polars frame
        (:func:`cendat.tabulate.tabulation_to_polars`)."""
        from cendat.tabulate import tabulation_to_polars

        return tabulation_to_polars(self)

    def to_pandas(self) -> Any:
        """The table as a pandas frame
        (:func:`cendat.tabulate.tabulation_to_pandas`)."""
        from cendat.tabulate import tabulation_to_pandas

        return tabulation_to_pandas(self)

    def __str__(self) -> str:
        from cendat.tabulate import format_tabulation

        return format_tabulation(self)


class ViewExports(Protocol):
    """What a combined view (:class:`~.result.TableView`) offers: its own
    columns and rows, as records or CSV. ``context=False`` leaves out the
    context columns.

    ``rows`` (positions of the view, in the order to write them; repeats
    allowed) exports only those rows; None, every row in the view's order.
    It is a sequence (a list, a tuple, a ``range`` or an ``array`` of
    integers), every position checked before anything is read or written
    (``QueryError``, ``query.bad_value``). Everything else is as for every
    row: the same columns and keys, the ``allow_incomplete`` rule over the
    view's sets, cancellation between pages, no partial file, and a close
    that stops the export at its next step."""

    def to_records(self, *, typed: bool = True, context: bool = True, allow_incomplete: bool = False,
                   rows: Optional[Sequence[int]] = None) -> Iterator[dict]: ...

    def to_csv(self, path: Any, *, typed: bool = True, context: bool = True, spreadsheet_safe: bool = False,
               allow_incomplete: bool = False, cancel: Any = None, rows: Optional[Sequence[int]] = None) -> ExportInfo: ...


class ResultExports(Protocol):
    """What every result offers user code and the app (see the module
    docstring). ``sets`` chooses the result sets (by index, in the order
    given; None: every set)."""

    def to_records(self, *, typed: bool = True, context: bool = True, sets: Optional[Sequence[int]] = None,
                   allow_incomplete: bool = False) -> Iterator[dict]:
        """One dictionary per row, keyed by :func:`column_keys`."""
        ...

    def to_csv(self, path: Any, *, typed: bool = True, context: bool = True, sets: Optional[Sequence[int]] = None,
               spreadsheet_safe: bool = False, allow_incomplete: bool = False, cancel: Any = None) -> ExportInfo:
        """Write the rows to ``path`` as CSV, atomically."""
        ...

    def to_polars(self, *, concat: Any = False, typed: bool = True, schema_overrides: Any = None, context: bool = True,
                  sentinels: str = "keep", sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False) -> Any:
        """One polars frame per set, or one stacked frame (``concat``):
        :func:`cendat.convert.to_polars`."""
        ...

    def to_pandas(self, *, concat: Any = False, typed: bool = True, dtypes: Any = None, context: bool = True,
                  sentinels: str = "keep", sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False) -> Any:
        """One pandas frame per set, or one stacked frame (``concat``):
        :func:`cendat.convert.to_pandas`."""
        ...

    def to_geopandas(self, *, concat: Any = True, how: str = "left", typed: bool = True, dtypes: Any = None,
                     context: bool = True, sentinels: str = "keep", sets: Optional[Sequence[int]] = None,
                     allow_incomplete: bool = False) -> Any:
        """Frames with each row's boundary, joined on the identifier."""
        ...

    def tabulate(self, *variables: str, strat_by: Optional[str] = None, weight_var: Optional[str] = None,
                 weight_div: Optional[float] = None, where: Any = None, logic: Any = "all", digits: int = 1,
                 sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False, cancel: Any = None,
                 progress: Optional[Callable[[int, int], Any]] = None) -> Tabulation:
        """A frequency table of ``variables`` (:func:`cendat.tabulate.tabulate`,
        which states the rules); ``sets`` chooses which result sets it
        considers (None: every set; those lacking a column named are left
        out). ``logic`` is ``"all"`` or ``"any"`` (or the built-ins ``all``
        and ``any``); ``cancel`` and ``progress`` pace it."""
        ...
