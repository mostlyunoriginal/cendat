"""The query: complete, executable, saved, planned and run.

A :class:`Query` names its targets (a product, a level and what to ask for)
and its scope (one or more :class:`Clause` values). Construction checks the
shape of everything and reports every problem at once as a
:class:`~.errors.QueryError`. Whether a product, level or name exists is not
checked here; that needs metadata.

Also here: converting what a ``within`` argument accepts into clauses,
deciding which clauses apply to which targets, and the columns a target is
asked for (:func:`planned_columns`).

**A level selector applies to that level in every product.** A clause's
``levels`` names levels as :class:`~.ids.LevelRef` values, which carry no
product: when several products or vintages of a query share a level, a
clause limited to it applies to that level in each of them. A selector may
be given product-qualified (a ``(ProductRef, LevelRef)`` pair, or a level
record of the catalog); the query then checks that the level is selected in
no other product, and a query that would need different scopes for the
same level in two products or vintages is refused with ``query.bad_scope``
and a message saying to run two queries. The model is not extended: a
qualified selector is stored as its plain level.

**What a query records.** A query records what the user asked for and
nothing the engine adds: asking for boundaries leaves ``Options.geoids`` as
given. Whether an identifier column is fetched because the user asked or
because boundaries need it is decided by :func:`planned_columns`, and the
result's :class:`~.result.Column` says which (``added_for``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence, Union

from . import errors as E
from ._json import (
    BAD,
    Reader,
    canonical_json,
    check_schema,
    codes_to_json,
    digest_of,
    load_document,
)
from .ids import (
    ALL,
    LevelRef,
    ProductRef,
    is_code,
    is_level_name,
    is_name,
    mapping_view,
)

#: The schema number written by this version.
QUERY_SCHEMA = 1

MAX_TARGETS = 500
MAX_CLAUSES = 1_000
MAX_CODES_PER_CLAUSE = 10_000
MAX_NAMES = 50_000
MAX_JSON_BYTES = 5_000_000

#: Migrations of older query documents: ``{version: function(document) -> document}``.
QUERY_MIGRATIONS: dict = {}


# --------------------------------------------------------------------------
# Measures and targets
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Variables:
    """One or more variable names, unique, in the order given (duplicates
    collapse to their first occurrence)."""

    names: tuple

    def __post_init__(self) -> None:
        problems = E.Problems("variables")
        names = self.names
        if isinstance(names, str) or not isinstance(names, (tuple, list)):
            problems.add(E.QUERY_BAD_VALUE, "Variables takes a sequence of names.", path=("names",), value=names)
            problems.raise_if_any()
        if not names:
            problems.add(E.QUERY_BAD_VALUE, "Variables needs at least one name.", path=("names",))
        for i, name in enumerate(names):
            if not is_name(name):
                problems.add(
                    E.QUERY_BAD_NAME,
                    "A variable name is 1 to 64 letters, digits and underscores.",
                    path=("names", i),
                    value=name,
                )
        problems.raise_if_any()
        object.__setattr__(self, "names", tuple(dict.fromkeys(names)))

    def to_json(self) -> dict:
        return {"kind": "variables", "names": list(self.names)}


@dataclass(frozen=True, slots=True, kw_only=True)
class Group:
    """A whole group, requested as ``group(NAME)``."""

    name: str

    def __post_init__(self) -> None:
        if not is_name(self.name):
            raise E.QueryError(
                E.Issue(
                    code=E.QUERY_BAD_NAME,
                    message="A group name is 1 to 64 letters, digits and underscores.",
                    field="groups",
                    path=("name",),
                    value=E.describe_value(self.name),
                )
            )

    def to_json(self) -> dict:
        return {"kind": "group", "name": self.name}


Measures = Union[Variables, Group]


@dataclass(frozen=True, slots=True, kw_only=True)
class Target:
    """One product, one level, and what to ask for. Each target becomes one
    result set."""

    product: ProductRef
    level: LevelRef
    measures: Any

    def __post_init__(self) -> None:
        problems = E.Problems()
        if not isinstance(self.product, ProductRef):
            problems.add(E.QUERY_BAD_VALUE, "A target's product is a ProductRef.", path=("product",), field="products", value=self.product)
        if not isinstance(self.level, LevelRef):
            problems.add(E.QUERY_BAD_VALUE, "A target's level is a LevelRef.", path=("level",), field="levels", value=self.level)
        if not isinstance(self.measures, (Variables, Group)):
            problems.add(
                E.QUERY_BAD_VALUE,
                "A target's measures are Variables(...) or Group(...).",
                path=("measures",),
                field="variables",
                value=self.measures,
            )
        problems.raise_if_any()

    def to_json(self) -> dict:
        return {
            "product": self.product.to_json(),
            "level": self.level.to_json(),
            "measures": self.measures.to_json(),
        }


# --------------------------------------------------------------------------
# Clauses
# --------------------------------------------------------------------------


def _normalize_codes(value: Any, problems: E.Problems, path: tuple) -> Any:
    """One clause value: ``"*"``/``ALL``, one code, or an iterable of codes."""
    if value is ALL or value == "*":
        return ALL
    if isinstance(value, str):
        if is_code(value):
            return (value,)
        problems.add(
            E.QUERY_BAD_CODE,
            "A code is 1 to 20 letters, digits, '-', '_', '.' or spaces, starting with a letter or digit.",
            path=path,
            value=value,
        )
        return BAD
    if isinstance(value, Mapping):
        problems.add(E.QUERY_BAD_SCOPE, "A clause value cannot be a mapping.", path=path, value=value)
        return BAD
    if isinstance(value, (bytes, bytearray)) or not isinstance(value, Iterable):
        problems.add(
            E.QUERY_BAD_CODE,
            "A code is text, never a number: write '001', not 1.",
            path=path,
            value=value,
        )
        return BAD
    # read once, and at most one item more than a clause holds, so a long
    # (or endless) iterable is refused without being read to its end
    items: list = []
    for item in value:
        if len(items) >= MAX_CODES_PER_CLAUSE:
            problems.add(E.QUERY_TOO_LARGE, f"A clause holds at most {MAX_CODES_PER_CLAUSE:,} codes.", path=path,
                         value=f"more than {MAX_CODES_PER_CLAUSE:,}")
            return BAD
        items.append(item)
    if not items:
        problems.add(E.QUERY_BAD_SCOPE, "A clause value cannot be an empty list.", path=path)
        return BAD
    bad = False
    has_all = any(v is ALL or v == "*" for v in items)
    if has_all:
        if len(items) == 1:
            return ALL
        problems.add(E.QUERY_BAD_SCOPE, "A list cannot mix '*' with codes.", path=path, value=items)
        return BAD
    for j, item in enumerate(items):
        if isinstance(item, (list, tuple, set, frozenset, Mapping)):
            problems.add(E.QUERY_BAD_SCOPE, "A clause value cannot be a nested list.", path=path + (j,), value=item)
            bad = True
        elif not isinstance(item, str):
            problems.add(
                E.QUERY_BAD_CODE,
                "A code is text, never a number: write '001', not 1.",
                path=path + (j,),
                value=item,
            )
            bad = True
        elif not is_code(item):
            problems.add(
                E.QUERY_BAD_CODE,
                "A code is 1 to 20 letters, digits, '-', '_', '.' or spaces, starting with a letter or digit.",
                path=path + (j,),
                value=item,
            )
            bad = True
    if bad:
        return BAD
    return tuple(sorted(set(items)))


def _normalize_where(raw: Any, problems: E.Problems, path: tuple) -> Any:
    """A mapping or pairs of level name -> codes, as sorted pairs."""
    if isinstance(raw, Mapping):
        if not raw:
            problems.add(
                E.QUERY_BAD_SCOPE,
                "A clause that is an empty mapping names nothing; use 'us' for the whole nation.",
                path=path,
            )
            return BAD
        items = list(raw.items())
    elif isinstance(raw, (tuple, list)):
        items = []
        for i, pair in enumerate(raw):
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                problems.add(E.QUERY_BAD_SCOPE, "A clause is level name -> codes pairs.", path=path + (i,), value=pair)
                return BAD
            items.append((pair[0], pair[1]))
    else:
        problems.add(E.QUERY_BAD_SCOPE, "A clause is a mapping from level names to codes.", path=path, value=raw)
        return BAD
    seen = set()
    out = []
    bad = False
    for key, value in items:
        if not is_level_name(key):
            problems.add(E.QUERY_BAD_SCOPE, "A clause key is a level name.", path=path + (str(key),), value=key)
            bad = True
            continue
        if key in seen:
            problems.add(E.QUERY_BAD_SCOPE, "A clause names each level once.", path=path + (key,), value=key)
            bad = True
            continue
        seen.add(key)
        codes = _normalize_codes(value, problems, path + (key,))
        if codes is BAD:
            bad = True
        else:
            out.append((key, codes))
    if bad:
        return BAD
    return tuple(sorted(out, key=lambda kv: kv[0]))


def _selector(item: Any) -> tuple:
    """A level selector as ``(level, product or None)``: a LevelRef, a
    ``(ProductRef, LevelRef)`` pair, or a record with ``product`` and
    ``level`` (a catalog level record). None when it is none of those."""
    if isinstance(item, LevelRef):
        return item, None
    if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], ProductRef) and isinstance(item[1], LevelRef):
        return item[1], item[0]
    product, level = getattr(item, "product", None), getattr(item, "level", None)
    if isinstance(product, ProductRef) and isinstance(level, LevelRef):
        return level, product
    return None


@dataclass(frozen=True, slots=True, kw_only=True)
class Clause:
    """Part of a scope: level name -> codes (or ``ALL``), optionally limited to
    some levels.

    ``where`` may be given as a mapping or as pairs; it is stored as pairs
    sorted by level name, each value ``ALL`` or a tuple of codes sorted in
    text order with duplicates removed, so the order codes were given in
    changes neither equality nor the query's digest. A clause
    with no keys (``where=()``) means "everything". ``levels=None`` lets the
    clause apply to every target it fits; a tuple of :class:`LevelRef` limits
    it to those levels, in every product that has them (see the module
    docstring); they are stored sorted, duplicates removed. A selector may
    also be given product-qualified, as a ``(ProductRef, LevelRef)`` pair or
    a level record: it is stored as its level, and the query it joins checks
    that no other product selects the same level.
    """

    where: tuple = ()
    levels: Optional[tuple] = None
    #: Product-qualified selectors as given: ``(level, products)`` pairs.
    #: Not part of the clause's value (equality, hash, JSON, digest).
    qualified: tuple = field(default=(), init=False, repr=False, compare=False, hash=False)

    def __post_init__(self) -> None:
        problems = E.Problems("within")
        where = _normalize_where(self.where, problems, ())
        levels = self.levels
        qualified: dict = {}
        if levels is not None:
            if not isinstance(levels, list) and _selector(levels) is not None:
                levels = (levels,)  # one selector: a LevelRef, a (ProductRef, LevelRef) pair or a record
            if not isinstance(levels, (tuple, list)):
                problems.add(E.QUERY_BAD_SCOPE, "A clause's levels are a sequence of LevelRef.", path=("levels",), value=levels)
                levels = BAD
            elif not levels:
                problems.add(
                    E.QUERY_BAD_SCOPE,
                    "levels=() would restrict the clause to no level; use None for every level.",
                    path=("levels",),
                )
                levels = BAD
            else:
                plain = []
                for i, item in enumerate(levels):
                    found = _selector(item)
                    if found is None:
                        problems.add(E.QUERY_BAD_SCOPE, "A clause's levels are LevelRef values.", path=("levels", i), value=item)
                        continue
                    level, product = found
                    plain.append(level)
                    if product is not None:
                        qualified.setdefault(level, set()).add(product)
                levels = tuple(sorted(set(plain), key=LevelRef.sort_key)) if not problems else BAD
        problems.raise_if_any()
        object.__setattr__(self, "where", where)
        object.__setattr__(self, "levels", levels)
        object.__setattr__(
            self,
            "qualified",
            tuple((lv, tuple(sorted(ps, key=lambda p: (p.dataset, p.vintage)))) for lv, ps in sorted(qualified.items(), key=lambda kv: LevelRef.sort_key(kv[0]))),
        )

    @property
    def where_map(self):
        """A read-only mapping view of ``where``."""
        return mapping_view(self.where)

    @property
    def keys(self) -> tuple:
        """The level names the clause mentions, sorted."""
        return tuple(k for k, _ in self.where)

    @property
    def n_codes(self) -> int:
        return sum(0 if v is ALL else len(v) for _, v in self.where)

    def to_json(self) -> dict:
        return {
            "where": {k: codes_to_json(v) for k, v in self.where},
            "levels": None if self.levels is None else [lv.to_json() for lv in self.levels],
        }

    def describe(self) -> str:
        """The clause written as ``within`` would accept it."""
        parts = []
        for key, codes in self.where:
            parts.append(f"{key!r}: " + ("'*'" if codes is ALL else repr(list(codes)) if len(codes) != 1 else repr(codes[0])))
        text = "{" + ", ".join(parts) + "}"
        if self.levels is not None:
            text += " for " + ", ".join(lv.name for lv in self.levels)
        return text


#: The whole nation: one clause with no keys.
NATION = (Clause(where=()),)


@dataclass(frozen=True, slots=True, kw_only=True)
class Options:
    """Extra columns and geometry, as the user asked for them.

    ``geometry=True`` does not change ``geoids``: boundaries are joined to
    rows by their identifier, so the identifier column is fetched for them
    whether or not it was asked for, and the result's column says why
    (:func:`planned_columns`)."""

    names: bool = False
    geoids: bool = False
    attributes: bool = False
    geometry: bool = False

    def __post_init__(self) -> None:
        problems = E.Problems("options")
        for name in ("names", "geoids", "attributes", "geometry"):
            if not isinstance(getattr(self, name), bool):
                problems.add(E.QUERY_BAD_VALUE, f"Option {E.quoted(name)} is True or False.", path=(name,), value=getattr(self, name))
        problems.raise_if_any()

    def to_json(self) -> dict:
        return {"names": self.names, "geoids": self.geoids, "attributes": self.attributes, "geometry": self.geometry}


# --------------------------------------------------------------------------
# Limits shared by every document that holds a scope or names
# --------------------------------------------------------------------------


def is_whole(value: Any) -> bool:
    """A whole number that is not a bool (so ``1.0`` and ``True`` are not)."""
    return isinstance(value, int) and not isinstance(value, bool)


def scope_limit_problems(scope: Sequence, problems: E.Problems) -> None:
    """Add a problem for each limit a scope passes: more than
    :data:`MAX_CLAUSES` clauses, or a clause with more than
    :data:`MAX_CODES_PER_CLAUSE` codes. A query and a selection share these."""
    for i, clause in enumerate(scope):
        if isinstance(clause, Clause) and clause.n_codes > MAX_CODES_PER_CLAUSE:
            problems.add(
                E.QUERY_TOO_LARGE,
                f"A clause holds at most {MAX_CODES_PER_CLAUSE:,} codes.",
                path=("within", i),
                field="within",
                value=clause.n_codes,
            )
    if len(scope) > MAX_CLAUSES:
        problems.add(E.QUERY_TOO_LARGE, f"A scope has at most {MAX_CLAUSES:,} clauses.", path=("within",), field="within", value=len(scope))


def check_json_size(document: dict, what: str) -> None:
    """Raise ``QueryError`` (``query.too_large``) when ``document``'s
    canonical JSON is over :data:`MAX_JSON_BYTES`, the most a query or a
    selection document may take when it is read back."""
    size = len(canonical_json(document).encode("utf-8"))
    if size > MAX_JSON_BYTES:
        raise E.QueryError(
            E.Issue(
                code=E.QUERY_TOO_LARGE,
                message=f"A {E.shown_text(what)}'s JSON is at most {MAX_JSON_BYTES:,} bytes.",
                value=str(size),
            )
        )


def _qualified_problems(scope: Sequence, targets: Sequence, problems: E.Problems) -> None:
    """A product-qualified level selector whose level is also selected in
    another product: a level selector applies to that level in every
    product, so the query cannot scope them apart."""
    for ci, clause in enumerate(scope):
        if not isinstance(clause, Clause) or not clause.qualified:
            continue
        for level, products in clause.qualified:
            others = sorted({str(t.product) for t in targets if isinstance(t, Target) and t.level == level and t.product not in products})
            if not others:
                continue
            li = clause.levels.index(level)
            problems.add(
                E.QUERY_BAD_SCOPE,
                f"Clause {ci} is limited to level {E.quoted(level.name)} of {', '.join(E.clipped(p) for p in products)}, but a "
                f"clause's level selector applies to that level in every product of the query, and "
                f"{', '.join(E.clipped(o) for o in others)} also selects it. "
                "To scope the same level differently in two products or vintages, run two queries.",
                path=("within", ci, "levels", li),
                field="within",
                level=level,
                value=level.name,
            )


# --------------------------------------------------------------------------
# Query
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, kw_only=True)
class Query:
    """A complete, executable request: targets (result order), a scope that is
    never empty, and options.

    The same target given twice is collapsed to its first occurrence.
    """

    schema: int = QUERY_SCHEMA
    targets: tuple
    scope: tuple
    options: Options = Options()

    def __post_init__(self) -> None:
        problems = E.Problems()
        if not is_whole(self.schema) or self.schema != QUERY_SCHEMA:
            problems.add(E.QUERY_BAD_VALUE, f"This version writes query schema {QUERY_SCHEMA}, a whole number.", path=("schema",), value=self.schema)
        targets = self.targets
        if isinstance(targets, Target):
            targets = (targets,)
        if not isinstance(targets, (tuple, list)):
            problems.add(E.QUERY_BAD_VALUE, "A query's targets are a sequence of Target.", path=("targets",), field="targets", value=targets)
            targets = ()
        for i, target in enumerate(targets):
            if not isinstance(target, Target):
                problems.add(E.QUERY_BAD_VALUE, "A query's targets are Target values.", path=("targets", i), field="targets", value=target)
        if not targets:
            problems.add(E.QUERY_NO_TARGETS, "A query needs at least one target.", path=("targets",), field="targets")
        targets = tuple(dict.fromkeys(targets)) if not problems else tuple(targets)
        if len(targets) > MAX_TARGETS:
            problems.add(E.QUERY_TOO_LARGE, f"A query has at most {MAX_TARGETS} targets.", path=("targets",), field="targets", value=len(targets))

        scope = self.scope
        if isinstance(scope, Clause):
            scope = (scope,)
        if not isinstance(scope, (tuple, list)):
            problems.add(E.QUERY_BAD_SCOPE, "A query's scope is a sequence of Clause.", path=("within",), field="within", value=scope)
            scope = (Clause(),)
        if not scope:
            problems.add(
                E.QUERY_EMPTY_SCOPE,
                "The scope is never empty: use NATION ('us') for the whole nation.",
                path=("within",),
                field="within",
            )
        for i, clause in enumerate(scope):
            if not isinstance(clause, Clause):
                problems.add(E.QUERY_BAD_SCOPE, "A query's scope holds Clause values.", path=("within", i), field="within", value=clause)
        scope_limit_problems(scope, problems)
        _qualified_problems(scope, targets, problems)

        if not isinstance(self.options, Options):
            problems.add(E.QUERY_BAD_VALUE, "A query's options are an Options value.", path=("options",), field="options", value=self.options)

        n_names = sum(
            len(t.measures.names) if isinstance(t.measures, Variables) else 1
            for t in targets
            if isinstance(t, Target)
        )
        if n_names > MAX_NAMES:
            problems.add(E.QUERY_TOO_LARGE, f"A query names at most {MAX_NAMES:,} variables and groups in all.", path=("targets",), field="targets", value=n_names)
        problems.raise_if_any()
        object.__setattr__(self, "targets", targets)
        object.__setattr__(self, "scope", tuple(scope))
        check_json_size(self.to_json(), "query")

    # JSON ---------------------------------------------------------------

    def to_json(self) -> dict:
        """The query as plain JSON types."""
        return {
            "schema": self.schema,
            "targets": [t.to_json() for t in self.targets],
            "scope": [c.to_json() for c in self.scope],
            "options": self.options.to_json(),
        }

    @classmethod
    def from_json(cls, data: Any) -> "Query":
        """Read an untrusted query document: JSON text, bytes or a mapping."""
        document = load_document(data, limit_bytes=MAX_JSON_BYTES, what="query")
        document = check_schema(document, current=QUERY_SCHEMA, migrations=QUERY_MIGRATIONS, what="query")
        reader = Reader()
        return reader.finish(read_query(reader, document, ()))

    def digest(self) -> str:
        """``"sha256:"`` and the hash of the canonical JSON."""
        return digest_of(self.to_json())

    def save(self, path: Any, *, overwrite: bool = False) -> None:
        """Write the query to ``path`` as JSON, atomically
        (:func:`~.queryfile.save_query`)."""
        from .queryfile import save_query

        save_query(self, path, overwrite=overwrite)

    @classmethod
    def load(cls, path: Any) -> "Query":
        """Read a query file as untrusted input
        (:func:`~.queryfile.load_query`)."""
        from .queryfile import load_query

        return load_query(path)

    def to_python(self) -> str:
        """The Python script that rebuilds the query from a literal of its
        JSON and runs it, reading the key from the environment variable
        ``CENSUS_API_KEY`` (:func:`~.queryfile.query_to_python`). The script
        never holds a key."""
        from .queryfile import query_to_python

        return query_to_python(self)

    @property
    def levels(self) -> tuple:
        """Each target's level, in target order."""
        return tuple(t.level for t in self.targets)


