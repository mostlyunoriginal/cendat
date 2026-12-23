"""Filter expressions for ``where``: a small tree, a parser and an evaluator.

Three condition forms are accepted, as in 0.9.0::

    column op literal          AGEP > 17
    literal op column          'CDP' not in NAME
    column / column op literal B01001_002E / B01001_001E >= 0.5

Operators: ``>``, ``<``, ``>=``, ``<=``, ``==``, ``!=``, ``in``, ``not in``. A
literal is a number (underscores allowed between digits), a quoted string, or
a list or tuple of those. Text is parsed by hand; nothing is evaluated as
code.

**Column names.** A name of letters, digits and underscores is written bare
(``AGEP``, ``2020_POP``), unless it would read as something else: a number
(``123``, ``1_000``, ``1e5``) or an operator word (``in``, ``not``). Any
other name, and those, is written between backticks, with a backtick or a
backslash inside escaped by a backslash; for example (shown here between
double quotes)  "`county subdivision` == '001'",
"`metropolitan statistical area/micropolitan statistical area` in ['1']",
"`123` > 5" and "`in` != 'x'". Backticks cannot be confused with a text
literal, which is always in single or double quotes. ``str()`` of a
condition uses the quoted form exactly when a name needs it, so every
condition the tree can hold is written as text that parses back to it.

**Numbers.** A whole number has at most :data:`MAX_LITERAL_DIGITS` digits and
never starts with 0 unless it is 0 (``00``, ``0_0``, ``017`` and ``00.5`` are
refused, with a hint to quote codes). A number that does not fit is refused
with ``query.bad_filter``; it never raises anything else.

**Limits.** At most :data:`MAX_CONDITIONS` conditions in a filter,
:data:`MAX_LIST_ITEMS` values in a list, :data:`MAX_CONDITION_LENGTH`
characters in one condition and :data:`MAX_WHERE_LENGTH` in all. Membership in
a list is tested through a set. The lengths are those of the text form
(``str()``), and they hold however a condition is made: parsed from text,
read from JSON or built directly; so the text and JSON forms accept exactly
the same conditions. (Text longer than the limit is refused before it is
parsed; text within it whose written form would be longer, such as
``1e5`` written as ``100000.0``, is refused once parsed.)

Evaluation rules: a null never satisfies a condition (``!=`` and ``not in``
included); a ratio whose denominator is zero or null is false; a ratio of
two whole numbers is compared exactly with a whole number, whatever their
size (``(2**53 + 1) / 2**53 > 1`` and ``1 / 10**500 > 0`` hold), and with a
decimal literal by the rules of floating point, as any arithmetic on a
decimal is; a ratio is computed exactly when it does not fit a float (a
whole number too large for one); comparing text
with a number raises :class:`~.errors.ConversionError`. ``in`` is membership
when its right side is a list, and "is contained in the text" when its right
side is a text column. Every column a filter names is looked up before any
condition is evaluated, so a missing column is reported whatever the other
conditions say. :meth:`Filter.bind` checks a filter against column names and
types before any row is read.
"""

from __future__ import annotations

import math
import operator
import re
from fractions import Fraction
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Optional, Union

from . import errors as E
from ._json import BAD, Reader, check_schema, load_document

OPERATORS = (">", "<", ">=", "<=", "==", "!=", "in", "not in")
LOGIC = ("all", "any")
_COMPARE: dict = {
    ">": operator.gt,
    "<": operator.lt,
    ">=": operator.ge,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}
