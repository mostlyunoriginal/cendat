"""A query said in the query pane's four fields. No Qt here."""

from __future__ import annotations

from typing import Any

FIELDS = (("product", "Product"), ("vintages", "Vintages"), ("geographies", "Geographies"), ("variables", "Variables"))


def _codes(value: Any) -> str:
    if isinstance(value, tuple):
        return ", ".join(value) if len(value) <= 6 else ", ".join(value[:6]) + f" … ({len(value)})"
    return "all"


def describe_query(query: Any) -> dict:
    """``{field: text}`` for the four fields (empty texts with no query)."""
    if query is None:
        return {key: "" for key, _ in FIELDS}
    targets = tuple(query.targets)
    datasets = list(dict.fromkeys(t.product.dataset for t in targets))
    vintages = sorted({t.product.vintage for t in targets})
    levels = list(dict.fromkeys(t.level.name for t in targets))
    scope = []
    for clause in query.scope:
        parts = [f"{name} {_codes(value)}" for name, value in clause.where]
        scope.append(" in ".join(reversed(parts)) if parts else "everywhere")
    geographies = ", ".join(levels)
    if scope:
        geographies += " · " + "; ".join(scope)
    measures = []
    for t in targets:
        m = t.measures
        text = f"group {m.name}" if hasattr(m, "name") else ", ".join(m.names)
        if text not in measures:
            measures.append(text)
    options = query.options
    extras = [name for name in ("names", "geoids", "attributes", "geometry") if getattr(options, name, False)]
    variables = "; ".join(measures)
    if extras:
        variables += " · with " + ", ".join(extras)
    return {
        "product": ", ".join(datasets),
        "vintages": ", ".join(str(v) for v in vintages),
        "geographies": geographies,
        "variables": variables,
    }
