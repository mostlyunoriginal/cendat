"""The catalog: the metadata an engine reads, and how it is listed and
searched.

:class:`Catalog` is the interface every catalog an engine is given
implements (the catalog that reads the Census metadata, and the test kit's
catalog over a scripted scenario).
The pure functions below are the parts of its behavior that must not differ
between implementations: how patterns are bounded, compiled and matched,
how a listing records its filters, how a ``within`` constraint on codes is
read, how a code is identified and ordered, and how a long search observes
cancellation.

**Identity of a code.** A code is identified by its product, its level (a
full :class:`~.ids.LevelRef`), its full parent path and its own text
(:func:`code_identity`): ``county 001`` of state ``10`` and ``county 001``
of state ``44`` are two records. Codes are listed in the order of their
parent path, then their own text (:func:`code_order`).

**Errors**, the same in every implementation:

=====================================================  ==================================================
A product the catalog does not list                    ``SelectionError`` ``selection.unknown_product``
A level the product does not have (``codes``)          ``SelectionError`` ``selection.unknown_level``
A group the product does not have (``group_schema``)   ``SelectionError`` ``selection.unknown_group``
``within`` names a level that is not a parent          ``ScopeError`` ``scope.key_not_in_hierarchy``
``within`` holds a value that is not a code, a list    ``QueryError`` ``query.bad_code`` or
of codes or ``"*"``                                    ``query.bad_scope``
A pattern that is not a valid regular expression, is   ``QueryError`` ``query.bad_pattern``
longer than :data:`MAX_PATTERN_LENGTH`, uses a
construct :func:`compile_patterns` refuses, or more
patterns than :data:`MAX_PATTERNS`
A search that used up its time budget                  ``QueryError`` ``query.pattern_too_slow``
(:data:`SEARCH_TIME_BUDGET`)
An unknown ``kind``, ``logic`` or ``match_in``; a      ``QueryError`` ``query.bad_value``
filter given for a kind it does not apply to
(``products`` on a search of products included:
never silently ignored), or a filter value of the
wrong type
A text given to the catalog (a product, level, group,  ``QueryError`` ``query.contains_key``
code or pattern) that holds an API key the catalog
holds; nothing is sent
Metadata that cannot be read                           ``MetadataUnavailableError``
                                                       ``metadata.unavailable``; ``retryable`` says
                                                       whether trying again can help; ``partial``
                                                       holds a :class:`~.records.Listing` of what
                                                       was read (``search`` over several products),
                                                       else ``None``
The call's ``cancel`` token was cancelled              ``OperationCancelled`` ``operation.cancelled``
=====================================================  ==================================================

No match is an empty listing, never an error; a listing is never silently
short. An error never repeats a rejected text in full (see
:func:`~.errors.describe_value`): its message names the problem and its
issue's ``value`` shows the start of the text and its length.

**Generation.** A catalog has a generation number, at least 1. Each
endpoint is read at most once per generation; :meth:`Catalog.refresh`
starts a new generation and returns its number. Values already handed out
stay valid; every :class:`~.records.Listing` carries the generation it was
read from; a run keeps the generation it started with.

**Cancellation.** Every call takes ``cancel``, a token with a ``cancelled``
flag. It is checked before each metadata fetch and, in a search, every
:data:`CANCEL_EVERY` records, so a long search over a large variable list
stops promptly. A caller that cancels stops waiting; a fetch shared with
other callers goes on for them. One match cannot be interrupted (Python's
regular-expression engine holds the interpreter while it runs), which is
why :func:`compile_patterns` refuses, before anything is matched, every
pattern whose matching could take long.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Iterable, Optional, Protocol, Sequence

from . import errors as E
from .ids import ALL, LevelRef, ProductRef, code_sort_key
from .records import CodeRecord, GroupSchema, Listing

#: The kinds :meth:`Catalog.search` lists.
SEARCH_KINDS = ("products", "levels", "groups", "variables")
#: The fields a pattern may be matched against, per kind; the first is the
#: default. A product's ``title`` is matched as its display title
#: (``"title (vintage/dataset)"``).
MATCH_FIELDS = {
    "products": ("title", "desc"),
    "levels": ("name",),
    "groups": ("description", "name"),
    "variables": ("label", "name", "concept"),
}
#: The longest pattern, in characters.
MAX_PATTERN_LENGTH = 1000
#: The most patterns one search takes.
MAX_PATTERNS = 100
#: The most values ``years``, ``groups`` or ``products`` holds in one call.
MAX_FILTER_VALUES = 10_000
#: The years a vintage given to a search may be.
MIN_YEAR = 1
MAX_YEAR = 9999
#: A search checks its cancel token at least this often, in records.
CANCEL_EVERY = 256
#: The characters of a field a pattern is matched against: its first 512.
MATCH_LENGTH = 512
#: The most unbounded repetitions (``*``, ``+``, ``{m,}``) one way through
#: a pattern can pass (alternatives each count on their own; a repetition
#: at the very end does not count); a pattern with more is refused with a
#: message that says so.
MAX_UNBOUNDED_REPEATS = 2
#: The largest count a bounded repetition (``{m,n}``, ``{n}``) may name.
MAX_REPEAT_COUNT = 64
#: The most matching work one pattern may imply (see
#: :func:`compile_patterns`), set by measurement so that no accepted
#: pattern takes more than about 200 ms on one field.
MAX_PATTERN_WORK = 3 * 2**16
#: Seconds one :func:`search_records` call may spend matching before it
#: stops with ``query.pattern_too_slow``.
SEARCH_TIME_BUDGET = 2.0

#: The control a pattern belongs to, per kind (codes are found by level).
_FIELD_OF_KIND = {"products": "products", "levels": "levels", "groups": "groups", "variables": "variables", "codes": "levels"}


class Cancellable(Protocol):
    """A cancel token: anything with a ``cancelled`` flag (the engine's
    ``CancelToken``)."""

    @property
    def cancelled(self) -> bool: ...


def cancelled_error(message: str = "The catalog call was cancelled.") -> E.OperationCancelled:
    return E.OperationCancelled(E.Issue(code=E.OPERATION_CANCELLED, message=message))


def check_cancel(cancel: Optional[Cancellable]) -> None:
    """Raise ``OperationCancelled`` when ``cancel`` is cancelled."""
    if cancel is not None and cancel.cancelled:
        raise cancelled_error()


def _bad(code: str, message: str, *, field: Optional[str] = None, path: tuple = (), value: Any = None) -> E.QueryError:
    return E.QueryError(
        E.Issue(code=code, message=message, field=field, path=path, value=None if value is None else E.describe_value(value))
    )


def check_kind(kind: Any) -> str:
    if kind not in SEARCH_KINDS:
        raise _bad(E.QUERY_BAD_VALUE, f"kind is one of {', '.join(SEARCH_KINDS)}.", path=("kind",), value=kind)
    return kind


def check_logic(logic: Any) -> str:
    """``"all"`` or ``"any"``; the built-in functions ``all`` and ``any`` are
    accepted too."""
    if logic is all or logic is any:
        return logic.__name__
    if logic not in ("all", "any"):
        raise _bad(E.QUERY_BAD_VALUE, "logic is 'all' or 'any'.", path=("logic",), value=logic)
    return logic


def check_match_in(kind: str, match_in: Any) -> str:
    """The field a pattern is matched against: ``match_in``, or the kind's
    default when None."""
    fields = MATCH_FIELDS[check_kind(kind)]
    if match_in is None:
        return fields[0]
    if match_in not in fields:
        raise _bad(E.QUERY_BAD_VALUE, f"match_in for {E.shown_text(kind)} is one of {', '.join(fields)}.", path=("match_in",),
                   value=match_in)
    return match_in


class CompiledPatterns(tuple):
    """What :func:`compile_patterns` returns: a tuple of compiled patterns
    that also keeps the texts they were compiled from (:attr:`texts`), so
    an iterable of patterns is read once and what a listing records is what
    was matched. Given back to :func:`compile_patterns` or
    :func:`search_records`, it is used as it is."""

    texts: tuple

    def __new__(cls, compiled: Iterable = (), texts: Iterable = ()) -> "CompiledPatterns":
        out = super().__new__(cls, compiled)
        out.texts = tuple(texts)
        return out


# The one place that reads Python's own parse of a regular expression. Its
# nodes are turned into plain tuples here, so a change in a future Python
# shows up in this function's tests, not as a pattern silently accepted.
def _regex_nodes(pattern: str, flags: int = re.IGNORECASE) -> list:
    """``pattern`` as Python's regular-expression parser reads it, as plain
    nodes: ``("REPEAT", min, max or None, kind, nodes)`` for every
    repetition (``kind`` is ``"greedy"``, ``"lazy"`` or ``"possessive"``),
    ``("GROUP", nodes)``, ``("ATOMIC", nodes)``, ``("BRANCH", [nodes,
    ...])``, ``("LOOK", nodes)``, ``("BACKREF",)``, ``("CONDITIONAL",)``,
    ``("LIT", code)`` for a literal character, ``("CHAR",)`` for any
    other one character (``.``, a class, a class escape), ``("AT",)`` for
    an anchor, and ``("OTHER", name)`` for anything else. Raises ``re.error`` for an invalid pattern."""
    from re import _constants, _parser  # noqa: PLC0415 - kept in this one function

    unbounded = _constants.MAXREPEAT
    repeats = {"MAX_REPEAT": "greedy", "MIN_REPEAT": "lazy", "POSSESSIVE_REPEAT": "possessive"}

    def nodes(sub: Any) -> list:
        return [node(op, av) for op, av in sub]

    def node(op: Any, av: Any) -> tuple:
        name = str(op)
        if name in repeats:
            low, high, sub = av
            return ("REPEAT", int(low), None if high == unbounded else int(high), repeats[name], nodes(sub))
        if name == "LITERAL":
            return ("LIT", int(av))
        if name in ("NOT_LITERAL", "ANY", "IN"):
            return ("CHAR",)
        if name == "AT":
            return ("AT",)
        if name == "SUBPATTERN":
            return ("GROUP", nodes(av[-1]))
        if name == "ATOMIC_GROUP":
            return ("ATOMIC", nodes(av))
        if name == "BRANCH":
            return ("BRANCH", [nodes(b) for b in av[1]])
        if name in ("ASSERT", "ASSERT_NOT"):
            return ("LOOK", nodes(av[1]))
        if name in ("GROUPREF", "GROUPREF_IGNORE", "GROUPREF_LOC_IGNORE", "GROUPREF_UNI_IGNORE"):
            return ("BACKREF",)
        if name == "GROUPREF_EXISTS":
            return ("CONDITIONAL",)
        return ("OTHER", name)

    return nodes(_parser.parse(pattern, flags))


class _Invalid(Exception):
    """A pattern Python cannot read or compile, with why in plain words."""


def _regex_compiled(pattern: str) -> tuple:
    """``(nodes, compiled)`` for ``pattern``: its parse (:func:`_regex_nodes`)
    and its compiled, case-insensitive form. Anything Python's parser or
    compiler raises is caught here and raised as :class:`_Invalid`, whose
    text holds no more of the pattern than a position."""
    try:
        return _regex_nodes(pattern), re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        # The parser's own short message, with any quoted part of the
        # pattern (a group name, an extension) left out.
        reason = re.sub(r"'[^']*'|\\\S+", "", str(getattr(exc, "msg", "") or "")).strip(" :") or "it cannot be read"
        where = getattr(exc, "pos", None)
        if isinstance(where, int):
            reason += f" at position {where}"
        raise _Invalid(f"the pattern is not a valid regular expression: {reason[:120]}") from None
    except RecursionError:
        raise _Invalid("the pattern is nested too deeply") from None
    except Exception:  # noqa: BLE001 - anything else from a private module
        raise _Invalid("the pattern is not a valid regular expression") from None


def pattern_problem(pattern: Any) -> Optional[str]:
    """Why :func:`compile_patterns` refuses ``pattern``, in plain words;
    None when it is accepted. Never raises, whatever it is given (a
    half-typed pattern included), so it can be called as a user types:
    it is the only judge :func:`compile_patterns` uses."""
    return _judge(pattern)[0]


def _judge(pattern: Any) -> tuple:
    """``(problem, compiled)``: why ``pattern`` is refused (None when it
    is accepted), and its compiled form when it is."""
    if not isinstance(pattern, str):
        return "a pattern is text", None
    if len(pattern) > MAX_PATTERN_LENGTH:
        return f"a pattern is at most {MAX_PATTERN_LENGTH} characters", None
    try:
        nodes, compiled = _regex_compiled(pattern)
        analysed, matched = _habitual_wildcards(pattern, nodes)
        if matched != pattern:
            compiled = _regex_compiled(matched)[1]
    except _Invalid as exc:
        return str(exc), None
    problem = _structure_problem(analysed)
    return problem, (compiled if problem is None else None)


#: A wildcard written at the start, after any inline flags and an optional
#: ``^``: ``.*`` or ``.*?``, not followed by another quantifier.
_LEADING_WILDCARD = re.compile(r"((?:\(\?[aiLmsux]+\))*)(\^?)\.\*\??(?![*+?{])")
#: A wildcard written at the end, before ``$``: ``.*$`` or ``.*?$``.
_TRAILING_WILDCARD = re.compile(r"\.\*\??\$\Z")


def _habitual_wildcards(pattern: str, nodes: list) -> tuple:
    """``(nodes to analyse, text to compile)`` for a pattern written with a
    wildcard at its start or end out of habit, which costs nothing:

    * ``.*X`` (``.*?X``) finds a match exactly when ``X`` does (the
      wildcard may match nothing), so it is analysed and **matched as**
      ``X``: matched as written, the wildcard would multiply the work of
      ``X`` by the length of the field (``.*income.*poverty`` took 22 ms
      against 0.1 ms for ``income.*poverty`` on one field);
    * ``^.*X`` is analysed and matched as ``X`` too: a field is matched as
      one line (:func:`pattern_search`), so the wildcard can reach every
      place ``X`` could begin;
    * ``X.*$`` is analysed and **matched as** ``X``: a field is matched as
      one line (:func:`pattern_search`), so the rest of the line always
      reaches its end. Matched as written, a field with a line break
      would make the wildcard scan the rest of the line once for every way
      ``X`` can match;
    * ``X.*`` with nothing after needs nothing: a repetition at the very
      end is tried once.

    A wildcard followed by another repetition (``.*.*x``) is not removed.
    Every rewrite is checked against the parse of the pattern; when the
    parse does not agree, the pattern is analysed and matched as written."""
    try:
        return _without_habitual_wildcards(pattern, nodes)
    except Exception:  # noqa: BLE001 - a rewrite that cannot be read is not made
        return list(nodes), pattern


def _without_habitual_wildcards(pattern: str, nodes: list) -> tuple:
    matched = pattern
    analysed = list(nodes)
    lead = _LEADING_WILDCARD.match(pattern)
    if lead:
        reduced = lead.group(1) + pattern[lead.end():]  # the inline flags kept, the ``^`` and the wildcard not
        at = 1 if lead.group(2) else 0
        rest = _regex_nodes(reduced) if reduced else []
        if (len(analysed) > at and analysed[at] == ("REPEAT", 0, None, analysed[at][3], [("CHAR",)])
                and (at == 0 or analysed[0] == ("AT",)) and rest == analysed[at + 1:]
                and not (rest and rest[0][0] == "REPEAT")):
            analysed = rest
            matched = reduced
    tail = _TRAILING_WILDCARD.search(matched)
    if tail and not _escaped(matched, tail.start()):
        reduced = matched[: tail.start()]
        if (len(analysed) >= 2 and analysed[-1] == ("AT",) and analysed[-2][:3] == ("REPEAT", 0, None)
                and analysed[-2][4] == [("CHAR",)] and _regex_nodes(reduced) == _regex_nodes(matched)[:-2]):
            analysed = analysed[:-2]
            matched = reduced
    return analysed, matched


def _escaped(text: str, index: int) -> bool:
    """Whether the character at ``index`` is escaped by backslashes."""
    count = 0
    while index - count - 1 >= 0 and text[index - count - 1] == "\\":
        count += 1
    return count % 2 == 1


def _has_repeat(nodes: list) -> bool:
    for item in nodes:
        tag = item[0]
        if tag == "REPEAT":
            return True
        if tag in ("GROUP", "ATOMIC", "LOOK") and _has_repeat(item[1]):
            return True
        if tag == "BRANCH" and any(_has_repeat(b) for b in item[1]):
            return True
    return False


# How the matching work of a pattern is counted (see compile_patterns).
#
# A part of a pattern is described by the ways the matcher can match it,
# kept apart by how many unbounded repetitions a way passes through:
# ``{unbounded: (ways, choices, checks)}``. ``ways`` counts each unbounded
# repetition as MATCH_LENGTH; ``choices`` is the most places along one way
# where the matcher chose; ``checks`` the most characters one way must
# check that no choice accounts for (literal text, a class, the fixed part
# of a repetition), each a step the matcher repeats for every way.
_ONE = {0: (1, 0, 0)}


def _then(a: dict, b: dict) -> dict:
    """``a`` followed by ``b``: the ways multiply, choices and checks add."""
    out: dict = {}
    for ua, (wa, ca, ka) in a.items():
        for ub, (wb, cb, kb) in b.items():
            u = min(ua + ub, MAX_UNBOUNDED_REPEATS + 1)
            w, c, k = out.get(u, (0, 0, 0))
            out[u] = (w + wa * wb, max(c, ca + cb), max(k, ka + kb))
    return out


def _either(parts: list, choice: int) -> dict:
    """One of ``parts``, tried in turn: the ways add. ``choice`` is 1 when
    something follows, so a way that fails later comes back to choose
    again, and 0 at the end of the pattern, where the parts are simply
    tried one after another."""
    out: dict = {}
    for part in parts:
        for u, (w, c, k) in part.items():
            w0, c0, k0 = out.get(u, (0, 0, 0))
            out[u] = (w0 + w, max(c0, c + choice), max(k0, k))
    return out


def _period(codes: list) -> int:
    """The smallest period of a run of literal characters, read without
    case (ASCII only; 1, the smallest, for any other run). Two places where
    the run is found in a field are at least this far apart, so it is found
    at most MATCH_LENGTH / period times."""
    if not codes or not all(c < 128 for c in codes):
        return 1
    text = bytes(codes).decode("ascii").lower()
    border = [0] * len(text)  # the prefix function: the longest border of each prefix
    for i in range(1, len(text)):
        k = border[i - 1]
        while k and text[i] != text[k]:
            k = border[k - 1]
        border[i] = k + (text[i] == text[k])
    return len(text) - border[-1]


def _run_checks(run: list) -> int:
    """The checks a run of single-character items costs each way: its
    length; for a run of literal text, its length over its period (a run
    such as ``household`` is checked deep only where it is found)."""
    if run and all(code is not None for code in run):
        return -(-len(run) // _period(run))
    return len(run)


def _ways(items: list, at_end: bool, in_look: bool, alternatives: bool, refused: list) -> dict:
    """The ways of the sequence ``items`` (see above); a reason it is
    refused goes to ``refused``. ``at_end``: nothing follows it, so its
    last item, once matched, is never matched again: a repetition there is
    tried once. ``alternatives`` False reads an alternation as its
    costliest branch alone (to tell which part makes a pattern slow)."""
    out = _ONE
    run: list = []  # the literal codes (None for a class) of the current run
    last = len(items) - 1
    for k, item in enumerate(items):
        if refused:
            return out
        end = at_end and k == last
        tag = item[0]
        if tag == "AT":
            continue
        if tag in ("CHAR", "LIT"):
            run.append(item[1] if tag == "LIT" else None)
            continue
        if run:
            out = _then(out, {0: (1, 0, _run_checks(run))})
            run = []
        if tag == "REPEAT":
            _, low, high, _, sub = item
            if len(sub) == 1 and sub[0][0] in ("CHAR", "LIT"):
                if low > MAX_REPEAT_COUNT or (high is not None and high > MAX_REPEAT_COUNT):
                    refused.append(f"a repetition count is larger than {MAX_REPEAT_COUNT}")
                    return out
                if end and low == 0:
                    part = _ONE  # nothing follows, and it can match nothing: it never fails
                elif end or high == low:
                    # tried once, but a repetition costs more to try than
                    # a character of text (the matcher cannot skip ahead)
                    part = {0: (1, 0, low + _REPEAT_COST)}
                elif high is None:
                    part = {1: (MATCH_LENGTH, 1, low)}
                else:
                    part = {0: (high - low + 1, 1, low)}
            elif low == 0 and high == 1 and not _has_repeat(sub):
                part = _either([_ways(sub, end, in_look, alternatives, refused), _ONE], 0 if end else 1)
            else:
                refused.append(
                    "a repetition (*, +, ?, {m,n}) applies to a group, an alternation or another repetition; it may "
                    "apply only to one character, '.', a character class such as [A-Z] or a class escape such as \\d"
                )
                return out
        elif tag in ("GROUP", "ATOMIC"):
            part = _ways(item[1], end, in_look, alternatives, refused)
        elif tag == "BRANCH":
            branches = [_ways(b, end, in_look, alternatives, refused) for b in item[1]]
            part = _either(branches, 0 if end else 1) if alternatives else max(branches, key=lambda b: _work(b, 1))
        elif tag == "LOOK":
            if in_look:
                refused.append("a lookahead or lookbehind is inside another one")
                return out
            # what a lookaround holds ends where the lookaround does
            part = _ways(item[1], True, True, alternatives, refused)
        elif tag == "BACKREF":
            refused.append("a backreference (such as \\1 or (?P=name)) is not supported")
            return out
        elif tag == "CONDITIONAL":
            refused.append("a conditional group (such as (?(1)a|b)) is not supported")
            return out
        else:
            refused.append("the pattern uses a construct that is not supported")
            return out
        out = _then(out, part)
    if run:
        out = _then(out, {0: (1, 0, _run_checks(run))})
    return out


#: The cost of trying one way, in the units of a choice or a check.
_TRY_COST = 2
#: The cost of trying a repetition of a fixed count, beyond the characters
#: it checks, in the same units.
_REPEAT_COST = 6
#: 6 / (u + 1)!: unbounded repetitions in a row share the characters of
#: the field, and a search starts at every one of them, so ``u`` of them
#: allow MATCH_LENGTH**u / (u + 1)! ways on average, not MATCH_LENGTH**u.
_SHARE = {0: 6, 1: 3, 2: 1, 3: 0}


def _work(ways: dict, starts: int) -> int:
    """The matching work of ``ways`` (see :func:`compile_patterns`), times
    6 so that it is a whole number: for each count ``u`` of unbounded
    repetitions along a way, ways x (choices + checks + :data:`_TRY_COST`)
    x 6 / (u + 1)!, over ``starts`` (how much a literal start divides the
    places a search can begin)."""
    return sum(w * (c + k + _TRY_COST) * _SHARE[u] for u, (w, c, k) in ways.items()) // starts


def _starts(nodes: list) -> int:
    """How much the text a pattern begins with divides the places where a
    search can begin: the period of a run of literal characters at its
    start (anchors aside), else 1."""
    run = []
    for item in nodes:
        if item[0] == "LIT":
            run.append(item[1])
        elif item[0] != "AT":
            break
    return _period(run) if run else 1


def _structure_problem(nodes: list) -> Optional[str]:
    """Why the parsed pattern ``nodes`` is refused by the bounds (see
    :func:`compile_patterns`); None when it is accepted."""
    refused: list = []
    try:
        ways = _ways(nodes, True, False, True, refused)
        if refused:
            return refused[0]
        if MAX_UNBOUNDED_REPEATS + 1 in ways:
            return ("the pattern has more than two unbounded repetitions (*, +, {m,}) in a row; use fewer wildcards, "
                    "or give each word as its own pattern with logic='all'")
        starts = _starts(nodes)
        if _work(ways, starts) <= 6 * MAX_PATTERN_WORK:
            return None
        if _work(_ways(nodes, True, False, False, refused), starts) <= 6 * MAX_PATTERN_WORK:
            return ("the pattern's alternatives together could take too long to match: it has too many alternatives "
                    "(a|b) in a row; use fewer alternatives in a row, or give the words as separate patterns with "
                    "logic=\"any\"")
    except RecursionError:
        return "the pattern is nested too deeply"
    return ("the pattern's repetitions together could take too long to match; use fewer of *, +, ? and {m,n}, or "
            "narrower counts")


def bounded_items(values: Iterable, limit: int, *, code: str = E.QUERY_BAD_VALUE, field: Optional[str] = None,
                  path: tuple = (), message: Optional[str] = None) -> list:
    """The items of ``values`` (any iterable, read once) as a list, taking
    at most ``limit`` + 1 of them: one more is refused with ``QueryError``
    (``code``), so an endless iterable is never read to its end. An object
    that cannot be iterated is refused the same way."""
    message = message or f"At most {limit:,} values are taken here."
    try:
        iterator = iter(values)
    except TypeError:
        raise _bad(code, "Expected a list of values.", field=field, path=path, value=type(values).__name__) from None
    out: list = []
    for item in iterator:
        if len(out) >= limit:
            raise _bad(code, message, field=field, path=path, value=f"more than {limit:,}")
        out.append(item)
    return out


def compile_patterns(patterns: Any, *, kind: str = "variables", name: str = "patterns") -> CompiledPatterns:
    """``patterns`` (None, one text, or an iterable of texts) as compiled,
    case-insensitive regular expressions. ``name`` is the argument's name,
    where an issue's path starts. A :class:`CompiledPatterns` is returned
    as it is.

    The iterable is read once, and at most :data:`MAX_PATTERNS` + 1 items
    of it: a list, a tuple, a generator and an iterator give the same
    result, and an endless one is refused.

    **Patterns are a bounded kind of regular expression**, so that no
    search can stall the program: Python's matcher cannot be interrupted
    once it starts, so a pattern whose matching could take long is refused
    before anything is matched. A pattern is accepted only when all of
    these hold; otherwise it is refused with ``query.bad_pattern`` and a
    message that names what is not allowed:

    * at most :data:`MAX_PATTERN_LENGTH` characters, and a valid regular
      expression;
    * no backreference (``\\1``, ``(?P=name)``) and no conditional group
      (``(?(1)a|b)``);
    * every repetition (``*``, ``+``, ``?``, ``{m,n}``, greedy or lazy)
      applies to one character: a literal character, ``.``, a character
      class (``[A-Z]``) or a class escape (``\\d``, ``\\w``, ``\\s``); never
      to a group, an alternation or another repetition, except that a
      group holding no repetition may be optional (``(?:household )?``).
      So ``(median|mean).*income`` and ``^B19\\d{3}_\\d+E$`` are accepted,
      and ``(ab)+``, ``(a|b)*`` and ``(\\w+\\s?)+`` are refused;
    * a count in ``{m,n}`` is at most :data:`MAX_REPEAT_COUNT`, and a
      lookahead or lookbehind is not inside another;
    * **at most two unbounded repetitions** (``*``, ``+``, ``{m,}``) **in a
      row**: alternatives each count on their own, and a repetition at the
      very end of the pattern (or of a lookaround) does not count;
    * **the work bound:** the number of ways the matcher can try, counted
      from the pattern's structure, is at most :data:`MAX_PATTERN_WORK`.
      A repetition whose count can vary gives as many ways as it has
      counts (``n - m + 1`` for ``{m,n}``, 2 for ``?``, :data:`MATCH_LENGTH`
      for an unbounded one); an optional group gives its own ways and one
      more; an alternation gives the sum of its branches' ways. A sequence
      multiplies the ways of its parts, so eighteen two-way alternations in
      a row give 2**18 ways, while alternatives at the end of a pattern are
      simply tried in turn: three branches cost three times one. Each way
      is then weighed by what trying it costs: the choices along it, the
      characters it checks (a run of literal text such as ``household``
      counts its length over its period, a fixed count such as ``\\d{3}``
      its count and a little more), and a constant. Unbounded repetitions
      in a row share the field, so ``u`` of them count MATCH_LENGTH**u /
      (u + 1)! ways; and literal text at the start of the pattern divides
      the work by its period, because it can begin at only so many places.
      A repetition at the very end of the pattern is tried once.

    The bound was set by measurement: for every kind of construct, the
    costliest pattern it accepts takes at most about 200 ms on one field
    of MATCH_LENGTH characters built to make the matcher backtrack.
    ``median.*household.*income`` and ``median.*income|mean.*income`` are
    far inside it; ``.*.*x`` (two wildcards and nothing to start from),
    ``.*.*.*x`` and eighteen ``(a|aa)`` in a row are refused, the last with
    advice to use fewer alternatives in a row or give the words as
    separate patterns with ``logic="any"``.

    To find several words in a given order when a pattern is refused, use
    fewer wildcards (``median.*household.*income`` has two, and is
    accepted), or give each word as its own pattern with ``logic="all"``
    (``["median", "household", "income"]``: every word, in any order),
    then read the order from the results.

    A wildcard written out of habit at the start (``.*income``,
    ``^.*income``) or the end (``income.*``, ``income.*$``) costs nothing:
    it is left out when the pattern is weighed and when it is matched, which
    gives the same answer (see ``_habitual_wildcards``). A wildcard
    followed by another (``.*.*x``) is not left out.

    A pattern is matched against the first :data:`MATCH_LENGTH`
    characters of a field, read as one line (:func:`pattern_search`).
    Earlier versions accepted any regular expression."""
    if isinstance(patterns, CompiledPatterns):
        return patterns
    field = _FIELD_OF_KIND.get(kind)
    if patterns is None:
        return CompiledPatterns()
    single = isinstance(patterns, str)
    if single:
        items: Any = (patterns,)
    elif isinstance(patterns, (bytes, bytearray)) or not isinstance(patterns, Iterable):
        raise _bad(E.QUERY_BAD_PATTERN, f"{E.shown_text(name)} is a text or a list of texts.", field=field, path=(name,),
                   value=patterns)
    else:
        items = bounded_items(patterns, MAX_PATTERNS, code=E.QUERY_BAD_PATTERN, field=field, path=(name,),
                              message=f"A search takes at most {MAX_PATTERNS} patterns.")
    out = []
    texts = []
    for i, p in enumerate(items):
        where = (name,) if single else (name, i)
        problem, compiled = _judge(p)
        if problem is not None:
            value = len(p) if isinstance(p, str) and len(p) > MAX_PATTERN_LENGTH else p
            raise _bad(E.QUERY_BAD_PATTERN, f"This pattern is refused: {E.clipped(problem)}.", field=field, path=where, value=value)
        out.append(compiled)
        texts.append(p)
    return CompiledPatterns(out, texts)


def pattern_search(regex: Any, text: str) -> bool:
    """Whether compiled ``regex`` is found in the first
    :data:`MATCH_LENGTH` characters of ``text``, read as one line: a line
    break counts as a space."""
    # A field is read as one line: a line break in it counts as a space (the
    # catalog's fields are single lines), so ``X.*$`` and ``^.*X`` ask what
    # ``X`` asks (see _habitual_wildcards).
    return regex.search(text[:MATCH_LENGTH].replace("\n", " ")) is not None


class SearchDeadline:
    """The time budget of one search: :meth:`check` raises ``QueryError``
    (``query.pattern_too_slow``) once ``budget`` seconds of ``clock`` have
    passed since the deadline was made. ``clock`` is injectable (a
    function returning seconds); it defaults to :func:`time.monotonic`."""

    __slots__ = ("_clock", "_end", "_field")

    def __init__(self, budget: float = SEARCH_TIME_BUDGET, clock: Optional[Callable[[], float]] = None, *,
                 kind: str = "variables") -> None:
        self._clock = time.monotonic if clock is None else clock
        self._end = self._clock() + budget
        self._field = _FIELD_OF_KIND.get(kind)

    def check(self) -> None:
        if self._clock() > self._end:
            raise E.QueryError(
                E.Issue(
                    code=E.QUERY_PATTERN_TOO_SLOW,
                    message="The search took too long and was stopped; try a simpler pattern, or fewer patterns.",
                    field=self._field,
                    path=("patterns",),
                )
            )


def record_text(kind: str, field: str, record: Any) -> str:
    """The text of ``record`` a pattern on ``field`` is matched against."""
    if kind == "products":
        return record.display if field == "title" else record.description
    if kind == "levels":
        return record.level.name
    return getattr(record, field) or ""


def search_records(kind: str, records: Iterable, *, patterns: Any = None, logic: Any = "all", match_in: Any = None,
                   cancel: Optional[Cancellable] = None, clock: Optional[Callable[[], float]] = None,
                   budget: float = SEARCH_TIME_BUDGET) -> tuple:
    """The records of ``kind`` that match: every pattern (``logic="all"``)
    or any (``"any"``), searched in the first :data:`MATCH_LENGTH`
    characters of ``match_in``; all of them with no pattern. Order is kept.
    ``cancel`` is checked every :data:`CANCEL_EVERY` records; the time
    budget (``budget`` seconds of ``clock``, :class:`SearchDeadline`) after
    every record a pattern was matched against, whether it matched or not
    (a slow record is usually one that does not match)."""
    regexes = compile_patterns(patterns, kind=kind)
    combine = all if check_logic(logic) == "all" else any
    field = check_match_in(kind, match_in)
    deadline = SearchDeadline(budget, clock, kind=kind) if regexes else None
    out = []
    for n, record in enumerate(records):
        if n % CANCEL_EVERY == 0:
            check_cancel(cancel)
        if deadline is None:
            out.append(record)
            continue
        text = record_text(kind, field, record)
        if combine(pattern_search(x, text) for x in regexes):
            out.append(record)
        deadline.check()
    check_cancel(cancel)
    return tuple(out)


def listing_filters(*, patterns: Any = None, logic: Any = "all", match_in: Optional[str] = None, years: Any = None,
                    groups: Any = None) -> tuple:
    """What a listing records of how it was filtered, as text pairs:
    ``logic`` and ``match_in`` always, ``patterns``, ``years`` and
    ``groups`` when given (as JSON arrays). Pass the
    :class:`CompiledPatterns` a search matched with, so an iterator of
    patterns is not read twice."""
    out = [("logic", check_logic(logic))]
    if match_in is not None:
        out.append(("match_in", match_in))
    if patterns is not None:
        out.append(("patterns", json.dumps(list(compile_patterns(patterns).texts))))
    if years is not None:
        out.append(("years", json.dumps(sorted(normalize_years(years)))))
    if groups is not None:
        out.append(("groups", json.dumps(sorted(normalize_groups(groups)))))
    return tuple(out)


def normalize_years(years: Any) -> frozenset:
    """``years`` (a vintage, or an iterable of vintages, read once) as a
    set of whole numbers from :data:`MIN_YEAR` to :data:`MAX_YEAR`."""
    single = isinstance(years, int) and not isinstance(years, bool)
    if single:
        out = [years]
    elif isinstance(years, (str, bytes, bytearray)) or not isinstance(years, Iterable):
        raise _bad(E.QUERY_BAD_VALUE, "years is a vintage or a list of vintages.", field="years", path=("years",), value=years)
    else:
        out = bounded_items(years, MAX_FILTER_VALUES, field="years", path=("years",),
                            message=f"years holds at most {MAX_FILTER_VALUES:,} vintages.")
    for i, y in enumerate(out):
        where = ("years",) if single else ("years", i)
        if not isinstance(y, int) or isinstance(y, bool):
            raise _bad(E.QUERY_BAD_VALUE, "years holds whole numbers.", field="years", path=where, value=y)
        if not MIN_YEAR <= y <= MAX_YEAR:
            # a whole number of thousands of digits cannot even be written out
            shown = y if -10**12 < y < 10**12 else f"a whole number of about {int(y.bit_length() * 0.30103):,} digits"
            raise _bad(E.QUERY_BAD_VALUE, f"A vintage is a year from {MIN_YEAR} to {MAX_YEAR}.", field="years", path=where,
                       value=shown)
    return frozenset(out)


def normalize_groups(groups: Any) -> frozenset:
    """``groups`` (a group name, or an iterable of names, read once) as a
    set of names."""
    if isinstance(groups, str):
        return frozenset({groups})
    if isinstance(groups, (bytes, bytearray)) or not isinstance(groups, Iterable):
        raise _bad(E.QUERY_BAD_VALUE, "groups is a group name or a list of names.", field="groups", path=("groups",), value=groups)
    out = bounded_items(groups, MAX_FILTER_VALUES, field="groups", path=("groups",),
                        message=f"groups holds at most {MAX_FILTER_VALUES:,} names.")
    for i, g in enumerate(out):
        if not isinstance(g, str):
            raise _bad(E.QUERY_BAD_VALUE, "groups holds names.", field="groups", path=("groups", i), value=g)
    return frozenset(out)


def check_search_filters(kind: str, *, products: Any, years: Any, groups: Any) -> Optional[tuple]:
    """The products a search reads, checked against its kind: ``years``
    filters products only, ``groups`` variables only, and every kind but
    products needs one or more products. ``years`` and ``groups`` are
    checked too (:func:`normalize_years`, :func:`normalize_groups`); an
    iterator given for one of them is read here, so normalize it first.
    Returns the products (None for a product search). ``products`` given
    to a search of products is refused: it would be ignored, and a filter
    is never silently ignored."""
    check_kind(kind)
    if products is not None and kind == "products":
        raise _bad(E.QUERY_BAD_VALUE, "products filters the other kinds of search, not a search of products; use years or "
                   "patterns.", field="products", path=("products",))
    if years is not None and kind != "products":
        raise _bad(E.QUERY_BAD_VALUE, "years filters products only.", field="years", path=("years",))
    if groups is not None and kind != "variables":
        raise _bad(E.QUERY_BAD_VALUE, "groups filters variables only.", field="groups", path=("groups",))
    if years is not None:
        normalize_years(years)
    if groups is not None:
        normalize_groups(groups)
    if kind == "products":
        return None
    if isinstance(products, ProductRef):
        products = (products,)
    if products is None or isinstance(products, (str, bytes, bytearray)) or not isinstance(products, Iterable):
        raise _bad(E.QUERY_BAD_VALUE, f"Listing {E.shown_text(kind)} needs the products to list them for.", field="products",
                   path=("products",),
                   value=None if products is None else products)
    products = tuple(bounded_items(products, MAX_FILTER_VALUES, field="products", path=("products",),
                                   message=f"products holds at most {MAX_FILTER_VALUES:,} products."))
    for i, p in enumerate(products):
        if not isinstance(p, ProductRef):
            raise _bad(E.QUERY_BAD_VALUE, "products holds one or more ProductRef.", field="products", path=("products", i), value=p)
    if not products:
        raise _bad(E.QUERY_BAD_VALUE, "products holds one or more ProductRef.", field="products", path=("products",))
    return tuple(dict.fromkeys(products))


def normalize_within(level: LevelRef, within: Any) -> tuple:
    """A ``within`` constraint on the codes of ``level``, as ``(parent name,
    codes or ALL)`` pairs in the level's parent order. ``within`` maps a
    parent name to one code, a list of codes or ``"*"``; None means no
    constraint. A name that is not a parent of the level is
    ``ScopeError`` (``scope.key_not_in_hierarchy``); a value that is not a
    code, a list of codes or ``"*"`` is ``QueryError``. A list (any
    iterable) of codes is read once, and at most one item more than a
    clause holds (:data:`~.query.MAX_CODES_PER_CLAUSE`): one more is
    ``QueryError`` (``query.too_large``)."""
    from .query import _normalize_where  # the same reading as a clause's

    if within is None or (isinstance(within, dict) and not within):
        return ()
    problems = E.Problems("within")
    pairs = _normalize_where(within, problems, ("within",))
    problems.raise_if_any()
    unknown = [name for name, _ in pairs if name not in level.requires]
    if unknown:
        raise E.ScopeError(
            tuple(
                E.Issue(
                    code=E.SCOPE_KEY_NOT_IN_HIERARCHY,
                    message=f"This name is not a parent of level {E.quoted(level.name)}, whose parents are "
                    f"{', '.join(E.quoted(r) for r in level.requires) or 'none'}.",
                    field="within",
                    path=("within", E.shown_text(name)),
                    level=level,
                    value=E.describe_value(name),
                )
                for name in unknown
            )
        )
    order = {name: i for i, name in enumerate(level.requires)}
    return tuple(sorted(pairs, key=lambda kv: order[kv[0]]))


def within_admits(constraint: Sequence, parents: Sequence) -> bool:
    """Whether a code whose parent path is ``parents`` (``(name, code)``
    pairs) lies inside ``constraint`` (from :func:`normalize_within`)."""
    own = dict(parents)
    for name, codes in constraint:
        if codes is ALL:
            continue
        if own.get(name) not in codes:
            return False
    return True


def code_identity(record: CodeRecord) -> tuple:
    """What identifies a code: product, level, full parent path and text."""
    return (record.product, record.level, tuple(record.parents), record.code)


def code_order(record: CodeRecord) -> tuple:
    """The order codes are listed in: parent path, then the code's text."""
    return (tuple(code_sort_key(c) for _, c in record.parents), code_sort_key(record.code))


