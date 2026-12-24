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
  level's summary level is three digits, each ``GEO_ID``, its trailing
  spaces left out, begins with it (a summary level of any other form, or
  none, says nothing about the identifier and is not checked), and where an
  identifier layout is supplied, the ``GEO_ID`` without its trailing spaces
  is the one the row's own codes make (``level_mismatch``); and, for a
  product whose rows are one per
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

import operator
from array import array
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Optional

from cendat.contracts import ALL, Feature, Request, is_code
from cendat.contracts.result import BOUNDARY_TYPES, MIN_RING_POSITIONS, boundary_bounds, parse_boundary

from . import permit as P
from .store import current_pacer

__all__ = [
    "BOUNDARY_TYPES",
    "CONFLICTING_SHAPES",
    "MIN_RING_POSITIONS",
    "RETRYABLE_KINDS",
    "Checked",
    "TableCheck",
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


#: How many rows a check reads between two steps of the pacer, where it does
#: not read them a batch at a time; nothing shorter has a step.
PACE_LONG = 4096


def paced(items: Iterable, every: int = 1, *, skip: int = 0) -> Iterator:
    """``items``, with a step of the pacer installed on this thread
    (:func:`cendat.engine.store.current_pacer`), if any, before every
    ``every``-th from the ``skip``-th on: how a long check stays
    cancellable. The same places are steps of the permit, with a pacer or
    without (:mod:`cendat.engine.permit`)."""
    pacer = current_pacer()
    step = pacer.step if pacer is not None else P.step
    for i, item in enumerate(items):
        if i >= skip and i % every == 0:
            step()
        yield item


#: The types a cell may have.
_CELL_TYPES = frozenset({str, type(None)})
#: How many arrays the hashes of the places a reply names are kept in (a
#: power of two): each is read whole, once, for the verdict.
_PLACE_BUCKETS = 256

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
    for r in paced(rows, PACE_LONG, skip=PACE_LONG):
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
            if any(r[i] != r[j] for r in paced(rows, PACE_LONG, skip=PACE_LONG)):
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


class TableCheck:
    """The checks of :func:`check_table`, fed a table's rows a batch at a
    time and asked for the verdict at the end: ``TableCheck(header,
    expected)``, then :meth:`feed` with each batch of rows, in order, then
    :meth:`verdict`.

    What the header decides is worked out once, when it is given. Each
    check over the rows keeps, as rows pass, the first problem it has met
    (the first row, in order, for each geography column, each asked list
    and each repeated column), so the verdict is the problem
    :func:`check_table` reports for the whole table: the order of the
    module docstring, every kind and its retryability the same. What is
    kept is bounded by the number of columns, and for a product whose rows
    are one per place by the number of places (the places seen), never by
    the number of cells: a place is kept as one 64-bit hash of its codes,
    eight bytes, and two places with the same hash are told apart by
    reading the rows again (``reread``, a callable giving the table's
    batches of rows again; without it the rows are kept for that only as
    their hashes, and a repeated hash is taken as a repeated place).

    :attr:`decided` is true once the verdict is a problem whatever rows
    follow (a bad header, a row of the wrong shape): the caller may stop
    reading then. Never raises for rows made of JSON values."""

    def __init__(self, header: Any, expected: ReplyExpectation, *, reread: Any = None) -> None:
        self.expected = expected
        self._reread = reread
        self.rows = 0
        #: A problem of the header itself, or the first row of the wrong
        #: shape: final.
        self._final: Optional[ReplyProblem] = _header_problem(header)
        self.header: tuple = tuple(header) if self._final is None else ()
        self._width = len(self.header)
        self._columns: Optional[ReplyProblem] = None  # the column set (checked after the rows' shape)
        self._lacking: Optional[ReplyProblem] = None  # a geography column missing (after the repeats)
        self._repeats: list = []  # (i, j): a repeated column and its first occurrence, in header order
        self._repeat_bad: set = set()
        self._codes: list = []  # (name, position), the geography in order
        self._code_bad: dict = {}  # index in _codes: its first problem
        self._asked: list = []  # (index, position, allowed)
        self._asked_bad: set = set()
        self._places: Optional[list] = None  # 256 arrays of 64-bit hashes of the places seen
        self._place_key: Any = None
        self._geoid: Optional[tuple] = None
        self._geoid_bad: Optional[ReplyProblem] = None
        if self._final is None:
            self._plan()

    def _plan(self) -> None:
        header, expected = self.header, self.expected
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
            self._columns = ReplyProblem("schema_mismatch",
                                         "The reply's columns are not the columns asked for: " + "; ".join(parts) + ".")
            return  # nothing after the column set can be reported
        first: dict = {}
        for i, h in enumerate(header):
            if h in first:
                self._repeats.append((i, first[h]))
            else:
                first[h] = i
        geography = tuple(expected.parents) + (expected.level,)
        for name in geography:
            if name not in names:
                self._lacking = ReplyProblem("schema_mismatch", f"The reply lacks the geography column {name}.")
                return  # only the repeats come before it
        position = first
        self._codes = [(name, position[name]) for name in geography]
        for index, (name, codes) in enumerate(expected.asked):
            if codes is ALL or name not in position:
                continue
            self._asked.append((index, name, position[name], set(codes)))
        geo = [position[n] for n in geography]
        if expected.one_per_place is True:
            self._places = [array("q") for _ in range(_PLACE_BUCKETS)]
            self._place_key = operator.itemgetter(*geo)
        if "GEO_ID" in position and (expected.sumlev or expected.layout is not None):
            self._geoid = (position["GEO_ID"], geo, geography)

    @property
    def decided(self) -> bool:
        """Whether the verdict is already a problem, whatever rows follow."""
        return self._final is not None

    def feed(self, rows: Any) -> None:
        """Check one batch of rows (each a tuple or list), the next in the
        table's order. Each check reads the batch a column at a time."""
        if self._final is not None:
            return
        width = self._width
        for n, r in enumerate(rows):
            if not isinstance(r, (tuple, list)) or len(r) != width:
                reason = "A row is not as long as the header."
            elif not _CELL_TYPES.issuperset(map(type, r)) and not all(c is None or isinstance(c, str) for c in r):
                reason = "A cell is neither text nor null."
            else:
                continue
            self.rows += n + 1
            self._final = ReplyProblem("malformed_reply", reason)
            return
        self.rows += len(rows)
        if self._columns is not None or not rows:
            return
        for i, j in self._repeats:
            if i not in self._repeat_bad and any(r[i] != r[j] for r in rows):
                self._repeat_bad.add(i)
        if self._lacking is not None:
            return
        for index, (name, k) in enumerate(self._codes):
            if index in self._code_bad:
                continue
            column = [r[k] for r in rows]
            what = f"A {name} code"
            # Each distinct code is judged once; only a batch holding a bad
            # one is read in order, for the first.
            if any(_code_problem(c, what) is not None for c in set(column)):
                self._code_bad[index] = next(p for p in (_code_problem(c, what) for c in column) if p is not None)
        for index, name, k, allowed in self._asked:
            if index not in self._asked_bad and not allowed.issuperset([r[k] for r in rows]):
                self._asked_bad.add(index)
        if self._places is not None:
            buckets, mask = self._places, _PLACE_BUCKETS - 1
            for h in map(hash, map(self._place_key, rows)):
                buckets[h & mask].append(h)
        if self._geoid is not None and self._geoid_bad is None:
            for r in rows:
                problem = self._geoid_problem(r)
                if problem is not None:
                    self._geoid_bad = problem
                    break

    def _geoid_problem(self, r: Any) -> Optional[ReplyProblem]:
        """The problem of one row's ``GEO_ID``, or None.

        What is required is only what the service's own identifiers show.
        Trailing spaces are not part of an identifier: when measured, the
        County Business Patterns of 2011 padded every state's to sixteen
        characters (``'0400000US01     '``). A summary level of three digits
        (10,886 of the 11,449 levels of the listed products when measured)
        is the identifier's first three characters, as in ``0500000US44001``
        and ``1400000US44007010100``. Any other form says nothing about the
        identifier and is not checked: two digits (120 levels, old County
        Business Patterns, ``"02"`` for a state), letters with digits (48:
        ``E60``, ``06V``), or none at all (385, and the ten written
        ``"08,09"``, read as none). A supplied layout is compared with the
        identifier without its trailing spaces."""
        k, geo, geography = self._geoid
        expected = self.expected
        geoid = r[k]
        if geoid is None:
            if expected.layout is not None:
                return ReplyProblem("level_mismatch", "A row has no GEO_ID where the level's identifiers are known.")
            return None
        geoid = geoid.rstrip(" ")
        sumlev = expected.sumlev
        if (isinstance(sumlev, str) and len(sumlev) == 3 and sumlev.isascii() and sumlev.isdigit()
                and geoid[:3] != sumlev):
            return ReplyProblem("level_mismatch", f"A GEO_ID does not begin with the summary level {sumlev}.")
        if expected.layout is not None:
            own = expected.layout.geoid({n: r[q] for n, q in zip(geography, geo)})
            if own is None or geoid != own:
                return ReplyProblem("level_mismatch", "A GEO_ID does not agree with the row's own geography codes.")
        return None

    def verdict(self) -> Optional[ReplyProblem]:
        """The first problem of the whole table, in the order of the module
        docstring, or None when every check passed."""
        if self._final is not None:
            return self._final
        if self._columns is not None:
            return self._columns
        if self._repeat_bad:
            i = min(self._repeat_bad)
            return ReplyProblem("schema_mismatch", f"The repeated column {self.header[i]} holds different values.")
        if self._lacking is not None:
            return self._lacking
        if self._code_bad:
            return self._code_bad[min(self._code_bad)]
        if self._asked_bad:
            index = min(self._asked_bad)
            name = next(n for i, n, _, _ in self._asked if i == index)
            return ReplyProblem("schema_mismatch", f"The reply holds a {name} code that was not asked for.")
        if self._places is not None and self._place_twice():
            return ReplyProblem("malformed_reply", "The reply repeats a place: two rows have the same geography codes.")
        return self._geoid_bad

    def _place_twice(self) -> bool:
        """Whether two rows name the same place: two equal hashes, then
        (when the rows can be read again) two equal codes among the rows
        with such a hash."""
        same: set = set()
        for bucket in paced(self._places, 8) if self.rows > PACE_LONG else self._places:
            if len(set(bucket)) != len(bucket):
                seen: set = set()
                for h in bucket:
                    if h in seen:
                        same.add(h)
                    seen.add(h)
        if not same:
            return False
        if self._reread is None:
            return True
        keys: set = set()
        for batch in self._reread():
            for r in batch:
                key = self._place_key(r)
                if hash(key) in same:
                    if key in keys:
                        return True
                    keys.add(key)
        return False


def _header_problem(header: Any) -> Optional[ReplyProblem]:
    if not isinstance(header, (tuple, list)) or not header:
        return ReplyProblem("malformed_reply", "The reply has no header row.")
    if not all(isinstance(h, str) and h for h in header):
        return ReplyProblem("malformed_reply", "The reply's header holds something other than column names.")
    return None


def check_table(header: Any, rows: Any, expected: ReplyExpectation) -> Any:
    """A data or confirmation reply checked against ``expected``: a
    :class:`Checked` with its rows, or the first :class:`ReplyProblem` (see
    the module docstring for the order). The whole table at once, through
    :class:`TableCheck`."""
    check = TableCheck(header, expected, reread=lambda: (rows,))
    if check.decided:
        return check.verdict()
    if not isinstance(rows, (tuple, list)):
        return ReplyProblem("malformed_reply", "The reply's rows are not a list.")
    check.feed(rows)
    problem = check.verdict()
    if problem is not None:
        return problem
    return Checked(tuple(header), tuple(tuple(r) for r in rows))


def lookup_columns(request: Request) -> tuple:
    """The columns a reply to a lookup ``request`` must hold, in the order
    the API writes them: each name of its ``get``, then each parent it
    names, then the level it lists."""
    if not isinstance(request, Request) or request.endpoint != "data" or request.for_ is None:
        raise TypeError("a lookup is checked against its data Request")
    return tuple(request.get) + tuple(n for n, _ in request.in_) + (request.for_[0],)


def check_lookup(header: Any, rows: Any, request: Request, *, one_per_place: bool = True) -> Any:
    """The codes a lookup returned, sorted, or a :class:`ReplyProblem` with
    kind ``malformed_reply``. The reply is checked against ``request``, the
    lookup's own data request (see the module docstring): a header with no
    rows is checked like any other before it is an empty list, whatever
    column the request asks for. ``one_per_place`` False is a listing of a
    product whose rows are records (microdata): a place is named once for
    every record it holds, so a code repeated under the same parents is
    one code, not a malformed reply; every row is checked all the same, and
    the codes are the distinct ones."""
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
        for r in paced(rows, PACE_LONG, skip=PACE_LONG):
            if r[q] is None or r[q] == "":
                return ReplyProblem("malformed_reply", f"The lookup's reply holds a null or empty {name} code.")
            if not is_code(r[q]):
                return ReplyProblem("malformed_reply", f"The lookup's reply holds a {name} code that is not a geography code.")
            if allowed is not None and r[q] not in allowed:
                return ReplyProblem("malformed_reply", f"The lookup's reply holds a {name} code that was not asked for.")
    k = header.index(level)
    # A row is named by its whole key, every parent and then the level: a
    # code may repeat under different parents (a wildcard parent), never
    # under the same ones.
    at = [header.index(n) for n in [n for n, _ in request.in_] + [level]]
    found, places, repeated = set(), set(), False
    for r in paced(rows, PACE_LONG, skip=PACE_LONG):
        found.add(r[k])
        place = tuple(r[q] for q in at)
        repeated = repeated or place in places
        places.add(place)
    if one_per_place and repeated:
        return ReplyProblem("malformed_reply", f"The lookup's reply names a {level} more than once under the same parents.")
    return tuple(sorted(found))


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
    for item in P.stepped(items, 1):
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
