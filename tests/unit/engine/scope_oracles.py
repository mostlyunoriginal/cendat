"""Independent oracles for what a query's scope means.

Two definitions, by direct enumeration over a small explicit tree of
places, in plain Python. Nothing here imports or calls the code that
resolves a scope today (``cendat.contracts.scope_merge``, ``ledger_rules``,
``obligations``, ``patterns``, or anything in ``cendat.engine``); nothing
here imports ``cendat`` at all. A clause is a plain mapping from level name
to a tuple of codes; a level it does not name is open.

* :func:`places_in_scope` (oracle A) is **the definition of the set of
  places a scope means**: a place is in the scope when some clause matches
  it, and a clause matches a place when, at every level the clause names,
  the place's code is one of the clause's codes. Clauses are a union.
* :func:`named_obligations` (oracle B) is **the definition of what a scope
  obliges a client to confirm**: every code a clause names at the target
  level, under every concrete parent path that clause admits in the world
  (a named parent code as named, whether or not it exists; an open parent
  level as the codes that exist there under that prefix), is an obligation
  whether or not that place exists. :func:`unmet_obligations` says which
  obligations a result leaves unmet: each must have a row in the result, or
  evidence that the service was asked for exactly that place and answered
  that it has none, or the result must say plainly that the place is still
  owed (incomplete, with it among what is unresolved). A complete result
  cannot use the last.

:class:`IntersectionOracle` is a deliberately wrong oracle (clauses taken as
an intersection), kept only to show that the hand-worked examples in
``test_scope_oracles.py`` can tell a wrong definition from the right one.
"""

from __future__ import annotations

from typing import Callable, Iterable, Mapping, Optional, Sequence

__all__ = [
    "Tree",
    "clause_matches",
    "normalize_clause",
    "places_in_scope",
    "named_obligations",
    "unmet_obligations",
    "IntersectionOracle",
    "RightOracle",
]


class Tree:
    """A world: level names outermost first (the last is the target level),
    the places at the target level as full addresses (tuples of codes), and
    optionally parents that exist but have no children (``extra``: shorter
    addresses). Every prefix of a place or of an extra node exists."""

    def __init__(self, levels: Sequence[str], places: Iterable[Sequence[str]], extra: Iterable[Sequence[str]] = ()) -> None:
        self.levels = tuple(levels)
        if len(set(self.levels)) != len(self.levels) or not self.levels:
            raise ValueError("levels are distinct names, at least one")
        self.places = frozenset(tuple(p) for p in places)
        depth = len(self.levels)
        if any(len(p) != depth for p in self.places):
            raise ValueError("a place has one code per level")
        extra = [tuple(e) for e in extra]
        self.extra = tuple(sorted(set(extra)))
        if any(not 0 < len(e) < depth for e in extra):
            raise ValueError("an extra node is a parent: shorter than a place")
        nodes: set = set()
        for full in list(self.places) + extra:
            for k in range(1, len(full) + 1):
                nodes.add(full[:k])
        self.nodes = frozenset(nodes)
        kids: dict = {}
        for n in nodes:
            kids.setdefault(n[:-1], set()).add(n[-1])
        self._children = {k: tuple(sorted(v)) for k, v in kids.items()}

    @property
    def target(self) -> str:
        return self.levels[-1]

    def children(self, prefix: Sequence[str]) -> tuple:
        """The codes that exist at the next level under ``prefix`` (sorted);
        none under a prefix that does not exist."""
        return self._children.get(tuple(prefix), ())

    def exists(self, prefix: Sequence[str]) -> bool:
        return tuple(prefix) in self.nodes

    def __repr__(self) -> str:
        return f"Tree(levels={self.levels!r}, places={sorted(self.places)!r})"