def unique_codes(records: Iterable[CodeRecord]) -> tuple:
    """Codes without repeats (by :func:`code_identity`, first kept), in
    :func:`code_order`."""
    seen: dict = {}
    for r in records:
        seen.setdefault(code_identity(r), r)
    return tuple(sorted(seen.values(), key=code_order))


class Catalog(Protocol):
    """The metadata of one engine (see the module docstring for errors,
    generation and cancellation, which hold for every method).

    * :attr:`generation`: the current generation (1 or more).
    * :meth:`products`: every listed product, by dataset then vintage.
    * :meth:`levels`: a product's geography levels, in the metadata's order.
    * :meth:`groups`: a product's groups, by name.
    * :meth:`variables`: a product's variables from its full variable list,
      by name, each with its attribute columns (``attributes``) and, on an
      attribute column, the variable it belongs to (``attribute_of``).
    * :meth:`group_schema`: the exact columns a ``group(NAME)`` request
      returns, by name.
    * :meth:`codes`: the codes of one level of one product, optionally under
      parent codes (``within``: a parent name to one code, a list or
      ``"*"``) and filtered by one pattern (a text; anything else is
      ``query.bad_pattern``) on the name (a code without a name never
      matches a pattern); a :class:`~.records.Listing` of
      :class:`~.records.CodeRecord`, each with its full parent path, unique
      by :func:`code_identity`, in :func:`code_order`. Reading codes sends a
      data request, so it needs the key; without one it raises
      ``CredentialError`` (``credential.missing``).
    * :meth:`search`: what every ``list_*`` method of the helper uses:
      the records of ``kind`` for ``products`` (required for every kind but
      products), matched by ``patterns`` with ``logic`` in ``match_in``
      (:func:`search_records`), products filtered by ``years`` and variables
      by ``groups`` (a variable in any of them); a
      :class:`~.records.Listing` whose ``filters`` are
      :func:`listing_filters` and whose ``products`` are the products read.
      Several products are listed product by product, each in its own
      order.
    * :meth:`refresh`: start a new generation; returns its number.
    """

    @property
    def generation(self) -> int: ...

    def products(self, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def levels(self, product: ProductRef, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def groups(self, product: ProductRef, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def variables(self, product: ProductRef, *, cancel: Optional[Cancellable] = None) -> tuple: ...

    def group_schema(self, product: ProductRef, group: str, *, cancel: Optional[Cancellable] = None) -> GroupSchema: ...

    def codes(self, product: ProductRef, level: LevelRef, *, within: Any = None, pattern: Optional[str] = None,
              cancel: Optional[Cancellable] = None) -> Listing: ...

    def search(self, kind: str, *, products: Any = None, patterns: Any = None, logic: Any = "all", match_in: Optional[str] = None,
               years: Any = None, groups: Any = None, cancel: Optional[Cancellable] = None) -> Listing: ...

    def refresh(self) -> int: ...
