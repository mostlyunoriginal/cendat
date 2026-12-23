"""A frequency table of a result: one specification, no optional package.

:func:`tabulate` counts the rows of a result (anything that satisfies
:class:`cendat.contracts.Result`) by the values of one or more columns, as
Stata's ``tab`` does, and returns a :class:`~cendat.contracts.Tabulation`.
:func:`format_tabulation` writes it as the text table 0.9 printed;
:func:`tabulation_to_polars` and :func:`tabulation_to_pandas` make a data
frame of it, importing their package only when called.

The module needs the standard library only. Rows are read in batches of
:data:`BATCH_ROWS` (typed, and only the columns needed); memory grows with
the number of distinct categories, never with the number of rows.

**The rules** (each pinned by a hand-calculated test):

* **Names.** A column is named as the exports key it
  (:func:`cendat.contracts.convert.column_keys` over the columns of
  ``result.view(sets)``): the context columns ``product``, ``vintage``,
  ``sumlev`` and ``desc`` (``vintage_ctx`` and so on where a data column
  has the name) can be used anywhere a data column can.
* **Rows used.** Every row of every candidate set (``sets``, or every set)
  that has every column named: the variables, ``strat_by``, ``weight_var``
  and every column a condition names. A set lacking one is left out and
  named in ``notices`` (code :data:`LEFT_OUT_CODE`); a set whose schema was
  never learned lacks every data column. A name no candidate set has, or
  no candidate set having every name, is a ``ConversionError``.
* **The same geography twice.** Two sets used together that have the same
  product (dataset and vintage) and the same level cover the same rows (a
  query's targets share its scope): that is a ``ConversionError`` asking to
  choose one with ``sets=``. Sets of several vintages are pooled, unless
  ``vintage`` is a variable or ``strat_by``.
* **Values** are read in the effective type the result records for the
  column (as ``result.view`` stacks the chosen sets: a column whose type
  differs between them is text). Integers and decimals are ordered as
  numbers, text as text (by code point). A null in a variable or in
  ``strat_by`` is a category of its own, sorted last.
* **Counts.** Without a weight each row counts 1 (counts are integers).
  With ``weight_var`` a row counts its weight; a row whose weight is null is
  left out and counted in ``excluded`` as ``("null_weight", k)`` (that pair
  is present, possibly with 0, exactly when a weight is given; rows that
  fail ``where`` are not counted there). Negative and fractional weights are
  used as they are. The weight column must be numeric; ``weight_div`` must
  be a finite number above zero and needs ``weight_var``.
* **Arithmetic.** Sums are exact (integers, or exact sums of floats), and
  every number in the table is its exact value rounded once to a float: so
  the table does not depend on the order of the rows or of the sets. A
  count of whole-number weights without ``weight_div`` is an integer;
  with ``weight_div`` every ``n`` and ``cumn`` is the exact sum divided by
  it. ``pct`` is 100 times the category's sum over its stratum's sum (the
  rows that passed ``where`` and have a weight); ``cumn`` and ``cumpct``
  accumulate in table order within the stratum, so the last ``cumn`` is the
  stratum's total and the last ``cumpct`` is exactly 100. A stratum whose
  total is zero has null ``pct`` and ``cumpct``.
* **where** is a condition, a sequence of them joined by ``logic``
  (``"all"`` or ``"any"``; the built-ins ``all`` and ``any`` too), or a
  :class:`~cendat.contracts.Filter`, which brings its own logic (passing
  ``logic="any"`` with one is refused rather than ignored). Text is parsed
  by :func:`cendat.contracts.filters.parse_where` (a malformed condition is
  ``QueryError``, ``query.bad_filter``) and nothing is evaluated as code.
  Its rules hold: a null never satisfies a condition, a ratio whose
  denominator is zero or null is false, and comparing text with a number is
  a ``ConversionError`` (``convert.type_mismatch``), raised before any row
  is read.
* **Columns** are ``strat_by`` (when given), the variables, then ``n``,
  ``pct``, ``cumn``, ``cumpct``; a variable may not be named like one of
  those four, appear twice, or also be ``strat_by``. **Order** is by
  stratum, then by the variables' values, ascending, nulls last.
* **Empty.** No row left after filtering gives a table with no rows.
* **Incomplete.** A set used whose state is ``partial`` or ``unresolved``
  raises ``IncompleteResultError`` unless ``allow_incomplete=True``; then
  the table is made from what arrived and a notice (``result.incomplete``)
  names those sets. A set left out for lacking a column is not used, so its
  state does not matter.
* **Closed.** A result closed before or during the tabulation raises
  ``RunStateError`` (``run.bad_state``); nothing partial is returned.
* **Cancel and progress.** ``cancel`` (anything with a ``cancelled``
  attribute, such as the engine's ``CancelToken``) is checked before each
  batch and once more before the table is returned; a cancel raises
  ``OperationCancelled``. ``progress(done_rows, total_rows)`` is called on
  the calling thread after a batch when :data:`PROGRESS_INTERVAL` seconds
  have passed since its last call, and once at the end with
  ``(total_rows, total_rows)``; ``total_rows`` counts the rows of the sets
  used, before ``where``. An exception it raises ends the tabulation.
* **Arguments.** Anything else malformed (no variable, a name that is not
  text, ``digits`` that is not a whole number from 0 to
  :data:`MAX_DIGITS`, a bad ``sets``, a flag that is not a bool) is a
  ``ConversionError`` (``convert.failed``) raised before any row is read.
"""

