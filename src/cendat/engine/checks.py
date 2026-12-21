"""The checks every engine makes on a reply before using it.

Pure functions over a reply table and what was expected of it. Each returns
either the validated rows or a :class:`ReplyProblem` naming the failure kind
and the reason; a reply that fails a check is not used.

* :func:`check_table`: a data or confirmation reply, in this order: a header
  of names and every row as long as it, each cell text or null
  (``malformed_reply``); the expected columns and no others, as a set of
  exact names, a repeated name holding equal values in every row, and the
  level's own column and each parent's column present
  (``schema_mismatch``); every geography code a code by the library's
  grammar (:func:`cendat.contracts.is_code`), never null, empty or blank
  (``malformed_reply``); every returned code asked for, at the target and at
  each explicit parent, compared exactly (``schema_mismatch``); and where the
  level has a summary level, each ``GEO_ID`` begins with it, and where an
  identifier layout is supplied, the rest of it agrees with the row's own
  codes (``level_mismatch``); and, for a product whose rows are one per
  place (``ReplyExpectation.one_per_place``), no place twice
  (``malformed_reply``). A table with a header and no rows (an HTTP
  200 table without data) passes the same checks and only then is an empty
  answer; only HTTP 204 is empty without a header to check.
* :func:`check_lookup`: a lookup reply, the codes of one level, checked
  against the request that asked for them: exactly the columns the request
  asks for (each name of its ``get``, such as ``NAME``, one column for each
  parent it names, and the level's own column), none missing and no
  other; every code, of each parent and of the level, a code by the
  library's grammar (never null, empty or blank) and, where the request
  names explicit codes (in its ``in`` or its ``for``), one of them; each
  row's whole key (every parent's code, then the level's) once,
  so a code may repeat only under different parents, as under a wildcard
  parent. It returns the distinct codes, sorted. A header with no rows is
  checked the same way. Any failure is ``malformed_reply``.
* :func:`check_features` and :func:`reconcile_features`: boundaries as
  received, ``(geoid, GeoJSON text)`` pairs. A boundary, by the one rule in
  :func:`cendat.contracts.result.boundary_rings` that
  :class:`~cendat.contracts.Feature` also enforces, is a ``Polygon`` or a
  ``MultiPolygon`` whose every ring has at least four positions and is
  closed, every coordinate a finite number; anything else (null, a point,
  a line, a collection, an empty or open ring, a non-finite or enormous
  number, text that is not JSON) gives its row no boundary. The same
  identifier twice with the same shape is kept once; with two different
  shapes, in one reply or across the replies of one run, it gives its row
  no boundary. That rule lives here only: an engine reconciles each reply
  with what it already holds by :func:`reconcile_features`.

**No check raises** for any input made of JSON values (text, numbers,
``None``, lists, mappings, at any nesting): each returns its value or a
:class:`ReplyProblem` (a reason, for a feature).

**Which problems are re-sent.** A reply that is not a well-formed table
(``malformed_reply``: a bad shape, a geography code that is not a code,
any malformed lookup) follows the same rule as a timeout or a 5xx: the work item
sends again within its one retry budget, and fails only when the budget is
spent. A reply that is well formed but wrong (``schema_mismatch``,
``level_mismatch``) is final at once: asking again will not change what the
service thinks the columns or the level are. Each :class:`ReplyProblem`
says which by :attr:`ReplyProblem.retryable`.

This module is internal to engines: front ends never call it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from cendat.contracts import ALL, Feature, Request, is_code
from cendat.contracts.result import BOUNDARY_TYPES, MIN_RING_POSITIONS, boundary_bounds, parse_boundary

__all__ = [
    "BOUNDARY_TYPES",
    "CONFLICTING_SHAPES",
    "MIN_RING_POSITIONS",
    "RETRYABLE_KINDS",
    "Checked",
    "IdentifierLayout",
    "ReplyExpectation",
    "ReplyProblem",
    "check_features",
    "check_lookup",
    "check_table",
    "feature_from_geojson",
    "lookup_columns",
    "reconcile_features",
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
    known. ``one_per_place``: the product's rows are one per place
    (aggregate data, as the resolution evidence says), so a reply that
    names a place twice is malformed.
    """

    columns: tuple
    level: str
    parents: tuple = ()
    asked: tuple = ()
    sumlev: Optional[str] = None
    layout: Optional[IdentifierLayout] = None
    one_per_place: bool = False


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


def _code_problem(code: Any, what: str) -> Optional[ReplyProblem]:
    """A ``malformed_reply`` for a geography code that is null, empty, or
    not a code by the library's grammar
    (:func:`cendat.contracts.is_code`: a letter or digit, then up to 19
    letters, digits, ``-``, ``_``, ``.`` or spaces); None for a code."""
    if code is None or code == "":
        return ReplyProblem("malformed_reply", f"{what} is null or empty.")
    if not is_code(code):
        return ReplyProblem("malformed_reply", f"{what} is not a geography code.")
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
            problem = _code_problem(r[k], f"A {name} code")
            if problem is not None:
                return problem
    for name, codes in expected.asked:
        if codes is ALL or name not in position:
            continue
        allowed = set(codes)
        k = position[name]
        for r in rows:
            if r[k] not in allowed:
                return ReplyProblem("schema_mismatch", f"The reply holds a {name} code that was not asked for.")
    if expected.one_per_place is True:
        geo = [position[n] for n in geography]
        seen: set = set()
        for r in rows:
            key = tuple(r[q] for q in geo)
            if key in seen:
                return ReplyProblem("malformed_reply", "The reply repeats a place: two rows have the same geography codes.")
            seen.add(key)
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


