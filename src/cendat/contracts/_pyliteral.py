"""Python literals of plain JSON values, laid out for reading: the query in
the script :func:`~.queryfile.query_to_python` writes.

A value is written by walking it, never by formatting text into code:

* text as a double-quoted literal: a quote and a backslash escaped, every
  character Python counts as printable (``str.isprintable``) written as
  itself, and every other one (control characters, line and paragraph
  separators, format characters, lone surrogates, unassigned code points)
  as the escape ``repr`` gives it, so the literal is one line, valid Python
  and UTF-8 for every string;
* ``True``, ``False``, ``None`` and whole numbers as Python writes them;
* a mapping with text keys one key a line, a list of plain values on one
  line when it fits and wrapped, as many to a line as fit, when it does
  not, a list holding lists or mappings one item a line; nested by four
  spaces, trailing commas inside a broken container.

Anything else (a number with a fraction, a tuple, bytes, a key that is not
text) is ``TypeError``: a JSON value never holds one, so it is a defect to
report, never a value to write as text. A subclass of ``str`` or ``int`` is
written as its plain value; its own ``repr`` and ``str`` are never called.
Lines stay within :data:`WIDTH` characters but for a line holding one
value that is longer by itself.
"""

from __future__ import annotations

from typing import Any

#: The most characters a line takes, but for a line holding one long value.
WIDTH = 100
INDENT = "    "


def python_string(text: str) -> str:
    """``text`` as a double-quoted Python literal on one line."""
    text = str.__str__(text)
    if text.isprintable() and '"' not in text and "\\" not in text:
        return '"' + text + '"'
    out = ['"']
    for ch in text:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch.isprintable():
            out.append(ch)
        else:
            out.append(repr(ch)[1:-1])
    out.append('"')
    return "".join(out)


def _scalar(value: Any) -> Any:
    """A plain value written, or None when ``value`` is a container."""
    if value is None or value is True or value is False:
        return repr(value)
    if isinstance(value, str):
        return python_string(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return int.__repr__(value)
    if isinstance(value, (dict, list)):
        return None
    raise TypeError(f"A JSON value holds no {type(value).__name__}; this one cannot be written as a literal.")


def python_literal(value: Any, *, indent: int = 0) -> list:
    """The lines of ``value`` written as a Python literal, its first line
    and its last at ``indent`` levels of four spaces (none of the lines
    ends with a newline)."""
    out: list = []
    _write(value, indent, "", "", out)
    return out


def _write(value: Any, depth: int, head: str, tail: str, out: list) -> None:
    """Append the lines of ``value``, the first starting with ``head`` (a
    key and its colon) and the last ending with ``tail`` (a comma)."""
    pad = INDENT * depth
    scalar = _scalar(value)
    if scalar is not None:
        out.append(pad + head + scalar + tail)
        return
    if isinstance(value, dict):
        if not value:
            out.append(pad + head + "{}" + tail)
            return
        out.append(pad + head + "{")
        for key, item in dict.items(value):
            if not isinstance(key, str):
                raise TypeError(f"A JSON object's keys are text, not {type(key).__name__}; this one cannot be written as a literal.")
            _write(item, depth + 1, python_string(key) + ": ", ",", out)
        out.append(pad + "}" + tail)
        return
    items = list.__iter__(value)
    written = []
    nested = []
    for item in items:
        scalar = _scalar(item)
        if scalar is None:
            nested.append(item)
        written.append(scalar)
    if not written:
        out.append(pad + head + "[]" + tail)
        return
    if not nested:
        line = pad + head + "[" + ", ".join(written) + "]" + tail
        if len(line) <= WIDTH:
            out.append(line)
            return
    out.append(pad + head + "[")
    inner = pad + INDENT
    if nested:
        for item in list.__iter__(value):
            _write(item, depth + 1, "", ",", out)
    else:
        line = ""
        for text in written:
            if line and len(inner) + len(line) + 1 + len(text) + 1 > WIDTH:
                out.append(inner + line)
                line = ""
            line = line + " " + text + "," if line else text + ","
        out.append(inner + line)
    out.append(pad + "]" + tail)