from __future__ import annotations

import math
import sys
import time
import unicodedata
from collections import Counter
from fractions import Fraction
from operator import itemgetter
from typing import Any, Callable, Optional, Sequence

from cendat.contracts import errors as E
from cendat.contracts.convert import TABULATION_COLUMNS, Tabulation, column_keys, incomplete_error
from cendat.contracts.filters import Filter, parse_where

__all__ = [
    "BATCH_ROWS",
    "LEFT_OUT_CODE",
    "MAX_DIGITS",
    "PROGRESS_INTERVAL",
    "format_tabulation",
    "print_tabulation",
    "tabulate",
    "tabulation_to_pandas",
    "tabulation_to_polars",
]

#: Rows read at a time.
BATCH_ROWS = 10_000
#: The shortest time between two calls of ``progress``, in seconds.
PROGRESS_INTERVAL = 0.05
#: The most decimal places ``digits`` may ask for.
MAX_DIGITS = 20
#: The code of the notice that names a set left out for lacking a column:
#: ``convert.set_left_out`` where the error codes declare it, otherwise
#: ``convert.failed``.
LEFT_OUT_CODE = getattr(E, "CONVERT_SET_LEFT_OUT", E.CONVERT_FAILED)
#: The most characters of a text cell :func:`format_tabulation` shows (then
#: an ellipsis), as 0.9's table did.
SHOWN_CHARS = 30
_INCOMPLETE_STATES = ("partial", "unresolved")
#: The clock that paces ``progress`` (replaced in tests).
_clock = time.monotonic


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


def _failed(message: str, value: Any = None, field: Optional[str] = None) -> E.ConversionError:
    return E.ConversionError(
        E.Issue(code=E.CONVERT_FAILED, message=message, field=field,
                value=None if value is None else E.describe_value(value))
    )


def _closed_error() -> E.RunStateError:
    return E.RunStateError(
        E.Issue(code=E.RUN_BAD_STATE, message="This result has been closed; it can no longer be tabulated.")
    )


def _check_open(result: Any) -> None:
    if bool(getattr(result, "closed", False)):
        raise _closed_error()


def _check_cancel(cancel: Any) -> None:
    if cancel is not None and cancel.cancelled:
        raise E.OperationCancelled(E.Issue(code=E.OPERATION_CANCELLED, message="The tabulation was cancelled."))


# --------------------------------------------------------------------------
# Arguments
# --------------------------------------------------------------------------