# --------------------------------------------------------------------------
# within -> clauses
# --------------------------------------------------------------------------


def scope_from_within(within: Any) -> tuple:
    """Convert what a ``within`` argument accepts into a tuple of clauses.

    Accepted: ``"us"`` in any case (the nation); a mapping from a level name to
    one code, an iterable of codes, or ``"*"``; a :class:`Clause`; or a
    non-empty list or tuple of those. Every problem is reported at once as
    :class:`~.errors.QueryError`.
    """
    problems = E.Problems("within")
    if isinstance(within, (list, tuple)):
        if not within:
            raise E.QueryError(
                E.Issue(
                    code=E.QUERY_EMPTY_SCOPE,
                    message="An empty list is not a scope: use 'us' for the whole nation.",
                    field="within",
                    path=("within",),
                )
            )
        out = []
        for i, item in enumerate(within):
            clauses = _one_within(item, problems, ("within", i))
            if clauses is not BAD:
                out.extend(clauses)
        problems.raise_if_any()
        return tuple(out)
    clauses = _one_within(within, problems, ("within",))
    problems.raise_if_any()
    return tuple(clauses)


def _one_within(item: Any, problems: E.Problems, path: tuple) -> Any:
    if isinstance(item, str):
        if item.lower() == "us":
            return NATION
        problems.add(
            E.QUERY_BAD_SCOPE,
            "The only text 'within' accepts is 'us'; give other scopes as a mapping such as {'state': '10'}.",
            path=path,
            value=item,
        )
        return BAD
    if isinstance(item, Clause):
        return (item,)
    if isinstance(item, Mapping):
        before = len(problems)
        where = _normalize_where(item, problems, path)
        if where is BAD or len(problems) != before:
            return BAD
        return (Clause(where=where),)
    if isinstance(item, (list, tuple)):
        problems.add(E.QUERY_BAD_SCOPE, "A scope list cannot hold another list.", path=path, value=item)
        return BAD
    problems.add(
        E.QUERY_BAD_SCOPE,
        "A scope is 'us', a mapping from level names to codes, a Clause, or a list of those.",
        path=path,
        value=item,
    )
    return BAD


