"""Filter expressions for ``where``: a small tree, a parser and an evaluator.

Three condition forms are accepted, as in 0.9.0::

    column op literal          AGEP > 17
    literal op column          'CDP' not in NAME
    column / column op literal B01001_002E / B01001_001E >= 0.5

Operators: ``>``, ``<``, ``>=``, ``<=``, ``==``, ``!=``, ``in``, ``not in``. A
literal is a number (underscores allowed between digits), a quoted string, or
a list or tuple of those. Text is parsed by hand; nothing is evaluated as
code.

Evaluation rules: a null never satisfies a condition (``!=`` and ``not in``
included); a ratio whose denominator is zero or null is false; comparing text
with a number raises :class:`~.errors.ConversionError`. ``in`` is membership
when its right side is a list, and "is contained in the text" when its right
side is a text column.
"""

from __future__ import annotations

import math
import operator
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
MAX_CONDITION_LENGTH = 10_000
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


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_scalar(value: Any) -> bool:
    return isinstance(value, str) or (_is_number(value) and math.isfinite(value))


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
    """A column, by name."""

    name: str

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _COLUMN_RE.fullmatch(self.name):
            raise _bad("A column in a condition is named by letters, digits and underscores.", self.name)

    def __str__(self) -> str:
        return self.name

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
    """A literal: a finite number, text, or a tuple of those."""

    value: Any

    def __post_init__(self) -> None:
        value = self.value
        if isinstance(value, list):
            value = tuple(value)
        if isinstance(value, tuple):
            if not all(_is_scalar(v) for v in value):
                raise _bad("A list in a condition holds numbers and quoted text only.", value)
        elif not _is_scalar(value):
            raise _bad("A literal is a finite number, quoted text, or a list of those.", value)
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
                    raise _bad(f"'{op}' after a column needs a list, such as [1, 2]; to test text, write 'CDP' in NAME.", str(self))
            elif right.is_list:
                raise _bad(f"'{op}' compares with one value, not a list.", str(self))
            if isinstance(left, Ratio):
                values = right.value if right.is_list else (right.value,)
                if any(isinstance(v, str) for v in values):
                    raise _bad("A ratio is compared with numbers.", str(self))
        elif isinstance(left, Constant) and isinstance(right, ColumnRef):
            if left.is_list:
                raise _bad("A list can only follow 'in' or 'not in'.", str(self))
            if op in ("in", "not in") and not isinstance(left.value, str):
                raise _bad(f"'{op}' with a column on the right tests for text inside it, so the left side is quoted text.", str(self))
        else:
            raise _bad(
                "A condition is 'column op literal', 'literal op column' or 'column / column op literal'.",
                str(self),
            )

    def __str__(self) -> str:
        """The condition as text that :func:`parse_condition` reads back to an
        equal condition."""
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
                    raise _mismatch(f"column {name!r} is text and cannot be divided", self)
                continue
            constant = self.right if isinstance(self.right, Constant) else self.left
            if isinstance(self.right, ColumnRef) and self.op in ("in", "not in"):
                if not text_column:
                    raise _mismatch(f"column {name!r} is a number, not text to search in", self)
                continue
            values = constant.value if constant.is_list else (constant.value,)
            if any(isinstance(v, str) != text_column for v in values):
                raise _mismatch(
                    f"column {name!r} is {'text' if text_column else 'a number'} and is compared with "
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
            return _apply(self.op, n / d, self.right.value, self)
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
                raise _mismatch(f"column {self.right.name!r} is a number, not text to search in", self)
            found = literal in value
            return found if self.op == "in" else not found
        return _apply(self.op, literal, value, self, literal_left=True)


def _mismatch(reason: str, condition: Condition) -> E.ConversionError:
    return E.ConversionError(
        E.Issue(
            code=E.CONVERT_TYPE_MISMATCH,
            field="where",
            message=f"Cannot evaluate {condition}: {reason}.",
            value=E.describe_value(str(condition)),
        )
    )


def _cell(row: Mapping, name: str, condition: Condition) -> Any:
    try:
        value = row[name]
    except KeyError:
        raise E.ConversionError(
            E.Issue(code=E.CONVERT_FAILED, field="where", message=f"Cannot evaluate {condition}: the row has no column {name!r}.", value=name)
        ) from None
    if not (value is None or isinstance(value, str) or _is_number(value)):
        raise E.ConversionError(
            E.Issue(code=E.CONVERT_FAILED, field="where", message=f"Cannot evaluate {condition}: column {name!r} holds a {type(value).__name__}.", value=name)
        )
    return value


def _same_kind(a: Any, b: Any) -> bool:
    return isinstance(a, str) == isinstance(b, str)


def _apply(op: str, left: Any, right: Any, condition: Condition, literal_left: bool = False) -> bool:
    if op in ("in", "not in"):
        if not all(_same_kind(left, v) for v in right):
            raise _mismatch("a value is compared with a list holding the other kind (text or number)", condition)
        found = left in right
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
        """Whether ``row`` passes. No conditions pass every row."""
        if self.logic == "all":
            return all(c.evaluate(row) for c in self.conditions)
        return any(c.evaluate(row) for c in self.conditions) if self.conditions else True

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


def _read_scalar(r: Reader, value: Any, path: tuple) -> Any:
    if isinstance(value, str) or (_is_number(value) and math.isfinite(value)):
        return value
    return r.fail(path, "A literal is a finite number or text.", value=value)


def _read_node(r: Reader, value: Any, path: tuple) -> Any:
    if not isinstance(value, dict) or "kind" not in value:
        return r.fail(path, "A node is an object with a 'kind'.")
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
                    m2 = re.compile(r"\s+in(?![A-Za-z0-9_])").match(text, i)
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
            raise _bad(f"Unexpected character {ch!r} in a condition.", text)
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
    if re.fullmatch(r"[0-9]+", plain):
        if len(plain) > 1 and plain[0] == "0" and plain.strip("0"):
            raise _bad("A whole number cannot start with 0; to compare codes, quote them, such as '001'.", text)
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
        raise _bad(f"A condition is at most {MAX_CONDITION_LENGTH:,} characters.", text)
    tokens = _Tokens(text)
    left = _operand(tokens, text)
    op = tokens.take()
    if op is None or op[0] != "op":
        raise _bad(f"Expected one of {', '.join(OPERATORS)} after {left}.", text)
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