def _name(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise _failed(f"{what} is a column name (non-empty text).", value, "variables")
    return value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_arguments(variables: tuple, strat_by: Any, weight_var: Any, weight_div: Any, digits: Any,
                     allow_incomplete: Any, cancel: Any, progress: Any) -> None:
    if not variables:
        raise _failed("Name at least one variable to tabulate.", field="variables")
    for v in variables:
        _name(v, "A variable")
    if strat_by is not None:
        _name(strat_by, "strat_by")
    if weight_var is not None:
        _name(weight_var, "weight_var")
    if len(set(variables)) != len(variables):
        raise _failed("A variable is named twice.", variables, "variables")
    if strat_by is not None and strat_by in variables:
        raise _failed("strat_by cannot also be a variable.", strat_by, "variables")
    for v in (strat_by, *variables):
        if v in TABULATION_COLUMNS:
            raise _failed(f"A tabulation's own columns are {', '.join(TABULATION_COLUMNS)}; a variable or "
                          "strat_by cannot have one of those names.", v, "variables")
    if weight_div is not None:
        if not _is_number(weight_div) or not math.isfinite(weight_div) or weight_div <= 0:
            raise _failed("weight_div is a finite number above zero.", weight_div)
        if weight_var is None:
            raise _failed("weight_div divides a weight; give weight_var too.", weight_div)
    if not isinstance(digits, int) or isinstance(digits, bool) or not 0 <= digits <= MAX_DIGITS:
        raise _failed(f"digits is a whole number from 0 to {MAX_DIGITS}.", digits)
    if not isinstance(allow_incomplete, bool):
        raise _failed("allow_incomplete is True or False.", allow_incomplete)
    if cancel is not None and not hasattr(cancel, "cancelled"):
        raise _failed("cancel is a cancel token (it has a 'cancelled' flag) or None.", cancel)
    if progress is not None and not callable(progress):
        raise _failed("progress is a function of (done_rows, total_rows) or None.", progress)


def _candidates(result_sets: tuple, sets: Any) -> list:
    if sets is None:
        return list(range(len(result_sets)))
    if isinstance(sets, (str, bytes)) or not hasattr(sets, "__iter__"):
        raise _failed("sets is a sequence of set indices.", sets)
    chosen = list(sets)
    for i in chosen:
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(result_sets):
            raise _failed(f"Set index {E.quoted(i)} is out of range (0 to {len(result_sets) - 1}).", i)
    if len(set(chosen)) != len(chosen):
        raise _failed("A set is named twice in sets.", chosen)
    return chosen


def _filter(where: Any, logic: Any) -> Optional[Filter]:
    if where is None:
        return None
    if isinstance(where, Filter):
        if logic not in ("all", all):
            raise _failed("A Filter brings its own logic; leave logic at 'all'.", logic, "where")
        return where
    return parse_where(where, logic)


# --------------------------------------------------------------------------
# Choosing the sets
# --------------------------------------------------------------------------


def _choose(result: Any, result_sets: tuple, candidates: list, names: tuple) -> tuple:
    """The sets used and the notices for those left out, and for each name
    the column it denotes: ``("context", position)`` or ``("data", name,
    occurrence)``."""
    view = result.view(candidates)
    keys = column_keys(view.columns)
    position = {k: j for j, k in enumerate(keys)}
    missing = [n for n in names if n not in position]
    if missing:
        raise E.ConversionError([
            E.Issue(code=E.CONVERT_FAILED, field="variables",
                    message=f"No set{' among those chosen' if len(candidates) < len(result_sets) else ''} has a "
                            f"column {E.quoted(n)}.", value=E.describe_value(n))
            for n in missing
        ])
    denoted: dict = {}
    lacking: dict = {i: [] for i in candidates}
    for n in names:
        j = position[n]
        c = view.columns[j]
        if c.role == "context":
            denoted[n] = ("context", j)
            continue
        denoted[n] = ("data", c.name, c.occurrence)
        for i, own in view.column_sources(j):
            if own is None:
                lacking[i].append(n)
    used = [i for i in candidates if not lacking[i]]
    if not used:
        raise _failed("No set has every column named (" + ", ".join(E.quoted(n) for n in names) + ").",
                      ", ".join(names), "variables")
    notices = [
        E.Issue(code=LEFT_OUT_CODE, field="variables",
                message=f"Set {i:d} is left out of the tabulation: it has no column "
                        + ", ".join(E.quoted(n) for n in lacking[i]) + ".",
                value=E.describe_value(lacking[i][0]))
        for i in candidates if lacking[i]
    ]
    seen: dict = {}
    for i in used:
        t = result_sets[i].target
        seen.setdefault((t.product, t.level), []).append(i)
    twice = [group for group in seen.values() if len(group) > 1]
    if twice:
        raise E.ConversionError([
            E.Issue(code=E.CONVERT_FAILED, field="variables",
                    message=f"Sets {', '.join(f'{i:d}' for i in group)} are the same geography of the same product "
                            "and would count its rows twice; choose one with sets=, such as "
                            f"sets=[{group[0]:d}].", value=E.describe_value(group))
            for group in twice
        ])
    return used, notices, denoted


def _locate(view: Any, denoted: tuple) -> int:
    if denoted[0] == "context":
        return denoted[1]
    for j, c in enumerate(view.columns):
        if c.role != "context" and c.name == denoted[1] and c.occurrence == denoted[2]:
            return j
    raise _failed(f"Column {E.quoted(denoted[1])} is not in the sets chosen.", denoted[1], "variables")  # pragma: no cover


# --------------------------------------------------------------------------
# Exact sums
# --------------------------------------------------------------------------


def _add(partials: list, x: float) -> None:
    """Add ``x`` to ``partials``, non-overlapping floats whose exact sum is
    the exact sum of everything added (Shewchuk's algorithm, as
    ``math.fsum`` uses)."""
    i = 0
    for y in partials:
        if abs(x) < abs(y):
            x, y = y, x
        hi = x + y
        lo = y - (hi - x)
        if lo:
            partials[i] = lo
            i += 1
        x = hi
    partials[i:] = [x]


def _exact(partials: list) -> Fraction:
    return sum((Fraction(p) for p in partials), Fraction(0))


def _quotient(a: Any, b: Any) -> float:
    """``a / b`` rounded once to a float (``b`` not zero)."""
    if isinstance(a, int) and isinstance(b, int):
        return a / b  # true division of integers is correctly rounded
    return float(Fraction(a) / Fraction(b))


def _category(values: tuple) -> tuple:
    """A category's values as the table shows them: ``-0.0`` and ``0.0``
    are one category, shown as ``0.0`` whichever row came first."""
    return tuple(0.0 if type(v) is float and v == 0 else v for v in values)


def _sort_key(values: tuple) -> tuple:
    return tuple((v is None, 0 if v is None else v) for v in values)


# --------------------------------------------------------------------------
# tabulate
# --------------------------------------------------------------------------


def tabulate(result: Any, *variables: str, strat_by: Optional[str] = None, weight_var: Optional[str] = None,
             weight_div: Optional[float] = None, where: Any = None, logic: Any = "all", digits: int = 1,
             sets: Optional[Sequence[int]] = None, allow_incomplete: bool = False, cancel: Any = None,
             progress: Optional[Callable[[int, int], Any]] = None) -> Tabulation:
    """A frequency table of ``variables`` in ``result``, by the rules of the
    module docstring: counts (or sums of ``weight_var``, divided by
    ``weight_div``), percentages within each stratum of ``strat_by``, and
    their running totals, for the rows that pass ``where``. ``sets`` chooses
    the candidate sets (None: every set); ``digits`` is kept for display.
    """
    _check_arguments(variables, strat_by, weight_var, weight_div, digits, allow_incomplete, cancel, progress)
    condition = _filter(where, logic)
    result_sets = tuple(result.sets)
    candidates = _candidates(result_sets, sets)
    _check_open(result)
    keyed = ((strat_by,) if strat_by is not None else ()) + tuple(variables)
    names = tuple(dict.fromkeys(keyed + ((weight_var,) if weight_var is not None else ())
                                + (condition.columns() if condition is not None else ())))
    used, notices, denoted = _choose(result, result_sets, candidates, names)
    lacking = [i for i in used if result_sets[i].state in _INCOMPLETE_STATES]
    if lacking:
        if not allow_incomplete:
            raise incomplete_error(result, lacking)
        notices.append(E.Issue(
            code=E.RESULT_INCOMPLETE,
            message=f"Set(s) {', '.join(f'{i:d}' for i in lacking)} lack data that was asked for; the table is made "
                    "from the rows that arrived."))

    view = result.view(used)
    where_in_view = {n: _locate(view, denoted[n]) for n in names}
    types = {n: view.columns[j].effective_type for n, j in where_in_view.items()}
    if weight_var is not None and types[weight_var] not in ("int", "float"):
        raise E.ConversionError(E.Issue(
            code=E.CONVERT_TYPE_MISMATCH, field="variables",
            message=f"The weight column {E.quoted(weight_var)} is {'text' if types[weight_var] == 'string' else types[weight_var]}, "
                    "not numbers.", value=E.describe_value(weight_var)))
    bound = None
    if condition is not None and condition.conditions:
        bound = condition.bind({n: types[n] for n in condition.columns()})

    read = list(dict.fromkeys(where_in_view[n] for n in names))
    slot = {n: read.index(where_in_view[n]) for n in names}
    key_slots = [slot[n] for n in keyed]
    single = len(key_slots) == 1
    key_of = itemgetter(*key_slots)
    weight_slot = None if weight_var is None else slot[weight_var]
    float_weights = weight_var is not None and types[weight_var] == "float"
    filter_slots = None if bound is None else [slot[n] for n in bound.columns]

    counts: Any = Counter() if weight_var is None else {}
    null_weights = 0
    total_rows = view.n_rows
    done = 0
    reported = None
    last = None
    pages = view.batches(BATCH_ROWS, columns=read, typed=True)
    while True:
        _check_cancel(cancel)
        _check_open(result)
        page = next(pages, None)
        if page is None:
            break
        rows = page.rows
        done += len(rows)
        if bound is not None:
            rows = bound.select(rows, filter_slots)
        if weight_slot is None:
            counts.update(map(key_of, rows))
        elif float_weights:
            for r in rows:
                w = r[weight_slot]
                if w is None:
                    null_weights += 1
                    continue
                k = key_of(r)
                partials = counts.get(k)
                if partials is None:
                    counts[k] = [w]
                else:
                    _add(partials, w)
        else:
            for r in rows:
                w = r[weight_slot]
                if w is None:
                    null_weights += 1
                    continue
                k = key_of(r)
                counts[k] = counts.get(k, 0) + w
        if progress is not None:
            now = _clock()
            if last is None or now - last >= PROGRESS_INTERVAL:
                progress(done, total_rows)
                reported, last = done, now
    _check_cancel(cancel)
    _check_open(result)
    if progress is not None and reported != total_rows:
        progress(total_rows, total_rows)

    sums = [(_category((k,) if single else k), _exact(v) if float_weights else v) for k, v in counts.items()]
    sums.sort(key=lambda item: _sort_key(item[0]))
    out_rows = _finish(sums, strat_by is not None, weight_div)
    return Tabulation(
        columns=keyed + TABULATION_COLUMNS,
        rows=out_rows,
        notices=tuple(notices),
        excluded=(("null_weight", null_weights),) if weight_var is not None else (),
        sets=tuple(used),
        digits=digits,
    )


def _finish(sums: list, stratified: bool, weight_div: Any) -> tuple:
    """The rows of the table from the sorted ``(key, exact sum)`` pairs."""

    def shown(value: Any) -> Any:
        if weight_div is None:
            return value if isinstance(value, int) else float(value)
        return _quotient(value, weight_div)

    totals: dict = {}
    for key, value in sums:
        stratum = key[0] if stratified else None
        totals[stratum] = totals.get(stratum, 0) + value
    out = []
    running: Any = 0
    current: Any = None
    for k, (key, value) in enumerate(sums):
        stratum = key[0] if stratified else None
        if k == 0 or stratum != current:
            current, running = stratum, 0
        running += value
        total = totals[stratum]
        pct = None if total == 0 else _quotient(value * 100, total)
        cumpct = None if total == 0 else _quotient(running * 100, total)
        out.append(key + (shown(value), pct, shown(running), cumpct))
    return tuple(out)


# --------------------------------------------------------------------------
# Display
# --------------------------------------------------------------------------

_ESCAPES = {"\n": "\\n", "\t": "\\t", "\r": "\\r"}


def _visible(text: str) -> str:
    """``text`` on one line: control, format and separator characters (and
    lone surrogates) written as escapes."""
    out = []
    for ch in text:
        category = unicodedata.category(ch)
        if category[0] == "C" or category in ("Zl", "Zp"):
            code = ord(ch)
            out.append(_ESCAPES.get(ch) or (f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}"))
        else:
            out.append(ch)
    return "".join(out)


def _width(text: str) -> int:
    """Columns a terminal gives ``text``: two for a wide character, none for
    a combining mark."""
    n = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


def _category_cell(value: Any) -> str:
    """A value of a variable or of the stratum: a category (a code, a year,
    an age), written plainly: an integer without thousands separators, a
    decimal as Python writes it (``0.25``, ``10.0``), never rounded to
    ``digits`` (so two categories never look alike)."""
    if value is None:
        return "null"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    text = _visible(str(value))
    return text if len(text) <= SHOWN_CHARS else text[:SHOWN_CHARS] + "\u2026"


def _cell(value: Any, digits: int) -> str:
    """A value of ``n``, ``pct``, ``cumn`` or ``cumpct``."""
    if value is None:
        return "null"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return f"{value:,.{digits}f}"
    return _category_cell(value)


def format_tabulation(tabulation: Tabulation) -> str:
    """The table as text, laid out as 0.9's ``tabulate`` printed it (a
    polars frame with ``float_precision=digits``, thousands separators and
    cells aligned right): a ``shape: (rows, columns)`` line, then a box
    with the column names and one line per row. A null is ``null``. The
    variables and the stratum are categories (codes, years, ages) and are
    written plainly: integers without thousands separators, decimals as
    Python writes them, unrounded (0.9 printed them as quantities, with
    separators and ``digits`` places). In ``n``, ``pct``, ``cumn`` and
    ``cumpct``, integers have thousands separators; decimals have ``digits`` places
    (``round half to even`` on the exact value), always in fixed-point
    notation (0.9 switched to scientific notation for very large values);
    text longer than :data:`SHOWN_CHARS` characters is cut there and ends
    with an ellipsis; a control character in text is written as an escape,
    so every row is one line. No line ends with a line break."""
    if not isinstance(tabulation, Tabulation):
        raise _failed("format_tabulation takes a Tabulation.", tabulation)
    digits = tabulation.digits
    heads = [_visible(c) for c in tabulation.columns]
    keyed = len(tabulation.columns) - len(TABULATION_COLUMNS)
    cells = [[_category_cell(v) for v in row[:keyed]] + [_cell(v, digits) for v in row[keyed:]]
             for row in tabulation.rows]
    widths = [_width(h) for h in heads]
    for row in cells:
        for k, text in enumerate(row):
            widths[k] = max(widths[k], _width(text))

    def line(texts: list) -> str:
        return "\u2502 " + " \u2506 ".join(" " * (w - _width(t)) + t for t, w in zip(texts, widths)) + " \u2502"

    out = [f"shape: ({len(cells)}, {len(heads)})",
           "\u250c" + "\u252c".join("\u2500" * (w + 2) for w in widths) + "\u2510",
           line(heads),
           "\u255e" + "\u256a".join("\u2550" * (w + 2) for w in widths) + "\u2561"]
    out.extend(line(row) for row in cells)
    out.append("\u2514" + "\u2534".join("\u2500" * (w + 2) for w in widths) + "\u2518")
    return "\n".join(out)


def print_tabulation(tabulation: Tabulation, file: Any = None) -> None:
    """Write :func:`format_tabulation` and a line break to ``file``
    (standard output by default; nothing when there is none). A stream
    that cannot encode a character gets ``?`` in its place instead of an
    error."""
    text = format_tabulation(tabulation) + "\n"
    if file is None:
        file = sys.stdout
        if file is None:
            return
    try:
        file.write(text)
    except UnicodeEncodeError:
        encoding = getattr(file, "encoding", None) or "ascii"
        try:
            text = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        except LookupError:
            text = text.encode("ascii", errors="replace").decode("ascii")
        file.write(text)


# --------------------------------------------------------------------------
# Data frames
# --------------------------------------------------------------------------


def _package(name: str) -> Any:
    try:
        return __import__(name)
    except ImportError:
        raise E.ConversionError(E.Issue(
            code=E.CONVERT_MISSING_PACKAGE,
            message=f"This conversion needs {name}, which is not installed; install it with "
                    f"pip install \"cendat[{name}]\".")) from None


def _kinds(tabulation: Tabulation) -> list:
    """Each column's kind, ``"int"``, ``"float"`` or ``"string"``, from its
    values (nulls aside). A variable or the stratum is ``"int"`` when every
    value is an integer, ``"float"`` when every value is a number and one is
    not, ``"string"`` when every value is text; a column of nulls only (or
    of no rows) is ``"string"``, its type being unknown. ``n`` and ``cumn``
    are ``"int"`` when every value is an integer, else ``"float"``; ``pct``
    and ``cumpct`` are ``"float"``. A column mixing text and numbers (only
    a hand-made tabulation has one) is refused."""
    keyed = len(tabulation.columns) - len(TABULATION_COLUMNS)
    out = []
    for k, name in enumerate(tabulation.columns):
        values = [r[k] for r in tabulation.rows if r[k] is not None]
        texts = sum(isinstance(v, str) for v in values)
        if texts and texts != len(values):
            raise _failed(f"Column {E.quoted(name)} mixes text and numbers.", name)
        if k >= keyed and name in ("pct", "cumpct"):
            out.append("float")
        elif texts or (not values and k < keyed):
            out.append("string")
        else:
            out.append("int" if all(isinstance(v, int) and not isinstance(v, bool) for v in values) else "float")
    return out


def tabulation_to_polars(tabulation: Tabulation) -> Any:
    """The table as a polars ``DataFrame``: one column per column of the
    tabulation, in order, typed ``Int64``, ``Float64`` or ``String`` by the
    kind of its values (see :func:`tabulation_to_pandas`); a null is the
    frame's null. Needs polars (``cendat[polars]``): without it,
    ``ConversionError`` (``convert.missing_package``)."""
    if not isinstance(tabulation, Tabulation):
        raise _failed("tabulation_to_polars takes a Tabulation.", tabulation)
    pl = _package("polars")
    types = {"int": pl.Int64, "float": pl.Float64, "string": pl.String}
    return pl.DataFrame([
        pl.Series(name, [r[k] for r in tabulation.rows], dtype=types[kind], strict=False)
        for k, (name, kind) in enumerate(zip(tabulation.columns, _kinds(tabulation)))
    ])


def tabulation_to_pandas(tabulation: Tabulation) -> Any:
    """The table as a pandas ``DataFrame``: one column per column of the
    tabulation, in order, with pandas' nullable types, so a null is the
    frame's null (``pd.NA``) and never turns an integer column into a float
    one. A variable or the stratum is ``Int64`` when every value is an
    integer, ``Float64`` when every value is a number, ``string`` when it is
    text, and ``string`` when it holds nulls only; ``n`` and ``cumn`` are
    ``Int64`` when every value is whole, else ``Float64``; ``pct`` and
    ``cumpct`` are ``Float64`` (null for a stratum whose total is zero).
    Needs pandas (``cendat[pandas]``): without it, ``ConversionError``
    (``convert.missing_package``)."""
    if not isinstance(tabulation, Tabulation):
        raise _failed("tabulation_to_pandas takes a Tabulation.", tabulation)
    pd = _package("pandas")
    types = {"int": "Int64", "float": "Float64", "string": "string"}
    return pd.DataFrame({
        name: pd.array([r[k] for r in tabulation.rows], dtype=types[kind])
        for k, (name, kind) in enumerate(zip(tabulation.columns, _kinds(tabulation)))
    })