# --------------------------------------------------------------------------
# Which clauses apply to which targets
# --------------------------------------------------------------------------


def clause_applies(clause: Clause, level: LevelRef) -> bool:
    """Whether ``clause`` applies to a target at ``level``.

    It does when its ``levels`` is ``None`` or contains ``level`` (as a full
    reference), and every key it names is the level's name or one of its
    parents. A level reference carries no product, so a clause limited to a
    level applies to that level in every product and vintage that has it.
    """
    if clause.levels is not None and level not in clause.levels:
        return False
    hierarchy = level.hierarchy
    return all(key in hierarchy for key in clause.keys)


def applicable_clauses(scope: Sequence[Clause], levels: Sequence[LevelRef]) -> tuple:
    """For each target level, the indices of the clauses that apply to it.

    Raises :class:`~.errors.ScopeError` with every misfit:
    ``scope.key_not_in_hierarchy`` for a level named in a clause's ``levels``
    whose hierarchy lacks one of the clause's keys;
    ``scope.clause_applies_to_nothing`` for any other clause that applies to
    no target; ``scope.level_unrestricted`` for a target no clause applies to.
    """
    scope = tuple(scope)
    levels = tuple(levels)
    problems = E.Problems("within")
    applies: list = [[] for _ in levels]
    for ci, clause in enumerate(scope):
        misfit = False
        if clause.levels is not None:
            for li, named in enumerate(clause.levels):
                missing = [k for k in clause.keys if k not in named.hierarchy]
                if missing:
                    misfit = True
                    problems.add(
                        E.SCOPE_KEY_NOT_IN_HIERARCHY,
                        f"Clause {ci} {E.clipped(clause.describe())} is limited to level {E.quoted(named.name)}, "
                        f"whose hierarchy ({' > '.join(E.shown_text(h) for h in named.hierarchy)}) has no "
                        f"{', '.join(E.quoted(m) for m in missing)}.",
                        path=("within", ci, "levels", li),
                        level=named,
                        value=", ".join(missing),
                    )
        hits = [ti for ti, level in enumerate(levels) if clause_applies(clause, level)]
        for ti in hits:
            applies[ti].append(ci)
        if not hits and not misfit:
            problems.add(
                E.SCOPE_CLAUSE_APPLIES_TO_NOTHING,
                f"Clause {ci} {E.clipped(clause.describe())} applies to none of the selected levels: "
                "a clause applies to a level only when every key it names is that level or one of its parents.",
                path=("within", ci),
                value=clause.describe(),
            )
    for ti, level in enumerate(levels):
        if applies[ti]:
            continue
        hint = _suggest_clause(scope, level)
        problems.add(
            E.SCOPE_LEVEL_UNRESTRICTED,
            f"No clause of the scope applies to level {E.quoted(level.name)} (target {ti:d}); "
            f"its hierarchy is {' > '.join(E.shown_text(h) for h in level.hierarchy)}.{E.clipped(hint)}",
            path=("within",),
            level=level,
            value=level.name,
        )
    problems.raise_if_any(E.ScopeError)
    return tuple(tuple(a) for a in applies)


