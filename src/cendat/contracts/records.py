"""Metadata records and listings.

What the catalog hands out: products, levels, groups, variables, group
schemas and codes, each qualified by its product. A :class:`Listing` is an
immutable sequence of records of one kind, with the names 0.9.0 returned as
lists.

These records are built by the library from metadata, so a record that breaks
its own rules is a programming error and raises ``ValueError``.
"""

from __future__ import annotations

import html
from dataclasses import dataclass
from collections.abc import Iterable, Mapping
from typing import Any, Generic, Iterator, Optional, TypeVar, Union, overload

from .errors import shown_text
from .ids import LevelRef, ProductRef, is_code, is_level_name, is_name, mapping_view

DECLARED_TYPES = ("int", "float", "string")
PRODUCT_KINDS = ("aggregate", "microdata")
LISTING_KINDS = ("products", "levels", "groups", "variables", "codes")
API_ORIGIN = "https://api.census.gov"


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _tuple(value: Any, what: str) -> tuple:
    if isinstance(value, list):
        value = tuple(value)
    _require(isinstance(value, tuple), f"{what} must be a tuple")
    return value


def _pairs(value: Any, what: str) -> tuple:
    """A mapping or an iterable of pairs, as a tuple of 2-tuples sorted by key."""
    if isinstance(value, Mapping):
        value = value.items()
    elif isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise ValueError(f"{what} must be a mapping or (key, value) pairs")
    pairs = tuple(tuple(p) if isinstance(p, (tuple, list)) else p for p in value)
    _require(all(isinstance(p, tuple) and len(p) == 2 for p in pairs), f"{what} holds (key, value) pairs")
    _require(all(isinstance(x, str) for p in pairs for x in p), f"{what} holds text pairs")
    _require(len({k for k, _ in pairs}) == len(pairs), f"{what} names each key once")
    return tuple(sorted(pairs))