def lookup_columns(request: Request) -> tuple:
    """The columns a reply to a lookup ``request`` must hold, in the order
    the API writes them: each name of its ``get``, then each parent it
    names, then the level it lists."""
    if not isinstance(request, Request) or request.endpoint != "data" or request.for_ is None:
        raise TypeError("a lookup is checked against its data Request")
    return tuple(request.get) + tuple(n for n, _ in request.in_) + (request.for_[0],)


def check_lookup(header: Any, rows: Any, request: Request) -> Any:
    """The codes a lookup returned, sorted, or a :class:`ReplyProblem` with
    kind ``malformed_reply``. The reply is checked against ``request``, the
    lookup's own data request (see the module docstring): a header with no
    rows is checked like any other before it is an empty list."""
    wanted = lookup_columns(request)
    level = request.for_[0]
    shaped = _shape(header, rows)
    if isinstance(shaped, ReplyProblem):
        return shaped
    header, rows = shaped
    names = set(header)
    lacking = [n for n in wanted if n not in names]
    if lacking:
        return ReplyProblem("malformed_reply", f"The lookup's reply lacks columns it asked for: {', '.join(lacking[:5])}.")
    extra = sorted(names - set(wanted))
    if extra:
        return ReplyProblem("malformed_reply", f"The lookup's reply has columns that were not asked for: {', '.join(extra[:5])}.")
    problem = _repeats_agree(header, rows)
    if problem is not None:
        return ReplyProblem("malformed_reply", problem.reason)
    for name, codes in tuple(request.in_) + (request.for_,):
        q = header.index(name)
        allowed = None if codes is ALL else set(codes)
        for r in rows:
            if r[q] is None or r[q] == "":
                return ReplyProblem("malformed_reply", f"The lookup's reply holds a null or empty {name} code.")
            if not is_code(r[q]):
                return ReplyProblem("malformed_reply", f"The lookup's reply holds a {name} code that is not a geography code.")
            if allowed is not None and r[q] not in allowed:
                return ReplyProblem("malformed_reply", f"The lookup's reply holds a {name} code that was not asked for.")
    k = header.index(level)
    codes = [r[k] for r in rows]
    # A row is named by its whole key, every parent and then the level: a
    # code may repeat under different parents (a wildcard parent), never
    # under the same ones.
    places = [n for n, _ in request.in_] + [level]
    keys = [tuple(r[header.index(n)] for n in places) for r in rows]
    if len(set(keys)) != len(keys):
        return ReplyProblem("malformed_reply", f"The lookup's reply names a {level} more than once under the same parents.")
    return tuple(sorted(set(codes)))


# --------------------------------------------------------------------------
# Boundaries
# --------------------------------------------------------------------------


def feature_from_geojson(geoid: Any, text: Any) -> Any:
    """A :class:`~cendat.contracts.Feature` from an identifier and GeoJSON
    geometry text, with its bounds computed; or the reason it is not a
    boundary (a string), by the one rule for a boundary
    (:func:`cendat.contracts.result.boundary_rings`). Never raises."""
    if not isinstance(geoid, str) or not geoid:
        return "the feature has no identifier"
    rings = parse_boundary(text)
    if isinstance(rings, str):
        return f"the geometry is not usable: {rings}"
    try:
        return Feature(geoid=geoid, geojson=text, bounds=boundary_bounds(rings))
    except (ValueError, TypeError) as exc:  # the contract's own rules, as a reason
        return f"the geometry is not usable: {exc}"


#: The reason :func:`reconcile_features` gives for an identifier that
#: arrived with two different shapes.
CONFLICTING_SHAPES = "the same identifier arrived with two different shapes"


def _feature_key(geoid: Any) -> str:
    return geoid if isinstance(geoid, str) else f"<{type(geoid).__name__}>"


def reconcile_features(held: Any, refused: Any, items: Any) -> tuple:
    """Boundaries as received, ``(geoid, GeoJSON text)`` pairs, reconciled
    with what is already held: ``(features, refused)``, new mappings (the
    arguments are not changed). ``held`` maps an identifier to its
    :class:`~cendat.contracts.Feature`, ``refused`` an identifier whose row
    gets no boundary to the reason; either may be None.

    The one rule for a shape (see the module docstring): an unusable
    geometry refuses its identifier; a second, different shape for an
    identifier, whether it came in this reply or an earlier one, refuses it;
    an identifier once refused stays refused. An item that is not a pair is
    skipped."""
    features = dict(held or {})
    out = dict(refused or {})
    if not isinstance(items, (list, tuple)):
        try:
            items = list(items)
        except Exception:  # noqa: BLE001 - not a list of pairs: nothing to take
            return features, out
    for item in items:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            continue
        geoid, text = item
        key = _feature_key(geoid)
        if key in out:
            continue
        made = feature_from_geojson(geoid, text)
        if isinstance(made, str):
            features.pop(key, None)
            out[key] = made
            continue
        have = features.get(key)
        if have is None:
            features[key] = made
        elif have.geojson != made.geojson:
            del features[key]
            out[key] = CONFLICTING_SHAPES
    return features, out


def check_features(items: Iterable) -> tuple:
    """Boundaries as received in one reply, ``(geoid, GeoJSON text)``
    pairs: ``(features, refused)`` (:func:`reconcile_features` with nothing
    held)."""
    return reconcile_features(None, None, items)
