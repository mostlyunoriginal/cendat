"""The result: interfaces for reading it, and the concrete values it hands out.

``Result``, ``ResultSet``, ``TableView``, ``GeometrySet`` and ``Fragment`` are
interfaces (``typing.Protocol``): the storage behind them belongs to the
engine. ``Column``, ``Page``, ``Feature``, ``FailureRecord`` and
``ArchiveInfo`` are concrete, frozen values.

A row is identified by ``(set index, row index)``, stable for the life of a
result and across saving and loading.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Iterator, Optional, Protocol, Sequence, runtime_checkable

from .convert import ResultExports, ViewExports
from .errors import FAILURE_KINDS, QUERY_BAD_VALUE, Issue, QueryError, describe_value, is_utf8_text, quoted
from .ids import PARTITION_ID_RE, WORK_ID_RE, LevelRef, ProductRef, mapping_view

if TYPE_CHECKING:  # pragma: no cover
    from .coverage import Coverage
    from .plan import PlanPolicy
    from .query import Query, Target

#: ``context`` marks the columns a combined view adds before the data
#: columns: ``product``, ``vintage``, ``sumlev`` and ``desc``.
COLUMN_ROLES = ("geography", "measure", "name", "geoid", "context")
#: The metadata a combined view's column can report disagreement on.
CONFLICT_FIELDS = ("role", "label", "concept", "group", "declared_type", "attribute_of", "value_labels")
DECLARED_TYPES = ("int", "float", "string")
SET_STATES = ("data", "empty", "partial", "unresolved")
FAILURE_STAGES = ("planning", "discovery", "data", "geometry")
FAILURE_KEYS = (
    "stage",
    "kind",
    "url",
    "params",
    "status",
    "reason",
    "product",
    "vintage",
    "sumlev",
    "level",
    "work_id",
    "attempts",
    "retryable",
)
#: Why the engine added a column the user did not ask for.
ADDED_FOR = ("geometry",)
#: The limits a failure (``FailureRecord.limit``) or a ``WorkFinished``
#: event may name: the settings of ``Budgets``, the allowance of expansion
#: of a planned item, and the ceiling on sends a plan states.
LIMIT_NAMES = ("partitions", "work", "attempts", "rows", "features", "reply_bytes", "bytes_in_flight", "retained_bytes",
               "expansion", "planned_sends")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _labels(value: Any, what: str) -> tuple:
    if isinstance(value, Mapping):
        value = tuple(value.items())
    value = tuple(tuple(p) for p in value)
    _require(
        all(len(p) == 2 and all(is_utf8_text(x) for x in p) for p in value),
        f"{what} holds (code, label) text pairs",
    )
    value = tuple(sorted(value))
    _require(len({k for k, _ in value}) == len(value), f"{what} has duplicate codes")
    return value


def _text_ok(value: Any, nullable: bool = True) -> bool:
    return (nullable and value is None) or is_utf8_text(value)


def _fits_record(value: Any, strings: Any, what: str) -> None:
    """Refuse a record whose JSON could not be read back: over
    :data:`MAX_RECORD_JSON_BYTES`. Measured exactly only when a cheap upper
    bound (six bytes a character, as escaping can take) says it might be."""
    rough = 0
    count = 0
    for text in strings:
        rough += len(text)
        count += 1
    if 6 * rough + 32 * count + 4096 <= MAX_RECORD_JSON_BYTES:
        return
    from ._json import canonical_json

    size = len(canonical_json(value.to_json()).encode("utf-8"))
    _require(size <= MAX_RECORD_JSON_BYTES, f"{what} is larger than the {MAX_RECORD_JSON_BYTES:,} bytes a record may take")


#: Codes of a numeric column read as numbers, for typed label lookup.
_INT_CODE = re.compile(r"[-+]?[0-9]+")
_FLOAT_CODE = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?")
#: Longer codes are never read as numbers.
_MAX_NUMERIC_CODE = 64


def _code_number(code: str, kind: str) -> Any:
    """The number a raw code means in a column of type ``kind``, or None."""
    if len(code) > _MAX_NUMERIC_CODE:
        return None
    if kind == "int":
        return int(code) if _INT_CODE.fullmatch(code) else None
    if _FLOAT_CODE.fullmatch(code):
        number = float(code)
        return number if math.isfinite(number) else None
    return None


# --------------------------------------------------------------------------
# Concrete values
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Column:
    """One column of a result set. ``(name, occurrence)`` is unique in a set."""

    index: int
    name: str
    occurrence: int = 1
    role: str = "measure"
    label: Optional[str] = None
    concept: Optional[str] = None
    group: Optional[str] = None
    declared_type: Optional[str] = None
    effective_type: str = "string"
    attribute_of: Optional[str] = None
    value_labels: tuple = ()
    #: In a combined view, the metadata fields (``label``, ``concept``,
    #: ``group``, ``declared_type``, ``attribute_of``, ``value_labels``,
    #: ``role``) on which the stacked sets disagree. Such a field is left
    #: empty in the view's column (``role`` keeps the first set's); each
    #: set's own column is reachable through the view. Empty everywhere else.
    conflicts: tuple = ()
    #: Why the engine added this column although the query does not ask
    #: for it: ``"geometry"`` for ``GEO_ID`` fetched only to join
    #: boundaries to rows. None for a column the query asks for.
    added_for: Optional[str] = None
    _numeric: Any = field(default=None, init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        _require(_is_int(self.index) and self.index >= 0, "Column.index is a non-negative int")
        _require(is_utf8_text(self.name) and self.name != "", "Column.name is non-empty text")
        _require(_is_int(self.occurrence) and self.occurrence >= 1, "Column.occurrence is 1 or more")
        _require(self.role in COLUMN_ROLES, f"Column.role is one of {COLUMN_ROLES}")
        for name in ("label", "concept", "group", "attribute_of"):
            _require(_text_ok(getattr(self, name)), f"Column.{name} is text or None")
        _require(self.declared_type is None or self.declared_type in DECLARED_TYPES, "Column.declared_type is int, float, string or None")
        _require(self.effective_type in DECLARED_TYPES, "Column.effective_type is int, float or string")
        _require(
            self.role in ("measure", "context") or self.effective_type == "string",
            "geography codes, NAME and GEO_ID are always text",
        )
        object.__setattr__(self, "value_labels", _labels(self.value_labels, "Column.value_labels"))
        conflicts = tuple(self.conflicts) if isinstance(self.conflicts, list) else self.conflicts
        _require(
            isinstance(conflicts, tuple) and all(c in CONFLICT_FIELDS for c in conflicts) and len(set(conflicts)) == len(conflicts),
            f"Column.conflicts names fields among {CONFLICT_FIELDS}",
        )
        object.__setattr__(self, "conflicts", tuple(sorted(conflicts, key=CONFLICT_FIELDS.index)))
        _require(self.added_for is None or self.added_for in ADDED_FOR, f"Column.added_for is one of {ADDED_FOR} or None")
        _require(self.added_for is None or self.name == "GEO_ID", "only GEO_ID is added for geometry")
        _fits_record(
            self,
            [self.name, *(v for v in (self.label, self.concept, self.group, self.attribute_of) if v), *(x for p in self.value_labels for x in p)],
            "Column",
        )

    @property
    def labels(self):
        """The value labels by raw code, as text."""
        return mapping_view(self.value_labels)

    def label_for(self, value: Any) -> Optional[str]:
        """The label of a cell's value, raw or typed.

        Text is looked up exactly, by raw code. A number (not a bool) is
        looked up numerically when the column's effective type is ``int``
        or ``float``: ``0`` finds the label stored under ``"00"``. When
        several raw codes mean the same number (``"0"`` and ``"00"``), their
        label is returned if they agree; if they disagree, the lookup raises
        ``QueryError`` (``query.bad_value``) naming the codes, and the label
        is read by raw code from :attr:`labels` instead. A number in a text
        column, and a value with no label, give ``None``.
        """
        if isinstance(value, str):
            return self.labels.get(value)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if self.effective_type not in ("int", "float"):
            return None
        if self._numeric is None:
            table: dict = {}
            for code, label in self.value_labels:
                number = _code_number(code, self.effective_type)
                if number is not None:
                    table.setdefault(number, []).append((code, label))
            object.__setattr__(self, "_numeric", table)
        found = self._numeric.get(value)
        if not found:
            return None
        labels = {label for _, label in found}
        if len(labels) > 1:
            raise QueryError(
                Issue(
                    code=QUERY_BAD_VALUE,
                    message=f"Codes {', '.join(quoted(c) for c, _ in found)} of column {quoted(self.name)} "
                    f"all mean {quoted(value)} and have different labels; look the label up by code.",
                    value=describe_value(value),
                )
            )
        return found[0][1]

    def to_json(self) -> dict:
        out = {
            "index": self.index,
            "name": self.name,
            "occurrence": self.occurrence,
            "role": self.role,
            "label": self.label,
            "concept": self.concept,
            "group": self.group,
            "declared_type": self.declared_type,
            "effective_type": self.effective_type,
            "attribute_of": self.attribute_of,
            "value_labels": [list(p) for p in self.value_labels],
        }
        if self.conflicts:  # written only when set: only a view's columns have them
            out["conflicts"] = list(self.conflicts)
        if self.added_for is not None:  # written only when set
            out["added_for"] = self.added_for
        return out

    @classmethod
    def from_json(cls, data: Any) -> "Column":
        """Read an untrusted column document: JSON text, bytes or a mapping."""
        from ._json import Reader, load_document

        document = load_document(data, limit_bytes=_RECORD_JSON_BYTES, what="column")
        r = Reader()
        return r.finish(read_column(r, document, ()))


def _check_rows(rows: Any, width: int, what: str) -> None:
    """Every row a tuple as wide as the columns, every cell text, a number
    (not a bool) or None."""
    for row in rows:
        _require(isinstance(row, tuple) and len(row) == width, f"every row of a {what} is a tuple as wide as its columns")
        for cell in row:
            _require(
                cell is None or isinstance(cell, str) or (isinstance(cell, (int, float)) and not isinstance(cell, bool)),
                "a cell is text, a number or None",
            )


def _built(cls: type, values: dict) -> Any:
    """An instance of the frozen record ``cls`` with ``values``, its checks
    skipped: for the engine's own pages, built from storage whose every
    cell was checked when it was stored."""
    out = object.__new__(cls)
    for name, value in values.items():
        object.__setattr__(out, name, value)
    return out


@dataclass(frozen=True, slots=True, kw_only=True)
class Page:
    """Rows ``start`` to ``stop`` (exclusive) of some columns.

    A page a caller constructs is checked cell by cell. A page the engine
    reads from a result is built from storage it checked when it stored it,
    and is not checked again."""

    start: int
    stop: int
    columns: tuple
    rows: tuple

    def __post_init__(self) -> None:
        _require(_is_int(self.start) and _is_int(self.stop) and 0 <= self.start <= self.stop, "Page needs 0 <= start <= stop")
        _require(isinstance(self.columns, tuple) and all(isinstance(c, Column) for c in self.columns), "Page.columns is a tuple of Column")
        _require(isinstance(self.rows, tuple), "Page.rows is a tuple")
        _require(len(self.rows) == self.stop - self.start, "Page holds exactly stop - start rows")
        _check_rows(self.rows, len(self.columns), "page")

    @classmethod
    def _trusted(cls, start: int, stop: int, columns: tuple, rows: tuple) -> "Page":
        """A page built by the engine from its own checked storage: the
        same value, without the checks (private to engines)."""
        return _built(cls, {"start": start, "stop": stop, "columns": columns, "rows": rows})

    def __len__(self) -> int:
        return len(self.rows)


#: The most row positions one read by position takes (:meth:`TableView.take`,
#: :meth:`ResultSet.take`, :meth:`TableView.row_ids_at`,
#: :meth:`ResultSet.geoids_at`), and the most rows one bulk identifier read
#: of a range returns (:meth:`TableView.row_ids`, :meth:`ResultSet.geoids`).
#: More is refused with ``QueryError`` (``query.too_large``) before anything
#: is read.
MAX_POSITIONS = 1 << 20


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionPage:
    """The rows at chosen positions, in the order asked (repeats allowed):
    what :meth:`TableView.take` and :meth:`ResultSet.take` return.

    A sibling of :class:`Page`, which holds a run of consecutive rows and
    could not say which rows a scattered read returned. ``positions`` are
    the row positions asked for, ``rows`` one tuple per position as wide as
    ``columns``. ``present`` has one entry per column: None when no row of
    the view can lack the column (a set's own column, a context column, a
    column every stacked set has), else one bool per row, False where the
    row's set does not have the column, so its ``None`` cell is absent, not
    null (as :meth:`TableView.present` says)."""

    positions: tuple
    columns: tuple
    rows: tuple
    present: tuple

    def __post_init__(self) -> None:
        _require(isinstance(self.positions, tuple) and all(_is_int(p) and p >= 0 for p in self.positions),
                 "PositionPage.positions is a tuple of row positions")
        _require(isinstance(self.columns, tuple) and all(isinstance(c, Column) for c in self.columns),
                 "PositionPage.columns is a tuple of Column")
        _require(isinstance(self.rows, tuple) and len(self.rows) == len(self.positions),
                 "PositionPage holds one row per position")
        _check_rows(self.rows, len(self.columns), "position page")
        _require(isinstance(self.present, tuple) and len(self.present) == len(self.columns),
                 "PositionPage.present has one entry per column")
        for flags in self.present:
            _require(flags is None or (isinstance(flags, tuple) and len(flags) == len(self.positions)
                                       and all(isinstance(f, bool) for f in flags)),
                     "PositionPage.present holds None or one bool per row for each column")

    @classmethod
    def _trusted(cls, positions: tuple, columns: tuple, rows: tuple, present: tuple) -> "PositionPage":
        """Built by the engine from its own checked storage, unchecked
        (private to engines)."""
        return _built(cls, {"positions": positions, "columns": columns, "rows": rows, "present": present})

    def __len__(self) -> int:
        return len(self.rows)


@dataclass(frozen=True, slots=True, kw_only=True)
class OrderKey:
    """One key of :meth:`TableView.order`: a column (by index or name) and
    its direction."""

    column: Any
    descending: bool = False

    def __post_init__(self) -> None:
        _require(isinstance(self.column, str) or _is_int(self.column), "OrderKey.column is a column index or name")
        _require(isinstance(self.descending, bool), "OrderKey.descending is True or False")


def _bounds(value: Any, what: str) -> tuple:
    value = tuple(value)
    _require(len(value) == 4, f"{what} is (min x, min y, max x, max y)")
    _require(
        all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in value),
        f"{what} holds finite numbers",
    )
    value = tuple(float(v) for v in value)
    _require(value[0] <= value[2] and value[1] <= value[3], f"{what} has min <= max")
    return value


#: The longest geometry one feature holds, as text (a detailed county
#: boundary takes a few megabytes).
MAX_GEOJSON_CHARS = 16 * 1024 * 1024
#: The geometry types a boundary may have.
BOUNDARY_TYPES = ("Polygon", "MultiPolygon")
#: A closed ring has at least this many positions (its first repeated last).
MIN_RING_POSITIONS = 4


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a finite number")


def _coordinate(value: Any) -> Optional[float]:
    """A coordinate as a finite float, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def boundary_rings(obj: Any) -> Any:
    """The rings of a parsed boundary, each a list of ``(x, y, ...)``
    tuples of finite floats; or, when ``obj`` is not a boundary, the reason
    (a string). **The one rule for a boundary**, used by :class:`Feature`
    and by every engine's reply checks: a ``Polygon`` or ``MultiPolygon``
    whose every ring holds at least :data:`MIN_RING_POSITIONS` positions and
    is closed, every coordinate a finite number. Every level is checked for
    its type before it is used, so no JSON-shaped input raises."""
    if not isinstance(obj, dict):
        return "a geometry is a JSON object"
    kind = obj.get("type")
    if not isinstance(kind, str) or kind not in BOUNDARY_TYPES:
        return "a boundary is a Polygon or a MultiPolygon"
    coordinates = obj.get("coordinates")
    polygons = [coordinates] if kind == "Polygon" else coordinates
    if not isinstance(polygons, list) or not polygons:
        return "a MultiPolygon holds at least one polygon"
    rings = []
    for polygon in polygons:
        if not isinstance(polygon, list) or not polygon:
            return "a polygon holds at least one ring"
        for ring in polygon:
            if not isinstance(ring, list) or len(ring) < MIN_RING_POSITIONS:
                return f"a ring holds at least {MIN_RING_POSITIONS} positions"
            points = []
            for position in ring:
                if not isinstance(position, list) or len(position) < 2:
                    return "a position is two or more numbers"
                values = tuple(_coordinate(v) for v in position)
                if any(v is None for v in values):
                    return "a coordinate is not a finite number"
                points.append(values)
            if points[0] != points[-1]:
                return "a ring is not closed"
            rings.append(points)
    return rings


