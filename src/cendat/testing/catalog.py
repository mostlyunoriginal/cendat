"""The reference engine's catalog: the scenario's metadata records, served
from memory. Nothing is fetched; the generation changes only on
:meth:`ScenarioCatalog.refresh`."""

from __future__ import annotations

import re
import threading
from typing import Any, Optional

from cendat.contracts import (
    ALL,
    CodeRecord,
    GroupSchema,
    Issue,
    Listing,
    OperationCancelled,
    ProductRef,
    QueryError,
    SelectionError,
)

_MATCH_IN = {
    "products": ("title", "desc"),
    "levels": ("name",),
    "groups": ("description", "name"),
    "variables": ("label", "name", "concept"),
}


class ScenarioCatalog:
    """Metadata of a :class:`~cendat.testing.Scenario`."""

    def __init__(self, scenario: Any) -> None:
        self._scenario = scenario
        self._lock = threading.Lock()
        self._generation = 1
        #: A :class:`~cendat.testing.Gate` every call waits at, when set: a
        #: slow catalog. A call whose ``cancel`` is cancelled meanwhile raises
        #: ``OperationCancelled``.
        self.gate: Any = None

    def _wait(self, cancel: Any) -> None:
        gate = self.gate
        if gate is not None and not gate.enter(cancel):
            raise OperationCancelled(Issue(code="operation.cancelled", message="The catalog call was cancelled."))

    @property
    def generation(self) -> int:
        return self._generation

    def refresh(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def products(self, *, cancel: Any = None) -> tuple:
        return tuple(sorted(self._scenario.products, key=lambda r: r.ref))

    def _product(self, product: ProductRef) -> None:
        if not any(r.ref == product for r in self._scenario.products):
            raise SelectionError(Issue(code="selection.unknown_product", message=f"{product} is not in the catalog.", field="products", product=product))

    def levels(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        self._wait(cancel)
        self._product(product)
        return tuple(r for r in self._scenario.levels if r.product == product)

    def groups(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        self._wait(cancel)
        self._product(product)
        return tuple(sorted((r for r in self._scenario.groups if r.product == product), key=lambda r: r.name))

    def variables(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        self._wait(cancel)
        self._product(product)
        return tuple(sorted((r for r in self._scenario.variables if r.product == product), key=lambda r: r.name))

    def group_schema(self, product: ProductRef, group: str, *, cancel: Any = None) -> GroupSchema:
        self._wait(cancel)
        self._product(product)
        members = tuple(r for r in self.variables(product) if group in r.groups)
        if not members:
            raise SelectionError(Issue(code="selection.unknown_group", message=f"{group} is not a group of {product}.", field="groups", product=product, value=group))
        return GroupSchema(product=product, group=group, members=members)

    def codes(self, product: ProductRef, level: Any, *, within: Optional[dict] = None, pattern: Optional[str] = None,
              cancel: Any = None) -> Listing:
        """The codes of ``level`` found in the universes of the scenario's
        cases for that product and level."""
        self._product(product)
        where = tuple((k, (v,) if isinstance(v, str) else ALL if v == "*" else tuple(v)) for k, v in (within or {}).items())
        regex = re.compile(pattern, re.IGNORECASE) if pattern else None
        found: dict = {}
        for case in self._scenario.cases:
            for t, target in enumerate(case.query.targets):
                if target.product != product or target.level != level:
                    continue
                universe = case.universes[t]
                pos = universe.position(level.name)
                name_pos = universe.position("NAME")
                parents = [(n, universe.position(n)) for n in level.requires]
                for row in universe.select(where):
                    code = row[pos]
                    name = row[name_pos] if name_pos is not None else None
                    if regex and not (name and regex.search(name)):
                        continue
                    found.setdefault(code, CodeRecord(product=product, level=level, code=code, name=name,
                                                      parents=tuple((n, row[p]) for n, p in parents if p is not None)))
        records = tuple(found[c] for c in sorted(found))
        return Listing(kind="codes", records=records, products=(product,), generation=self._generation)

    def search(self, kind: str, *, products: Any = None, patterns: Any = None, logic: str = "all",
               match_in: Optional[str] = None, years: Any = None, groups: Any = None, cancel: Any = None) -> Listing:
        if kind not in _MATCH_IN:
            raise QueryError(Issue(code="query.bad_value", message=f"kind is one of {', '.join(_MATCH_IN)}.", value=kind))
        field = match_in or _MATCH_IN[kind][0]
        if field not in _MATCH_IN[kind]:
            raise QueryError(Issue(code="query.bad_value", message=f"match_in for {kind} is one of {', '.join(_MATCH_IN[kind])}.", value=field))
        if logic in (all, any):
            logic = logic.__name__
        if logic not in ("all", "any"):
            raise QueryError(Issue(code="query.bad_value", message="logic is 'all' or 'any'.", value=logic))
        if isinstance(patterns, str):
            patterns = [patterns]
        try:
            regexes = [re.compile(p, re.IGNORECASE) for p in patterns or ()]
        except re.error:
            raise QueryError(Issue(code="query.bad_pattern", message="A pattern is not a valid regular expression.")) from None
        if kind == "products":
            records = self.products()
            if years:
                years = {years} if isinstance(years, int) else set(years)
                records = tuple(r for r in records if r.ref.vintage in years)
            text = (lambda r: r.display) if field == "title" else (lambda r: r.description)
            refs = tuple(r.ref for r in records)
        else:
            refs = tuple(products or ())
            getter = {"levels": self.levels, "groups": self.groups, "variables": self.variables}[kind]
            records = tuple(r for ref in refs for r in getter(ref))
            if kind == "variables" and groups:
                wanted = {groups} if isinstance(groups, str) else set(groups)
                records = tuple(r for r in records if wanted & set(r.groups))
            if kind == "levels":
                text = lambda r: r.level.name  # noqa: E731
            else:
                text = lambda r: getattr(r, field) or ""  # noqa: E731
        if regexes:
            combine = all if logic == "all" else any
            records = tuple(r for r in records if combine(x.search(text(r)) for x in regexes))
        return Listing(kind=kind, records=records, products=refs, generation=self._generation,
                       filters=(("logic", logic), ("match_in", field)))
