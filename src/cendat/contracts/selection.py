"""The selection: what a helper or a query builder holds while a query is put
together.

A :class:`Selection` may be incomplete. Every entry names its product, so
nothing applies to every product by implication. Its operations are pure:
each returns a new selection. :meth:`Selection.compile` turns a complete
selection into a :class:`~.query.Query`, and :func:`selection_from_query` goes
the other way when the query can be expressed as a selection.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Optional

from . import errors as E
from ._json import BAD, Reader, check_schema, digest_of, load_document
from .ids import MAX_VINTAGE, MIN_VINTAGE, LevelRef, ProductRef
from .ids import is_name
from .query import (
    MAX_JSON_BYTES,
    MAX_NAMES,
    MAX_TARGETS,
    Clause,
    Group,
    Options,
    Query,
    Target,
    Variables,
    read_clause,
    read_level,
    read_options,
    read_product,
    check_json_size,
    is_whole,
    scope_limit_problems,
)

SELECTION_SCHEMA = 1
REQUEST_MODES = ("variables", "groups")

#: Migrations of older selection documents: ``{version: function(document) -> document}``.
SELECTION_MIGRATIONS: dict = {}


def _seq(value: Any) -> tuple:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise E.QueryError(
            E.Issue(code=E.QUERY_BAD_VALUE, message="Expected a sequence.", value=E.describe_value(value))
        )
    return tuple(value)


@dataclass(frozen=True, slots=True, kw_only=True)
class Selection:
    """A query being put together; possibly incomplete.

    Entries are unique (a repeat collapses to its first occurrence) and keep
    the order given. ``request`` is one mode for the whole selection:
    ``"variables"`` asks each product for its selected variables and nothing
    else; ``"groups"`` asks each product for each of its selected groups in
    full. Levels, groups and variables may only name selected products.
    """

    schema: int = SELECTION_SCHEMA
    years: tuple = ()
    products: tuple = ()
    levels: tuple = ()
    groups: tuple = ()
    variables: tuple = ()
    request: Optional[str] = None
    scope: Optional[tuple] = None
    options: Options = Options()

    def __post_init__(self) -> None:
        problems = E.Problems()
        if not is_whole(self.schema) or self.schema != SELECTION_SCHEMA:
            problems.add(E.QUERY_BAD_VALUE, f"This version writes selection schema {SELECTION_SCHEMA}, a whole number.", path=("schema",), value=self.schema)

        years = _seq(self.years)
        for i, year in enumerate(years):
            if not isinstance(year, int) or isinstance(year, bool) or not MIN_VINTAGE <= year <= MAX_VINTAGE:
                problems.add(E.QUERY_BAD_VALUE, f"A year is a whole number from {MIN_VINTAGE} to {MAX_VINTAGE}.", path=("years", i), field="years", value=year)

        products = _seq(self.products)
        for i, ref in enumerate(products):
            if not isinstance(ref, ProductRef):
                problems.add(E.QUERY_BAD_PRODUCT, "Selected products are ProductRef values.", path=("products", i), field="products", value=ref)

        def pairs(name: str, kind: type, field: str) -> tuple:
            out = _seq(getattr(self, name))
            for i, pair in enumerate(out):
                if not (
                    isinstance(pair, tuple)
                    and len(pair) == 2
                    and isinstance(pair[0], ProductRef)
                    and isinstance(pair[1], kind)
                ):
                    problems.add(
                        E.QUERY_BAD_VALUE,
                        f"Selection.{name} holds (ProductRef, {kind.__name__}) pairs.",
                        path=(name, i),
                        field=field,
                        value=pair,
                    )
            return out

        levels = pairs("levels", LevelRef, "levels")
        groups = pairs("groups", str, "groups")
        variables = pairs("variables", str, "variables")
        for name, entries in (("groups", groups), ("variables", variables)):
            for i, pair in enumerate(entries):
                if isinstance(pair, tuple) and len(pair) == 2 and isinstance(pair[1], str) and not is_name(pair[1]):
                    problems.add(
                        E.QUERY_BAD_NAME,
                        "A variable or group name is 1 to 64 letters, digits and underscores.",
                        path=(name, i),
                        field=name,
                        value=pair[1],
                    )
        if len(groups) + len(variables) > MAX_NAMES:
            problems.add(
                E.QUERY_TOO_LARGE,
                f"A selection names at most {MAX_NAMES:,} variables and groups in all.",
                path=("variables",),
                field="variables",
                value=len(groups) + len(variables),
            )
        if self.request is not None and self.request not in REQUEST_MODES:
            problems.add(E.QUERY_BAD_VALUE, "Selection.request is 'variables', 'groups' or None.", path=("request",), value=self.request)
        scope = self.scope
        if scope is not None:
            scope = _seq(scope)
            if not scope:
                problems.add(E.QUERY_EMPTY_SCOPE, "A selection's scope is None or at least one clause.", path=("within",), field="within")
            for i, clause in enumerate(scope):
                if not isinstance(clause, Clause):
                    problems.add(E.QUERY_BAD_SCOPE, "A selection's scope holds Clause values.", path=("within", i), field="within", value=clause)
            scope_limit_problems(scope, problems)
        if not isinstance(self.options, Options):
            problems.add(E.QUERY_BAD_VALUE, "Selection.options is an Options value.", path=("options",), field="options", value=self.options)
        problems.raise_if_any()

        years = tuple(dict.fromkeys(years))
        products = tuple(dict.fromkeys(products))
        levels = tuple(dict.fromkeys(levels))
        groups = tuple(dict.fromkeys(groups))
        variables = tuple(dict.fromkeys(variables))

        selected = set(products)
        for name, entries, field in (("levels", levels, "levels"), ("groups", groups, "groups"), ("variables", variables, "variables")):
            for i, (ref, item) in enumerate(entries):
                if ref not in selected:
                    problems.add(
                        E.SELECTION_PRODUCT_NOT_SELECTED,
                        f"{E.quoted(item if isinstance(item, str) else item.name)} belongs to {E.clipped(ref)}, "
                        "which is not a selected product.",
                        path=(name, i),
                        field=field,
                        product=ref,
                        value=item if isinstance(item, str) else item.name,
                    )
        if variables and self.request != "variables":
            problems.add(E.QUERY_BAD_VALUE, "A selection with variables requests 'variables'.", path=("request",), value=self.request)
        if groups and self.request is None:
            problems.add(E.QUERY_BAD_VALUE, "A selection with groups requests 'groups' or 'variables'.", path=("request",), value=self.request)
        problems.raise_if_any(E.SelectionError if all(i.code == E.SELECTION_PRODUCT_NOT_SELECTED for i in problems.issues) else E.QueryError)

        object.__setattr__(self, "years", years)
        object.__setattr__(self, "products", products)
        object.__setattr__(self, "levels", levels)
        object.__setattr__(self, "groups", groups)
        object.__setattr__(self, "variables", variables)
        object.__setattr__(self, "scope", scope)
        check_json_size(self.to_json(), "selection")

    # Pure operations ------------------------------------------------------

    def with_years(self, years: Iterable[int]) -> "Selection":
        """Years only filter what a product listing shows."""
        return replace(self, years=_seq(years))

    def with_products(self, refs: Iterable[ProductRef]) -> "Selection":
        """Levels, groups and variables of products no longer selected are
        dropped; the rest are kept."""
        refs = _seq(refs)
        keep = {r for r in refs if isinstance(r, ProductRef)}
        return replace(
            self,
            products=refs,
            levels=tuple(p for p in self.levels if p[0] in keep),
            groups=tuple(p for p in self.groups if p[0] in keep),
            variables=tuple(p for p in self.variables if p[0] in keep),
        )

    def with_levels(self, pairs: Iterable) -> "Selection":
        return replace(self, levels=_seq(pairs))

    def with_groups(self, pairs: Iterable) -> "Selection":
        """All variables are dropped; whole groups become the request."""
        return replace(self, groups=_seq(pairs), variables=(), request="groups")

    def with_variables(self, pairs: Iterable) -> "Selection":
        """Variables become the request; groups stay, as the filter they were
        listed under."""
        return replace(self, variables=_seq(pairs), request="variables")

    def with_scope(self, clauses: Optional[Iterable[Clause]]) -> "Selection":
        return replace(self, scope=None if clauses is None else _seq(clauses))

    def with_options(self, options: Options) -> "Selection":
        return replace(self, options=options)

    # Compiling -----------------------------------------------------------

    def gaps(self, scope: Optional[tuple] = None) -> tuple:
        """Every reason :meth:`compile` would refuse, as issues."""
        problems = E.Problems()
        if not self.products:
            problems.add(E.SELECTION_NO_PRODUCTS, "No product is selected.", field="products", path=("products",))
        for i, ref in enumerate(self.products):
            if not any(p == ref for p, _ in self.levels):
                problems.add(E.SELECTION_NO_LEVELS, f"No geography level is selected for {E.clipped(ref)}.", field="levels", path=("products", i), product=ref, value=str(ref))
            if not self._measures_for(ref):
                what = "variables" if self.request == "variables" else "groups"
                problems.add(
                    E.SELECTION_NO_MEASURES,
                    f"Nothing would be requested from {E.clipped(ref)}: select {what} for it, or deselect it.",
                    field="groups" if self.request == "groups" else "variables",
                    path=("products", i),
                    product=ref,
                    value=str(ref),
                )
        if scope is None and self.scope is None:
            problems.add(E.SELECTION_NO_SCOPE, "No scope is given: pass 'within', or 'us' for the whole nation.", field="within", path=("within",))
        return problems.issues

    def count_targets(self) -> int:
        """How many targets :meth:`compile` would make, counted without
        making them: for each product, its levels times its measures."""
        n_levels: dict = {}
        for p, _ in self.levels:
            n_levels[p] = n_levels.get(p, 0) + 1
        n_measures: dict = {}
        if self.request == "variables":
            for p, _ in self.variables:
                n_measures[p] = 1
        elif self.request == "groups":
            for p, _ in self.groups:
                n_measures[p] = n_measures.get(p, 0) + 1
        return sum(n_levels.get(p, 0) * n_measures.get(p, 0) for p in self.products)

    def _measures_for(self, ref: ProductRef) -> tuple:
        if self.request == "variables":
            names = tuple(n for p, n in self.variables if p == ref)
            return (Variables(names=names),) if names else ()
        if self.request == "groups":
            return tuple(Group(name=n) for p, n in self.groups if p == ref)
        return ()

    def compile(self, scope: Optional[Iterable[Clause]] = None, options: Optional[Options] = None) -> Query:
        """The query this selection describes.

        Uses the selection's own scope and options unless others are given.
        Raises :class:`~.errors.SelectionError` with every gap found. Targets
        come in product order, then level order, then group order.
        """
        scope_t = None if scope is None else _seq(scope)
        issues = self.gaps(scope_t)
        if issues:
            raise E.SelectionError(issues)
        n = self.count_targets()
        if n > MAX_TARGETS:
            raise E.QueryError(
                E.Issue(
                    code=E.QUERY_TOO_LARGE,
                    message=f"This selection would make {n:,} targets; a query has at most {MAX_TARGETS}.",
                    field="targets",
                    path=("targets",),
                    value=str(n),
                )
            )
        targets = []
        for ref in self.products:
            measures = self._measures_for(ref)
            for p, level in self.levels:
                if p != ref:
                    continue
                for m in measures:
                    targets.append(Target(product=ref, level=level, measures=m))
        return Query(
            targets=tuple(targets),
            scope=scope_t if scope_t is not None else self.scope,
            options=options if options is not None else self.options,
        )

    # JSON ---------------------------------------------------------------

    def to_json(self) -> dict:
        return {
            "schema": self.schema,
            "years": list(self.years),
            "products": [p.to_json() for p in self.products],
            "levels": [{"product": p.to_json(), "level": lv.to_json()} for p, lv in self.levels],
            "groups": [{"product": p.to_json(), "name": n} for p, n in self.groups],
            "variables": [{"product": p.to_json(), "name": n} for p, n in self.variables],
            "request": self.request,
            "scope": None if self.scope is None else [c.to_json() for c in self.scope],
            "options": self.options.to_json(),
        }

    @classmethod
    def from_json(cls, data: Any) -> "Selection":
        """Read an untrusted selection document: JSON text, bytes or a mapping."""
        document = load_document(data, limit_bytes=MAX_JSON_BYTES, what="selection")
        document = check_schema(document, current=SELECTION_SCHEMA, migrations=SELECTION_MIGRATIONS, what="selection")
        r = Reader()
        o = r.obj(
            document,
            (),
            ("schema", "years", "products", "levels", "groups", "variables", "request", "scope", "options"),
        )
        if o is BAD:
            return r.finish(BAD)

        def entry(kind: str):
            def read(v: Any, p: tuple) -> Any:
                e = r.obj(v, p, ("product", kind))
                if e is BAD:
                    return BAD
                product = read_product(r, e["product"], p + ("product",))
                item = read_level(r, e[kind], p + (kind,)) if kind == "level" else r.text(e[kind], p + (kind,))
                return BAD if BAD in (product, item) else (product, item)

            return read

        scope = o["scope"]
        value = r.build(
            (),
            cls,
            schema=r.integer(o["schema"], ("schema",)),
            years=r.array(o["years"], ("years",), r.integer),
            products=r.array(o["products"], ("products",), lambda v, p: read_product(r, v, p)),
            levels=r.array(o["levels"], ("levels",), entry("level")),
            groups=r.array(o["groups"], ("groups",), entry("name")),
            variables=r.array(o["variables"], ("variables",), entry("name")),
            request=r.text(o["request"], ("request",), nullable=True),
            scope=None if scope is None else r.array(scope, ("scope",), lambda v, p: read_clause(r, v, p)),
            options=read_options(r, o["options"], ("options",)),
        )
        return r.finish(value)

    def digest(self) -> str:
        return digest_of(self.to_json())


def selection_from_query(query: Query) -> Selection:
    """The selection that compiles back to exactly ``query``, with its scope and
    options.

    A query can say things a selection cannot: different variables for two
    levels of one product, groups and variable lists side by side, or targets
    in an order that compiling would not reproduce. Such a query raises
    :class:`~.errors.SelectionError` with ``selection.not_editable``.
    """
    if not isinstance(query, Query):
        raise E.QueryError(E.Issue(code=E.QUERY_BAD_VALUE, message="Expected a Query.", value=E.describe_value(query)))
    kinds = {type(t.measures) for t in query.targets}
    if len(kinds) != 1:
        raise _not_editable("it asks some targets for variables and others for whole groups")
    mode = "variables" if kinds == {Variables} else "groups"
    products: dict = {}
    levels: dict = {}
    groups: dict = {}
    variables: dict = {}
    for t in query.targets:
        products.setdefault(t.product, None)
        levels.setdefault((t.product, t.level), None)
        if mode == "groups":
            groups.setdefault((t.product, t.measures.name), None)
        else:
            first = variables.setdefault(t.product, t.measures.names)
            if first != t.measures.names:
                raise _not_editable(f"two levels of {E.clipped(t.product)} ask for different variables")
    try:
        selection = Selection(
            products=tuple(products),
            levels=tuple(levels),
            groups=tuple(groups),
            variables=tuple((p, n) for p, names in variables.items() for n in names),
            request=mode,
            scope=query.scope,
            options=query.options,
        )
    except E.CendatError:
        raise _not_editable("it cannot be written as a selection") from None
    if selection.count_targets() != len(query.targets):
        raise _not_editable("its targets are not the combinations a selection produces")
    try:
        rebuilt = selection.compile()
    except E.CendatError:  # pragma: no cover - counted above, so compile succeeds
        raise _not_editable("it cannot be rebuilt from a selection") from None
    if rebuilt.targets != query.targets:
        raise _not_editable("its targets are not in the order, or not the combinations, a selection produces")
    return selection


def is_editable(query: Query) -> bool:
    """Whether ``query`` can be expressed as a :class:`Selection`. Never
    raises for a query: anything that stops the selection being rebuilt
    answers ``False``."""
    if not isinstance(query, Query):
        return False
    try:
        selection_from_query(query)
    except E.CendatError:
        return False
    return True


def _not_editable(reason: str) -> E.SelectionError:
    return E.SelectionError(
        E.Issue(
            code=E.SELECTION_NOT_EDITABLE,
            message=f"This query cannot be opened as a selection because {reason}; it can still be run as it is.",
        )
    )