def parse_boundary(text: Any) -> Any:
    """GeoJSON text as the rings of a boundary (:func:`boundary_rings`), or
    the reason it is not one. Never raises."""
    if not isinstance(text, str) or not text:
        return "the geometry is empty"
    if len(text) > MAX_GEOJSON_CHARS:
        return "the geometry is too large"
    try:
        obj = json.loads(text, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return "not well-formed JSON"
    if obj is None:
        return "the geometry is null"
    return boundary_rings(obj)


def geojson_problem(text: Any) -> Optional[str]:
    """Why ``text`` is not a boundary (:func:`boundary_rings`), or None when
    it is. Never raises, for any input; linear in the text."""
    rings = parse_boundary(text)
    return rings if isinstance(rings, str) else None


def boundary_bounds(rings: list) -> tuple:
    """``(min x, min y, max x, max y)`` of the rings of a boundary, as
    floats: the one way a feature's bounds are computed."""
    xs = [p[0] for ring in rings for p in ring]
    ys = [p[1] for ring in rings for p in ring]
    return (float(min(xs)), float(min(ys)), float(max(xs)), float(max(ys)))


@dataclass(frozen=True, slots=True, kw_only=True)
class Feature:
    """One boundary: its identifier, its geometry as GeoJSON text (EPSG:4326,
    longitude then latitude) and its bounds. The geometry follows the one
    rule for a boundary (:func:`boundary_rings`): anything else raises
    ``ValueError``.

    **The bounds are computed from the rings** (:func:`boundary_bounds`, the
    one function the reply checks and the saved-result loader use too).
    ``bounds`` may be left out; a value given is checked for its shape (four
    finite numbers, min <= max) and the computed bounds are kept. The
    loader refuses a saved feature whose stored bounds differ from its
    rings'."""

    geoid: str
    geojson: str
    bounds: Optional[tuple] = None

    def __post_init__(self) -> None:
        _require(is_utf8_text(self.geoid) and self.geoid != "", "Feature.geoid is non-empty text")
        _require(is_utf8_text(self.geojson) and self.geojson != "", "Feature.geojson is non-empty text")
        _require(len(self.geojson) <= MAX_GEOJSON_CHARS, f"Feature.geojson is at most {MAX_GEOJSON_CHARS:,} characters")
        rings = parse_boundary(self.geojson)
        if isinstance(rings, str):
            # :func:`geojson_problem` is the judge of a boundary and gives
            # the reason (the text is parsed a second time only when it is
            # refused).
            problem = geojson_problem(self.geojson)
            _require(problem is None, f"Feature.geojson is a boundary: {problem}")
        given = None if self.bounds is None else _bounds(self.bounds, "Feature.bounds")
        computed = boundary_bounds(rings) if not isinstance(rings, str) else given
        _require(computed is not None, "Feature.bounds cannot be computed from the geometry")
        object.__setattr__(self, "bounds", computed)

    def geometry(self) -> Any:
        """A fresh, parsed copy of the geometry object."""
        return json.loads(self.geojson)


@dataclass(frozen=True, slots=True, kw_only=True)
class FailureRecord(Mapping):
    """A recorded failure. Frozen, and also a read-only mapping with 0.9.0's
    keys (``stage``, ``kind``, ``url``, ``params``, ``status``, ``reason``,
    ``product``, ``vintage``, ``sumlev``) and new ones (``level``,
    ``work_id``, ``attempts``, ``retryable``); ``target_index`` and
    ``partition_ids`` are attributes only, so the mapping keeps the keys code written for
    0.9.0 expects.

    As a mapping, ``product`` is ``"acs/acs5@2023"`` and ``vintage`` an
    ``int``. ``url`` never has a query string and ``params`` never holds a
    key.

    **What it bears on.** ``target_index`` is the index of the result set it
    bears on and ``partition_ids`` the ids of the ledger partitions (where it has
    them: a planning failure of a whole query has neither), so a front end
    can address the rows, the retry selector and the map to it.

    **How many a result carries** (the one rule, implemented by
    :func:`cendat.contracts.coverage.failure_records`): one record per work
    item that ended unresolved, is the latest work of its kind (data,
    discovery or geometry) for some partition it serves, and bears on a
    partition still unresolved; one per unresolved leaf partition that no
    such record covers; and one geometry summary per target whose rows
    lack boundaries (``geometry_unsupported`` when no layer has them, else
    ``incomplete_geometry``). Attempts that failed before a later success are
    history, kept in the coverage's work records, and are not failures: a
    complete result has none. Order: stage (planning, discovery, data,
    geometry), then plan order.
    """

    stage: str
    kind: str
    reason: str
    url: Optional[str] = None
    params: tuple = ()
    status: Optional[int] = None
    product: Optional[ProductRef] = None
    level: Optional[LevelRef] = None
    work_id: Optional[str] = None
    attempts: int = 0
    retryable: bool = False
    #: Where the work's own kind summarizes (a lookup that failed is
    #: ``lookup_failed``, a confirmation ``code_unconfirmed``, work not
    #: attempted ``not_attempted``), the kind of the failure that caused it,
    #: such as ``invalid_key`` when the API refused the key; None otherwise.
    cause: Optional[str] = None
    #: The result set it bears on, where it has one.
    target_index: Optional[int] = None
    #: The ledger partitions it bears on, where it has them.
    partition_ids: tuple = ()
    #: For work a limit stopped (``limit_exceeded``), the limit's name: a
    #: setting of ``Budgets`` (``attempts``, ``partitions``, ``work``,
    #: ``rows``, ``features``, ``reply_bytes``, ``bytes_in_flight``,
    #: ``retained_bytes``), ``expansion`` (the allowance of work a planned
    #: item may add at run time) or ``planned_sends`` (the ceiling on sends
    #: its plan states); None otherwise. An attribute only, like
    #: ``target_index``.
    limit: Optional[str] = None

    def __post_init__(self) -> None:
        _require(self.target_index is None or (_is_int(self.target_index) and self.target_index >= 0),
                 "FailureRecord.target_index is a set index or None")
        partitions = tuple(self.partition_ids) if isinstance(self.partition_ids, list) else self.partition_ids
        _require(
            isinstance(partitions, tuple) and all(isinstance(p, str) and PARTITION_ID_RE.fullmatch(p) for p in partitions)
            and len(set(partitions)) == len(partitions),
            "FailureRecord.partition_ids holds partition ids, each once",
        )
        object.__setattr__(self, "partition_ids", partitions)
        _require(self.stage in FAILURE_STAGES, f"FailureRecord.stage is one of {FAILURE_STAGES}")
        _require(self.kind in FAILURE_KINDS, "FailureRecord.kind is a known failure kind")
        _require(is_utf8_text(self.reason), "FailureRecord.reason is text")
        if self.url is not None:
            _require(is_utf8_text(self.url), "FailureRecord.url is text")
            _require("?" not in self.url and "#" not in self.url, "FailureRecord.url has no query string")
        params = self.params
        if isinstance(params, Mapping):
            params = tuple(params.items())
        params = tuple(sorted(tuple(p) for p in params))
        _require(all(len(p) == 2 and all(is_utf8_text(x) for x in p) for p in params), "FailureRecord.params holds (name, text) pairs")
        _require(len({k for k, _ in params}) == len(params), "FailureRecord.params names each parameter once")
        _require(all(k.strip().lower() != "key" for k, _ in params), "FailureRecord.params never holds a key")
        _require(self.status is None or _is_int(self.status), "FailureRecord.status is an int or None")
        _require(self.product is None or isinstance(self.product, ProductRef), "FailureRecord.product is a ProductRef or None")
        _require(self.level is None or isinstance(self.level, LevelRef), "FailureRecord.level is a LevelRef or None")
        _require(self.work_id is None or (isinstance(self.work_id, str) and WORK_ID_RE.fullmatch(self.work_id) is not None), "FailureRecord.work_id is a work id or None")
        _require(_is_int(self.attempts) and self.attempts >= 0, "FailureRecord.attempts is a non-negative int")
        _require(isinstance(self.retryable, bool), "FailureRecord.retryable is a bool")
        _require(self.cause is None or self.cause in FAILURE_KINDS, "FailureRecord.cause is a failure kind or None")
        _require(self.limit is None or (isinstance(self.limit, str) and self.limit in LIMIT_NAMES),
                 "FailureRecord.limit is the name of a limit or None")
        object.__setattr__(self, "params", params)
        _fits_record(self, [self.reason, self.url or "", *(x for p in params for x in p)], "FailureRecord")

    def __getitem__(self, key: str) -> Any:
        if key == "product":
            return None if self.product is None else str(self.product)
        if key == "vintage":
            return None if self.product is None else self.product.vintage
        if key == "sumlev":
            return None if self.level is None else self.level.sumlev
        if key == "level":
            return None if self.level is None else self.level.name
        if key == "params":
            return mapping_view(self.params)
        if key in FAILURE_KEYS:
            return getattr(self, key)
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(FAILURE_KEYS)

    def __len__(self) -> int:
        return len(FAILURE_KEYS)

    def sort_key(self, plan_order: int = 0) -> tuple:
        """Stage order (planning, discovery, data, geometry), then plan order."""
        return (FAILURE_STAGES.index(self.stage), plan_order)

    def to_json(self) -> dict:
        return {
            "stage": self.stage,
            "kind": self.kind,
            "reason": self.reason,
            "url": self.url,
            "params": [list(p) for p in self.params],
            "status": self.status,
            "product": None if self.product is None else self.product.to_json(),
            "level": None if self.level is None else self.level.to_json(),
            "work_id": self.work_id,
            "attempts": self.attempts,
            "retryable": self.retryable,
            **({"cause": self.cause} if self.cause is not None else {}),  # written only when set
            **({"target_index": self.target_index} if self.target_index is not None else {}),
            **({"partition_ids": list(self.partition_ids)} if self.partition_ids else {}),
            **({"limit": self.limit} if self.limit is not None else {}),  # written only when set
        }

    @classmethod
    def from_json(cls, data: Any) -> "FailureRecord":
        """Read an untrusted failure document: JSON text, bytes or a mapping."""
        from ._json import Reader, load_document

        document = load_document(data, limit_bytes=_RECORD_JSON_BYTES, what="failure record")
        r = Reader()
        return r.finish(read_failure(r, document, ()))


@dataclass(frozen=True, slots=True, kw_only=True)
class ArchiveInfo:
    """What an archive's manifest says, and what was measured on disk.

    Read from the manifest and **not verified** (no checksum is computed):
    ``schema``, ``query``, ``created_at``, ``n_rows``, ``n_features``,
    ``complete`` and ``declared_bytes`` (the manifest's size plus the
    lengths its inventory declares). Measured on disk: ``bytes_on_disk``
    (the manifest and the inventory's files only, whatever else the folder
    holds), and the comparison of the inventory with the folder:
    ``missing_files`` (listed, absent or not a plain file), ``resized_files``
    (listed, with another length), ``unlisted_files`` (present, not listed;
    a folder counts as one entry) and ``inventory_matches`` (none of the
    three). ``load_result`` verifies everything.
    """

    path: str
    schema: int
    query: Any
    created_at: datetime
    n_rows: int
    n_features: int
    bytes_on_disk: int
    complete: bool
    #: Temporary or set-aside folders a save left beside the archive (an
    #: interrupted save); ``load_result`` ignores them.
    leftovers: tuple = ()
    declared_bytes: int = 0
    inventory_matches: bool = True
    missing_files: tuple = ()
    resized_files: tuple = ()
    unlisted_files: tuple = ()
    #: A front end's own files in the folder's ``app/``, as the inventory
    #: lists them: ``(name, bytes)`` pairs.
    app_files: tuple = ()

    def __post_init__(self) -> None:
        from .query import Query

        _require(isinstance(self.path, str) and self.path != "", "ArchiveInfo.path is non-empty text")
        _require(_is_int(self.schema) and self.schema >= 1, "ArchiveInfo.schema is a positive int")
        _require(isinstance(self.query, Query), "ArchiveInfo.query is a Query")
        _require(
            isinstance(self.created_at, datetime) and self.created_at.utcoffset() == timedelta(0),
            "ArchiveInfo.created_at is a UTC datetime",
        )
        for name in ("n_rows", "n_features", "bytes_on_disk", "declared_bytes"):
            _require(_is_int(getattr(self, name)) and getattr(self, name) >= 0, f"ArchiveInfo.{name} is a non-negative int")
        _require(isinstance(self.complete, bool), "ArchiveInfo.complete is a bool")
        _require(isinstance(self.inventory_matches, bool), "ArchiveInfo.inventory_matches is a bool")
        for name in ("leftovers", "missing_files", "resized_files", "unlisted_files"):
            paths = tuple(getattr(self, name)) if isinstance(getattr(self, name), list) else getattr(self, name)
            _require(isinstance(paths, tuple) and all(isinstance(x, str) for x in paths), f"ArchiveInfo.{name} holds paths")
            object.__setattr__(self, name, paths)
        apps = tuple(tuple(p) for p in self.app_files) if isinstance(self.app_files, (list, tuple)) else self.app_files
        _require(
            isinstance(apps, tuple) and all(len(p) == 2 and isinstance(p[0], str) and _is_int(p[1]) and p[1] >= 0 for p in apps),
            "ArchiveInfo.app_files holds (name, bytes) pairs",
        )
        object.__setattr__(self, "app_files", apps)
        _require(
            self.inventory_matches == (not (self.missing_files or self.resized_files or self.unlisted_files)),
            "ArchiveInfo.inventory_matches is true exactly when no file is missing, resized or unlisted",
        )


# --------------------------------------------------------------------------
# Reading JSON
# --------------------------------------------------------------------------

#: The largest single column or failure document ``from_json`` reads; the
#: constructors refuse a record whose JSON would be larger.
MAX_RECORD_JSON_BYTES = 16 * 1024 * 1024
_RECORD_JSON_BYTES = MAX_RECORD_JSON_BYTES


#: The fields a column document must have (``conflicts`` is written only
#: when set, so it may be left out).
COLUMN_FIELDS = (
    "index", "name", "occurrence", "role", "label", "concept", "group",
    "declared_type", "effective_type", "attribute_of", "value_labels",
)  # fmt: skip
#: The fields a failure document must have (``cause``, ``target_index``,
#: ``partition_ids`` and ``limit`` are written only when set, so they may be
#: left out).
FAILURE_FIELDS = (
    "stage", "kind", "reason", "url", "params", "status", "product", "level", "work_id", "attempts", "retryable",
)  # fmt: skip
FAILURE_OPTIONAL_FIELDS = ("cause", "target_index", "partition_ids", "limit")


def _read_pairs(r: Any, value: Any, path: tuple) -> Any:
    def pair(v: Any, p: tuple) -> Any:
        if not isinstance(v, list) or len(v) != 2:
            return r.fail(p, "A pair is [text, text].")
        a = r.text(v[0], p + (0,))
        b = r.text(v[1], p + (1,))
        from ._json import BAD

        return BAD if BAD in (a, b) else (a, b)

    return r.array(value, path, pair)


def read_column(r: Any, value: Any, path: tuple) -> Any:
    """Read a :class:`Column` from parsed, untrusted JSON with a
    :class:`~._json.Reader`."""
    from ._json import BAD

    o = r.obj(value, path, COLUMN_FIELDS, ("conflicts", "added_for"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Column,
        index=r.integer(o["index"], path + ("index",)),
        name=r.text(o["name"], path + ("name",)),
        occurrence=r.integer(o["occurrence"], path + ("occurrence",)),
        role=r.text(o["role"], path + ("role",)),
        label=r.text(o["label"], path + ("label",), nullable=True),
        concept=r.text(o["concept"], path + ("concept",), nullable=True),
        group=r.text(o["group"], path + ("group",), nullable=True),
        declared_type=r.text(o["declared_type"], path + ("declared_type",), nullable=True),
        effective_type=r.text(o["effective_type"], path + ("effective_type",)),
        attribute_of=r.text(o["attribute_of"], path + ("attribute_of",), nullable=True),
        value_labels=_read_pairs(r, o["value_labels"], path + ("value_labels",)),
        conflicts=r.array(o.get("conflicts", []), path + ("conflicts",), r.text),
        added_for=r.text(o.get("added_for"), path + ("added_for",), nullable=True),
    )


def read_failure(r: Any, value: Any, path: tuple) -> Any:
    """Read a :class:`FailureRecord` from parsed, untrusted JSON with a
    :class:`~._json.Reader`."""
    from ._json import BAD
    from .query import read_level, read_product

    o = r.obj(value, path, FAILURE_FIELDS, FAILURE_OPTIONAL_FIELDS)
    if o is BAD:
        return BAD
    product = o["product"]
    level = o["level"]
    return r.build(
        path,
        FailureRecord,
        stage=r.text(o["stage"], path + ("stage",)),
        kind=r.text(o["kind"], path + ("kind",)),
        reason=r.text(o["reason"], path + ("reason",)),
        url=r.text(o["url"], path + ("url",), nullable=True),
        params=_read_pairs(r, o["params"], path + ("params",)),
        status=r.integer(o["status"], path + ("status",), nullable=True),
        product=None if product is None else read_product(r, product, path + ("product",)),
        level=None if level is None else read_level(r, level, path + ("level",)),
        work_id=r.text(o["work_id"], path + ("work_id",), nullable=True),
        attempts=r.integer(o["attempts"], path + ("attempts",)),
        retryable=r.boolean(o["retryable"], path + ("retryable",)),
        cause=r.text(o.get("cause"), path + ("cause",), nullable=True),
        target_index=r.integer(o.get("target_index"), path + ("target_index",), nullable=True),
        partition_ids=r.array(o.get("partition_ids", []), path + ("partition_ids",), r.text),
        limit=r.text(o.get("limit"), path + ("limit",), nullable=True),
    )


# --------------------------------------------------------------------------
# Interfaces
# --------------------------------------------------------------------------


@runtime_checkable
class GeometrySet(Protocol):
    """The boundaries of one result set, indexed by row identifier."""

    @property
    def crs(self) -> str: ...

    @property
    def n_features(self) -> int: ...

    @property
    def matched_rows(self) -> int: ...

    @property
    def unmatched_rows(self) -> int: ...

    @property
    def bounds(self) -> Optional[tuple]:
        """``(min x, min y, max x, max y)`` of the features some row uses (the
        union of their bounds), or None when there are none."""
        ...

    def feature(self, geoid: str) -> Optional[Feature]:
        """A single lookup admitted before close finishes."""
        ...

    def features(self) -> Iterator[Feature]:
        """Yield only features some row uses. Close refuses the next step."""
        ...

    def rows(self, geoid: str) -> tuple:
        """The rows of the set that carry this identifier."""
        ...


@runtime_checkable
class Fragment(Protocol):
    """A reply that arrived but could not be joined with its sibling chunks.
    Kept for inspection and retry; never part of rows, views or exports.
    ``id`` is stable across saving and loading; a join names the kept
    fragments it combines by these ids."""

    @property
    def id(self) -> str: ...

    @property
    def work_id(self) -> str: ...

    @property
    def partition(self) -> str: ...

    @property
    def columns(self) -> tuple: ...

    @property
    def n_rows(self) -> int: ...

    def page(self, start: int, stop: int) -> Page: ...


@runtime_checkable
class TableView(ViewExports, Protocol):
    """Several result sets read as one table, without building a frame.

    This is the whole interface a front end may use on a view, statically
    and at run time: the members below and the records and CSV of its rows
    (:class:`~.convert.ViewExports`), which it includes. An ``isinstance``
    check against it asks for every one of them.

    Columns are the context columns ``product``, ``vintage``, ``sumlev`` and
    ``desc``, then the union of the sets' columns in first-seen order.
    """

    @property
    def columns(self) -> tuple: ...

    @property
    def n_rows(self) -> int: ...

    @property
    def set_indices(self) -> tuple:
        """The result sets the view stacks, by index in the result, in order."""
        ...

    @property
    def set_states(self) -> tuple:
        """The state of each stacked set (``data``, ``empty``, ``partial`` or
        ``unresolved``), in the order of :attr:`set_indices`."""
        ...

    @property
    def unlearned_sets(self) -> tuple:
        """The stacked sets whose schema was never learned: they contribute no
        rows (a set with a schema and no rows is not listed)."""
        ...

    def page(self, start: int, stop: int, *, columns: Optional[Sequence] = None, typed: bool = False) -> Page: ...

    def column(self, which: Any, start: int = 0, stop: Optional[int] = None, *, typed: bool = False) -> tuple: ...

    def batches(self, size: int = 10_000, *, columns: Optional[Sequence] = None, typed: bool = False) -> Iterator[Page]:
        """Yield one page per step. Close refuses the next page."""
        ...

    def row_id(self, row: int) -> tuple:
        """``(set index, row index within the set)``."""
        ...

    def column_sources(self, which: Any) -> tuple:
        """For a data column of the view, ``(set index, that set's own
        column or None)`` per stacked set: None where the set lacks the
        column, so its cells there are absent, not null."""
        ...

    def present(self, which: Any, start: int = 0, stop: Optional[int] = None) -> tuple:
        """Per row, whether the row's set has the column: a ``None`` cell
        where this is False is an absent column, not a null value."""
        ...

    def take(self, positions: Sequence, *, columns: Optional[Sequence] = None, typed: bool = False) -> PositionPage:
        """The rows at ``positions`` (any order, repeats allowed), in that
        order, in one read: a :class:`PositionPage` that also says, for each
        column some row may lack, which returned cells are present.
        ``columns`` and ``typed`` are as for :meth:`page`. At most
        :data:`MAX_POSITIONS` positions (``query.too_large``); a position
        outside the view is ``query.bad_value``. A bounded read: it
        finishes if it began before ``close()``, and is refused after."""
        ...

    def order(self, keys: Sequence, *, rows: Optional[Sequence] = None, cancel: Any = None, progress: Any = None) -> Any:
        """The positions of the view's rows (or of ``rows``, positions of the
        view) ordered by ``keys``, as an ``array`` of unsigned integers
        (``"I"``, 4 bytes a row; ``"Q"`` for a view of 2**32 rows or more).

        Each key is an :class:`OrderKey` or a column (index or name,
        ascending); the first key is the most significant. Numbers compare
        as numbers and text as text (by code point); the order is stable
        (rows that compare equal keep the order of ``rows``, the view's
        order by default); null cells come after every value and absent
        cells (a set without the column) after the nulls, whichever the
        direction.

        Done in steps of a bounded number of rows: between steps
        ``cancel`` (anything with ``cancelled``) is checked, and a cancel
        raises ``OperationCancelled`` (``operation.cancelled``); and
        ``progress(done, total)`` is called on the calling thread at most
        about 20 times a second, ``done`` and ``total`` counting row-steps
        (each key reads every row of the view once and moves each row to
        order twice); an exception from it ends the ordering and is raised.
        An iteration under the result's rules: a ``close()`` stops it at
        its next step with ``RunStateError``, and it is refused after.
        What it builds while it runs is counted in the result's
        ``held_bytes``; the array returned is the caller's and is not."""
        ...

    def row_ids(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        """:meth:`row_id` of each row from ``start`` to ``stop`` (clipped as
        :meth:`page` clips), in order: at most :data:`MAX_POSITIONS` rows. A
        bounded read."""
        ...

    def row_ids_at(self, positions: Sequence) -> tuple:
        """:meth:`row_id` of each of ``positions``, in order (repeats
        allowed); at most :data:`MAX_POSITIONS`. A bounded read."""
        ...


@runtime_checkable
class ResultSet(Protocol):
    """The rows answering one target."""

    @property
    def target(self) -> "Target": ...

    @property
    def columns(self) -> Optional[tuple]: ...

    @property
    def n_rows(self) -> int: ...

    @property
    def fragments(self) -> tuple: ...

    @property
    def state(self) -> str: ...

    @property
    def geometry(self) -> Optional[GeometrySet]: ...

    @property
    def schema_learned(self) -> bool:
        """False only when the set's columns were never learned (``columns`` is
        None and reading raises); a learned schema with no rows is True with
        ``n_rows == 0``."""
        ...

    def geoid(self, row: int) -> Optional[str]: ...

    def geoids(self, start: int = 0, stop: Optional[int] = None) -> tuple:
        """:meth:`geoid` of each row from ``start`` to ``stop`` (clipped as
        :meth:`page` clips), in order: at most :data:`MAX_POSITIONS` rows. A
        bounded read."""
        ...

    def geoids_at(self, positions: Sequence) -> tuple:
        """:meth:`geoid` of each of ``positions``, in order (repeats
        allowed); at most :data:`MAX_POSITIONS`. A bounded read."""
        ...

    def page(self, start: int, stop: int, *, columns: Optional[Sequence] = None, typed: bool = False) -> Page: ...

    def take(self, positions: Sequence, *, columns: Optional[Sequence] = None, typed: bool = False) -> PositionPage:
        """The rows at ``positions``, in that order, in one read (see
        :meth:`TableView.take`); every column of a set is its own, so each
        entry of ``present`` is None."""
        ...

    def column(self, which: Any, start: int = 0, stop: Optional[int] = None, *, typed: bool = False) -> tuple: ...

    def batches(self, size: int = 10_000, *, columns: Optional[Sequence] = None, typed: bool = False) -> Iterator[Page]:
        """Yield one page per step. Close refuses the next page."""
        ...


@runtime_checkable
class Result(ResultExports, Protocol):
    """What a run returns: one set per query target, with its coverage.

    A read with one answer (a page, column, feature or boundary lookup)
    admitted before close finishes. Its storage stays live until the last
    reader and retry lease finish. New reads after close raise
    :class:`RunStateError` even while that storage remains. Iterators read
    one step at a time. Close refuses the next set, batch, feature or
    record, including buffered records. A CSV export stops at the next row
    without publishing a partial file. Counts, schema and history remain
    available after close.

    This is the whole interface a front end may use on a result, statically
    and at run time: the members below, the exports and conversions of
    :class:`~.convert.ResultExports` (records, CSV, data frames,
    tabulation), which it includes, the planner policy the result was made
    under (:attr:`policy`, read-only), whether it has been closed
    (:attr:`closed`), the storage counted against its budget
    (:attr:`retained_bytes`) and its estimated memory use (:attr:`held_bytes`).
    An ``isinstance`` check against it asks for every one of them. What
    else an engine's result offers is the engine's own."""

    @property
    def run_id(self) -> str: ...

    @property
    def parent_run_id(self) -> Optional[str]: ...

    @property
    def query(self) -> "Query": ...

    @property
    def plan_digest(self) -> Optional[str]: ...

    @property
    def catalog_generation(self) -> int: ...

    @property
    def started_at(self) -> datetime: ...

    @property
    def finished_at(self) -> datetime: ...

    @property
    def sets(self) -> tuple: ...

    @property
    def coverage(self) -> "Coverage": ...

    @property
    def policy_version(self) -> int:
        """What made the result: a retry by a different planner policy or
        capability map is refused."""
        ...

    @property
    def capability_version(self) -> int: ...

    @property
    def complete(self) -> bool: ...

    @property
    def data_complete(self) -> bool: ...

    @property
    def failures(self) -> tuple: ...

    @property
    def notices(self) -> tuple: ...

    @property
    def column_names(self) -> tuple: ...

    @property
    def policy(self) -> "PlanPolicy":
        """The planner policy the result's plan was made under; its version
        is :attr:`policy_version`. A retry keeps it unless given another."""
        ...

    @property
    def closed(self) -> bool:
        """Whether :meth:`close` has been called: reading rows, exporting
        and retrying then raise ``RunStateError``."""
        ...

    @property
    def retained_bytes(self) -> int:
        """Bytes of storage subject to the run's ``retained_bytes`` budget,
        including rows shared with another result, fragments and boundaries.
        Readable after close and zero once that storage has been released."""
        ...

    @property
    def held_bytes(self) -> int:
        """Estimated bytes held by this result. This includes retained rows,
        fragments and boundaries, the query, policy, resolution, coverage,
        work history, failures, notices, column metadata and value labels.
        Text is measured by length and character width, including failure
        reasons and diagnostic values. Records and container slots use
        estimates. Lazy boundary and partition indexes count once built,
        including every reference to a piece.

        Each result counts shared storage in full, including rows shared
        with a retry. Closing one result may free less. Metadata still
        accessible after storage is released remains in the estimate."""
        ...

    def raise_for_incomplete(self, *, geometry: bool = True) -> "Result": ...

    def retry_eligibility(self) -> Any:
        """Whether a retry can help, for each unresolved partition and for
        the whole result (a :class:`~.retry.RetryEligibility`)."""
        ...

    def __len__(self) -> int: ...

    def __getitem__(self, i: int) -> ResultSet: ...

    def __iter__(self) -> Iterator[ResultSet]:
        """Yield sets in query order. Close refuses the next set."""
        ...

    def view(self, sets: Optional[Sequence[int]] = None) -> TableView: ...

    def save(self, folder: Any, *, overwrite: bool = False, app_files: Optional[Mapping] = None, cancel: Any = None,
             progress: Any = None) -> ArchiveInfo:
        """Save the result to ``folder``; ``app_files`` (``{name: bytes}``)
        are a front end's own files, kept in the folder's ``app/``, never
        interpreted and never searched for a key by the library. Closing
        during feature output stops the next feature with ``RunStateError``
        and leaves no partial archive.

        ``cancel`` (anything with ``cancelled``) is checked at least every
        50 ms of work until the archive is put in place; a cancel raises
        ``OperationCancelled`` and leaves ``folder`` exactly as it was (no
        partial folder; an existing archive not replaced).
        ``progress(done, total)`` is called on the calling thread, at most
        about 20 times a second and once at the end with ``done ==
        total``, in bytes: the archive's estimated size, counted once as
        its rows are checked and once as it is written. An exception from
        ``progress`` ends the save as a cancel does, and is raised."""
        ...

    def estimate_archive_bytes(self) -> int:
        """An admitted size estimate finishes even if close begins meanwhile."""
        ...

    def close(self) -> None: ...


def _annotate_values(*protocols: type) -> None:
    """List every value a protocol declares as a read-only property in its
    annotations too, with the property's return type: earlier versions
    declared these values as annotated attributes, and code that reads a
    protocol's annotations (as some introspection does) still finds them.
    A type checker reads the properties."""
    for protocol in protocols:
        annotations = dict(protocol.__dict__.get("__annotations__", {}))
        for name, value in vars(protocol).items():
            if isinstance(value, property) and value.fget is not None and name not in annotations:
                annotations[name] = value.fget.__annotations__.get("return", Any)
        protocol.__annotations__ = annotations


_annotate_values(GeometrySet, Fragment, TableView, ResultSet, Result)
