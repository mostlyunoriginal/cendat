"""From a draft to a query, and back. No Qt here.

:func:`compile_draft` takes a draft and what has been read from the catalog
so far and gives a :class:`Compiled`: a :class:`~cendat.contracts.Query`;
or the reasons it is not one yet, each at its field; or the reads it is
waiting for. The rules:

* one :class:`~cendat.contracts.ProductRef` per vintage; each chosen level
  in each vintage that has it, matched by name and parents (the catalog's
  level of that vintage, summary level included, is the target's level);
* only tables: the query requests groups; only variables: variables; both:
  variables, each table written out as its variables in that vintage (read
  from the catalog: until the read arrives, the compile waits for it);
* the scope is written per level. A clause applies to a level only when
  every key it names is that level or one of its parents
  (:func:`~cendat.contracts.clause_applies`), so for each chosen level the
  keys of each scope entry that the level's hierarchy has are kept (the
  state; the county when counties were named), and each clause is limited to
  the levels that share that fit. A level with neither key gets everything
  (the states chosen do not narrow it). When every chosen level has the same
  fit, the clauses carry no level limit. The nation is one clause with no
  keys; clauses from a file (``other``) are kept exactly;
* "kept where available": names a chosen vintage lacks (``gaps``, found by
  the engine's check) are left out of that vintage only, as long as some
  chosen vintage has them; a name no chosen vintage has is kept, and stays a
  problem.

:func:`draft_from_query` goes the other way, for a query from a file or a
sample, when the query can be said in the draft's terms.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from cendat.contracts import ALL, Clause, Group, Options, ProductRef, Query, QueryError, Target, Variables

from .model import NATION, OTHER, STATES, UNSET, Draft, DraftError, DraftOptions, LevelChoice, Scope, StateChoice

#: The draft's fields, in the order the pane shows them.
FIELDS = ("product", "vintages", "levels", "within", "variables", "options")

#: What is still needed, by field, in the pane's words.
NEEDED = {
    "product": "Choose a product",
    "vintages": "Choose a vintage",
    "levels": "Choose a geography level",
    "within": "Choose where: a state, a county or the whole nation",
    "variables": "Choose a table or a variable",
}


@dataclass(frozen=True)
class Reason:
    """Why the draft is not a query yet, or a note about it, at a field."""

    field: str
    text: str


@dataclass(frozen=True)
class Kept:
    """A name some chosen vintages lack, kept where available."""

    kind: str  # "variable" or "table"
    name: str
    missing: tuple  # the chosen vintages that lack it
    present: tuple  # the chosen vintages that have it


@dataclass(frozen=True)
class Compiled:
    """The outcome: ``query`` (when it compiles), ``reasons`` (when it does
    not), ``waiting`` (the reads it needs first: ``("levels" | "variables",
    dataset, vintage)``), and notes that hold either way."""

    query: Optional[Query] = None
    reasons: tuple = ()
    waiting: tuple = ()
    notes: tuple = ()
    kept: tuple = ()

    @property
    def ok(self) -> bool:
        return self.query is not None

    def reasons_at(self, name: str) -> tuple:
        return tuple(r.text for r in self.reasons if r.field == name)

    def notes_at(self, name: str) -> tuple:
        return tuple(r.text for r in self.notes if r.field == name)


class Known:
    """What has been read from the catalog, as the compile asks for it:
    ``levels(dataset, vintage)`` gives the product's levels (LevelRef
    values) or None while unread; ``members(dataset, vintage, table)``
    gives the table's estimates in that vintage (``()`` when the vintage
    lacks the table) or None while unread. :meth:`of_query` knows only the
    levels a query names (for :func:`draft_from_query`)."""

    def __init__(self, levels: Callable[[str, int], Any], members: Callable[[str, int, str], Any]) -> None:
        self.levels = levels
        self.members = members

    @classmethod
    def nothing(cls) -> "Known":
        return cls(lambda d, v: None, lambda d, v, t: None)

    @classmethod
    def of_query(cls, query: Query) -> "Known":
        by: dict = {}
        for t in query.targets:
            by.setdefault((t.product.dataset, t.product.vintage), []).append(t.level)
        return cls(lambda d, v: tuple(dict.fromkeys(by.get((d, v), ()))), lambda d, v, t: None)


# --------------------------------------------------------------------------
# Words used by the compile (the pane's words module says the rest)
# --------------------------------------------------------------------------


def years_text(years: Any) -> str:
    """``2013 to 2023``; ``2019, 2021 and 2023``; runs of consecutive years
    as ranges."""
    years = sorted(set(years))
    runs: list = []
    for y in years:
        if runs and y == runs[-1][1] + 1:
            runs[-1][1] = y
        else:
            runs.append([y, y])
    parts = [str(a) if a == b else (f"{a} and {b}" if b == a + 1 else f"{a} to {b}") for a, b in runs]
    if len(parts) <= 1:
        return "".join(parts)
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def kept_text(kept: Kept) -> str:
    """``B19013_001E is not published for 2012: kept where available
    (2013 to 2023 only)``."""
    return (f"{kept.name} is not published for {years_text(kept.missing)}: kept where available "
            f"({years_text(kept.present)} only)")


# --------------------------------------------------------------------------
# Compiling
# --------------------------------------------------------------------------


def _fit(level: LevelChoice, entry: StateChoice) -> tuple:
    """The where of one scope entry for one level: the keys its hierarchy
    has, as sorted pairs."""
    hierarchy = level.hierarchy
    where = []
    if "state" in hierarchy:
        if entry.counties is not None and "county" in hierarchy:
            where.append(("county", entry.counties))
        where.append(("state", (entry.state,)))
    return tuple(sorted(where))


def _wheres(level: LevelChoice, states: tuple) -> tuple:
    """The clauses (as wheres) of a level: states that keep only their state
    key share one clause; each state narrowed to counties has its own."""
    fits = [_fit(level, e) for e in states]
    if any(not f for f in fits):
        return ((),)
    plain = sorted({f[0][1][0] for f in fits if len(f) == 1})
    out = []
    if plain:
        out.append((("state", tuple(plain)),))
    out += sorted({f for f in fits if len(f) > 1})
    return tuple(out)


def _scope(draft: Draft, refs: dict) -> tuple:
    """``(clauses, reasons, notes)`` for the draft's scope over the chosen
    levels; ``refs`` maps a level's key to its LevelRef values (every
    vintage)."""
    scope = draft.scope
    levels = [lv for lv in draft.levels if refs.get(lv.key)]
    if scope.kind == OTHER:
        return scope.clauses, (), ()
    if scope.kind == NATION:
        return (Clause(where=()),), (), ()
    if scope.kind == UNSET:
        if levels and all("state" not in lv.hierarchy for lv in levels):
            return (Clause(where=()),), (), ()  # nationwide levels: nothing to choose
        return (), (Reason("within", NEEDED["within"]),), ()
    empty = [s.state for s in scope.states if s.counties == ()]
    if empty:
        return (), (Reason("within", "Choose at least one county of each state listed, or every county."),), ()
    notes = []
    groups: dict = {}
    for lv in levels:
        wheres = _wheres(lv, scope.states)
        if wheres == ((),):
            notes.append(Reason("within", f"The states chosen do not narrow {lv.name}: every {lv.name} is returned."))
        groups.setdefault(wheres, []).append(lv)
    if len(groups) <= 1:
        wheres = next(iter(groups), ())
        return tuple(Clause(where=w) for w in wheres), (), tuple(notes)
    clauses = []
    for wheres, members in groups.items():
        selector = tuple(r for lv in members for r in refs[lv.key])
        clauses += [Clause(where=w, levels=selector) for w in wheres]
    return tuple(clauses), (), tuple(notes)


def compile_draft(draft: Draft, known: Known, gaps: Any = frozenset()) -> Compiled:
    """See the module docstring. ``gaps``: ``(kind, name, vintage)`` the
    check found missing (``kind`` is ``variable`` or ``table``)."""
    reasons: list = []
    notes: list = []
    waiting: list = []
    if draft.dataset is None:
        reasons.append(Reason("product", NEEDED["product"]))
    if not draft.vintages:
        reasons.append(Reason("vintages", NEEDED["vintages"]))
    if not draft.levels:
        reasons.append(Reason("levels", NEEDED["levels"]))
    if draft.scope.kind == UNSET and draft.levels and any("state" in lv.hierarchy for lv in draft.levels):
        reasons.append(Reason("within", NEEDED["within"]))
    if draft.scope.kind == UNSET and not draft.levels:
        reasons.append(Reason("within", NEEDED["within"]))
    if not draft.tables and not draft.variables:
        reasons.append(Reason("variables", NEEDED["variables"]))
    if draft.dataset is None or not draft.vintages:
        return Compiled(reasons=tuple(reasons))
    dataset = draft.dataset

    # The levels of each vintage.
    available: dict = {}
    for v in draft.vintages:
        levels = known.levels(dataset, v)
        if levels is None:
            waiting.append(("levels", dataset, v))
        else:
            available[v] = tuple(levels)
    both = bool(draft.tables and draft.variables)
    members: dict = {}
    if both:
        for v in draft.vintages:
            for t in draft.tables:
                names = known.members(dataset, v, t)
                if names is None:
                    if ("variables", dataset, v) not in waiting:
                        waiting.append(("variables", dataset, v))
                else:
                    members[(v, t)] = tuple(names)
    if waiting:
        return Compiled(reasons=tuple(reasons), waiting=tuple(waiting))

    by_vintage: dict = {}  # vintage -> [(choice, ref)]
    refs: dict = {}  # level key -> refs across vintages
    for lv in draft.levels:
        has = [v for v in draft.vintages if any(lv.matches(r) for r in available[v])]
        if not has:
            reasons.append(Reason("levels", f"{lv.name} is not a level of {dataset} in {years_text(draft.vintages)}."))
            continue
        if len(has) < len(draft.vintages):
            missing = [v for v in draft.vintages if v not in has]
            notes.append(Reason("levels", f"{lv.name} is not published for {years_text(missing)}: kept where "
                                          f"available ({years_text(has)} only)."))
        for v in has:
            ref = next(r for r in available[v] if lv.matches(r))
            by_vintage.setdefault(v, []).append((lv, ref))
            refs.setdefault(lv.key, []).append(ref)
    refs = {k: tuple(dict.fromkeys(v)) for k, v in refs.items()}

    clauses, scope_reasons, scope_notes = _scope(draft, refs) if refs else ((), (), ())
    if draft.scope.kind != UNSET or refs:
        reasons += [r for r in scope_reasons if r not in reasons]
    notes += scope_notes

    # Measures, vintage by vintage, with what is kept where available.
    gaps = frozenset(gaps)
    kept: list = []

    def dropped(kind: str, name: str) -> frozenset:
        missing = frozenset(v for v in draft.vintages if (kind, name, v) in gaps)
        if missing and len(missing) < len(draft.vintages):
            kept.append(Kept(kind, name, tuple(sorted(missing)), tuple(v for v in draft.vintages if v not in missing)))
            return missing
        return frozenset()  # every chosen vintage lacks it: kept, and the check says so

    drop_vars = {n: dropped("variable", n) for n in draft.variables}
    drop_tables = {t: dropped("table", t) for t in draft.tables}
    if both:
        for t in draft.tables:
            lacking = [v for v in draft.vintages if not members.get((v, t))]
            if len(lacking) == len(draft.vintages):
                reasons.append(Reason("variables", f"{t} is not a table of {dataset} in {years_text(draft.vintages)}."))
            elif lacking and not drop_tables[t]:
                kept.append(Kept("table", t, tuple(lacking), tuple(v for v in draft.vintages if v not in lacking)))
                drop_tables[t] = frozenset(lacking)

    if reasons:
        return Compiled(reasons=tuple(reasons), notes=tuple(notes), kept=tuple(kept))
    targets = []
    for v in draft.vintages:
        product = ProductRef(dataset=dataset, vintage=v)
        for lv, ref in by_vintage.get(v, ()):
            if both or draft.request == "variables":
                names = [n for n in draft.variables if v not in drop_vars[n]]
                if both:
                    for t in draft.tables:
                        if v not in drop_tables[t]:
                            names += list(members.get((v, t), ()))
                if names:
                    targets.append(Target(product=product, level=ref, measures=Variables(names=tuple(names))))
            else:
                for t in draft.tables:
                    if v not in drop_tables[t]:
                        targets.append(Target(product=product, level=ref, measures=Group(name=t)))
    o = draft.options
    try:
        query = Query(targets=tuple(targets), scope=clauses,
                      options=Options(names=o.names, geoids=o.geoids, attributes=o.attributes, geometry=o.geometry))
    except QueryError as exc:
        out = []
        for issue in exc.issues:
            where = {"targets": "variables", "within": "within", "options": "options"}.get(issue.field or "", "variables")
            out.append(Reason(where, issue.message))
        return Compiled(reasons=tuple(out), notes=tuple(notes), kept=tuple(kept))
    return Compiled(query=query, notes=tuple(notes), kept=tuple(kept))


# --------------------------------------------------------------------------
# From a query to a draft
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FromQuery:
    """``draft`` when the query can be said in the draft's terms, else
    ``reason`` (in words)."""

    draft: Optional[Draft] = None
    reason: Optional[str] = None
    details: tuple = field(default=())


def _scope_of(query: Query, levels: tuple) -> Scope:
    """The query's scope as the pane draws it, when compiling it back gives
    the same clauses; else the clauses kept as they are (``other``)."""
    scope = query.scope
    if len(scope) == 1 and not scope[0].where and scope[0].levels is None:
        return Scope(NATION)
    states: dict = {}
    drawable = True
    for clause in scope:
        where = dict(clause.where)
        if not where and clause.levels is not None:
            continue  # everything, for levels the states do not narrow
        if set(where) - {"state", "county"} or "state" not in where or where["state"] is ALL:
            drawable = False
            break
        counties = where.get("county")
        if counties is ALL:
            drawable = False
            break
        for s in where["state"]:
            if counties is None:
                states.setdefault(s, None)
            elif len(where["state"]) != 1:
                drawable = False
            else:
                have = states.get(s)
                states[s] = tuple(have or ()) + tuple(counties)
    if drawable and states:
        try:
            candidate = Scope(STATES, tuple(StateChoice(s, c) for s, c in states.items()))
        except DraftError:
            candidate = None
        if candidate is not None:
            draft = Draft(dataset="x", vintages=(2000,), levels=levels, scope=candidate, tables=("X",))
            refs = {lv.key: tuple(dict.fromkeys(t.level for t in query.targets if lv.matches(t.level))) for lv in levels}
            clauses, reasons, _ = _scope(draft, refs)
            if not reasons and tuple(clauses) == tuple(scope):
                return candidate
    return Scope(OTHER, clauses=tuple(scope))


def draft_from_query(query: Query) -> FromQuery:
    """The draft that compiles to ``query``, or why there is none (see the
    module docstring)."""
    targets = query.targets
    datasets = list(dict.fromkeys(t.product.dataset for t in targets))
    if len(datasets) != 1:
        return FromQuery(reason=f"It asks {len(datasets)} products at once ({', '.join(datasets[:4])}); the pane "
                                "builds a query of one product.")
    vintages = tuple(sorted({t.product.vintage for t in targets}))
    levels = tuple(dict.fromkeys(LevelChoice.of(t.level) for t in targets))
    groups = [t for t in targets if isinstance(t.measures, Group)]
    if groups and len(groups) != len(targets):
        return FromQuery(reason="It asks for whole tables for some places and single variables for others; the pane "
                                "asks for one or the other.")
    grid: dict = {}
    for t in targets:
        cell = grid.setdefault((t.product.vintage, LevelChoice.of(t.level).key), [])
        cell.append(t.measures.name if isinstance(t.measures, Group) else t.measures.names)
    shapes = {tuple(v) for v in grid.values()}
    if len(grid) != len(vintages) * len(levels) or len(shapes) != 1:
        return FromQuery(reason="It asks for different levels or measures in different vintages; the pane asks for "
                                "the same in every vintage.")
    (shape,) = shapes
    if groups:
        tables, variables = tuple(shape), ()
    else:
        if len(shape) != 1:
            return FromQuery(reason="It asks for several lists of variables for one level; the pane asks for one.")
        tables, variables = (), tuple(shape[0])
    o = query.options
    try:
        draft = Draft(dataset=datasets[0], vintages=vintages, levels=levels, scope=_scope_of(query, levels),
                      tables=tables, variables=variables,
                      options=DraftOptions(names=o.names, geoids=o.geoids, attributes=o.attributes, geometry=o.geometry))
    except DraftError as exc:
        return FromQuery(reason=str(exc))
    again = compile_draft(draft, Known.of_query(query))
    if again.query != query:
        return FromQuery(reason="The pane would write it differently (the order of its parts, or its geography); it "
                                "is shown as it is, and runs as it is.")
    return FromQuery(draft=draft)