_COLUMN_RE = re.compile(r"[A-Za-z0-9_]+")
_NUMBER_RE = re.compile(
    r"(?:[0-9](?:_?[0-9])*(?:\.(?:[0-9](?:_?[0-9])*)?)?|\.[0-9](?:_?[0-9])*)"
    r"(?:[eE][+-]?[0-9](?:_?[0-9])*)?"
)
_WORD_CHAR = re.compile(r"[A-Za-z0-9_]")
_ESCAPES = {"\\": "\\", "'": "'", '"': '"', "n": "\n", "t": "\t", "r": "\r"}
_NOT_IN = re.compile(r"\s+in(?![A-Za-z0-9_])")
#: Words that cannot be a bare column name.
KEYWORDS = ("in", "not")
#: The longest condition, written as text: as long as a whole ``where``,
#: so that a list of :data:`MAX_LIST_ITEMS` short values can be written.
MAX_CONDITION_LENGTH = 100_000
#: All the conditions of one ``where``, together, written as text.
MAX_WHERE_LENGTH = 100_000
MAX_CONDITIONS = 1_000
MAX_LIST_ITEMS = 10_000
#: The most digits a whole-number literal has.
MAX_LITERAL_DIGITS = 100
_LITERAL_BOUND = 10**MAX_LITERAL_DIGITS
#: The longest column name.
MAX_COLUMN_NAME = 200
#: The schema number a filter document is written with.
FILTER_SCHEMA = 1
#: Migrations of older filter documents: ``{version: function(document) -> document}``.
FILTER_MIGRATIONS: dict = {}
MAX_FILTER_JSON_BYTES = 5_000_000
_RENDER_ESCAPES = {"\\": "\\\\", "'": "\\'", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _bad(message: str, text: Any = None, path: tuple = ()) -> E.QueryError:
    return E.QueryError(
        E.Issue(
            code=E.QUERY_BAD_FILTER,
            message=message,
            field="where",
            path=path,
            value=None if text is None else E.describe_value(text),
        )
    )


def _q(text: str) -> str:
    """``text`` quoted for a message, shortened as an error shortens a
    rejected text (:func:`~.errors.quoted`)."""
    return E.quoted(text)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_scalar(value: Any) -> bool:
    """Text that can be written as UTF-8, a whole number of at most
    :data:`MAX_LITERAL_DIGITS` digits, or a finite float."""
    if isinstance(value, str):
        return E.is_utf8_text(value)
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -_LITERAL_BOUND < value < _LITERAL_BOUND
    return isinstance(value, float) and math.isfinite(value)


def is_bare_column(name: str) -> bool:
    """Whether ``name`` can be written without backticks."""
    return (
        _COLUMN_RE.fullmatch(name) is not None
        and name not in KEYWORDS
        and _NUMBER_RE.fullmatch(name) is None
    )


def _render_column(name: str) -> str:
    if is_bare_column(name):
        return name
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def _render(value: Any) -> str:
    """A literal as the parser reads it back: text in single quotes with
    backslash, quote, newline, carriage return and tab escaped (every other
    character is written as it is), numbers as Python writes them."""
    if isinstance(value, str):
        return "'" + "".join(_RENDER_ESCAPES.get(ch, ch) for ch in value) + "'"
    return repr(value)


# --------------------------------------------------------------------------
# The tree
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class ColumnRef:
    """A column, by name: 1 to :data:`MAX_COLUMN_NAME` printable characters
    (spaces and slashes included, as in ``county subdivision``)."""

    name: str

    def __post_init__(self) -> None:
        name = self.name
        if not isinstance(name, str) or not 0 < len(name) <= MAX_COLUMN_NAME or not name.isprintable():
            raise _bad(f"A column in a condition is named by 1 to {MAX_COLUMN_NAME} printable characters.", name)

    def __str__(self) -> str:
        """The name, in backticks when it is not a plain identifier."""
        return _render_column(self.name)

    def columns(self) -> tuple:
        return (self.name,)

    def to_json(self) -> dict:
        return {"kind": "column", "name": self.name}


@dataclass(frozen=True, slots=True, kw_only=True)
class Ratio:
    """One column divided by another."""

    numerator: ColumnRef
    denominator: ColumnRef

    def __post_init__(self) -> None:
        if not isinstance(self.numerator, ColumnRef) or not isinstance(self.denominator, ColumnRef):
            raise _bad("A ratio divides one column by another.")

    def __str__(self) -> str:
        return f"{self.numerator} / {self.denominator}"

    def columns(self) -> tuple:
        return (self.numerator.name, self.denominator.name)

    def to_json(self) -> dict:
        return {"kind": "ratio", "numerator": self.numerator.name, "denominator": self.denominator.name}


@dataclass(frozen=True, slots=True, kw_only=True)
class Constant:
    """A literal: a finite number, text, or a tuple of at most
    :data:`MAX_LIST_ITEMS` of those."""

    value: Any
    _members: Any = field(default=None, init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        value = self.value
        if isinstance(value, list):
            value = tuple(value)
        if isinstance(value, tuple):
            if len(value) > MAX_LIST_ITEMS:
                raise _bad(f"A list in a condition holds at most {MAX_LIST_ITEMS:,} values.", len(value))
            if not all(_is_scalar(v) for v in value):
                raise _bad(
                    f"A list in a condition holds numbers (whole numbers of at most {MAX_LITERAL_DIGITS} digits) and quoted text only.",
                    value,
                )
            has_text = any(isinstance(v, str) for v in value)
            has_number = any(not isinstance(v, str) for v in value)
            object.__setattr__(self, "_members", (frozenset(value), has_text, has_number))
        elif not _is_scalar(value):
            raise _bad(
                f"A literal is a finite number (a whole number has at most {MAX_LITERAL_DIGITS} digits), quoted text, or a list of those.",
                value,
            )
        object.__setattr__(self, "value", value)

    @property
    def is_list(self) -> bool:
        return isinstance(self.value, tuple)

    def to_json(self) -> dict:
        return {"kind": "constant", "value": list(self.value) if self.is_list else self.value}

    def __str__(self) -> str:
        if self.is_list:
            return "[" + ", ".join(_render(v) for v in self.value) + "]"
        return _render(self.value)


Operand = Union[ColumnRef, Ratio, Constant]


@dataclass(frozen=True, slots=True, kw_only=True)
class Condition:
    """One condition in one of the three accepted forms."""

    left: Any
    op: str
    right: Any

    def __post_init__(self) -> None:
        left, op, right = self.left, self.op, self.right
        if op not in OPERATORS:
            raise _bad(f"The operators are {', '.join(OPERATORS)}.", op)
        if isinstance(left, (ColumnRef, Ratio)) and isinstance(right, Constant):
            if op in ("in", "not in"):
                if not right.is_list:
                    raise _bad(f"'{E.shown_text(op)}' after a column needs a list, such as [1, 2]; to test text, write 'CDP' in NAME.", str(self))
            elif right.is_list:
                raise _bad(f"'{E.shown_text(op)}' compares with one value, not a list.", str(self))
            if isinstance(left, Ratio):
                values = right.value if right.is_list else (right.value,)
                if any(isinstance(v, str) for v in values):
                    raise _bad("A ratio is compared with numbers.", str(self))
        elif isinstance(left, Constant) and isinstance(right, ColumnRef):
            if left.is_list:
                raise _bad("A list can only follow 'in' or 'not in'.", str(self))
            if op in ("in", "not in") and not isinstance(left.value, str):
                raise _bad(f"'{E.shown_text(op)}' with a column on the right tests for text inside it, so the left side is quoted text.", str(self))
        else:
            raise _bad(
                "A condition is 'column op literal', 'literal op column' or 'column / column op literal'.",
                str(self),
            )
        length = len(str(self))
        if length > MAX_CONDITION_LENGTH:
            raise _bad(f"A condition is at most {MAX_CONDITION_LENGTH:,} characters written as text.", length)

    def __str__(self) -> str:
        """The condition as text that :func:`parse_condition` reads back to an
        equal condition (column names in backticks where they need them)."""
        return f"{self.left} {self.op} {self.right}"

    def to_json(self) -> dict:
        return {"kind": "condition", "left": self.left.to_json(), "op": self.op, "right": self.right.to_json()}

    @classmethod
    def from_json(cls, data: Any) -> "Condition":
        """Read an untrusted condition: JSON text, bytes or a mapping."""
        document = load_document(data, limit_bytes=MAX_FILTER_JSON_BYTES, what="condition")
        reader = Reader()
        return reader.finish(_read_condition(reader, document, ()))

    def columns(self) -> tuple:
        side = self.right if isinstance(self.right, ColumnRef) else self.left
        return side.columns()

    def check_types(self, types: Mapping) -> None:
        """Raise :class:`~.errors.ConversionError` if the condition compares
        text with a number, given each column's type (``"int"``,
        ``"float"`` or ``"string"``). Columns not in ``types`` are skipped."""
        for name in self.columns():
            kind = types.get(name)
            if kind is None:
                continue
            text_column = kind == "string"
            if isinstance(self.left, Ratio):
                if text_column:
                    raise _mismatch(f"column {_q(name)} is text and cannot be divided", self)
                continue
            constant = self.right if isinstance(self.right, Constant) else self.left
            if isinstance(self.right, ColumnRef) and self.op in ("in", "not in"):
                if not text_column:
                    raise _mismatch(f"column {_q(name)} is a number, not text to search in", self)
                continue
            values = constant.value if constant.is_list else (constant.value,)
            if any(isinstance(v, str) != text_column for v in values):
                raise _mismatch(
                    f"column {_q(name)} is {'text' if text_column else 'a number'} and is compared with "
                    f"{'a number' if text_column else 'text'}",
                    self,
                )

    def evaluate(self, row: Mapping) -> bool:
        """Whether ``row`` (column name -> value) satisfies the condition."""
        if isinstance(self.left, Ratio):
            n = _cell(row, self.left.numerator.name, self)
            d = _cell(row, self.left.denominator.name, self)
            if n is None or d is None:
                return False
            if isinstance(n, str) or isinstance(d, str):
                raise _mismatch("a ratio divides numbers, not text", self)
            if d == 0:
                return False
            right = self.right.value
            if isinstance(n, int) and isinstance(d, int) and not isinstance(right, float):
                return _apply_whole_ratio(self.op, n, d, right, self)
            return _apply(self.op, _ratio(n, d), right, self)
        if isinstance(self.left, ColumnRef):
            value = _cell(row, self.left.name, self)
            if value is None:
                return False
            return _apply(self.op, value, self.right.value, self)
        value = _cell(row, self.right.name, self)
        if value is None:
            return False
        literal = self.left.value
        if self.op in ("in", "not in"):
            if not isinstance(value, str):
                raise _mismatch(f"column {_q(self.right.name)} is a number, not text to search in", self)
            found = literal in value
            return found if self.op == "in" else not found
        return _apply(self.op, literal, value, self)


def _ratio(n: Any, d: Any) -> Any:
    """``n / d`` (``d`` not zero): a float, or, when the quotient or an
    operand does not fit a float, the exact quotient (a ``Fraction``,
    which compares and hashes like the number it equals); an infinite or
    NaN float operand keeps float rules."""
    try:
        return n / d
    except OverflowError:
        pass
    n_finite = not isinstance(n, float) or math.isfinite(n)
    d_finite = not isinstance(d, float) or math.isfinite(d)
    if n_finite and d_finite:
        return Fraction(n) / Fraction(d)
    if not d_finite:  # a finite or infinite numerator over an infinite or NaN denominator
        return math.nan if (not n_finite or math.isnan(d)) else 0.0
    return n if d > 0 else -n  # an infinite or NaN numerator over a whole number too large for a float


def _apply_whole_ratio(op: str, n: int, d: int, right: Any, condition: Condition) -> bool:
    """``n / d`` (whole numbers, ``d`` not zero) compared with ``right``:
    exactly with a whole number (by multiplying out, so no size loses
    precision), and with a decimal by the rules of floating point."""
    if isinstance(right, int):
        if d < 0:
            return bool(_COMPARE[op](-n, -right * d))
        return bool(_COMPARE[op](n, right * d))
    if op not in ("in", "not in"):
        return _apply(op, _ratio(n, d), right, condition)  # text: refused there
    members, has_text, _ = condition.right._members
    if has_text:
        raise _mismatch("a value is compared with a list holding the other kind (text or number)", condition)
    if n % d:  # not a whole number: it can equal only a decimal member
        quotient = _ratio(n, d)
        found = quotient in members and any(isinstance(m, float) and m == quotient for m in members)
    else:
        found = n // d in members
    return found if op == "in" else not found


def _mismatch(reason: str, condition: Condition) -> E.ConversionError:
    return E.ConversionError(
        E.Issue(
            code=E.CONVERT_TYPE_MISMATCH,
            field="where",
            message=f"Cannot evaluate {_q(str(condition))}: {reason}.",
            value=E.describe_value(str(condition)),
        )
    )


def _cell(row: Mapping, name: str, condition: Condition) -> Any:
    try:
        value = row[name]
    except KeyError:
        raise E.ConversionError(
            E.Issue(code=E.CONVERT_FAILED, field="where", message=f"Cannot evaluate {_q(str(condition))}: the row has no column {_q(name)}.", value=E.describe_value(name))
        ) from None
    if not (value is None or isinstance(value, str) or _is_number(value)):
        raise E.ConversionError(
            E.Issue(code=E.CONVERT_FAILED, field="where", message=f"Cannot evaluate {_q(str(condition))}: column {_q(name)} holds a {type(value).__name__}.", value=E.describe_value(name))
        )
    return value


def _same_kind(a: Any, b: Any) -> bool:
    return isinstance(a, str) == isinstance(b, str)


def _apply(op: str, left: Any, right: Any, condition: Condition) -> bool:
    if op in ("in", "not in"):
        members, has_text, has_number = condition.right._members
        if has_number if isinstance(left, str) else has_text:
            raise _mismatch("a value is compared with a list holding the other kind (text or number)", condition)
        found = left in members
        return found if op == "in" else not found
    if not _same_kind(left, right):
        raise _mismatch("text is compared with a number", condition)
    return bool(_COMPARE[op](left, right))


@dataclass(frozen=True, slots=True, kw_only=True)
class Filter:
    """Conditions joined by ``logic``: ``"all"`` or ``"any"``."""

    conditions: tuple
    logic: str = "all"

    def __post_init__(self) -> None:
        conditions = self.conditions
        if isinstance(conditions, Condition):
            conditions = (conditions,)
        if not isinstance(conditions, (tuple, list)) or not all(isinstance(c, Condition) for c in conditions):
            raise _bad("A filter holds Condition values.")
        if len(conditions) > MAX_CONDITIONS:
            raise _bad(f"A filter holds at most {MAX_CONDITIONS:,} conditions.", len(conditions))
        total = sum(len(str(c)) for c in conditions)
        if total > MAX_WHERE_LENGTH:
            raise _bad(f"The conditions of a filter are at most {MAX_WHERE_LENGTH:,} characters in all, written as text.", total)
        object.__setattr__(self, "conditions", tuple(conditions))
        object.__setattr__(self, "logic", _logic(self.logic))

    def __str__(self) -> str:
        return f" {'and' if self.logic == 'all' else 'or'} ".join(f"({c})" for c in self.conditions)

    def columns(self) -> tuple:
        """Every column named, in first-seen order."""
        return tuple(dict.fromkeys(name for c in self.conditions for name in c.columns()))

    def check_types(self, types: Mapping) -> None:
        for condition in self.conditions:
            condition.check_types(types)

    def evaluate(self, row: Mapping) -> bool:
        """Whether ``row`` passes. No conditions pass every row. Every
        column named is looked up first, so a missing one raises
        ``ConversionError`` even where another condition decides the row."""
        for c in self.conditions:
            for name in c.columns():
                _cell(row, name, c)
        if self.logic == "all":
            return all(c.evaluate(row) for c in self.conditions)
        return any(c.evaluate(row) for c in self.conditions) if self.conditions else True

    def bind(self, types: Mapping) -> "BoundFilter":
        """This filter checked against a table's columns before any row is
        read: ``types`` maps each column name to ``"int"``, ``"float"`` or
        ``"string"`` (its effective type). Raises ``ConversionError`` with
        every problem: a column the table lacks (``convert.failed``) and
        every comparison of text with a number (``convert.type_mismatch``)."""
        if not isinstance(types, Mapping) or not all(isinstance(k, str) and v in ("int", "float", "string") for k, v in types.items()):
            raise E.QueryError(
                E.Issue(
                    code=E.QUERY_BAD_VALUE,
                    field="where",
                    message="A filter is bound to a mapping of column name to 'int', 'float' or 'string'.",
                    value=E.describe_value(types),
                )
            )
        problems = E.Problems("where")
        for i, c in enumerate(self.conditions):
            missing = [n for n in c.columns() if n not in types]
            for name in missing:
                problems.add(E.CONVERT_FAILED, f"Cannot evaluate {_q(str(c))}: the table has no column {_q(name)}.", path=("where", i), value=name)
            if missing:
                continue
            try:
                c.check_types(types)
            except E.ConversionError as exc:
                problems.extend(exc.issues, prefix=("where", i))
        problems.raise_if_any(E.ConversionError)
        names = self.columns()
        return BoundFilter(filter=self, columns=names, types=tuple(types[n] for n in names))

    def to_json(self) -> dict:
        """The filter as plain JSON types; every node carries its ``kind``."""
        return {
            "schema": FILTER_SCHEMA,
            "kind": "filter",
            "logic": self.logic,
            "conditions": [c.to_json() for c in self.conditions],
        }

    @classmethod
    def from_json(cls, data: Any) -> "Filter":
        """Read an untrusted filter document: JSON text, bytes or a mapping."""
        document = load_document(data, limit_bytes=MAX_FILTER_JSON_BYTES, what="filter")
        document = check_schema(document, current=FILTER_SCHEMA, migrations=FILTER_MIGRATIONS, what="filter")
        r = Reader()
        o = r.obj(document, (), ("schema", "kind", "logic", "conditions"))
        if o is BAD:
            return r.finish(BAD)
        if o["kind"] != "filter":
            return r.finish(r.fail(("kind",), "A filter document has kind 'filter'.", value=o["kind"]))
        if o["schema"] != FILTER_SCHEMA:
            return r.finish(r.fail(("schema",), f"Expected filter schema {FILTER_SCHEMA}.", value=o["schema"]))
        value = r.build(
            (),
            cls,
            logic=r.text(o["logic"], ("logic",)),
            conditions=r.array(o["conditions"], ("conditions",), lambda v, p: _read_condition(r, v, p)),
        )
        return r.finish(value)


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundFilter:
    """A :class:`Filter` checked against a table's columns (see
    :meth:`Filter.bind`). :meth:`evaluate` takes a row's values in the order
    of :attr:`columns`; with values of the bound types, as a typed read
    gives them (``None``, or a number for ``int`` and ``float``, text for
    ``string``), evaluation never meets a missing column or a type
    mismatch."""

    filter: Filter
    columns: tuple
    types: tuple

    def evaluate(self, values: Sequence) -> bool:
        """Whether a row passes; ``values[k]`` is column ``columns[k]``. A
        value that does not have its bound type raises ``ConversionError``
        (``convert.type_mismatch``): the row is not one the binding was
        made for."""
        if len(values) != len(self.columns):
            raise ValueError(f"a bound filter reads {len(self.columns)} value(s) per row, not {len(values)}")
        row = {}
        for name, kind, value in zip(self.columns, self.types, values):
            if value is not None and (isinstance(value, str) != (kind == "string") or not (isinstance(value, str) or _is_number(value))):
                raise E.ConversionError(
                    E.Issue(
                        code=E.CONVERT_TYPE_MISMATCH,
                        field="where",
                        message=f"Column {_q(name)} was bound as {E.shown_text(kind)}, but a row holds {type(value).__name__}.",
                        value=E.describe_value(name),
                    )
                )
            row[name] = value
        return self.filter.evaluate(row)

    def select(self, rows: Sequence, positions: Sequence) -> list:
        """The rows of a batch that pass, in order: row ``r`` passes
        exactly when :meth:`evaluate` of ``[r[p] for p in positions]`` is
        true (``positions[k]`` is where column :attr:`columns` ``[k]`` is
        in a row). It means exactly what calling :meth:`evaluate` on each
        row in turn means, errors included; it is faster on a batch whose
        values all have their bound types (``None``, ``int`` or ``float``
        for ``int`` and ``float``, ``str`` for ``string``), which is what a
        typed read gives: there each condition is applied straight to the
        row. Any other batch is evaluated row by row."""
        positions = tuple(positions)
        if len(positions) != len(self.columns) or not all(isinstance(p, int) and not isinstance(p, bool) for p in positions):
            raise ValueError(f"a bound filter reads {len(self.columns)} position(s) per row")
        rows = rows if isinstance(rows, (list, tuple)) else list(rows)
        if not self._consistent() or not self._batch_has_bound_types(rows, positions):
            return [r for r in rows if self.evaluate([r[p] for p in positions])]
        if not self.filter.conditions:
            return list(rows)
        at = dict(zip(self.columns, positions))
        tests = [_row_test(c, at) for c in self.filter.conditions]
        if self.filter.logic == "all":
            for test in tests:
                rows = [r for r in rows if test(r)]
            return rows if isinstance(rows, list) else list(rows)
        if len(tests) == 1:
            return [r for r in rows if tests[0](r)]
        return [r for r in rows if any(test(r) for test in tests)]

    def _consistent(self) -> bool:
        """Whether the binding is one :meth:`Filter.bind` would make: every
        column the filter names is bound, every type is known, and no
        condition compares text with a number under those types. A binding
        made by hand that is not is always evaluated row by row."""
        if not all(kind in ("int", "float", "string") for kind in self.types) or len(self.types) != len(self.columns):
            return False
        types = dict(zip(self.columns, self.types))
        if any(name not in types for name in self.filter.columns()):
            return False
        try:
            self.filter.check_types(types)
        except E.ConversionError:
            return False
        return True

    def _batch_has_bound_types(self, rows: Sequence, positions: tuple) -> bool:
        """Whether every value the filter reads in ``rows`` has its bound
        type, by the exact class (so ``bool`` and subclasses are not)."""
        for p, kind in zip(positions, self.types):
            allowed = _TEXT_CLASSES if kind == "string" else _NUMBER_CLASSES
            try:
                found = set(map(type, map(operator.itemgetter(p), rows)))
            except (IndexError, KeyError, TypeError):
                return False
            if not found <= allowed:
                return False
        return True


_TEXT_CLASSES = frozenset({str, type(None)})
_NUMBER_CLASSES = frozenset({int, float, type(None)})


def _row_test(condition: Condition, at: Mapping) -> Any:
    """``condition`` as a function of a row whose values have their bound
    types: the same steps as :meth:`Condition.evaluate`, minus the checks
    that such values always pass."""
    op = condition.op
    left, right = condition.left, condition.right
    if isinstance(left, Ratio):
        pn, pd = at[left.numerator.name], at[left.denominator.name]
        literal = right.value
        whole_literal = not isinstance(literal, float)

        def ratio_test(row: Sequence) -> bool:
            n = row[pn]
            d = row[pd]
            if n is None or d is None or d == 0:
                return False
            if whole_literal and type(n) is int and type(d) is int:
                return _apply_whole_ratio(op, n, d, literal, condition)
            return _apply(op, _ratio(n, d), literal, condition)

        return ratio_test
    if isinstance(left, ColumnRef):
        p = at[left.name]
        if op in ("in", "not in"):
            members = right._members[0]
            if op == "in":
                return lambda row: (v := row[p]) is not None and v in members
            return lambda row: (v := row[p]) is not None and v not in members
        compare = _COMPARE[op]
        literal = right.value
        return lambda row: (v := row[p]) is not None and bool(compare(v, literal))
    p = at[right.name]
    literal = left.value
    if op == "in":
        return lambda row: (v := row[p]) is not None and literal in v
    if op == "not in":
        return lambda row: (v := row[p]) is not None and literal not in v
    compare = _COMPARE[op]
    return lambda row: (v := row[p]) is not None and bool(compare(literal, v))


def _read_scalar(r: Reader, value: Any, path: tuple) -> Any:
    if _is_scalar(value):
        return value
    return r.fail(path, f"A literal is a finite number (a whole number of at most {MAX_LITERAL_DIGITS} digits) or text.", value=value)


def _read_node(r: Reader, value: Any, path: tuple) -> Any:
    if not isinstance(value, dict):
        return r.fail(path, "A node is an object with a 'kind'.")
    if "kind" not in value:
        return r.fail(path + ("kind",), "Missing field 'kind'.", E.FILE_MISSING_FIELD, "kind")
    kind = value["kind"]
    if kind == "column":
        o = r.obj(value, path, ("kind", "name"))
        return BAD if o is BAD else r.build(path, ColumnRef, name=r.text(o["name"], path + ("name",)))
    if kind == "ratio":
        o = r.obj(value, path, ("kind", "numerator", "denominator"))
        if o is BAD:
            return BAD
        n = r.text(o["numerator"], path + ("numerator",))
        d = r.text(o["denominator"], path + ("denominator",))
        n = BAD if n is BAD else r.build(path + ("numerator",), ColumnRef, name=n)
        d = BAD if d is BAD else r.build(path + ("denominator",), ColumnRef, name=d)
        return r.build(path, Ratio, numerator=n, denominator=d)
    if kind == "constant":
        o = r.obj(value, path, ("kind", "value"))
        if o is BAD:
            return BAD
        raw = o["value"]
        decoded = r.array(raw, path + ("value",), lambda v, p: _read_scalar(r, v, p)) if isinstance(raw, list) else _read_scalar(r, raw, path + ("value",))
        return r.build(path, Constant, value=decoded)
    return r.fail(path + ("kind",), "A node's kind is 'column', 'ratio' or 'constant'.", value=kind)


def _read_condition(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("kind", "left", "op", "right"))
    if o is BAD:
        return BAD
    if o["kind"] != "condition":
        return r.fail(path + ("kind",), "A condition has kind 'condition'.", value=o["kind"])
    return r.build(
        path,
        Condition,
        left=_read_node(r, o["left"], path + ("left",)),
        op=r.text(o["op"], path + ("op",)),
        right=_read_node(r, o["right"], path + ("right",)),
    )


def _logic(value: Any) -> str:
    if value is all or value == "all":
        return "all"
    if value is any or value == "any":
        return "any"
    raise _bad("logic is 'all' or 'any'.", value)


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


class _Tokens:
    """Tokens: ('num', value) ('str', value) ('word', name) ('op', text)
    ('punct', char)."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.items = self._scan(text)
        self.i = 0

    def _scan(self, text: str) -> list:
        out = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch.isspace():
                i += 1
                continue
            if ch in "'\"":
                value, i = self._string(text, i)
                out.append(("str", value))
                continue
            if ch == "`":
                name, i = self._quoted_column(text, i)
                out.append(("word", name))
                continue
            m = _NUMBER_RE.match(text, i)
            if m and not (m.end() < n and _WORD_CHAR.match(text, m.end())):
                out.append(("num", _number(m.group())))
                i = m.end()
                continue
            m = _COLUMN_RE.match(text, i)
            if m:
                word = m.group()
                i = m.end()
                if word == "in":
                    out.append(("op", "in"))
                elif word == "not":
                    m2 = _NOT_IN.match(text, i)
                    if not m2:
                        raise _bad("'not' is only used as 'not in'.", text)
                    out.append(("op", "not in"))
                    i = m2.end()
                else:
                    out.append(("word", word))
                continue
            two = text[i : i + 2]
            if two in (">=", "<=", "==", "!="):
                out.append(("op", two))
                i += 2
                continue
            if ch in "<>":
                out.append(("op", ch))
                i += 1
                continue
            if ch in "/[](),+-":
                out.append(("punct", ch))
                i += 1
                continue
            raise _bad(f"Unexpected character {_q(ch)} in a condition.", text)
        return out

    @staticmethod
    def _string(text: str, i: int) -> tuple:
        quote = text[i]
        i += 1
        parts = []
        while i < len(text):
            ch = text[i]
            if ch == quote:
                return "".join(parts), i + 1
            if ch == "\\":
                if i + 1 >= len(text) or text[i + 1] not in _ESCAPES:
                    raise _bad("Text in a condition may use the escapes \\\\, \\', \\\", \\n, \\t and \\r only.", text)
                parts.append(_ESCAPES[text[i + 1]])
                i += 2
                continue
            if ch in "\n\r":
                raise _bad("Quoted text in a condition ends on the line it starts.", text)
            parts.append(ch)
            i += 1
        raise _bad("Quoted text in a condition is not closed.", text)

    @staticmethod
    def _quoted_column(text: str, i: int) -> tuple:
        i += 1
        parts = []
        while i < len(text):
            ch = text[i]
            if ch == "`":
                return "".join(parts), i + 1
            if ch == "\\":
                if i + 1 >= len(text) or text[i + 1] not in "`\\":
                    raise _bad("A column name in backticks may escape only a backtick and a backslash.", text)
                parts.append(text[i + 1])
                i += 2
                continue
            parts.append(ch)
            i += 1
        raise _bad("A column name in backticks is not closed.", text)

    def peek(self) -> Optional[tuple]:
        return self.items[self.i] if self.i < len(self.items) else None

    def take(self) -> Optional[tuple]:
        token = self.peek()
        if token is not None:
            self.i += 1
        return token

    def done(self) -> bool:
        return self.i >= len(self.items)


def _number(text: str) -> Union[int, float]:
    plain = text.replace("_", "")
    whole = re.match(r"[0-9]*", plain).group()
    if len(whole) > 1 and whole[0] == "0":
        raise _bad("A number cannot start with 0 unless it is 0; to compare codes, quote them, such as '001'.", text)
    if len(whole) == len(plain):
        if len(plain) > MAX_LITERAL_DIGITS:
            raise _bad(f"A whole number in a condition has at most {MAX_LITERAL_DIGITS} digits.", text)
        return int(plain)
    value = float(plain)
    if not math.isfinite(value):
        raise _bad("Numbers in a condition must be finite.", text)
    return value


def _scalar(tokens: _Tokens, source: str) -> Any:
    token = tokens.take()
    if token is None:
        raise _bad("A condition ends where a value was expected.", source)
    kind, value = token
    if kind == "punct" and value in "+-":
        nxt = tokens.take()
        if nxt is None or nxt[0] != "num":
            raise _bad("A sign must be followed by a number.", source)
        return -nxt[1] if value == "-" else nxt[1]
    if kind in ("num", "str"):
        return value
    raise _bad("Expected a number or quoted text.", source)


def _literal(tokens: _Tokens, source: str) -> Constant:
    token = tokens.peek()
    if token in (("punct", "["), ("punct", "(")):
        closing = "]" if token[1] == "[" else ")"
        tokens.take()
        items = []
        trailing_comma = False
        while True:
            if tokens.peek() == ("punct", closing):
                tokens.take()
                break
            items.append(_scalar(tokens, source))
            trailing_comma = False
            nxt = tokens.take()
            if nxt == ("punct", ","):
                trailing_comma = True
                continue
            if nxt == ("punct", closing):
                break
            raise _bad(f"Expected ',' or '{closing}' in a list.", source)
        if closing == ")" and len(items) == 1 and not trailing_comma:
            return Constant(value=items[0])  # (x) is x, as in Python
        return Constant(value=tuple(items))
    return Constant(value=_scalar(tokens, source))


def _operand(tokens: _Tokens, source: str) -> Any:
    token = tokens.peek()
    if token is not None and token[0] == "word":
        tokens.take()
        column = ColumnRef(name=token[1])
        if tokens.peek() == ("punct", "/"):
            tokens.take()
            denominator = tokens.take()
            if denominator is None or denominator[0] != "word":
                raise _bad("A ratio divides one column by another column.", source)
            return Ratio(numerator=column, denominator=ColumnRef(name=denominator[1]))
        return column
    return _literal(tokens, source)


def parse_condition(text: str) -> Condition:
    """Parse one condition. Raises :class:`~.errors.QueryError`
    (``query.bad_filter``)."""
    if not isinstance(text, str):
        raise _bad("A condition is text.", text)
    if len(text) > MAX_CONDITION_LENGTH:
        raise _bad(f"A condition is at most {MAX_CONDITION_LENGTH:,} characters.", len(text))
    tokens = _Tokens(text)
    left = _operand(tokens, text)
    op = tokens.take()
    if op is None or op[0] != "op":
        raise _bad(f"Expected one of {', '.join(OPERATORS)} after {_q(str(left))}.", text)
    right = _operand(tokens, text)
    if not tokens.done():
        raise _bad("Unexpected text after the end of a condition.", text)
    return Condition(left=left, op=op[1], right=right)


def parse_where(where: Union[str, Sequence], logic: Any = "all") -> Filter:
    """Parse a ``where`` argument (one condition, or a list of them) joined by
    ``logic`` (``"all"`` or ``"any"``; the built-ins ``all`` and ``any`` are
    accepted too). Every condition is parsed, and all problems are raised
    together, each with its position in ``path``."""
    if isinstance(where, str):
        where = (where,)
    if not isinstance(where, Sequence):
        raise _bad("where is a condition or a list of conditions.", where)
    if len(where) > MAX_CONDITIONS:
        raise _bad(f"A filter holds at most {MAX_CONDITIONS:,} conditions.", len(where))
    total = sum(len(t) for t in where if isinstance(t, str))
    if total > MAX_WHERE_LENGTH:
        raise _bad(f"The conditions of a filter are at most {MAX_WHERE_LENGTH:,} characters in all.", total)
    problems = E.Problems()
    conditions = []
    for i, text in enumerate(where):
        try:
            conditions.append(parse_condition(text))
        except E.QueryError as exc:
            problems.extend(exc.issues, prefix=("where", i))
    try:
        logic = _logic(logic)
    except E.QueryError as exc:
        problems.extend(exc.issues, prefix=("logic",))
    problems.raise_if_any()
    return Filter(conditions=tuple(conditions), logic=logic)

