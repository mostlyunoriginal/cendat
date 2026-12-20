"""The checks every engine makes on a reply before using it.

Pure functions over a reply table and what was expected of it. Each returns
either the validated rows or a :class:`ReplyProblem` naming the failure kind
and the reason; a reply that fails a check is not used.

* :func:`check_table`: a data or confirmation reply, in this order: a header
  of names and every row as long as it, each cell text or null
  (``malformed_reply``); the expected columns and no others, as a set of
  exact names, a repeated name holding equal values in every row, and the
  level's own column and each parent's column present
  (``schema_mismatch``); no null or empty geography code
  (``malformed_reply``); every returned code asked for, at the target and at
  each explicit parent, compared exactly (``schema_mismatch``); and where the
  level has a summary level, each ``GEO_ID`` begins with it, and where an
  identifier layout is supplied, the rest of it agrees with the row's own
  codes (``level_mismatch``). A table with a header and no rows passes the
  same checks and is then an empty answer.
* :func:`check_lookup`: a lookup reply, the codes of one level: the level's
  column present, no column other than ``NAME``, the parents and the level,
  every parent code the one asked for, no null, empty or repeated code. Any
  failure is ``malformed_reply``.
* :func:`check_features`: boundaries as received, ``(geoid, GeoJSON text)``
  pairs: a feature whose geometry is null, empty or not a usable geometry
  gives its row no boundary; the same identifier twice with the same shape
  is kept once, with two different shapes it gives its row no boundary.

**Which problems are re-sent.** A reply that is not a well-formed table
(``malformed_reply``: a bad shape, a null or empty geography code, any
malformed lookup) follows the same rule as a timeout or a 5xx: the work item
sends again within its one retry budget, and fails only when the budget is
spent. A reply that is well formed but wrong (``schema_mismatch``,
``level_mismatch``) is final at once: asking again will not change what the
service thinks the columns or the level are. Each :class:`ReplyProblem`
says which by :attr:`ReplyProblem.retryable`.

This module is internal to engines: front ends never call it.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from cendat.contracts import ALL, Feature
from cendat.contracts.result import MAX_GEOJSON_CHARS, geojson_problem

__all__ = [
    "RETRYABLE_KINDS",
    "Checked",
    "IdentifierLayout",
    "ReplyExpectation",
    "ReplyProblem",
    "check_features",
    "check_lookup",
    "check_table",
    "feature_from_geojson",
]


#: Problems that sending again may cure: the reply was not a well-formed
#: table.
RETRYABLE_KINDS = frozenset({"malformed_reply"})


@dataclass(frozen=True)
class IdentifierLayout:
    """How a level's ``GEO_ID`` is made: ``prefix`` (which begins with the
    summary level, such as ``"0500000US"``) followed by the codes of
    ``parts``, outermost first, written one after another."""

    prefix: str
    parts: tuple

    def geoid(self, codes: dict) -> Optional[str]:
        """The identifier of a row with these codes, or None when a part is
        missing."""
        values = [codes.get(p) for p in self.parts]
        if any(v is None for v in values):
            return None
        return self.prefix + "".join(values)


@dataclass(frozen=True)
class ReplyExpectation:
    """What a data or confirmation reply must hold.

    ``columns``: the names expected, as a set (a name may repeat in the
    header). ``level``: the target level's name; ``parents``: its parents'
    names, outermost first. ``asked``: ``(name, codes or ALL)`` for the
    target and each parent in the request; a code returned where explicit
    codes were asked must be one of them. ``sumlev``: the level's summary
    level, when known. ``layout``: the level's identifier layout, when
    known.
    """

    columns: tuple
    level: str
    parents: tuple = ()
    asked: tuple = ()
    sumlev: Optional[str] = None
    layout: Optional[IdentifierLayout] = None


@dataclass(frozen=True)
class ReplyProblem:
    """A reply that failed a check: the failure kind and why.
    :attr:`retryable` says whether sending again may help (see the module
    docstring)."""

    kind: str
    reason: str

    @property
    def retryable(self) -> bool:
        """True for a reply that is not a well-formed table
        (``malformed_reply``); False for one that is well formed but wrong."""
        return self.kind in RETRYABLE_KINDS


@dataclass(frozen=True)
class Checked:
    """A reply that passed every check: its header and rows (tuples of
    text or None). ``empty`` when it has no row."""

    header: tuple
    rows: tuple

    @property
    def empty(self) -> bool:
        return not self.rows


def _shape(header: Any, rows: Any) -> Any:
    """``(header, rows)`` as tuples, or a problem."""
    if not isinstance(header, (tuple, list)) or not header:
        return ReplyProblem("malformed_reply", "The reply has no header row.")
    if not all(isinstance(h, str) and h for h in header):
        return ReplyProblem("malformed_reply", "The reply's header holds something other than column names.")
    if not isinstance(rows, (tuple, list)):
        return ReplyProblem("malformed_reply", "The reply's rows are not a list.")
    width = len(header)
    out = []
    for r in rows:
        if not isinstance(r, (tuple, list)) or len(r) != width:
            return ReplyProblem("malformed_reply", "A row is not as long as the header.")
        if not all(c is None or isinstance(c, str) for c in r):
            return ReplyProblem("malformed_reply", "A cell is neither text nor null.")
        out.append(tuple(r))
    return tuple(header), tuple(out)


def _repeats_agree(header: tuple, rows: tuple) -> Optional[ReplyProblem]:
    first: dict = {}
    for i, h in enumerate(header):
        if h in first:
            j = first[h]
            if any(r[i] != r[j] for r in rows):
                return ReplyProblem("schema_mismatch", f"The repeated column {h} holds different values.")
        else:
            first[h] = i
    return None


def check_table(header: Any, rows: Any, expected: ReplyExpectation) -> Any:
    """A data or confirmation reply checked against ``expected``: a
    :class:`Checked` with its rows, or the first :class:`ReplyProblem` (see
    the module docstring for the order)."""
    shaped = _shape(header, rows)
    if isinstance(shaped, ReplyProblem):
        return shaped
    header, rows = shaped
    names = set(header)
    wanted = set(expected.columns)
    if names != wanted:
        extra = sorted(names - wanted)
        lacking = sorted(wanted - names)
        parts = []
        if lacking:
            parts.append("without " + ", ".join(lacking[:5]))
        if extra:
            parts.append("with " + ", ".join(extra[:5]) + ", not asked for")
        return ReplyProblem("schema_mismatch", "The reply's columns are not the columns asked for: " + "; ".join(parts) + ".")
    problem = _repeats_agree(header, rows)
    if problem is not None:
        return problem
    geography = tuple(expected.parents) + (expected.level,)
    for name in geography:
        if name not in names:
            return ReplyProblem("schema_mismatch", f"The reply lacks the geography column {name}.")
    position = {h: header.index(h) for h in names}
    for name in geography:
        k = position[name]
        for r in rows:
            if r[k] is None or r[k] == "":
                return ReplyProblem("malformed_reply", f"A {name} code is null or empty.")
    for name, codes in expected.asked:
        if codes is ALL or name not in position:
            continue
        allowed = set(codes)
        k = position[name]
        for r in rows:
            if r[k] not in allowed:
                return ReplyProblem("schema_mismatch", f"The reply holds a {name} code that was not asked for.")
    if "GEO_ID" in position and (expected.sumlev or expected.layout is not None):
        k = position["GEO_ID"]
        geo = [position[n] for n in geography]
        for r in rows:
            geoid = r[k]
            if geoid is None:
                if expected.layout is not None:
                    return ReplyProblem("level_mismatch", "A row has no GEO_ID where the level's identifiers are known.")
                continue
            if expected.sumlev and not geoid.startswith(expected.sumlev):
                return ReplyProblem("level_mismatch", f"A GEO_ID does not begin with the summary level {expected.sumlev}.")
            if expected.layout is not None:
                own = expected.layout.geoid({n: r[q] for n, q in zip(geography, geo)})
                if own is None or geoid != own:
                    return ReplyProblem("level_mismatch", "A GEO_ID does not agree with the row's own geography codes.")
    return Checked(header, rows)


def check_lookup(header: Any, rows: Any, level: str, path: Sequence) -> Any:
    """The codes a lookup of ``level`` under ``path`` (explicit ``(name,
    code)`` pairs) returned, sorted, or a :class:`ReplyProblem` with kind
    ``malformed_reply``."""
    shaped = _shape(header, rows)
    if isinstance(shaped, ReplyProblem):
        return shaped
    header, rows = shaped
    allowed = {"NAME", level} | {n for n, _ in path}
    if level not in header:
        return ReplyProblem("malformed_reply", f"The lookup's reply has no {level} column.")
    extra = sorted(set(header) - allowed)
    if extra:
        return ReplyProblem("malformed_reply", f"The lookup's reply has columns that were not asked for: {', '.join(extra[:5])}.")
    problem = _repeats_agree(header, rows)
    if problem is not None:
        return ReplyProblem("malformed_reply", problem.reason)
    k = header.index(level)
    for name, code in path:
        if name in header:
            q = header.index(name)
            if any(r[q] != code for r in rows):
                return ReplyProblem("malformed_reply", f"The lookup's reply holds a {name} code that was not asked for.")
    codes = [r[k] for r in rows]
    if any(c is None or c == "" for c in codes):
        return ReplyProblem("malformed_reply", f"The lookup's reply holds a null or empty {level} code.")
    if len(set(codes)) != len(codes):
        return ReplyProblem("malformed_reply", f"The lookup's reply names a {level} code more than once.")
    return tuple(sorted(codes))


def _positions(obj: Any) -> Iterable:
    """Every position (a list of numbers) of a parsed geometry."""
    if obj.get("type") == "GeometryCollection":
        for part in obj["geometries"]:
            yield from _positions(part)
        return
    stack = [obj["coordinates"]]
    while stack:
        item = stack.pop()
        if item and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in item):
            yield item
        else:
            stack.extend(item)


def feature_from_geojson(geoid: Any, text: Any) -> Any:
    """A :class:`~cendat.contracts.Feature` from an identifier and GeoJSON
    geometry text, with its bounds computed; or the reason it is not one
    (a string)."""
    if not isinstance(geoid, str) or not geoid:
        return "the feature has no identifier"
    if not isinstance(text, str) or not text:
        return "the geometry is empty"
    if len(text) > MAX_GEOJSON_CHARS:
        return "the geometry is too large"
    problem = geojson_problem(text)
    if problem is not None:
        return f"the geometry is not usable: {problem}"
    xs, ys = [], []
    for position in _positions(json.loads(text)):
        xs.append(float(position[0]))
        ys.append(float(position[1]))
    if not xs or not all(math.isfinite(v) for v in xs + ys):
        return "the geometry has no finite position"
    return Feature(geoid=geoid, geojson=text, bounds=(min(xs), min(ys), max(xs), max(ys)))


def check_features(items: Iterable) -> tuple:
    """Boundaries as received, ``(geoid, GeoJSON text)`` pairs:
    ``(features, refused)``. ``features`` maps an identifier to its
    :class:`~cendat.contracts.Feature`; ``refused`` maps an identifier whose
    row gets no boundary (an unusable geometry, or two different shapes) to
    the reason."""
    features: dict = {}
    refused: dict = {}
    for geoid, text in items:
        key = geoid if isinstance(geoid, str) else repr(geoid)
        if key in refused:
            continue
        made = feature_from_geojson(geoid, text)
        if isinstance(made, str):
            features.pop(key, None)
            refused[key] = made
            continue
        held = features.get(key)
        if held is None:
            features[key] = made
        elif held.geojson != made.geojson:
            del features[key]
            refused[key] = "the same identifier arrived with two different shapes"
    return features, refused