def _text(value: Any, what: str, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    _require(isinstance(value, str), f"{what} must be text")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductRecord:
    """A product as the catalog lists it.

    ``display`` is ``f"{title} ({vintage}/{dataset})"``, the text 0.9.0 called
    the title and the text patterns match by default.
    """

    ref: ProductRef
    title: str
    display: str
    description: str
    kind: str
    url: str

    def __post_init__(self) -> None:
        _require(isinstance(self.ref, ProductRef), "ProductRecord.ref must be a ProductRef")
        _text(self.title, "ProductRecord.title")
        _text(self.description, "ProductRecord.description")
        _require(
            self.display == f"{self.title} ({self.ref.vintage}/{self.ref.dataset})",
            "ProductRecord.display must be 'title (vintage/dataset)'",
        )
        _require(self.kind in PRODUCT_KINDS, f"ProductRecord.kind must be one of {PRODUCT_KINDS}")
        _require(
            self.url == f"{API_ORIGIN}/data/{self.ref.api_path}",
            "ProductRecord.url must be the API's access URL for the product",
        )

    @classmethod
    def make(cls, *, ref: ProductRef, title: str, description: str = "", kind: str = "aggregate") -> "ProductRecord":
        """A record with ``display`` and ``url`` derived from the reference."""
        return cls(
            ref=ref,
            title=title,
            display=f"{title} ({ref.vintage}/{ref.dataset})",
            description=description,
            kind=kind,
            url=f"{API_ORIGIN}/data/{ref.api_path}",
        )

    @property
    def name(self) -> str:
        return self.display

    def to_dict(self) -> dict:
        return {
            "product": str(self.ref),
            "dataset": self.ref.dataset,
            "vintage": self.ref.vintage,
            "title": self.title,
            "display": self.display,
            "description": self.description,
            "kind": self.kind,
            "url": self.url,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class LevelRecord:
    """A geography level of a product, with the API's wildcard rules."""

    product: ProductRef
    level: LevelRef
    wildcard: tuple = ()
    optional_with_wildcard_for: Optional[str] = None
    reference_date: Optional[str] = None

    def __post_init__(self) -> None:
        _require(isinstance(self.product, ProductRef), "LevelRecord.product must be a ProductRef")
        _require(isinstance(self.level, LevelRef), "LevelRecord.level must be a LevelRef")
        wildcard = _tuple(self.wildcard, "LevelRecord.wildcard")
        _require(
            all(w in self.level.requires for w in wildcard),
            "LevelRecord.wildcard names only the level's parents",
        )
        _require(
            self.optional_with_wildcard_for is None or self.optional_with_wildcard_for in wildcard,
            "LevelRecord.optional_with_wildcard_for must be one of the wildcard parents",
        )
        _text(self.reference_date, "LevelRecord.reference_date", nullable=True)
        object.__setattr__(self, "wildcard", wildcard)

    @property
    def name(self) -> str:
        """The summary level, or the level's name when it has none."""
        return self.level.sumlev if self.level.sumlev is not None else self.level.name

    def to_dict(self) -> dict:
        return {
            "product": str(self.product),
            "name": self.level.name,
            "sumlev": self.level.sumlev,
            "requires": list(self.level.requires),
            "wildcard": list(self.wildcard),
            "optional_with_wildcard_for": self.optional_with_wildcard_for,
            "reference_date": self.reference_date,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class GroupRecord:
    """A group of variables in a product."""

    product: ProductRef
    name: str
    description: str
    universe: Optional[str] = None

    def __post_init__(self) -> None:
        _require(isinstance(self.product, ProductRef), "GroupRecord.product must be a ProductRef")
        _require(is_name(self.name), "GroupRecord.name must match the name grammar")
        _text(self.description, "GroupRecord.description")
        _text(self.universe, "GroupRecord.universe", nullable=True)

    def to_dict(self) -> dict:
        return {
            "product": str(self.product),
            "name": self.name,
            "description": self.description,
            "universe": self.universe,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class VariableRecord:
    """A variable of a product. ``value_labels`` maps codes to labels, stored
    as pairs sorted by code; :attr:`labels` is a read-only view."""

    product: ProductRef
    name: str
    label: str
    concept: Optional[str] = None
    groups: tuple = ()
    declared_type: Optional[str] = None
    attributes: tuple = ()
    attribute_of: Optional[str] = None
    predicate_only: bool = False
    value_labels: tuple = ()
    value_range: Optional[tuple] = None
    suggested_weight: Optional[str] = None
    is_weight: bool = False

    def __post_init__(self) -> None:
        _require(isinstance(self.product, ProductRef), "VariableRecord.product must be a ProductRef")
        _require(
            isinstance(self.name, str) and 0 < len(self.name) <= 200,
            "VariableRecord.name must be 1 to 200 characters",
        )
        _text(self.label, "VariableRecord.label")
        _text(self.concept, "VariableRecord.concept", nullable=True)
        groups = _tuple(self.groups, "VariableRecord.groups")
        attributes = _tuple(self.attributes, "VariableRecord.attributes")
        _require(all(isinstance(g, str) for g in groups), "VariableRecord.groups holds names")
        _require(all(isinstance(a, str) for a in attributes), "VariableRecord.attributes holds names")
        _require(
            self.declared_type is None or self.declared_type in DECLARED_TYPES,
            f"VariableRecord.declared_type must be one of {DECLARED_TYPES} or None",
        )
        _text(self.attribute_of, "VariableRecord.attribute_of", nullable=True)
        _require(isinstance(self.predicate_only, bool), "VariableRecord.predicate_only must be a bool")
        _require(isinstance(self.is_weight, bool), "VariableRecord.is_weight must be a bool")
        labels = _pairs(self.value_labels, "VariableRecord.value_labels")
        value_range = self.value_range
        if value_range is not None:
            value_range = _tuple(value_range, "VariableRecord.value_range")
            _require(
                len(value_range) == 2 and all(isinstance(x, str) for x in value_range),
                "VariableRecord.value_range is (low, high) text",
            )
        _text(self.suggested_weight, "VariableRecord.suggested_weight", nullable=True)
        object.__setattr__(self, "groups", groups)
        object.__setattr__(self, "attributes", attributes)
        object.__setattr__(self, "value_labels", labels)
        object.__setattr__(self, "value_range", value_range)

    @property
    def labels(self):
        """A read-only mapping view of ``value_labels``."""
        return mapping_view(self.value_labels)

    def to_dict(self) -> dict:
        return {
            "product": str(self.product),
            "name": self.name,
            "label": self.label,
            "concept": self.concept,
            "groups": list(self.groups),
            "declared_type": self.declared_type,
            "attributes": list(self.attributes),
            "attribute_of": self.attribute_of,
            "predicate_only": self.predicate_only,
            "value_labels": dict(self.value_labels),
            "value_range": None if self.value_range is None else list(self.value_range),
            "suggested_weight": self.suggested_weight,
            "is_weight": self.is_weight,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class GroupSchema:
    """The exact columns a ``group(...)`` request returns, sorted by name."""

    product: ProductRef
    group: str
    members: tuple

    def __post_init__(self) -> None:
        _require(isinstance(self.product, ProductRef), "GroupSchema.product must be a ProductRef")
        _require(is_name(self.group), "GroupSchema.group must match the name grammar")
        members = _tuple(self.members, "GroupSchema.members")
        _require(all(isinstance(m, VariableRecord) for m in members), "GroupSchema.members holds VariableRecord")
        members = tuple(sorted(members, key=lambda m: m.name))
        names = [m.name for m in members]
        _require(len(set(names)) == len(names), "GroupSchema.members names each column once")
        object.__setattr__(self, "members", members)

    @property
    def names(self) -> tuple:
        return tuple(m.name for m in self.members)

    def to_dict(self) -> dict:
        return {"product": str(self.product), "group": self.group, "members": [m.to_dict() for m in self.members]}


@dataclass(frozen=True, slots=True, kw_only=True)
class CodeRecord:
    """One code of a level, with its name and its parent path (outermost
    first)."""

    product: ProductRef
    level: LevelRef
    code: str
    name: Optional[str] = None
    parents: tuple = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.product, ProductRef), "CodeRecord.product must be a ProductRef")
        _require(isinstance(self.level, LevelRef), "CodeRecord.level must be a LevelRef")
        _require(is_code(self.code), "CodeRecord.code must match the code grammar")
        _text(self.name, "CodeRecord.name", nullable=True)
        parents = tuple(tuple(p) for p in _tuple(self.parents, "CodeRecord.parents"))
        _require(
            all(len(p) == 2 and is_level_name(p[0]) and is_code(p[1]) for p in parents),
            "CodeRecord.parents holds (level name, code) pairs",
        )
        object.__setattr__(self, "parents", parents)

    def to_dict(self) -> dict:
        return {
            "product": str(self.product),
            "level": self.level.name,
            "sumlev": self.level.sumlev,
            "code": self.code,
            "name": self.name,
            "parents": dict(self.parents),
        }


Record = Union[ProductRecord, LevelRecord, GroupRecord, VariableRecord, CodeRecord]
R = TypeVar("R")

_RECORD_TYPE = {
    "products": ProductRecord,
    "levels": LevelRecord,
    "groups": GroupRecord,
    "variables": VariableRecord,
    "codes": CodeRecord,
}

_COLUMNS = {
    "products": (("product", lambda r: str(r.ref)), ("title", lambda r: r.title)),
    "levels": (
        ("product", lambda r: str(r.product)),
        ("sumlev", lambda r: r.level.sumlev or ""),
        ("name", lambda r: r.level.name),
        ("requires", lambda r: " > ".join(r.level.requires)),
    ),
    "groups": (("product", lambda r: str(r.product)), ("name", lambda r: r.name), ("description", lambda r: r.description)),
    "variables": (("product", lambda r: str(r.product)), ("name", lambda r: r.name), ("label", lambda r: r.label)),
    "codes": (
        ("product", lambda r: str(r.product)),
        ("level", lambda r: r.level.name),
        ("code", lambda r: r.code),
        ("name", lambda r: r.name or ""),
    ),
}

_REPR_ROWS = 20
_REPR_WIDTH = 60


def _record_name(kind: str, record: Any) -> str:
    if kind == "products":
        return record.display
    if kind == "levels":
        return record.name
    if kind == "codes":
        return record.code
    return record.name


@dataclass(frozen=True, slots=True, kw_only=True)
class Listing(Generic[R]):
    """An immutable sequence of records of one kind.

    ``names`` holds the distinct names, sorted: display titles for products,
    summary levels for levels (a level without one shows its name), names for
    groups and variables, codes for codes.
    """

    kind: str
    records: tuple
    products: tuple = ()
    generation: int = 0
    filters: tuple = ()

    def __post_init__(self) -> None:
        _require(self.kind in LISTING_KINDS, f"Listing.kind must be one of {LISTING_KINDS}")
        records = _tuple(self.records, "Listing.records")
        record_type = _RECORD_TYPE[self.kind]
        _require(all(isinstance(r, record_type) for r in records), f"a {shown_text(self.kind)} listing holds {record_type.__name__}")
        products = _tuple(self.products, "Listing.products")
        _require(all(isinstance(p, ProductRef) for p in products), "Listing.products holds ProductRef")
        _require(
            isinstance(self.generation, int) and not isinstance(self.generation, bool) and self.generation >= 0,
            "Listing.generation is a non-negative int",
        )
        filters = _pairs(self.filters, "Listing.filters")
        object.__setattr__(self, "records", records)
        object.__setattr__(self, "products", products)
        object.__setattr__(self, "filters", filters)

    @property
    def names(self) -> tuple:
        return tuple(sorted({_record_name(self.kind, r) for r in self.records}))

    @property
    def filter_map(self):
        return mapping_view(self.filters)

    def to_dicts(self) -> list:
        return [r.to_dict() for r in self.records]

    def __len__(self) -> int:
        return len(self.records)

    def __iter__(self) -> Iterator:
        return iter(self.records)

    @overload
    def __getitem__(self, index: int) -> Any: ...

    @overload
    def __getitem__(self, index: slice) -> "Listing": ...

    def __getitem__(self, index: Any) -> Any:
        if isinstance(index, slice):
            return Listing(
                kind=self.kind,
                records=self.records[index],
                products=self.products,
                generation=self.generation,
                filters=self.filters,
            )
        return self.records[index]

    def _rows(self) -> tuple:
        columns = _COLUMNS[self.kind]
        rows = [tuple(get(r) for _, get in columns) for r in self.records[:_REPR_ROWS]]
        return tuple(name for name, _ in columns), rows

    def __repr__(self) -> str:
        header, rows = self._rows()

        def clip(text: str) -> str:
            return text if len(text) <= _REPR_WIDTH else text[: _REPR_WIDTH - 1] + "\u2026"

        cells = [tuple(clip(c) for c in row) for row in rows]
        widths = [max([len(h)] + [len(row[i]) for row in cells]) for i, h in enumerate(header)]
        lines = [f"Listing of {len(self.records)} {self.kind}"]
        lines.append("  ".join(h.ljust(w) for h, w in zip(header, widths)).rstrip())
        for row in cells:
            lines.append("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())
        if len(self.records) > _REPR_ROWS:
            lines.append(f"\u2026 {len(self.records) - _REPR_ROWS} more")
        return "\n".join(lines)

    def _repr_html_(self) -> str:
        header, rows = self._rows()
        parts = [f"<p>Listing of {len(self.records)} {html.escape(self.kind)}</p><table><thead><tr>"]
        parts.extend(f"<th>{html.escape(h)}</th>" for h in header)
        parts.append("</tr></thead><tbody>")
        for row in rows:
            parts.append("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in row) + "</tr>")
        parts.append("</tbody></table>")
        if len(self.records) > _REPR_ROWS:
            parts.append(f"<p>\u2026 {len(self.records) - _REPR_ROWS} more</p>")
        return "".join(parts)
