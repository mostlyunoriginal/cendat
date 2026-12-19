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
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Iterator, Optional, Protocol, Sequence, runtime_checkable

from .errors import FAILURE_KINDS
from .ids import WORK_ID_RE, LevelRef, ProductRef, mapping_view

if TYPE_CHECKING:  # pragma: no cover
    from .coverage import Coverage
    from .errors import Issue
    from .query import Query, Target

#: ``context`` marks the columns a combined view adds before the data
#: columns: ``product``, ``vintage``, ``sumlev`` and ``desc``.
COLUMN_ROLES = ("geography", "measure", "name", "geoid", "context")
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


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _labels(value: Any, what: str) -> tuple:
    if isinstance(value, Mapping):
        value = tuple(value.items())
    value = tuple(sorted(tuple(p) for p in value))
    _require(
        all(len(p) == 2 and all(isinstance(x, str) for x in p) for p in value),
        f"{what} holds (code, label) text pairs",
    )
    _require(len({k for k, _ in value}) == len(value), f"{what} has duplicate codes")
    return value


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

    def __post_init__(self) -> None:
        _require(_is_int(self.index) and self.index >= 0, "Column.index is a non-negative int")
        _require(isinstance(self.name, str) and self.name != "", "Column.name is non-empty text")
        _require(_is_int(self.occurrence) and self.occurrence >= 1, "Column.occurrence is 1 or more")
        _require(self.role in COLUMN_ROLES, f"Column.role is one of {COLUMN_ROLES}")
        for field in ("label", "concept", "group", "attribute_of"):
            value = getattr(self, field)
            _require(value is None or isinstance(value, str), f"Column.{field} is text or None")
        _require(self.declared_type is None or self.declared_type in DECLARED_TYPES, "Column.declared_type is int, float, string or None")
        _require(self.effective_type in DECLARED_TYPES, "Column.effective_type is int, float or string")
        _require(
            self.role in ("measure", "context") or self.effective_type == "string",
            "geography codes, NAME and GEO_ID are always text",
        )
        object.__setattr__(self, "value_labels", _labels(self.value_labels, "Column.value_labels"))

    @property
    def labels(self):
        return mapping_view(self.value_labels)

    def to_json(self) -> dict:
        return {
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

    @classmethod
    def from_json(cls, data: Any) -> "Column":
        """Read an untrusted column document: JSON text, bytes or a mapping."""
        from ._json import Reader, load_document

        document = load_document(data, limit_bytes=_RECORD_JSON_BYTES, what="column")
        r = Reader()
        return r.finish(read_column(r, document, ()))


@dataclass(frozen=True, slots=True, kw_only=True)
class Page:
    """Rows ``start`` to ``stop`` (exclusive) of some columns."""

    start: int
    stop: int
    columns: tuple
    rows: tuple

    def __post_init__(self) -> None:
        _require(_is_int(self.start) and _is_int(self.stop) and 0 <= self.start <= self.stop, "Page needs 0 <= start <= stop")
        _require(isinstance(self.columns, tuple) and all(isinstance(c, Column) for c in self.columns), "Page.columns is a tuple of Column")
        _require(isinstance(self.rows, tuple), "Page.rows is a tuple")
        _require(len(self.rows) == self.stop - self.start, "Page holds exactly stop - start rows")
        width = len(self.columns)
        for row in self.rows:
            _require(isinstance(row, tuple) and len(row) == width, "every row of a page is a tuple as wide as its columns")
            for cell in row:
                _require(
                    cell is None or isinstance(cell, str) or (isinstance(cell, (int, float)) and not isinstance(cell, bool)),
                    "a cell is text, a number or None",
                )

    def __len__(self) -> int:
        return len(self.rows)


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


@dataclass(frozen=True, slots=True, kw_only=True)
class Feature:
    """One boundary: its identifier, its geometry as GeoJSON text (EPSG:4326,
    longitude then latitude) and its bounds."""

    geoid: str
    geojson: str
    bounds: tuple

    def __post_init__(self) -> None:
        _require(isinstance(self.geoid, str) and self.geoid != "", "Feature.geoid is non-empty text")
        _require(isinstance(self.geojson, str) and self.geojson != "", "Feature.geojson is non-empty text")
        object.__setattr__(self, "bounds", _bounds(self.bounds, "Feature.bounds"))

    def geometry(self) -> Any:
        """A fresh, parsed copy of the geometry object."""
        return json.loads(self.geojson)


@dataclass(frozen=True, slots=True, kw_only=True)
class FailureRecord(Mapping):
    """A recorded failure. Frozen, and also a read-only mapping with 0.9.0's
    keys (``stage``, ``kind``, ``url``, ``params``, ``status``, ``reason``,
    ``product``, ``vintage``, ``sumlev``) and new ones (``level``,
    ``work_id``, ``attempts``, ``retryable``).

    As a mapping, ``product`` is ``"acs/acs5@2023"`` and ``vintage`` an
    ``int``. ``url`` never has a query string and ``params`` never holds a
    key.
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

    def __post_init__(self) -> None:
        _require(self.stage in FAILURE_STAGES, f"FailureRecord.stage is one of {FAILURE_STAGES}")
        _require(self.kind in FAILURE_KINDS, "FailureRecord.kind is a known failure kind")
        _require(isinstance(self.reason, str), "FailureRecord.reason is text")
        if self.url is not None:
            _require(isinstance(self.url, str), "FailureRecord.url is text")
            _require("?" not in self.url and "#" not in self.url, "FailureRecord.url has no query string")
        params = self.params
        if isinstance(params, Mapping):
            params = tuple(params.items())
        params = tuple(sorted(tuple(p) for p in params))
        _require(all(len(p) == 2 and all(isinstance(x, str) for x in p) for p in params), "FailureRecord.params holds (name, text) pairs")
        _require(len({k for k, _ in params}) == len(params), "FailureRecord.params names each parameter once")
        _require(all(k.strip().lower() != "key" for k, _ in params), "FailureRecord.params never holds a key")
        _require(self.status is None or _is_int(self.status), "FailureRecord.status is an int or None")
        _require(self.product is None or isinstance(self.product, ProductRef), "FailureRecord.product is a ProductRef or None")
        _require(self.level is None or isinstance(self.level, LevelRef), "FailureRecord.level is a LevelRef or None")
        _require(self.work_id is None or (isinstance(self.work_id, str) and WORK_ID_RE.fullmatch(self.work_id) is not None), "FailureRecord.work_id is a work id or None")
        _require(_is_int(self.attempts) and self.attempts >= 0, "FailureRecord.attempts is a non-negative int")
        _require(isinstance(self.retryable, bool), "FailureRecord.retryable is a bool")
        object.__setattr__(self, "params", params)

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
    """What an archive's manifest says, and its measured size on disk."""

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

    def __post_init__(self) -> None:
        from .query import Query

        _require(isinstance(self.path, str) and self.path != "", "ArchiveInfo.path is non-empty text")
        _require(_is_int(self.schema) and self.schema >= 1, "ArchiveInfo.schema is a positive int")
        _require(isinstance(self.query, Query), "ArchiveInfo.query is a Query")
        _require(
            isinstance(self.created_at, datetime) and self.created_at.utcoffset() == timedelta(0),
            "ArchiveInfo.created_at is a UTC datetime",
        )
        for field in ("n_rows", "n_features", "bytes_on_disk"):
            _require(_is_int(getattr(self, field)) and getattr(self, field) >= 0, f"ArchiveInfo.{field} is a non-negative int")
        _require(isinstance(self.complete, bool), "ArchiveInfo.complete is a bool")
        leftovers = tuple(self.leftovers) if isinstance(self.leftovers, list) else self.leftovers
        _require(isinstance(leftovers, tuple) and all(isinstance(x, str) for x in leftovers), "ArchiveInfo.leftovers holds paths")
        object.__setattr__(self, "leftovers", leftovers)


# --------------------------------------------------------------------------
# Reading JSON
# --------------------------------------------------------------------------

#: The largest single column or failure document ``from_json`` reads.
_RECORD_JSON_BYTES = 4_000_000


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

    fields = ("label", "concept", "group", "declared_type", "attribute_of", "value_labels", "occurrence", "role", "effective_type")
    o = r.obj(value, path, ("index", "name"), fields)
    if o is BAD:
        return BAD
    return r.build(
        path,
        Column,
        index=r.integer(o["index"], path + ("index",)),
        name=r.text(o["name"], path + ("name",)),
        occurrence=r.integer(o.get("occurrence", 1), path + ("occurrence",)),
        role=r.text(o.get("role", "measure"), path + ("role",)),
        label=r.text(o.get("label"), path + ("label",), nullable=True),
        concept=r.text(o.get("concept"), path + ("concept",), nullable=True),
        group=r.text(o.get("group"), path + ("group",), nullable=True),
        declared_type=r.text(o.get("declared_type"), path + ("declared_type",), nullable=True),
        effective_type=r.text(o.get("effective_type", "string"), path + ("effective_type",)),
        attribute_of=r.text(o.get("attribute_of"), path + ("attribute_of",), nullable=True),
        value_labels=_read_pairs(r, o.get("value_labels", []), path + ("value_labels",)),
    )


def read_failure(r: Any, value: Any, path: tuple) -> Any:
    """Read a :class:`FailureRecord` from parsed, untrusted JSON with a
    :class:`~._json.Reader`."""
    from ._json import BAD
    from .query import read_level, read_product

    fields = ("url", "params", "status", "product", "level", "work_id", "attempts", "retryable")
    o = r.obj(value, path, ("stage", "kind", "reason"), fields)
    if o is BAD:
        return BAD
    product = o.get("product")
    level = o.get("level")
    return r.build(
        path,
        FailureRecord,
        stage=r.text(o["stage"], path + ("stage",)),
        kind=r.text(o["kind"], path + ("kind",)),
        reason=r.text(o["reason"], path + ("reason",)),
        url=r.text(o.get("url"), path + ("url",), nullable=True),
        params=_read_pairs(r, o.get("params", []), path + ("params",)),
        status=r.integer(o.get("status"), path + ("status",), nullable=True),
        product=None if product is None else read_product(r, product, path + ("product",)),
        level=None if level is None else read_level(r, level, path + ("level",)),
        work_id=r.text(o.get("work_id"), path + ("work_id",), nullable=True),
        attempts=r.integer(o.get("attempts", 0), path + ("attempts",)),
        retryable=r.boolean(o.get("retryable", False), path + ("retryable",)),
    )


# --------------------------------------------------------------------------
# Interfaces
# --------------------------------------------------------------------------


@runtime_checkable
class GeometrySet(Protocol):
    """The boundaries of one result set, indexed by row identifier."""

    crs: str
    n_features: int
    matched_rows: int
    unmatched_rows: int
    bounds: Optional[tuple]

    def feature(self, geoid: str) -> Optional[Feature]: ...

    def features(self) -> Iterator[Feature]:
        """Only the features some row uses."""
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

    id: str
    work_id: str
    partition: str
    columns: tuple
    n_rows: int

    def page(self, start: int, stop: int) -> Page: ...


@runtime_checkable
class TableView(Protocol):
    """Several result sets read as one table, without building a frame.

    Columns are the context columns ``product``, ``vintage``, ``sumlev`` and
    ``desc``, then the union of the sets' columns in first-seen order.
    """

    columns: tuple
    n_rows: int

    def page(self, start: int, stop: int, *, columns: Optional[Sequence] = None, typed: bool = False) -> Page: ...

    def column(self, which: Any, start: int = 0, stop: Optional[int] = None, *, typed: bool = False) -> tuple: ...

    def batches(self, size: int = 10_000, *, columns: Optional[Sequence] = None, typed: bool = False) -> Iterator[Page]: ...

    def row_id(self, row: int) -> tuple:
        """``(set index, row index within the set)``."""
        ...


@runtime_checkable
class ResultSet(Protocol):
    """The rows answering one target."""

    target: "Target"
    columns: Optional[tuple]
    n_rows: int
    fragments: tuple
    state: str
    geometry: Optional[GeometrySet]

    def geoid(self, row: int) -> Optional[str]: ...

    def page(self, start: int, stop: int, *, columns: Optional[Sequence] = None, typed: bool = False) -> Page: ...

    def column(self, which: Any, start: int = 0, stop: Optional[int] = None, *, typed: bool = False) -> tuple: ...

    def batches(self, size: int = 10_000, *, columns: Optional[Sequence] = None, typed: bool = False) -> Iterator[Page]: ...


@runtime_checkable
class Result(Protocol):
    """What a run returns: one set per query target, with its coverage."""

    run_id: str
    parent_run_id: Optional[str]
    query: "Query"
    plan_digest: Optional[str]
    catalog_generation: int
    started_at: datetime
    finished_at: datetime
    sets: tuple
    coverage: "Coverage"
    #: What made the result: a retry by a different planner policy or
    #: capability map is refused.
    policy_version: int
    capability_version: int
    complete: bool
    data_complete: bool
    failures: tuple
    notices: tuple
    column_names: tuple

    def raise_for_incomplete(self, *, geometry: bool = True) -> "Result": ...

    def __len__(self) -> int: ...

    def __getitem__(self, i: int) -> ResultSet: ...

    def __iter__(self) -> Iterator[ResultSet]: ...

    def view(self, sets: Optional[Sequence[int]] = None) -> TableView: ...

    def save(self, folder: Any, *, overwrite: bool = False) -> ArchiveInfo: ...

    def estimate_archive_bytes(self) -> int: ...

    def close(self) -> None: ...