def normalize_clause(levels: Sequence[str], clause: Mapping) -> dict:
    """A clause as ``{level: tuple of codes}``; ``"*"`` or ``None`` as a
    value means the level is open and is left out. A level the world does
    not have is an error of the test, not of the scope."""
    out = {}
    for name, codes in dict(clause).items():
        if name not in levels:
            raise ValueError(f"the clause names a level the world does not have: {name!r}")
        if codes in ("*", None):
            continue
        if isinstance(codes, str):
            codes = (codes,)
        out[name] = tuple(sorted(set(codes)))
    return out


def clause_matches(levels: Sequence[str], clause: Mapping, address: Sequence[str]) -> bool:
    """Whether ``clause`` matches the place at ``address``: at every level
    the clause names, the place's code is one of the clause's codes."""
    c = normalize_clause(levels, clause)
    return all(address[levels.index(name)] in codes for name, codes in c.items())


def places_in_scope(tree: Tree, clauses: Sequence[Mapping]) -> frozenset:
    """Oracle A. The set of places the scope means: every place of the
    world that some clause matches."""
    return frozenset(p for p in tree.places if any(clause_matches(tree.levels, c, p) for c in clauses))


def named_obligations(tree: Tree, clauses: Sequence[Mapping]) -> frozenset:
    """Oracle B. Every code a clause names at the target level, under every
    concrete parent path the clause admits in this world, whether or not the
    place exists. A parent level the clause names contributes its named
    codes (existing or not); an open parent level contributes the codes that
    exist there under the prefix built so far (none under a prefix that does
    not exist)."""
    levels = tree.levels
    out: set = set()
    for raw in clauses:
        c = normalize_clause(levels, raw)
        if tree.target not in c:
            continue
        prefixes: list = [()]
        for level in levels[:-1]:
            nxt = []
            for p in prefixes:
                codes = c[level] if level in c else tree.children(p)
                nxt.extend(p + (x,) for x in codes)
            prefixes = nxt
        for p in prefixes:
            for code in c[tree.target]:
                out.add(p + (code,))
    return frozenset(out)


def unmet_obligations(obligations: Iterable[tuple], *, rows: Iterable[tuple], answered_none: Iterable[tuple],
                      complete: bool, owed: Callable[[tuple], bool]) -> list:
    """The obligations a result leaves unmet, sorted. ``rows`` are the
    addresses the result holds; ``answered_none`` the addresses the service
    was asked for exactly and answered it has none of; ``owed(address)``
    whether the result says that place is still unresolved. A complete
    result may not lean on ``owed``."""
    have = set(rows)
    negative = set(answered_none)
    unmet = []
    for o in sorted(obligations):
        if o in have or o in negative:
            continue
        if not complete and owed(o):
            continue
        unmet.append(o)
    return unmet


class RightOracle:
    """Oracles A and B behind one interface, so a test of the oracles can be
    run against a deliberately wrong pair."""

    places = staticmethod(places_in_scope)
    obligations = staticmethod(named_obligations)


class IntersectionOracle:
    """Deliberately wrong: clauses taken as an intersection (a place must
    match every clause; an obligation must be named by every clause that
    names the target level). Used only to show the examples have teeth."""

    @staticmethod
    def places(tree: Tree, clauses: Sequence[Mapping]) -> frozenset:
        return frozenset(p for p in tree.places if clauses and all(clause_matches(tree.levels, c, p) for c in clauses))

    @staticmethod
    def obligations(tree: Tree, clauses: Sequence[Mapping]) -> frozenset:
        named = [named_obligations(tree, [c]) for c in clauses
                 if tree.target in normalize_clause(tree.levels, c)]
        if not named:
            return frozenset()
        out = set(named[0])
        for n in named[1:]:
            out &= n
        return frozenset(out)


def describe(tree: Tree, clauses: Sequence[Mapping], extra: Optional[str] = None) -> str:
    """A one-line description of a world and a scope, for failure messages."""
    text = f"levels={list(tree.levels)} places={sorted(tree.places)}"
    if tree.extra:
        text += f" childless={list(tree.extra)}"
    text += f" clauses={[dict(c) for c in clauses]}"
    return text if extra is None else f"{text} {extra}"
