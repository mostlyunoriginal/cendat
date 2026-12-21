"""What the engine is told about a query's metadata. Internal to engines.

**Provisional.** This is the seam where the resolver that reads the real
catalog will plug in; until then whoever constructs the engine supplies
the facts, and nothing checks them against a catalog. It is kept small on
purpose and may change when that resolver is written.

The engine is constructed with a :class:`MetadataSource`. For each query it
plans or runs, it asks the source once for a :class:`QueryFacts`: per
target (:class:`TargetFacts`), the columns in order, the level with the
parents the API lets stay a wildcard, the identifier layout of its
``GEO_ID`` values, its boundary capability, which identifiers it offers,
which listings cannot be made, and whether its columns may be asked for
in chunks. Everything in it is something a catalog can say; nothing in it
says what a service will answer.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol

from cendat.contracts import Column, Issue, LevelRecord, Query, SelectionError
from cendat.contracts.errors import clipped
from cendat.contracts.planning import GeometryCapability

from .checks import IdentifierLayout

__all__ = ["IDENTIFIERS", "MetadataSource", "QueryFacts", "TargetFacts", "unknown_query"]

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
      outermost first).
    * ``chunking``: whether its product is qualified for asking its columns
      in chunks.
    """

    columns: tuple
    level: LevelRecord
    layout: Optional[IdentifierLayout] = None
    capability: Optional[GeometryCapability] = None
    identifiers: tuple = ()
    unlistable: frozenset = frozenset()
    chunking: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))
        object.__setattr__(self, "identifiers", tuple(self.identifiers))
        object.__setattr__(self, "unlistable", frozenset((level, tuple(path)) for level, path in self.unlistable))
        if not all(isinstance(c, Column) for c in self.columns):
            raise TypeError("TargetFacts.columns holds Column values")
        if not isinstance(self.level, LevelRecord):
            raise TypeError("TargetFacts.level is a LevelRecord")
        if self.capability is not None and not isinstance(self.capability, GeometryCapability):
            raise TypeError("TargetFacts.capability is a GeometryCapability or None")
        if any(x not in IDENTIFIERS for x in self.identifiers):
            raise ValueError(f"TargetFacts.identifiers names only {IDENTIFIERS}")

    def cannot_list(self, level: str, path: Any) -> bool:
        """Whether the metadata says the codes of ``level`` under ``path``
        cannot be listed."""
        return (level, tuple(path)) in self.unlistable


@dataclass(frozen=True)
class QueryFacts:
    """What the metadata says about one query: the query the facts describe
    and one :class:`TargetFacts` per target, in the query's order."""

    query: Query
    targets: tuple

    def __post_init__(self) -> None:
        object.__setattr__(self, "targets", tuple(self.targets))
        if not all(isinstance(t, TargetFacts) for t in self.targets):
            raise TypeError("QueryFacts.targets holds TargetFacts values")
        if len(self.targets) != len(self.query.targets):
            raise ValueError("QueryFacts has one TargetFacts per target of its query")

    @property
    def columns(self) -> tuple:
        """Each target's columns, in the query's order."""
        return tuple(t.columns for t in self.targets)


class MetadataSource(Protocol):
    """Where the engine learns what the metadata says (provisional; see the
    module docstring).

    * ``capability_version``: the version of the boundary capability map
      the facts follow; a result made under another cannot be retried.
    * ``requires_key``: whether data requests need an API key.
    * ``products``: the :class:`~cendat.contracts.ProductRecord` values it
      knows (whether a product's rows are one per place comes from its
      ``kind``; a product not among them is taken as aggregate).
    * :meth:`facts`: the facts of a query, or ``SelectionError``
      (``selection.unknown_product``, one issue per target:
      :func:`unknown_query`) when it has none for that query.
    """

    @property
    def capability_version(self) -> int: ...

    @property
    def requires_key(self) -> bool: ...

    @property
    def products(self) -> tuple: ...

    def facts(self, query: Query) -> QueryFacts: ...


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
