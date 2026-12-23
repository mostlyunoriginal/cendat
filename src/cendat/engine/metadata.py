"""What the engine is told about a query's metadata. Internal to engines.

This is the seam between the engine and the metadata. Two sources
implement it: :class:`cendat.engine.catalog_source.CatalogMetadata`, which
reads the real catalog and checks every name of a query against it, and
the test kit's scripted source, which reads a scenario. Whoever constructs
the engine still chooses the source and supplies what no metadata document
states: the boundary capability map's version (``capability_version``),
whether data requests need a key (``requires_key``), and, for a scripted
source only, a level's identifier layout and boundary capability.

The engine is constructed with a :class:`MetadataSource`. For each query it
plans or runs, it asks the source once for a :class:`QueryFacts`: per
target (:class:`TargetFacts`), the columns in order, the level with the
parents the API lets stay a wildcard, the identifier layout of its
``GEO_ID`` values, its boundary capability, which identifiers it offers,
which listings cannot be made, and whether its columns may be asked for
in chunks. Everything in it is something a catalog can say; nothing in it
says what a service will answer. A source that reads a catalog records the
catalog generation the facts were read from (:attr:`QueryFacts.generation`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol

from cendat.contracts import Column, Issue, LevelRecord, Query, SelectionError
from cendat.contracts.errors import clipped
from cendat.contracts.planning import GeometryCapability

from .checks import IdentifierLayout

__all__ = ["IDENTIFIERS", "MetadataSource", "QueryFacts", "TargetFacts", "reads_metadata", "unknown_query"]

#: The identifier columns a target may offer, in the order the engine
#: records them.
IDENTIFIERS = ("NAME", "GEO_ID")


@dataclass(frozen=True)
class TargetFacts:
    """What the metadata says about one target of a query.

    * ``columns``: the target's :class:`~cendat.contracts.Column` values, in
      order.
    * ``level``: the target's level, with the parents the API lets stay a
      wildcard (``level.wildcard``, in the metadata's order); every other
      parent is listed.
    * ``layout``: the identifier layout its ``GEO_ID`` values follow, or
      None: where one is given, a reply's ``GEO_ID`` must agree with its own
      codes.
    * ``capability``: its boundary capability, or None when boundaries are
      not available for it.
    * ``identifiers``: which of :data:`IDENTIFIERS` it offers.
    * ``unlistable``: the listings the metadata says cannot be made, as
      ``(level name, path)`` pairs (``path`` explicit ``(name, code)`` pairs,
      outermost first). A scripted source names them one path at a time.
    * ``unlistable_levels``: the names of the parent levels whose codes
      cannot be listed at all, under any path: the product has no level of
      that name whose own parents are the ones above it. This is the
      catalog's rule, which depends only on names.
    * ``chunking``: whether its product is qualified for asking its columns
      in chunks.
    * ``listing_columns``: ``(level name, column)`` pairs: the column a
      listing of the codes of each parent level asks the service for (the
      first column the product names its places in, else one it has: see
      :meth:`~cendat.engine.catalog.MetadataCatalog.listing_column`). A
      parent level not named here is listed by asking for ``NAME``
      (:meth:`listing_column`).
    * ``microdata``: whether its product's rows are records rather than
      places (microdata: many rows may share a place), as the catalog the
      facts were read from says; None when the source does not say, and
      the engine reads the source's product records instead.
    """

    columns: tuple
    level: LevelRecord
    layout: Optional[IdentifierLayout] = None
    capability: Optional[GeometryCapability] = None
    identifiers: tuple = ()
    unlistable: frozenset = frozenset()
    chunking: bool = True
    unlistable_levels: frozenset = frozenset()
    microdata: Optional[bool] = None
    listing_columns: tuple = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "identifiers", tuple(self.identifiers))
        object.__setattr__(self, "unlistable", frozenset((level, tuple(path)) for level, path in self.unlistable))
        if isinstance(self.unlistable_levels, str):
            raise TypeError("TargetFacts.unlistable_levels is a set of level names, not one text")
        object.__setattr__(self, "unlistable_levels", frozenset(self.unlistable_levels))
        if not all(isinstance(n, str) for n in self.unlistable_levels):
            raise TypeError("TargetFacts.unlistable_levels holds level names")
        if not all(isinstance(c, Column) for c in self.columns):
            raise TypeError("TargetFacts.columns holds Column values")
        if not isinstance(self.level, LevelRecord):
            raise TypeError("TargetFacts.level is a LevelRecord")
        if self.capability is not None and not isinstance(self.capability, GeometryCapability):
            raise TypeError("TargetFacts.capability is a GeometryCapability or None")
        pairs = self.listing_columns.items() if isinstance(self.listing_columns, dict) else self.listing_columns
        object.__setattr__(self, "listing_columns", tuple((level, column) for level, column in pairs))
        if not all(isinstance(level, str) and isinstance(column, str) and column for level, column in self.listing_columns):
            raise TypeError("TargetFacts.listing_columns holds (level name, column) pairs of text")
        if self.microdata is not None and not isinstance(self.microdata, bool):
            raise TypeError("TargetFacts.microdata is True, False or None")
        if any(x not in IDENTIFIERS for x in self.identifiers):
            raise ValueError(f"TargetFacts.identifiers names only {IDENTIFIERS}")

    def listing_column(self, level: str) -> str:
        """The column a listing of ``level``'s codes asks for: the one
        ``listing_columns`` names, else ``NAME``."""
        return dict(self.listing_columns).get(level, "NAME")

    def cannot_list(self, level: str, path: Any) -> bool:
        """Whether the metadata says the codes of ``level`` under ``path``
        cannot be listed: the level is one whose codes cannot be listed
        under any path (``unlistable_levels``), or this listing is one of
        ``unlistable``."""
        return level in self.unlistable_levels or (level, tuple(path)) in self.unlistable


@dataclass(frozen=True)
class QueryFacts:
    """What the metadata says about one query: the query the facts describe
    and one :class:`TargetFacts` per target, in the query's order.
    ``generation`` is the catalog generation every fact was read from, or
    None for a source that reads no catalog."""

    query: Query
    targets: tuple
    generation: Optional[int] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", tuple(self.targets))
        if self.generation is not None and (not isinstance(self.generation, int) or isinstance(self.generation, bool)
                                            or self.generation < 1):
            raise ValueError("QueryFacts.generation is a whole number of 1 or more, or None")
        if not all(isinstance(t, TargetFacts) for t in self.targets):
            raise TypeError("QueryFacts.targets holds TargetFacts values")
        if len(self.targets) != len(self.query.targets):
            raise ValueError("QueryFacts has one TargetFacts per target of its query")

    @property
    def columns(self) -> tuple:
        """Each target's columns, in the query's order."""
        return tuple(t.columns for t in self.targets)


class MetadataSource(Protocol):
    """Where the engine learns what the metadata says (see the module
    docstring).

    * ``capability_version``: the version of the boundary capability map
      the facts follow; a result made under another cannot be retried.
    * ``requires_key``: whether data requests need an API key.
    * ``products``: the :class:`~cendat.contracts.ProductRecord` values it
      knows (whether a product's rows are one per place comes from its
      ``kind``; a product not among them is taken as aggregate).
    * ``reads_metadata`` (optional; False when absent): whether the source
      reads the service's metadata documents itself, through the transport
      (a catalog does). For such a source the engine sends no metadata
      request of its own: a failure to read the metadata reaches a run
      from :meth:`facts`. A source that does not (a scripted one) has the
      engine send one ``geography.json`` request per product of a query,
      which stands for reading it.
    * :meth:`facts`: the facts of a query, or ``SelectionError`` when it
      has none for that query (a scripted source:
      ``selection.unknown_product``, one issue per target,
      :func:`unknown_query`; a catalog: every name of the query the catalog
      does not have, at once). ``cancel``, when given, is a token whose
      cancel ends the call with ``OperationCancelled``; a source that never
      blocks may ignore it.
    """

    @property
    def capability_version(self) -> int: ...

    @property
    def requires_key(self) -> bool: ...

    @property
    def products(self) -> tuple: ...

    def facts(self, query: Query, *, cancel: Any = None) -> QueryFacts: ...


def reads_metadata(source: Any) -> bool:
    """Whether ``source`` reads the service's metadata itself (its
    ``reads_metadata``, False when it has none)."""
    return getattr(source, "reads_metadata", False) is True


def unknown_query(query: Query) -> SelectionError:
    """The error of a query a metadata source has no facts for: one
    ``selection.unknown_product`` issue per target."""
    return SelectionError(
        tuple(
            Issue(code="selection.unknown_product", message=f"{clipped(t.product)} is not available to this engine.", field="products",
                  product=t.product)
            for t in query.targets
        )
    )
