"""The reference engine's catalog over a :class:`~cendat.testing.world.World`.

The reference engine reads its metadata from a
:class:`~cendat.testing.Scenario` (its catalog is not fetched through its
transport yet). :func:`world_scenario` is that scenario for a world: the
products, levels, groups and variables the world's metadata lists, and, for
each query, a :class:`~cendat.testing.Case` made from the query and the
world's metadata when the query is first run (:func:`world_case`): each
target's columns as the catalog gives them, the parents a level lets stay
a wildcard, the identifier layout, whether the product is qualified for
asking columns in chunks (aggregate data is), and the boundary layer of the
target's level in its vintage's boundary service.

A case made here holds no rows and no boundaries: everything an engine
learns of the data comes through its transport.
"""

from __future__ import annotations

from typing import Any, Optional

from cendat.contracts import Column, Group, LevelRecord, ProductRecord, Query, VariableRecord
from cendat.contracts.planning import GeometryCapability
from cendat.engine.checks import IdentifierLayout

from .scenario import Case, Scenario
from .world import LEVELS, World

__all__ = ["ColumnsOnly", "boundary_capability", "world_case", "world_scenario"]


class ColumnsOnly:
    """A universe that names its columns and holds no rows: what the catalog
    says a product offers, with nothing to answer from."""

    def __init__(self, names: Any) -> None:
        self.names = tuple(names)
        self._pos = {n: i for i, n in enumerate(self.names)}
        self.rows: list = []

    def select(self, where: Any) -> Any:
        return iter(())

    def position(self, name: str) -> Optional[int]:
        return self._pos.get(name)


def boundary_capability(world: World, target: Any) -> Optional[GeometryCapability]:
    """Where the boundaries of a target's level are, in its vintage's
    boundary service, or None where the world has none."""
    service = world.boundary_service(target.product.vintage)
    layer = world.boundary_layer(target.level.name)
    if service is None or layer is None:
        return None
    hierarchy = tuple(target.level.hierarchy)
    return GeometryCapability(
        service=service,
        layer=layer,
        id_field="GEOID",
        id_prefix=f"{target.level.sumlev}0000US",
        id_parts=hierarchy,
        order_by="GEOID",
        filters=tuple((n, n.upper()) for n in hierarchy),
    )


def _columns(world: World, query: Query, t: int) -> tuple:
    target = query.targets[t]
    hierarchy = tuple(target.level.hierarchy)
    options = query.options
    entries: list = []  # (name, role, declared type, added for)
    if isinstance(target.measures, Group):
        members = sorted(world.groups(target.product).get(target.measures.name, ()))
        for name in members:
            if name in hierarchy:
                continue
            role = {"NAME": "name", "GEO_ID": "geoid"}.get(name, "measure")
            entries.append((name, role, "string" if role != "measure" else "int", None))
        if options.geometry and "GEO_ID" not in members:
            entries.append(("GEO_ID", "geoid", "string", "geometry"))
    else:
        for name in target.measures.names:
            entries.append((name, "measure", "int", None))
        if options.names:
            entries.append(("NAME", "name", "string", None))
        if options.geoids or options.geometry:
            entries.append(("GEO_ID", "geoid", "string", None if options.geoids else "geometry"))
    out = []
    for name, role, declared, added_for in entries:
        if role == "measure":
            out.append(Column(index=len(out), name=name, role=role, declared_type=declared, effective_type=declared))
        else:
            out.append(Column(index=len(out), name=name, role=role, declared_type=declared, added_for=added_for))
    for name in hierarchy:
        out.append(Column(index=len(out), name=name, role="geography"))
    return tuple(out)


def world_case(world: World, query: Query, name: str = "case") -> Case:
    """The case of ``query`` over ``world`` (see the module docstring)."""
    columns, universes, levels, layouts, capabilities, chunking = [], [], [], [], [], []
    for t, target in enumerate(query.targets):
        cols = _columns(world, query, t)
        columns.append(cols)
        offered = tuple(world.variables(target.product)) + tuple(world.identifiers(target.product))
        universes.append(ColumnsOnly(offered + tuple(target.level.hierarchy)))
        levels.append(world.wildcards(target.product, target.level.name))
        layouts.append(IdentifierLayout(f"{target.level.sumlev}0000US", tuple(target.level.hierarchy)))
        capabilities.append(boundary_capability(world, target))
        # Microdata rows are not unique by place: such a product is not
        # qualified for asking its columns in chunks.
        chunking.append(world.kind(target.product) != "microdata")
    return Case(query, columns=columns, universes=universes, levels=levels, layouts=layouts, capabilities=capabilities,
                chunking=chunking, name=name)


def world_scenario(world: World) -> Scenario:
    """The reference engine's catalog over ``world``: its metadata records,
    and a case for each query when it is first run."""
    products = tuple(ProductRecord.make(ref=p, title=f"Test product {p.dataset}", kind=world.kind(p)) for p in world.products)
    levels = tuple(LevelRecord(product=p, level=LEVELS[name], wildcard=world.wildcards(p, name))
                   for p in world.products for name in world.levels_of(p))
    variables = []
    for p in world.products:
        member_of = {m: g for g, members in world.groups(p).items() for m in members}
        for name in world.variables(p):
            variables.append(VariableRecord(product=p, name=name, label=f"Estimate!!{name}",
                                            groups=(member_of[name],) if name in member_of else (), declared_type="int"))
        for name in world.identifiers(p):
            variables.append(VariableRecord(product=p, name=name, label=name, groups=(member_of[name],) if name in member_of else (),
                                            declared_type="string"))
    return Scenario(products=products, levels=levels, variables=tuple(variables),
                    source=lambda query: world_case(world, query, name=f"query-{query.digest()[:12]}"))
