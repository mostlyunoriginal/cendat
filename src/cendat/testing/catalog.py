"""The reference engine's catalog: the scenario's metadata records, served
from memory. It implements :class:`cendat.contracts.catalog.Catalog`, with
the errors, order, identity of codes, bounds on patterns and cancellation
stated there. Nothing is fetched; the generation changes only on
:meth:`ScenarioCatalog.refresh`. (What the scenario's cases say of each
query is the engine's metadata source,
:class:`~cendat.testing.metadata.ScenarioMetadata`.)

Two test hooks: :attr:`ScenarioCatalog.gate` makes every call wait (a slow
catalog), and :attr:`ScenarioCatalog.unavailable` names products whose
metadata cannot be read (``MetadataUnavailableError``, retryable).
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from cendat.contracts.errors import describe_value

from cendat.contracts import (
    CodeRecord,
    GroupSchema,
    Issue,
    Listing,
    MetadataUnavailableError,
    ProductRef,
    QueryError,
    SelectionError,
)
from cendat.contracts.catalog import (
    CANCEL_EVERY,
    SearchDeadline,
    cancelled_error,
    check_cancel,
    check_logic,
    check_match_in,
    check_search_filters,
    compile_patterns,
    listing_filters,
    normalize_groups,
    normalize_within,
    normalize_years,
    pattern_search,
    search_records,
    unique_codes,
    within_admits,
)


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
        #: Products whose metadata cannot be read: a call that needs it
        #: raises ``MetadataUnavailableError`` (retryable).
        self.unavailable: set = set()

    def _wait(self, cancel: Any) -> None:
        check_cancel(cancel)
        gate = self.gate
        if gate is not None and not gate.enter(cancel):
            raise cancelled_error()

    @property
    def generation(self) -> int:
        return self._generation

    def refresh(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    # -- reading -------------------------------------------------------------

    def _read(self, product: ProductRef, cancel: Any) -> None:
        """Wait as a fetch would, then check the product is listed and its
        metadata can be read."""
        self._wait(cancel)
        if not isinstance(product, ProductRef):
            raise QueryError(Issue(code="query.bad_value", message="A product is a ProductRef.", field="products",
                                   value=describe_value(product)))
        if not any(r.ref == product for r in self._scenario.products):
            # The product is the rejected value: shown shortened, not as the
            # issue's product.
            raise SelectionError(Issue(code="selection.unknown_product", message="This product is not in the catalog.",
                                       field="products", value=describe_value(str(product))))
        if product in self.unavailable:
            raise MetadataUnavailableError(
                Issue(code="metadata.unavailable", message=f"The metadata of {product} could not be read.", product=product,
                      retryable=True)
            )

    def products(self, *, cancel: Any = None) -> tuple:
        self._wait(cancel)
        return tuple(sorted(self._scenario.products, key=lambda r: (r.ref.dataset, r.ref.vintage)))

    def levels(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        self._read(product, cancel)
        return tuple(r for r in self._scenario.levels if r.product == product)

    def groups(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        self._read(product, cancel)
        return tuple(sorted((r for r in self._scenario.groups if r.product == product), key=lambda r: r.name))

    def variables(self, product: ProductRef, *, cancel: Any = None) -> tuple:
        self._read(product, cancel)
        return tuple(sorted((r for r in self._scenario.variables if r.product == product), key=lambda r: r.name))

    def group_schema(self, product: ProductRef, group: str, *, cancel: Any = None) -> GroupSchema:
        if not isinstance(group, str):
            raise QueryError(Issue(code="query.bad_value", message="A group is named by text.", field="groups",
                                   value=describe_value(group)))
        members = tuple(r for r in self.variables(product, cancel=cancel) if group in r.groups)
        if not members:
            raise SelectionError(Issue(code="selection.unknown_group", message="The product has no group of this name.",
                                       field="groups", product=product, value=describe_value(group)))
        return GroupSchema(product=product, group=group, members=members)

    def _levels_of(self, product: ProductRef) -> tuple:
        """The product's levels: its level records, and the levels its cases
        ask for."""
        found = [r.level for r in self._scenario.levels if r.product == product]
        for case in self._scenario.cases:
            found += [t.level for t in case.query.targets if t.product == product]
        return tuple(dict.fromkeys(found))

    def codes(self, product: ProductRef, level: Any, *, within: Any = None, pattern: Optional[str] = None,
              cancel: Any = None) -> Listing:
        """The codes of ``level`` found in the universes of the scenario's
        cases for that product and level: unique by product, level, parent
        path and code, in parent-path then code order."""
        self._read(product, cancel)
        if level not in self._levels_of(product):
            raise SelectionError(Issue(code="selection.unknown_level", message="The product has no such level.",
                                       field="levels", product=product, value=describe_value(getattr(level, "name", level))))
        constraint = normalize_within(level, within)
        regexes = compile_patterns(pattern, kind="codes", name="pattern")
        deadline = SearchDeadline(kind="codes") if regexes else None
        found = []
        seen = 0
        for case in self._scenario.cases:
            for t, target in enumerate(case.query.targets):
                if target.product != product or target.level != level:
                    continue
                universe = case.universes[t]
                pos = universe.position(level.name)
                name_pos = universe.position("NAME")
                parents = [(n, universe.position(n)) for n in level.requires]
                if pos is None or any(p is None for _, p in parents):
                    continue
                for row in universe.select(constraint):
                    seen += 1
                    if seen % CANCEL_EVERY == 0:
                        check_cancel(cancel)
                    path = tuple((n, row[p]) for n, p in parents)
                    if row[pos] is None or any(c is None for _, c in path) or not within_admits(constraint, path):
                        continue
                    name = row[name_pos] if name_pos is not None else None
                    if deadline is not None:
                        matched = bool(name) and pattern_search(regexes[0], name)
                        deadline.check()
                        if not matched:
                            continue
                    found.append(CodeRecord(product=product, level=level, code=row[pos], name=name, parents=path))
        check_cancel(cancel)
        filters = (("within", repr(constraint)),) if constraint else ()
        if regexes:
            filters += (("pattern", regexes.texts[0]),)
        return Listing(kind="codes", records=unique_codes(found), products=(product,), generation=self._generation, filters=filters)

    def search(self, kind: str, *, products: Any = None, patterns: Any = None, logic: Any = "all", match_in: Optional[str] = None,
               years: Any = None, groups: Any = None, cancel: Any = None) -> Listing:
        # Each argument is read once (an iterator gives what a list would),
        # and everything is refused before anything is read.
        years = None if years is None else sorted(normalize_years(years)) if kind == "products" else years
        groups = None if groups is None else sorted(normalize_groups(groups)) if kind == "variables" else groups
        refs = check_search_filters(kind, products=products, years=years, groups=groups)
        field = check_match_in(kind, match_in)
        logic = check_logic(logic)
        compiled = compile_patterns(patterns, kind=kind)
        generation = self._generation
        problems = []
        if kind == "products":
            records = self.products(cancel=cancel)
            if years is not None:
                wanted = set(years)
                records = tuple(r for r in records if r.ref.vintage in wanted)
            read = tuple(r.ref for r in records)
        else:
            getter = {"levels": self.levels, "groups": self.groups, "variables": self.variables}[kind]
            records = []
            read = []
            for ref in refs:
                try:
                    found = getter(ref, cancel=cancel)
                except MetadataUnavailableError as exc:
                    problems.extend(exc.issues)
                    continue
                records.extend(found)
                read.append(ref)
            if kind == "variables" and groups is not None:
                wanted = normalize_groups(groups)
                records = [r for r in records if wanted & set(r.groups)]
        matched = search_records(kind, records, patterns=compiled, logic=logic, match_in=field, cancel=cancel)
        listing = Listing(kind=kind, records=matched, products=tuple(read), generation=generation,
                          filters=listing_filters(patterns=None if patterns is None else compiled, logic=logic, match_in=field,
                                                  years=years, groups=groups))
        if problems:
            raise MetadataUnavailableError(tuple(problems), partial=listing)
        return listing