def _suggest_clause(scope: tuple, level: LevelRef) -> str:
    for clause in scope:
        if clause.levels is not None:
            continue
        kept = tuple((k, v) for k, v in clause.where if k in level.hierarchy)
        if kept and len(kept) < len(clause.where):
            fitted = Clause(where=kept, levels=(level,))
            return f" Write a separate clause for it, for example {fitted.describe()}."
    return " Add a clause for it, for example Clause(where=(), levels=(that level,))."


# --------------------------------------------------------------------------
# The columns a target is asked for
# --------------------------------------------------------------------------

#: Why the engine added a column the user did not ask for: boundaries are
#: joined to rows by ``GEO_ID``.
ADDED_FOR = ("geometry",)


def planned_columns(query: Query, target: int, *, members: Optional[Sequence[str]] = None,
                    attributes: Sequence[str] = ()) -> tuple:
    """The columns target ``target`` of ``query`` is asked for, in result
    order, as ``(name, added_for)`` pairs: ``added_for`` is None for a
    column the query asks for and ``"geometry"`` for ``GEO_ID`` fetched only
    because boundaries need it.

    For variables: the names as given, then their attribute columns
    (``attributes``, when the options ask for them), then ``NAME`` and
    ``GEO_ID`` when asked. For a group: its members as the catalog gives
    them (``members``, required). Then ``GEO_ID`` for boundaries when it is
    not there already, and last the geography, outermost first. A name is
    listed once."""
    t = query.targets[target]
    out: dict = {}
    if isinstance(t.measures, Group):
        if members is None:
            raise ValueError("the columns of a group target come from the catalog: pass its members")
        names = list(members)
    else:
        names = list(t.measures.names)
        if query.options.attributes:
            names += list(attributes)
        if query.options.names:
            names.append("NAME")
        if query.options.geoids:
            names.append("GEO_ID")
    geography = tuple(t.level.hierarchy)
    for name in names:
        if name not in geography:
            out.setdefault(name, None)
    if query.options.geometry and "GEO_ID" not in out:
        out["GEO_ID"] = "geometry"
    for name in geography:
        out.setdefault(name, None)
    return tuple(out.items())


