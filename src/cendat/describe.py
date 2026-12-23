"""What ``describe_groups`` returns: a :class:`GroupDescription`.

Plain data: for each group of each product it was asked about, the group's
description and its variables, each with its label split into the parts of
its hierarchy (the Census API writes a label's levels joined by ``"!!"``,
as in ``"Estimate!!Total:!!Male:"``). Its text form, which is also its
``repr`` (what a notebook shows), is the indented hierarchy the helper of
0.9 printed: a header per group, a line per product, and a line per
variable indented by its depth, showing the last part of its label.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from cendat.contracts import GroupRecord, ProductRecord, ProductRef, VariableRecord

__all__ = ["DescribedGroup", "DescribedVariable", "GroupDescription", "LABEL_SEPARATOR"]

#: What separates the levels of a variable's label.
LABEL_SEPARATOR = "!!"


@dataclass(frozen=True, slots=True, kw_only=True)
class DescribedVariable:
    """A variable of a described group: its name, its full label, the
    label's parts (split on ``"!!"``), and its depth in the hierarchy (the
    number of separators: 0 for a label of one part)."""

    name: str
    label: str
    parts: tuple
    depth: int

    @classmethod
    def from_record(cls, record: VariableRecord) -> "DescribedVariable":
        parts = tuple(record.label.split(LABEL_SEPARATOR))
        return cls(name=record.name, label=record.label, parts=parts, depth=len(parts) - 1)

    @property
    def leaf(self) -> str:
        """The last part of the label, stripped: what the text form shows."""
        return self.parts[-1].strip()


@dataclass(frozen=True, slots=True, kw_only=True)
class DescribedGroup:
    """One group of one product: the group's name and description, the
    product (its reference and its display title) and the group's
    variables, by name."""

    name: str
    description: str
    product: ProductRef
    product_title: str
    variables: tuple


@dataclass(frozen=True, slots=True, kw_only=True)
class GroupDescription:
    """The groups described, ordered by group name, then product title, then
    vintage (the order the text form follows). ``str()`` and ``repr()`` are
    the text form."""

    groups: tuple

    @classmethod
    def from_records(cls, products: Iterable[ProductRecord], groups: Iterable[GroupRecord],
                     variables: Iterable[VariableRecord]) -> "GroupDescription":
        """The description of ``groups`` (records, each of its product) with
        the ``variables`` that belong to them (a variable belongs to every
        group it names), titled from ``products``."""
        titles = {p.ref: p.display for p in products}
        members: dict = {}
        for v in variables:
            for g in v.groups:
                members.setdefault((v.product, g), []).append(v)
        out = []
        for g in groups:
            found = sorted(members.get((g.product, g.name), ()), key=lambda r: r.name)
            out.append(DescribedGroup(name=g.name, description=g.description, product=g.product,
                                      product_title=titles.get(g.product, str(g.product)),
                                      variables=tuple(DescribedVariable.from_record(r) for r in found)))
        out.sort(key=lambda d: (d.name, d.product_title, d.product.vintage))
        return cls(groups=tuple(out))

    def __len__(self) -> int:
        return len(self.groups)

    def __iter__(self):
        return iter(self.groups)

    def text(self) -> str:
        """The hierarchy as text, as the helper of 0.9 printed it."""
        lines: list = []
        last = None
        for g in self.groups:
            if g.name != last:
                lines.append("")
                lines.append(f"--- Group: {g.name} ({g.description or 'No description available.'}) ---")
                last = g.name
            lines.append("")
            lines.append(f"  Product: {g.product_title} (Vintage: {g.product.vintage})")
            for v in g.variables:
                lines.append(f"    {'  ' * v.depth}{v.name}: {v.leaf}")
        return "\n".join(lines[1:]) if lines else "No groups to describe."

    def __str__(self) -> str:
        return self.text()

    def __repr__(self) -> str:
        return self.text()

    def to_dicts(self) -> list:
        """One dict per variable: group, product, name, label and depth."""
        return [
            {"group": g.name, "product": str(g.product), "name": v.name, "label": v.label, "depth": v.depth}
            for g in self.groups
            for v in g.variables
        ]
