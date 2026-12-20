"""Patterns and extents: exact set algebra on parts of a geography.

A **pattern** is one entry per position (each parent level, then the target
level), each a code or :data:`~.ids.ALL`. It stands for every place whose
code at each position equals the pattern's code, wherever the pattern names
one. A pattern whose wildcards all come after its codes is
*prefix-shaped*; that is the only shape a request can ask for.

An **extent** is a union of patterns (its *bases*) minus a union of patterns
(its *exclusions*): what a partition covers once the parts carved out of it
are taken away.

Everything here is decided without listing any wildcard. The rule that makes
that possible: a level has more codes than any finite ledger names, so a
pattern lies inside a finite union of patterns only when it lies inside one
of them (take, at each of its wildcard positions, a code that no pattern of
the union names: that place is in the union only if one member contains the
whole pattern). Each function below rests on it.

These are pure functions over tuples; :class:`PatternIndex` makes the
questions "which indexed patterns contain this one" and "which intersect
it" cost a few dictionary lookups instead of a scan.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional, Sequence

from .ids import ALL, is_code

__all__ = [
    "PatternIndex",
    "extent_contains",
    "extent_is_empty",
    "extent_overlap",
    "extent_subtract",
    "extents_divide",
    "is_pattern",
    "is_prefix_pattern",
    "pattern_contains",
    "pattern_intersection",
    "patterns_disjoint",
    "show_pattern",
    "uncovered",
]


def is_pattern(value: Any, width: Optional[int] = None) -> bool:
    """Whether ``value`` is a pattern (of ``width`` entries, when given)."""
    return (
        isinstance(value, tuple)
        and len(value) > 0
        and (width is None or len(value) == width)
        and all(v is ALL or is_code(v) for v in value)
    )


def is_prefix_pattern(pattern: Sequence) -> bool:
    """Whether every wildcard of ``pattern`` comes after every code."""
    seen_all = False
    for v in pattern:
        if v is ALL:
            seen_all = True
        elif seen_all:
            return False
    return True


def pattern_contains(outer: Sequence, inner: Sequence) -> bool:
    """Whether every place of ``inner`` is a place of ``outer``."""
    if len(outer) != len(inner):
        raise ValueError("patterns of different widths cannot be compared")
    for o, i in zip(outer, inner):
        if o is not ALL and o != i:
            return False
    return True


def pattern_intersection(a: Sequence, b: Sequence) -> Optional[tuple]:
    """The places common to ``a`` and ``b``, as a pattern; ``None`` when
    there are none."""
    if len(a) != len(b):
        raise ValueError("patterns of different widths cannot be compared")
    out = []
    for x, y in zip(a, b):
        if x is ALL:
            out.append(y)
        elif y is ALL or x == y:
            out.append(x)
        else:
            return None
    return tuple(out)


def patterns_disjoint(a: Sequence, b: Sequence) -> bool:
    """Whether ``a`` and ``b`` have no place in common."""
    return pattern_intersection(a, b) is None


def show_pattern(names: Sequence[str], pattern: Sequence) -> str:
    """``state=10 county=* <target>=003``: the parent names, then the target."""
    labels = tuple(names) + ("<target>",)
    if len(labels) != len(pattern):
        labels = tuple(f"#{i}" for i in range(len(pattern) - 1)) + ("<target>",)
    return " ".join(f"{labels[i]}={'*' if v is ALL else v}" for i, v in enumerate(pattern))


# --------------------------------------------------------------------------
# An index of patterns
# --------------------------------------------------------------------------


def _explicit(pattern: Sequence) -> tuple:
    return tuple([i for i, v in enumerate(pattern) if v is not ALL])


class PatternIndex:
    """Patterns with a value each, grouped by which positions they name.

    :meth:`supersets` lists the indexed patterns that contain a pattern;
    :meth:`intersecting` those that share a place with it. Both look up one
    dictionary per group of positions, so their cost does not grow with the
    number of patterns indexed.
    """

    __slots__ = ("_shapes", "_sub", "width", "_count")

    def __init__(self, items: Iterable = ()) -> None:
        self._shapes: dict = {}  # explicit positions -> {codes there: [(pattern, value)]}
        self._sub: dict = {}  # (shape, positions) -> {codes there: [(pattern, value)]}
        self.width: Optional[int] = None
        self._count = 0
        for pattern, value in items:
            self.add(pattern, value)

    def __len__(self) -> int:
        return self._count

    def add(self, pattern: Sequence, value: Any = None) -> None:
        pattern = tuple(pattern)
        if self.width is None:
            self.width = len(pattern)
        elif len(pattern) != self.width:
            raise ValueError("an index holds patterns of one width")
        shape = _explicit(pattern)
        key = tuple(pattern[i] for i in shape)
        self._shapes.setdefault(shape, {}).setdefault(key, []).append((pattern, value))
        self._count += 1
        if self._sub:
            self._sub = {}

    def supersets(self, pattern: Sequence) -> list:
        """The ``(pattern, value)`` entries whose pattern contains ``pattern``."""
        if self.width is None:
            return []
        out: list = []
        for shape, table in self._shapes.items():
            if all(pattern[i] is not ALL for i in shape):
                found = table.get(tuple(pattern[i] for i in shape))
                if found:
                    out.extend(found)
        return out

    def any_superset(self, pattern: Sequence) -> bool:
        """Whether some indexed pattern contains ``pattern``."""
        if self.width is None:
            return False
        for shape, table in self._shapes.items():
            if all(pattern[i] is not ALL for i in shape) and tuple(pattern[i] for i in shape) in table:
                return True
        return False

    def intersecting(self, pattern: Sequence) -> list:
        """The ``(pattern, value)`` entries whose pattern shares a place with
        ``pattern``."""
        if self.width is None:
            return []
        out: list = []
        for shape, table in self._shapes.items():
            common = tuple([i for i in shape if pattern[i] is not ALL])
            if common == shape:
                found = table.get(tuple(pattern[i] for i in shape))
                if found:
                    out.extend(found)
                continue
            sub = self._sub.get((shape, common))
            if sub is None:
                sub = {}
                for entries in table.values():
                    for entry in entries:
                        sub.setdefault(tuple(entry[0][i] for i in common), []).append(entry)
                self._sub[(shape, common)] = sub
            found = sub.get(tuple(pattern[i] for i in common))
            if found:
                out.extend(found)
        return out


def _index(patterns: Iterable) -> PatternIndex:
    return PatternIndex((p, None) for p in patterns)


# --------------------------------------------------------------------------
# Extents
# --------------------------------------------------------------------------


def extent_is_empty(bases: Sequence, excluding: Sequence = ()) -> bool:
    """Whether the extent has no place: every base lies inside one of the
    exclusions."""
    index = _index(excluding)
    return all(index.any_superset(b) for b in bases)


def extent_contains(bases: Sequence, excluding: Sequence, pattern: Sequence) -> bool:
    """Whether every place of ``pattern`` lies in the extent: inside one base
    and apart from every exclusion."""
    return any(pattern_contains(b, pattern) for b in bases) and all(patterns_disjoint(pattern, e) for e in excluding)


def extent_overlap(a: tuple, b: tuple) -> Optional[tuple]:
    """A pattern of places that both extents cover, or ``None`` when they
    are disjoint. Each extent is ``(bases, excluding)``."""
    a_bases, a_excl = a
    b_bases, b_excl = b
    excluded = _index(tuple(a_excl) + tuple(b_excl))
    for x in a_bases:
        for y in b_bases:
            w = pattern_intersection(x, y)
            if w is not None and not excluded.any_superset(w):
                return w
    return None


def extent_subtract(bases: Sequence, excluding: Sequence, removed: Iterable) -> tuple:
    """The extent less the ``removed`` patterns, as ``(bases, excluding)``.
    Each removed pattern must share a place with the extent."""
    excl = list(excluding)
    for r in removed:
        r = tuple(r)
        if not any(pattern_intersection(b, r) is not None for b in bases):
            raise ValueError(f"{r!r} is outside the extent")
        if r not in excl:
            excl.append(r)
    return tuple(bases), tuple(excl)


class _Region:
    __slots__ = ("key", "bases", "excluding", "_index")

    def __init__(self, key: Any, bases: Sequence, excluding: Sequence = ()) -> None:
        self.key = key
        self.bases = tuple(tuple(b) for b in bases)
        self.excluding = tuple(tuple(e) for e in excluding)
        self._index: Optional[PatternIndex] = None

    @property
    def index(self) -> PatternIndex:
        if self._index is None:
            self._index = _index(self.excluding)
        return self._index


def uncovered(pattern: Sequence, regions: PatternIndex, avoid: Optional[PatternIndex] = None, *, limit: int = 1_000_000,
              expand: Any = None) -> Optional[tuple]:
    """A part of ``pattern`` (less what ``avoid`` holds) that no region
    covers, or ``None`` when the regions cover all of it.

    ``regions`` indexes each region's bases with a value that has
    ``excluding`` and ``index`` (a :class:`PatternIndex` of its exclusions).
    The answer is exact: the generic place of a pattern (a fresh code at
    every wildcard) must lie in a region whose base contains the pattern and
    no exclusion of which contains it; what that region's exclusions take
    from the pattern is then checked the same way. Each step names one more
    position, so the search ends. ``limit`` bounds the steps for hostile
    input; past it, the pattern counts as uncovered.

    ``expand``, when given, is asked for a pattern no region covers: it may
    return the more explicit patterns that stand for it on some authority
    (a lookup that listed one of its wildcard positions), each then checked
    in its place, or ``None``.
    """
    stack = [tuple(pattern)]
    steps = 0
    while stack:
        c = stack.pop()
        steps += 1
        if steps > limit:
            return c
        if avoid is not None and avoid.any_superset(c):
            continue
        chosen = None
        for _, region in regions.supersets(c):
            if not region.index.any_superset(c):
                chosen = region
                break
        if chosen is None:
            pieces = expand(c) if expand is not None else None
            if pieces is None:
                return c
            stack.extend(tuple(x) for x in pieces if tuple(x) != c)
            continue
        for e, _ in chosen.index.intersecting(c):
            piece = pattern_intersection(c, e)
            if piece is not None and piece != c:
                stack.append(piece)
    return None


def extents_divide(parent: tuple, children: Sequence[tuple], *, limit: int = 1_000_000) -> list:
    """Whether ``children`` divide ``parent`` exactly: together they cover
    every place of it, none covers a place outside it, and no two share a
    place. Each extent is ``(bases, excluding)``. Returns the problems, each
    ``(kind, child index or None, other child index or None, pattern)`` with
    ``kind`` one of ``"outside"``, ``"overlap"`` or ``"uncovered"``; empty
    when the division is exact. Past ``limit`` candidate pairs the overlap
    search stops and adds ``("stopped", None, None, None)``."""
    problems: list = []
    p_bases, p_excl = parent
    p_region = _Region("parent", p_bases, p_excl)
    p_index = PatternIndex((b, p_region) for b in p_region.bases)
    regions = [_Region(k, b, e) for k, (b, e) in enumerate(children)]
    child_index = PatternIndex()
    for r in regions:
        for b in r.bases:
            child_index.add(b, r)
    # Each child inside the parent.
    for r in regions:
        for b in r.bases:
            w = uncovered(b, p_index, r.index)
            if w is not None:
                problems.append(("outside", r.key, None, w))
    # No two children share a place.
    examined = 0
    for r in regions:
        if examined > limit:
            break
        for b in r.bases:
            candidates = child_index.intersecting(b)
            examined += len(candidates)
            if examined > limit:
                problems.append(("stopped", None, None, None))
                break
            for q, other in candidates:
                if other.key <= r.key:
                    continue
                w = pattern_intersection(b, q)
                if w is not None and not r.index.any_superset(w) and not other.index.any_superset(w):
                    problems.append(("overlap", r.key, other.key, w))
    # The parent covered.
    for b in p_region.bases:
        w = uncovered(b, child_index, p_region.index)
        if w is not None:
            problems.append(("uncovered", None, None, w))
    return problems