# --------------------------------------------------------------------------
# Reading JSON
# --------------------------------------------------------------------------


def read_product(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("dataset", "vintage"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        ProductRef,
        dataset=r.text(o["dataset"], path + ("dataset",)),
        vintage=r.integer(o["vintage"], path + ("vintage",)),
    )


def read_level(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("name", "sumlev", "requires"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        LevelRef,
        name=r.text(o["name"], path + ("name",)),
        sumlev=r.text(o["sumlev"], path + ("sumlev",), nullable=True),
        requires=r.array(o["requires"], path + ("requires",), r.text),
    )


def _described_or(value: Any) -> Any:
    """A saved issue's value, kept as it was written (it was shortened
    when the issue was made)."""
    return E.described(value) if isinstance(value, str) else value


def read_issue(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("code", "message", "field", "path", "product", "level", "value", "retryable", "status"))
    if o is BAD:
        return BAD

    def path_item(v: Any, p: tuple) -> Any:
        if isinstance(v, str):
            return E.described(v)  # kept as it was written
        if isinstance(v, int) and not isinstance(v, bool):
            return v
        return r.fail(p, "An issue path holds text and whole numbers.", value=v)

    product = o.get("product")
    level = o.get("level")
    return r.build(
        path,
        E.Issue,
        code=r.text(o["code"], path + ("code",)),
        message=r.text(o["message"], path + ("message",)),
        field=r.text(o["field"], path + ("field",), nullable=True),
        path=r.array(o["path"], path + ("path",), path_item),
        product=None if product is None else read_product(r, product, path + ("product",)),
        level=None if level is None else read_level(r, level, path + ("level",)),
        value=_described_or(r.text(o["value"], path + ("value",), nullable=True)),
        retryable=r.boolean(o["retryable"], path + ("retryable",)),
        status=r.integer(o["status"], path + ("status",), nullable=True),
    )


def read_measures(r: Reader, value: Any, path: tuple) -> Any:
    if not isinstance(value, dict):
        return r.fail(path, "Measures are an object with 'kind': 'variables' or 'group'.")
    if "kind" not in value:
        return r.fail(path + ("kind",), "Missing field 'kind'.", E.FILE_MISSING_FIELD, "kind")
    kind = value["kind"]
    if kind == "variables":
        o = r.obj(value, path, ("kind", "names"))
        if o is BAD:
            return BAD
        return r.build(path, Variables, names=r.array(o["names"], path + ("names",), r.text))
    if kind == "group":
        o = r.obj(value, path, ("kind", "name"))
        if o is BAD:
            return BAD
        return r.build(path, Group, name=r.text(o["name"], path + ("name",)))
    return r.fail(path + ("kind",), "Measures 'kind' is 'variables' or 'group'.", value=kind)


def read_target(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("product", "level", "measures"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Target,
        product=read_product(r, o["product"], path + ("product",)),
        level=read_level(r, o["level"], path + ("level",)),
        measures=read_measures(r, o["measures"], path + ("measures",)),
    )


def read_clause(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("where", "levels"))
    if o is BAD:
        return BAD
    where = o["where"]
    if not isinstance(where, dict):
        return r.fail(path + ("where",), "A clause's 'where' is a JSON object.")
    pairs = []
    for key, codes in where.items():
        decoded = r.codes_or_all(codes, path + ("where", key))
        if decoded is BAD:
            return BAD
        pairs.append((key, decoded))
    if not pairs:
        pairs = ()  # an empty object is the nation, as written by to_json
    levels = o["levels"]
    return r.build(
        path,
        Clause,
        where=tuple(pairs),
        levels=None if levels is None else r.array(levels, path + ("levels",), lambda v, p: read_level(r, v, p)),
    )


def read_options(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("names", "geoids", "attributes", "geometry"))
    if o is BAD:
        return BAD
    return r.build(
        path,
        Options,
        **{k: r.boolean(o[k], path + (k,)) for k in ("names", "geoids", "attributes", "geometry")},
    )


def read_query(r: Reader, value: Any, path: tuple) -> Any:
    o = r.obj(value, path, ("schema", "targets", "scope", "options"))
    if o is BAD:
        return BAD
    schema = r.integer(o["schema"], path + ("schema",))
    if schema is not BAD and schema != QUERY_SCHEMA:
        return r.fail(path + ("schema",), f"Expected query schema {QUERY_SCHEMA}.", E.FILE_NEWER_SCHEMA if schema > QUERY_SCHEMA else E.FILE_MALFORMED, schema)
    return r.build(
        path,
        Query,
        schema=schema,
        targets=r.array(o["targets"], path + ("targets",), lambda v, p: read_target(r, v, p)),
        scope=r.array(o["scope"], path + ("scope",), lambda v, p: read_clause(r, v, p)),
        options=read_options(r, o["options"], path + ("options",)),
    )


def read_part(read: Any, value: Any, path: tuple) -> Any:
    """Read one part of an untrusted, already parsed document (a query, a
    column, a failure, an issue, a coverage record) with its reader
    function, such as :func:`read_query`. Raises
    :class:`~.errors.QueryFileError` with every problem, its path under
    ``path``."""
    reader = Reader()
    return reader.finish(read(reader, value, path))


def read_query_part(value: Any, path: tuple) -> "Query":
    """A query held inside another untrusted document: its schema checked
    (and migrated) as :meth:`Query.from_json` does, then read."""
    if not isinstance(value, dict):
        raise E.QueryFileError(E.Issue(code=E.FILE_MALFORMED, message="A query is a JSON object.", field="file", path=path))
    value = check_schema(value, current=QUERY_SCHEMA, migrations=QUERY_MIGRATIONS, what="query")
    return read_part(read_query, value, path)
