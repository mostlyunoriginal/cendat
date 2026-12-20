"""The rules of the ledger, checked from what is recorded.

A target's ledger is its root partitions and the children split from them.
Every partition's **extent** is its own pattern less what it excludes
(:mod:`.patterns`). Three kinds of split are allowed, each a rule on
extents:

* **explicit**: the children divide the parent's target codes, each code
  once, under the parent's path;
* **carve-out**: one or more carved children, each a pattern inside the
  parent's extent and apart from the others (a carved pattern may itself be
  a wildcard, such as one state with every county), and one remainder with
  the parent's pattern, the parent's exclusions and the carved patterns;
* **refinement**: on the authority of a recorded lookup that is exactly the
  listing the parent needs (:func:`listing_found`), one child per code the
  lookup found at the parent's first wildcard position (less the codes
  excluded there), each keeping the parent's target codes and deeper
  wildcards; the parent's assertions are spread over the codes found; an
  assertion piece that a child's own reply could not show (an explicit
  code below a wildcard) is carved into a child of its own, still to be
  listed; an assertion whose code the lookup did not find becomes a carved
  child of its own (:func:`refinement`).

Children inherit the exclusions and assertions that fall inside them
(:func:`inherited`). :func:`split_problems` checks one split, with the same
functions the ledger operations use to make it; :func:`check_conservation`
checks a whole ledger against what was intended. :func:`deciding_work`
says which work decides a leaf (its latest run's) and :func:`decide_leaves`
what it decides.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from .ids import ALL, code_sort_key, is_code, is_level_name
from .patterns import (
    PatternIndex,
    is_prefix_pattern,
    pattern_contains,
    pattern_intersection,
    show_pattern,
    uncovered,
)
from .plan import Partition

DATA_WORK_KINDS = ("data", "confirm", "join")
#: The most overlaps :func:`check_conservation` lists; past it one line
#: says how many more there were.
MAX_REPORTED_OVERLAPS = 1000
#: The most problems :func:`check_conservation` and :func:`split_problems`
#: return; past it one line says how many more there were. Above
#: :data:`MAX_REPORTED_OVERLAPS`, so a stopped overlap pass is always said.
MAX_PROBLEMS = 2000
#: The most partition ids a problem names when it lists several.
MAX_SHOWN_IDS = 5
#: The most candidate pairs an overlap pass examines. A ledger built so
#: that every leaf shares places with every other would otherwise take time
#: in the square of its size; past this the pass stops and says so.
MAX_OVERLAP_CANDIDATES = 1_000_000


def _stopped(examined: int, found: int) -> str:
    return (f"the overlap check stopped after examining {examined:,} candidate pairs, "
            f"having found {found:,} overlap(s); the ledger is not accepted")


def show_ids(ids: Iterable[str]) -> str:
    """Ids for a message, sorted: at most :data:`MAX_SHOWN_IDS`, then how
    many more."""
    ids = sorted(ids)
    if len(ids) <= MAX_SHOWN_IDS:
        return ", ".join(ids)
    return ", ".join(ids[:MAX_SHOWN_IDS]) + f" and {len(ids) - MAX_SHOWN_IDS:,} more"


def bounded(problems: list, limit: int = MAX_PROBLEMS) -> list:
    """``problems`` cut to ``limit``, with one line saying how many more."""
    if len(problems) <= limit:
        return problems
    return problems[:limit] + [f"and {len(problems) - limit:,} more problem(s)"]


def pad(values: Sequence, width: int) -> tuple:
    """A pattern written for a shorter path (one value per path position,
    then the target) widened to ``width`` entries: the positions the path
    leaves out are wildcards."""
    values = tuple(values)
    if len(values) > width:
        raise ValueError("a pattern is wider than its target's levels")
    return values[:-1] + (ALL,) * (width - len(values)) + values[-1:]


def _sort_patterns(patterns: Iterable) -> list:
    return sorted(set(patterns), key=lambda p: tuple(code_sort_key(c) for c in p))


class _View:
    """A partition seen at its target's full width."""

    __slots__ = ("p", "bases", "excluding", "asserted", "_index")

    def __init__(self, p: Any, width: int) -> None:
        self.p = p
        self.bases = tuple(pad(b, width) for b in p.bases())
        self.excluding = tuple(pad(e, width) for e in p.excluding)
        self.asserted = tuple(pad(a, width) for a in p.asserted)
        self._index: Optional[PatternIndex] = None

    @property
    def index(self) -> PatternIndex:
        if self._index is None:
            self._index = PatternIndex((e, None) for e in self.excluding)
        return self._index


def target_names(partitions: Iterable[Partition]) -> Any:
    """The parent level names of a target, from its longest path; or a
    problem text when some path does not follow them."""
    sequences = [p.names for p in partitions]
    names = max(sequences, key=len) if sequences else ()
    for seq in sequences:
        if seq != names[: len(seq)]:
            return f"path levels {' > '.join(seq) or '(none)'} do not follow {' > '.join(names)}"
    return names


def outermost(patterns: Sequence) -> list:
    """The patterns that lie inside no other of them, in the order given."""
    index = PatternIndex((p, None) for p in patterns)
    return [p for p in patterns if not any(q != p for q, _ in index.supersets(p))]


# --------------------------------------------------------------------------
# The split rules, as functions the operations and the checker share
# --------------------------------------------------------------------------


def inherited(excluding: Sequence, asserted: Sequence, bases: Sequence) -> tuple:
    """``(excluding, asserted)`` of a child whose bases are ``bases``, split
    from a partition with these exclusions and assertions (all patterns of
    one width): the part of each exclusion inside the child, and the
    assertions inside the child that are not one of its own bases. Sorted
    tuples."""
    index = PatternIndex((e, None) for e in excluding)
    out_e = set()
    for b in bases:
        for e, _ in index.intersecting(b):
            out_e.add(pattern_intersection(e, b))
    out_a = {a for a in asserted if any(pattern_contains(b, a) and a != b for b in bases)}
    return tuple(_sort_patterns(out_e)), tuple(_sort_patterns(out_a))


def remainder_of(excluding: Sequence, asserted: Sequence, carved: Sequence) -> tuple:
    """``(excluding, asserted)`` of a carve-out's remainder: the parent's
    exclusions and the carved patterns; the parent's assertions that no
    carved pattern holds."""
    index = PatternIndex((q, None) for q in carved)
    return (tuple(_sort_patterns(set(excluding) | set(carved))),
            tuple(_sort_patterns(a for a in asserted if not index.any_superset(a))))


def refinement(bases: Sequence, excluding: Sequence, asserted: Sequence, k: int, found: Iterable) -> list:
    """The children a refinement at parent position ``k`` makes, on the
    authority of a listing that found the codes ``found`` there. Every
    pattern has one width. Each child is ``(bases, excluding, asserted,
    why)``, in order:

    * for each code found (in order), unless the parent excludes it there
      entirely: the parent's bases with that code at ``k``; the parent's
      assertions spread over it (an assertion with a wildcard at ``k``
      gives its piece with that code); a piece that is not a prefix (an
      explicit code below a wildcard, which no reply to the child could
      show) is carved into a child of its own, which the child excludes;
    * for each outermost assertion naming a code at ``k`` that the listing
      did not find: a carved child for it, owed a confirmation.

    No children: the listing left nothing of the parent."""
    bases = [tuple(b) for b in bases]
    index = PatternIndex((tuple(e), None) for e in excluding)
    asserted = [tuple(a) for a in asserted]
    found = set(found)
    out: list = []
    for f in sorted(found, key=code_sort_key):
        kids = tuple(b[:k] + (f,) + b[k + 1:] for b in bases if not index.any_superset(b[:k] + (f,) + b[k + 1:]))
        if not kids:
            continue  # excluded there entirely: covered elsewhere
        pieces = set()
        for a in asserted:
            if a[k] is not ALL and a[k] != f:
                continue
            for b in kids:
                w = pattern_intersection(a, b)
                if w is not None and w != b and not index.any_superset(w):
                    pieces.add(w)
        carved = outermost(_sort_patterns(w for w in pieces if not is_prefix_pattern(w)))
        held = PatternIndex((c, None) for c in carved)
        excl, _ = inherited(tuple(excluding), (), kids)
        out.append((kids, tuple(_sort_patterns(set(excl) | set(carved))),
                    tuple(_sort_patterns(w for w in pieces if not held.any_superset(w))), f"found {f}"))
        for c in carved:
            c_excl, _ = inherited(tuple(excluding), (), (c,))
            inside = tuple(_sort_patterns(w for w in pieces if w != c and pattern_contains(c, w)))
            out.append(((c,), c_excl, inside, f"an assertion under {f} below a wildcard, still to be listed"))
    unfound = [a for a in asserted if a[k] is not ALL and a[k] not in found and not index.any_superset(a)]
    for a in outermost(_sort_patterns(unfound)):
        excl, inside = inherited(tuple(excluding), asserted, (a,))
        out.append(((a,), excl, inside, f"asserted {a[k]}, which the lookup did not find"))
    return out


def first_wildcard(pattern: Sequence) -> Optional[int]:
    """The first parent position of ``pattern`` that is a wildcard (the
    target, last, is not a parent), or None."""
    return next((i for i, v in enumerate(tuple(pattern)[:-1]) if v is ALL), None)


def _request_problem(partition: Any, record: Any, names: tuple) -> Optional[str]:
    """Why ``record`` is not a lookup sent for exactly the listing
    ``partition`` needs, or None when it is (whatever came of it)."""
    w = getattr(record, "work", None)
    if w is None or w.kind != "lookup":
        return "is not a lookup"
    if partition.id not in w.partitions:
        return "was not made for it"
    width = len(names) + 1
    first = pad(partition.bases()[0], width)
    k = first_wildcard(first)
    if k is None:
        return "has no wildcard parent position to list"
    path = tuple((names[i], first[i]) for i in range(k))
    request = w.request
    if (request is None or request.endpoint != "data" or request.for_ != (names[k], ALL)
            or tuple(request.in_) != predicates(path) or tuple(w.expects.path) != path):
        where = " ".join(f"{n}={c}" for n, c in path) or "the whole nation"
        return f"did not list {names[k]} under {where}"
    return None


def _listing(partition: Any, record: Any, names: tuple) -> tuple:
    """``(codes found, None)`` when ``record`` is exactly the listing
    ``partition`` needs and answered it, else ``(None, why not)``."""
    why = _request_problem(partition, record, names)
    if why is not None:
        return None, why
    last = record.attempts[-1] if record.attempts else None
    if record.state == "answered":
        if not record.found or last is None or last.outcome != "ok":
            return None, "is not an answered lookup with the codes it found"
    elif record.state == "empty":
        if record.found or last is None or last.outcome != "empty":
            return None, "is not a lookup that found nothing"
    else:
        return None, "is not an answered lookup with the codes it found"
    n = len(record.found)
    if (record.rows is not None and record.rows != n) or (last.rows is not None and last.rows != n):
        return None, "counts other rows than the codes it found"
    return tuple(record.found), None


def listing_problem(partition: Any, record: Any, *, names: Sequence[str]) -> Optional[str]:
    """Why ``record`` is not evidence for ``partition`` under
    :func:`listing_found` ("was not made for it", "did not list county
    under state=10" ...), or None when it is."""
    return _listing(partition, record, tuple(names))[1]


def listing_found(partition: Any, record: Any, *, names: Sequence[str]) -> Optional[tuple]:
    """The codes ``record`` found for ``partition`` (possibly none), when it
    is exactly the listing the partition needs; else None.

    It is when it is a lookup made for the partition (the partition is
    among the work's partitions) whose request lists the level at the
    partition's first wildcard parent position under exactly the explicit
    codes above it (``for`` that level and every code, ``in`` those codes,
    nothing else), and whose record is consistent: answered with the codes
    it found, or empty with none, its last attempt agreeing, its row counts
    (where given) those codes. Any other lookup is evidence of nothing for
    the partition: not one for another partition, another level, another
    path or another place. ``names`` are the target's parent level names.
    Every rule that lets a listing settle or refine a branch reads it
    through this function. Products are checked where the query is known
    (:func:`cendat.contracts.obligations.obligation_problems`)."""
    return _listing(partition, record, tuple(names))[0]


def split_kind(parent: Partition, children: Sequence[Partition]) -> str:
    """``"refinement"`` when a child names a lookup, ``"explicit"`` for a
    parent with explicit codes, otherwise ``"carve-out"``."""
    if any(c.found_by is not None for c in children):
        return "refinement"
    return "explicit" if parent.codes is not ALL else "carve-out"


def split_problems(parent: Partition, children: Sequence[Partition], *, names: Sequence[str],
                   lookups: Optional[Mapping] = None) -> list:
    """Every way the split of ``parent`` into ``children`` breaks its rule.

    ``names`` are the target's parent level names (its longest path);
    ``lookups`` maps work ids to the work records available as evidence for
    a refinement: without them no refinement is accepted. Empty when the
    split is one of the three kinds and is exact.
    """
    names = tuple(names)
    width = len(names) + 1
    return _split_problems(_View(parent, width), [_View(c, width) for c in children], names, lookups)


def _split_problems(pv: _View, views: list, names: tuple, lookups: Optional[Mapping]) -> list:
    show = lambda p: show_pattern(names, p)  # noqa: E731
    out: list = []
    parent = pv.p
    children = [v.p for v in views]
    for c in children:
        if tuple(c.clauses) != tuple(parent.clauses):
            out.append(f"partition {c.id} (split from {parent.id}) names clauses {list(c.clauses)}, not its parent's {list(parent.clauses)}")
    kind = split_kind(parent, children)
    if kind == "explicit":
        out.extend(_explicit_problems(pv, views, show))
    elif kind == "carve-out":
        out.extend(_carve_problems(pv, views, show))
    else:
        out.extend(_refinement_problems(pv, views, names, lookups or {}, show))
    return bounded(out)


def _inherit_problems(child: _View, parent_id: str, expected: tuple, show: Any) -> list:
    """How a child's exclusions and assertions differ from ``expected``,
    ``(excluding, asserted)`` as :func:`inherited` gives them."""
    out = []
    excl, asserted = set(expected[0]), set(expected[1])
    mine = set(child.excluding)
    for e in _sort_patterns(excl - mine)[:MAX_REPORTED_OVERLAPS]:
        out.append(f"partition {child.p.id} (split from {parent_id}) does not exclude {show(e)}, which falls inside it and is excluded from its parent")
    for e in _sort_patterns(mine - excl)[:MAX_REPORTED_OVERLAPS]:
        out.append(f"partition {child.p.id} (split from {parent_id}) excludes {show(e)}, which its split does not exclude")
    have = set(child.asserted)
    for a in _sort_patterns(asserted - have)[:MAX_REPORTED_OVERLAPS]:
        out.append(f"partition {child.p.id} (split from {parent_id}) drops the assertion {show(a)}")
    for a in _sort_patterns(have - asserted)[:MAX_REPORTED_OVERLAPS]:
        out.append(f"partition {child.p.id} (split from {parent_id}) asserts {show(a)}, which its parent does not assert inside it")
    return out


def _explicit_problems(pv: _View, views: list, show: Any) -> list:
    P = pv.p
    out = []
    if len(views) < 2:
        out.append(f"partition {P.id} is split explicitly into {len(views)} child; an explicit split has at least two")
    counts: Counter = Counter()
    valid = []
    for v in views:
        c = v.p
        if c.path != P.path or c.codes is ALL:
            out.append(f"partition {c.id} (split from {P.id}) is not part of an explicit split: it must keep its parent's path and name some of its codes")
            continue
        valid.append(v)
        counts.update(c.codes)
    values = pv.bases[0][:-1]
    owners: dict = {}
    for v in valid:
        for code in v.p.codes:
            if counts[code] > 1:
                owners.setdefault(code, []).append(v.p.id)
    for code in sorted(owners)[:MAX_REPORTED_OVERLAPS]:
        ids = sorted(owners[code])
        out.append(f"partitions {ids[0]} and {ids[1]} overlap: both cover {show(values + (code,))}")
    children = show_ids(v.p.id for v in views)
    for code in sorted(set(P.codes) - set(counts))[:MAX_REPORTED_OVERLAPS]:
        out.append(f"partition {P.id} is split, but none of its children ({children}) covers {show(values + (code,))}")
    for v in valid:
        for code in v.p.codes:
            if code not in P.codes:
                out.append(f"partition {v.p.id} (split from {P.id}) covers {show(values + (code,))}, which its parent does not cover")
        out.extend(_inherit_problems(v, P.id, inherited(pv.excluding, pv.asserted, v.bases), show))
    return out


def _carve_problems(pv: _View, views: list, show: Any) -> list:
    P = pv.p
    out = []
    whole = pv.bases[0]
    remainders = [v for v in views if v.p.path == P.path and v.p.codes is ALL]
    if len(remainders) != 1:
        if not remainders:
            out.append(
                f"partition {P.id} is split, but none of its children ({show_ids(v.p.id for v in views)}) "
                f"covers {show(whole)}: a carve-out keeps one remainder with its parent's path and every code"
            )
        else:
            out.append(f"partition {P.id} has {len(remainders)} remainders ({show_ids(v.p.id for v in remainders)}); a carve-out has exactly one")
    carved: dict = {}
    for v in views:
        if remainders and v is remainders[0]:
            continue
        c = v.p
        if c.codes is not ALL and len(c.codes) != 1:
            out.append(f"partition {c.id} (split from {P.id}) is carved out with {len(c.codes)} codes; a carved child is one pattern")
            continue
        q = v.bases[0]
        if not pattern_contains(whole, q):
            out.append(f"partition {c.id} (split from {P.id}) covers {show(q)}, which its parent does not cover")
            continue
        if q == whole:
            out.append(f"partition {c.id} (split from {P.id}) carves out the whole of its parent")
            continue
        if pv.index.any_superset(q):
            out.append(
                f"partition {c.id} (split from {P.id}) carves out {show(q)}, which {P.id} has already carved out or excludes"
            )
            continue
        carved[c.id] = q
        out.extend(_inherit_problems(v, P.id, inherited(pv.excluding, pv.asserted, (q,)), show))
    index = PatternIndex((q, cid) for cid, q in carved.items())
    examined = found = 0
    for cid, q in sorted(carved.items()):
        candidates = index.intersecting(q)
        examined += len(candidates)
        if examined > MAX_OVERLAP_CANDIDATES:
            out.append(f"partition {P.id}: {_stopped(examined, found)}")
            break
        for other_q, other in candidates:
            if other > cid:
                found += 1
                if found <= MAX_REPORTED_OVERLAPS:
                    out.append(f"partitions {cid} and {other} overlap: both cover {show(pattern_intersection(q, other_q))}")
    if len(remainders) == 1:
        r = remainders[0]
        carved_set = set(carved.values())
        expected_e, expected_a = remainder_of(pv.excluding, pv.asserted, tuple(carved.values()))
        expected, mine = set(expected_e), set(r.excluding)
        lacking = _sort_patterns(expected - mine)
        for e in lacking[:MAX_REPORTED_OVERLAPS]:
            what = "carved out beside it" if e in carved_set else "excluded from its parent"
            out.append(f"partition {r.p.id} (the remainder of {P.id}) does not exclude {show(e)}, which is {what}; the two overlap")
        if len(lacking) > MAX_REPORTED_OVERLAPS:
            out.append(f"partition {r.p.id} (the remainder of {P.id}) fails to exclude {len(lacking) - MAX_REPORTED_OVERLAPS:,} more patterns")
        for e in _sort_patterns(mine - expected)[:MAX_REPORTED_OVERLAPS]:
            out.append(f"partition {r.p.id} (the remainder of {P.id}) excludes {show(e)}, which no child covers")
        for a in _sort_patterns(set(expected_a) - set(r.asserted))[:MAX_REPORTED_OVERLAPS]:
            out.append(f"partition {r.p.id} (the remainder of {P.id}) drops the assertion {show(a)}")
        for a in _sort_patterns(set(r.asserted) - set(expected_a))[:MAX_REPORTED_OVERLAPS]:
            out.append(f"partition {r.p.id} (the remainder of {P.id}) asserts {show(a)}, which its parent does not assert outside the carved children")
    return out


def _refinement_problems(pv: _View, views: list, names: tuple, lookups: Mapping, show: Any) -> list:
    P = pv.p
    out: list = []
    named = {v.p.found_by for v in views}
    if len(named) != 1 or None in named:
        out.append(f"partition {P.id} is refined, but its children do not all name one lookup ({show_ids(str(n) for n in named)})")
        return out
    (wid,) = named
    record = lookups.get(wid)
    if record is None:
        out.append(f"partition {P.id} is refined on the authority of lookup {wid}, which is not among the work records given")
        return out
    found, why = _listing(P, record, names)
    if found is None:
        out.append(f"partition {P.id} is refined by lookup {wid}, which {why}")
        return out
    k = first_wildcard(pv.bases[0])
    expected = {kids: (excl, asserted, label) for kids, excl, asserted, label in
                refinement(pv.bases, pv.excluding, pv.asserted, k, found)}
    seen: dict = {}
    for v in views:
        key = v.bases
        if key in seen:
            out.append(f"partitions {seen[key]} and {v.p.id} overlap: both cover {show(key[0])}")
            continue
        seen[key] = v.p.id
        if key not in expected:
            out.append(f"partition {v.p.id} covers {show(key[0])}, which lookup {wid} did not find under {P.id} and no assertion of {P.id} names")
            continue
        excl, asserted, _ = expected[key]
        out.extend(_inherit_problems(v, P.id, (excl, asserted), show))
    children = show_ids(v.p.id for v in views)
    missing = [key for key in expected if key not in seen]
    for key in missing[:MAX_REPORTED_OVERLAPS]:
        out.append(f"partition {P.id} is split, but none of its children ({children}) covers {show(key[0])} ({expected[key][2]} by {wid})")
    return out


def listing_leaves_nothing(partition: Partition, record: Any, *, names: Sequence[str]) -> bool:
    """Whether ``record`` is exactly the listing ``partition`` needs
    (:func:`listing_found`) and the refinement it allows has no children
    (:func:`refinement`): every code it found is excluded from the
    partition there entirely, and no assertion of the partition names a
    code it did not find. On the listing's authority the partition is then
    empty. ``names`` are the target's parent level names."""
    names = tuple(names)
    found = listing_found(partition, record, names=names)
    if found is None:
        return False
    pv = _View(partition, len(names) + 1)
    return not refinement(pv.bases, pv.excluding, pv.asserted, first_wildcard(pv.bases[0]), found)


# --------------------------------------------------------------------------
# Which work decides a leaf
# --------------------------------------------------------------------------


def run_order(records: Iterable) -> dict:
    """Each run named by the records, numbered in order of first appearance
    (a record without a run counts as one run of its own, ``None``)."""
    order: dict = {}
    for r in records:
        if r.run not in order:
            order[r.run] = len(order)
    return order


def deciding_work(records: Sequence, order: Mapping) -> tuple:
    """``(decider, problems)`` for the data, confirmation and join records
    of one partition: the latest run's join when its data came in chunks,
    else that run's one data or confirmation item. ``problems`` names every
    run whose records serve the partition more than once."""
    by_run: dict = {}
    for r in records:
        by_run.setdefault(r.run, []).append(r)
    problems = []
    deciders = {}
    for run, items in by_run.items():
        joins = [r for r in items if r.work.kind == "join"]
        chunks = {d for j in joins for d in j.work.depends_on}
        singles = [r for r in items if r.work.kind != "join" and r.work.id not in chunks]
        label = "a record without a run" if run is None else f"run {run}"
        if len(joins) > 1 or (joins and singles) or len(singles) > 1:
            ids = ", ".join(r.work.id for r in items)
            problems.append(f"{label} has more than one request deciding the partition ({ids}); one request batch serves one leaf")
        deciders[run] = joins[-1] if joins else singles[-1] if singles else None
    if not deciders:
        return None, problems
    latest = max(deciders, key=lambda run: order.get(run, -1))
    return deciders[latest], problems


def predicates(path: Sequence) -> tuple:
    """A path as a request's ``in`` predicates."""
    return tuple((name, ALL if code is ALL else (code,)) for name, code in path)


def asks_for_problems(record: Any, partition: Partition) -> list:
    """Whether a data, confirmation or join item asks for exactly its
    partition's pattern (its exclusions are applied to the rows)."""
    w = record.work
    out = []
    if tuple(w.expects.path) != tuple(partition.path) or w.expects.codes != partition.codes:
        out.append(f"work {w.id} expects a path or codes other than those of partition {partition.id}")
    if w.kind != "join" and w.request is not None and w.request.endpoint == "data":
        if w.request.for_ is None or w.request.for_[1] != partition.codes or tuple(w.request.in_) != predicates(partition.path):
            out.append(f"work {w.id} asks for a path or codes other than those of partition {partition.id}")
    return out


def chunk_work_id(fragment: str) -> str:
    """The chunk work a kept fragment came from (``f000123`` is the reply to
    ``w000123``)."""
    return "w" + fragment[1:]


def join_problems(record: Any, records: Mapping) -> list:
    """Why a join that ended answered or empty is not evidence for its
    leaf's data: every chunk it depends on must be a data item on record
    for the same one leaf that ended the same way (answered for an answered
    join, empty for an empty one), the chunks together must hold every
    column the join expects, and it combines no kept fragment (those are
    for inspection only, never joined again). Empty when the join stands."""
    w = record.work
    want = "empty" if record.state == "empty" else "answered"
    out = []
    held: set = set()
    if w.fragments:
        # Chunks kept from an earlier result are for inspection only.
        out.append(f"join {w.id} combines kept fragments ({', '.join(w.fragments[:3])}); a join combines only its own run's chunks")
    for wid, what in [(d, "chunk") for d in w.depends_on]:
        chunk = records.get(wid)
        if chunk is None:
            out.append(f"join {w.id} combines {wid} ({what}), which is not on record")
        elif chunk.work.kind != "data" or tuple(chunk.work.partitions) != tuple(w.partitions):
            out.append(f"join {w.id} combines {wid} ({what}), which is not a data item for its partition")
        elif chunk.state != want:
            out.append(f"join {w.id} ended {record.state}, but {wid} ({what}) ended {chunk.state}")
        else:
            held.update(chunk.work.expects.columns)
    if not out and want == "answered":
        lacking = [c for c in w.expects.columns if c not in held]
        if lacking:
            out.append(f"join {w.id} ended answered, but no chunk it combines holds {', '.join(lacking[:5])}")
    return out


# --------------------------------------------------------------------------
# What decides a leaf
# --------------------------------------------------------------------------


def ledger_order(partitions: Iterable[Partition]) -> tuple:
    """The partitions with every split child placed after its parent, in
    child order, and the roots in the order given."""
    items = list(partitions)
    children: dict = {}
    roots = []
    known = {p.id for p in items}
    for p in items:
        if p.split_from is not None and p.split_from in known:
            children.setdefault(p.split_from, []).append(p)
        else:
            roots.append(p)
    out: list = []
    stack = list(reversed(roots))
    seen: set = set()
    while stack:
        p = stack.pop()
        if p.id in seen:
            continue
        seen.add(p.id)
        out.append(p)
        stack.extend(reversed(sorted(children.get(p.id, ()), key=lambda x: _child_key(x.id))))
    return tuple(out)


def parents_of(partitions: Iterable[Partition]) -> frozenset:
    """The ids of partitions that have been split."""
    return frozenset(p.split_from for p in partitions if p.split_from is not None)


def _unresolved_kind(record: Any) -> str:
    if record.failure is not None:
        return record.failure.kind
    return record.state


def _decide(decider: Any, records: Mapping) -> tuple:
    """(data outcome, reason, unresolved columns) from the work that decides
    a leaf."""
    if decider.work.kind == "join":
        if decider.state in ("answered", "expanded", "empty"):
            if join_problems(decider, records):
                return "unresolved", "chunk_join_failed", ()
            return ("empty" if decider.state == "empty" else "answered"), None, ()
        chunks = [records[d] for d in decider.work.depends_on if d in records]
        failed = [c for c in chunks if c.state not in ("answered", "empty", "expanded")]
        if decider.state in ("not_attempted", "cancelled") and failed:
            arrived = {n for c in chunks if c not in failed for n in c.work.expects.columns}
            columns = tuple(dict.fromkeys(n for c in failed for n in c.work.expects.columns if n not in arrived))
            return "unresolved", _unresolved_kind(failed[0]), columns
        return "unresolved", _unresolved_kind(decider), ()
    if decider.state in ("answered", "expanded"):
        return "answered", None, ()
    if decider.state == "empty":
        return "empty", None, ()
    return "unresolved", _unresolved_kind(decider), ()


def _reason_of(partition: Partition) -> str:
    code = partition.reason.code if partition.reason is not None else "not_attempted"
    return code[len("failure."):] if code.startswith("failure.") else code


@dataclass(frozen=True)
class LeafDecision:
    """How a leaf's data outcome was decided: the outcome, its reason, the
    columns still missing, the work whose reply holds its rows
    (``settled_by``) and the work that decided it (``work``)."""

    data: str
    reason: Optional[str] = None
    columns: tuple = ()
    settled_by: Optional[str] = None
    work: Optional[str] = None


def decide_leaves(partitions: Iterable[Partition], work: Iterable) -> dict:
    """Each leaf's :class:`LeafDecision`, by id: the one derivation of a
    leaf's data outcome, which building coverage uses and checking it
    repeats.

    A leaf is decided by its own current work: the latest run's data or
    confirmation item, or that run's join when its data came in chunks (a
    join stands only with every chunk it combines, :func:`join_problems`).
    Without data work of its own, a leaf whose latest lookup is exactly
    the listing it needs and leaves nothing of it
    (:func:`listing_leaves_nothing`) is empty; a branch waiting for a lookup
    (not ``resolved``) whose latest lookup did not answer is unresolved
    with that lookup's failure, and one that was listed but not refined is
    unresolved, ``not_attempted``. A leaf made when its parent's reply
    arrived without some codes is the one child left without work of its
    own: that reply settled it. A sibling's work, an older run's, or a
    listing made for another place never decides a leaf. Otherwise the
    state the resolver gave it.
    """
    ordered = ledger_order(partitions)
    by_id = {p.id: p for p in ordered}
    split = parents_of(ordered)
    work = tuple(work)
    records = {r.work.id: r for r in work}
    order = run_order(work)
    data: dict = {}
    looked: dict = {}
    for r in work:
        if r.work.kind in DATA_WORK_KINDS and len(r.work.partitions) == 1:
            data.setdefault(r.work.partitions[0], []).append(r)
        elif r.work.kind == "lookup":
            for pid in r.work.partitions:
                looked.setdefault(pid, []).append(r)
    children: dict = {}
    by_target: dict = {}
    for p in ordered:
        by_target.setdefault(p.target, []).append(p)
        if p.split_from is not None:
            children.setdefault(p.split_from, []).append(p.id)
    names_of: dict = {}
    out: dict = {}
    for p in ordered:
        if p.id in split:
            continue
        own = data.get(p.id)
        decider = deciding_work(own, order)[0] if own else None
        if decider is not None:
            d, reason, columns = _decide(decider, records)
            out[p.id] = LeafDecision(d, reason, columns, decider.work.id if d == "answered" else None, decider.work.id)
            continue
        lookups = looked.get(p.id)
        if lookups:
            if p.target not in names_of:
                names_of[p.target] = target_names(by_target[p.target])
            names = names_of[p.target]
            # The latest lookup that is the listing this leaf needs; any
            # other lookup naming it is evidence of nothing about it.
            mine = [r for r in lookups if isinstance(names, tuple) and _request_problem(p, r, names) is None]
            latest = mine[-1] if mine else None
            if latest is not None:
                if listing_leaves_nothing(p, latest, names=names):
                    out[p.id] = LeafDecision("empty", work=latest.work.id)
                    continue
                if p.state != "resolved":
                    if latest.state in ("answered", "empty"):
                        # Listed, but not refined: what it holds was not asked for.
                        out[p.id] = LeafDecision("unresolved", "not_attempted", work=latest.work.id)
                    else:
                        out[p.id] = LeafDecision("unresolved", _unresolved_kind(latest), work=latest.work.id)
                    continue
        parent = p.split_from
        if parent is not None and parent in by_id:
            pdec = deciding_work(data.get(parent, ()), order)[0] if data.get(parent) else None
            if pdec is not None and pdec.state == "expanded":
                idle = [k for k in children.get(parent, ()) if k not in data and k not in looked]
                if idle == [p.id]:
                    out[p.id] = LeafDecision("answered", None, (), pdec.work.id, pdec.work.id)
                    continue
        if p.state == "empty":
            out[p.id] = LeafDecision("empty")
        elif p.state == "unresolved":
            out[p.id] = LeafDecision("unresolved", _reason_of(p))
        else:
            out[p.id] = LeafDecision("unresolved", "not_attempted")
    return out


# --------------------------------------------------------------------------
# Conservation
# --------------------------------------------------------------------------


class _Entry:
    __slots__ = ("pid", "p", "outcome", "coverage", "children", "view")

    def __init__(self, item: Any) -> None:
        partition = getattr(item, "partition", None)
        if isinstance(partition, Partition) and hasattr(item, "data"):
            self.outcome = item.data
            self.coverage = True
        elif isinstance(item, Partition):
            partition = item
            self.outcome = item.state
            self.coverage = False
        else:
            raise TypeError(f"a ledger holds Partition or PartitionCoverage values, not {type(item).__name__}")
        self.p = partition
        self.pid = partition.id
        self.children: list = []
        self.view: Optional[_View] = None


class _Intended:
    """An intended region, shaped like a partition for :class:`_View`.
    ``owed`` is set for a region given as a partition: its own explicit
    patterns and its assertions are obligations a root must hold, not only
    places some leaf must cover."""

    __slots__ = ("path", "codes", "excluding", "asserted", "owed")

    def __init__(self, path: tuple, codes: Any, excluding: tuple = (), asserted: tuple = (), owed: bool = False) -> None:
        self.path = path
        self.codes = codes
        self.excluding = excluding
        self.asserted = asserted
        self.owed = owed

    @property
    def names(self) -> tuple:
        return tuple(n for n, _ in self.path)

    def bases(self) -> tuple:
        values = tuple(c for _, c in self.path)
        return (values + (ALL,),) if self.codes is ALL else tuple(values + (c,) for c in self.codes)


def _normalize_region(region: Any) -> Any:
    partition = region if isinstance(region, Partition) else getattr(region, "partition", None)
    if isinstance(partition, Partition):
        return _Intended(partition.path, partition.codes, partition.excluding, partition.asserted, owed=True)
    if not isinstance(region, (tuple, list)) or len(region) != 2:
        raise TypeError("an intended region is (path, codes)")
    path, codes = region
    path = tuple(tuple(p) for p in path)
    if not all(len(p) == 2 and is_level_name(p[0]) and (p[1] is ALL or p[1] == "*" or is_code(p[1])) for p in path):
        raise ValueError("an intended path holds (level name, code or ALL) pairs")
    path = tuple((n, ALL if c == "*" else c) for n, c in path)
    if codes == "*" or codes is ALL:
        codes = ALL
    else:
        codes = tuple(codes)
        if not codes or not all(is_code(c) for c in codes):
            raise ValueError("intended codes are ALL or one or more codes")
    return _Intended(path, codes)


def split_graph(entries: Mapping) -> tuple:
    """``(children by parent id, ids on a cycle, problems)`` of a ledger's
    ``split_from`` links, found without unbounded traversal."""
    problems = []
    children: dict = {}
    for pid, p in entries.items():
        parent = p.split_from
        if parent is None:
            continue
        if parent not in entries:
            problems.append(f"partition {pid}: split_from names {parent}, which is not in the ledger")
        elif entries[parent].target != p.target:
            problems.append(
                f"partition {pid}: belongs to target {p.target} but was split from {parent} of target {entries[parent].target}"
            )
        else:
            children.setdefault(parent, []).append(pid)
    state: dict = {}  # 1: on the current walk, 2: settled
    cyclic: set = set()
    for start in entries:
        if start in state:
            continue
        walk = []
        node = start
        while node is not None and node in entries and node not in state:
            state[node] = 1
            walk.append(node)
            node = entries[node].split_from
        if node is not None and state.get(node) == 1:
            cyclic.update(walk[walk.index(node):])
        for n in walk:
            state[n] = 2
    for pid in sorted(cyclic):
        problems.append(f"partition {pid}: split_from forms a cycle")
    return children, cyclic, problems


def owed_patterns(view: Any) -> list:
    """What a region or root owes as obligations, at full width: its own
    patterns where it names target codes, and its assertions."""
    p = view.p
    out = list(view.bases) if p.codes is not ALL else []
    return out + list(view.asserted)


def holds(view: Any, pattern: tuple) -> bool:
    """Whether a root holds an obligation: as one of its own patterns or an
    assertion, or inside it when a listing found it empty."""
    return (pattern in view.bases or pattern in view.asserted
            or (view.p.state == "empty" and any(pattern_contains(b, pattern) for b in view.bases)))


def hold_problems(owed: Iterable, roots: Sequence, show: Any) -> list:
    """One message per obligation in ``owed`` that none of ``roots`` (views)
    holds (:func:`holds`); at most :data:`MAX_PROBLEMS`."""
    index = PatternIndex()
    for v in roots:
        for b in v.bases:
            index.add(b, v)
    out = []
    lost = 0
    for n in _sort_patterns(owed):
        if not any(holds(v, n) for _, v in index.intersecting(n)):
            lost += 1
            if lost <= MAX_PROBLEMS:
                out.append(f"{show(n)} is owed (a clause names it) but no root partition holds it, as its own pattern or an assertion")
    if lost > MAX_PROBLEMS:
        out.append(f"and {lost - MAX_PROBLEMS:,} more obligation(s) no root holds")
    return out


def check_conservation(intended: Any, ledger: Iterable, *, work: Iterable = ()) -> tuple:
    """Check that a ledger covers exactly what was intended, once.

    ``intended`` maps each target index to its intended regions, each a
    ``(path, codes)`` pair in the form a :class:`~.plan.Partition` uses
    (``"*"`` may stand for ``ALL``), or a partition (whose extent counts). A
    sequence is read as target 0, 1, 2 ...

    ``ledger`` holds :class:`~.plan.Partition` or
    :class:`~.coverage.PartitionCoverage` values, split children included.
    ``work`` holds the work records available as evidence: a refinement is
    accepted only against an answered lookup among them (see
    :func:`split_problems`), so a call without work records accepts none.
    An intended region whose wildcard parent a recorded lookup listed is
    covered by partitions for the codes it found, on the same authority;
    a lookup that names a partition the ledger does not hold is evidence of
    nothing.

    **Assertions are checked apart from coverage.** A region given as a
    partition owes its explicit patterns (its codes, where it names codes)
    and its assertions: each must be held by a root partition of the
    ledger, as its own pattern or as an assertion (or lie inside a root a
    listing found empty), whence the split rules carry it to the leaves.
    Covering the place is not enough: a wildcard covers a county without
    anyone having confirmed it.

    Returns one precise message per problem, empty when the ledger is
    conserved: a gap (an intended place no leaf covers); an obligation no
    root holds; an overlap (two leaves sharing a place, exclusions
    considered); a place covered beyond what was intended; a split that
    breaks its rule; a partition without exactly one outcome; an unknown or
    cyclic ``split_from``; a duplicate id; a partition that can be
    requested but has an explicit code below a wildcard. At most
    :data:`MAX_PROBLEMS` messages, then one saying how many more.
    """
    if isinstance(intended, Mapping):
        intended_by_target = {int(k): [_normalize_region(r) for r in v] for k, v in intended.items()}
    else:
        intended_by_target = {i: [_normalize_region(r) for r in v] for i, v in enumerate(intended)}
    lookups = {r.work.id: r for r in work}

    problems: list = []
    entries: dict = {}
    for item in ledger:
        entry = _Entry(item)
        if entry.pid in entries:
            problems.append(f"partition {entry.pid}: the id appears more than once in the ledger")
            continue
        entries[entry.pid] = entry
    children, cyclic, graph_problems = split_graph({pid: e.p for pid, e in entries.items()})
    problems.extend(graph_problems)
    for pid, kids in children.items():
        entries[pid].children = [entries[k] for k in sorted(kids, key=_child_key)]

    by_target: dict = {}
    for entry in entries.values():
        by_target.setdefault(entry.p.target, []).append(entry)
    for target in sorted(set(by_target) | set(intended_by_target)):
        if target not in intended_by_target:
            problems.append(f"target {target}: nothing was intended, but the ledger holds {show_ids(e.pid for e in by_target[target])}")
            continue
        problems.extend(
            _check_target(target, intended_by_target[target], by_target.get(target, []), cyclic, lookups)
        )
        if len(problems) > MAX_PROBLEMS:
            break
    return tuple(bounded(problems))


def _child_key(pid: str) -> tuple:
    return tuple(int(x) for x in pid[1:].split("."))


def _check_target(target: int, regions: list, entries: list, cyclic: set, lookups: Mapping) -> list:
    out: list = []
    tag = f"target {target}"
    names = target_names([r for r in regions] + [e.p for e in entries])
    if isinstance(names, str):
        return [f"{tag}: {names}"]
    width = len(names) + 1
    show = lambda p: show_pattern(names, p)  # noqa: E731
    if not regions:
        out.append(f"{tag}: no region is intended")
    for e in entries:
        e.view = _View(e.p, width)
    for e in sorted(entries, key=lambda x: x.pid):
        if e.p.state == "resolved":
            for b in e.view.bases:
                if not is_prefix_pattern(b):
                    out.append(f"{tag}: partition {e.pid} has an explicit code below a wildcard ({show(b)})")
                    break

    # Outcomes: a parent's is carried by its children; a leaf has its own.
    for e in sorted(entries, key=lambda x: x.pid):
        if e.children and e.coverage and e.outcome != "split":
            out.append(
                f"{tag}: partition {e.pid} is split into {', '.join(sorted(c.pid for c in e.children))} "
                f"but has its own outcome {e.outcome!r}; a split partition's data outcome is 'split'"
            )
        elif not e.children and e.outcome == "split":
            out.append(f"{tag}: partition {e.pid} is marked 'split' but has no children, so it has no outcome")

    # Each split follows its rule.
    refined: list = []
    for e in sorted(entries, key=lambda x: x.pid):
        if not e.children or e.pid in cyclic:
            continue
        found = _split_problems(e.view, [c.view for c in e.children], names, lookups)
        out.extend(f"{tag}: {m}" for m in found)
        if not found and split_kind(e.p, [c.p for c in e.children]) == "refinement":
            refined.append(e)

    leaves = [e for e in entries if not e.children and e.pid not in cyclic]
    cover = PatternIndex()
    for e in leaves:
        for b in e.view.bases:
            cover.add(b, e.view)

    # Overlaps between leaves, exclusions considered.
    reported = 0
    extra = 0
    examined = 0
    stopped = False
    for e in sorted(leaves, key=lambda x: x.pid):
        if stopped:
            break
        mine = e.view
        for b in mine.bases:
            candidates = cover.intersecting(b)
            examined += len(candidates)
            if examined > MAX_OVERLAP_CANDIDATES:
                out.append(f"{tag}: {_stopped(examined, reported + extra)}")
                stopped = True
                break
            for q, other in candidates:
                if other.p.id <= e.pid:
                    continue
                w = pattern_intersection(b, q)
                if w is None or mine.index.any_superset(w) or other.index.any_superset(w):
                    continue
                if reported < MAX_REPORTED_OVERLAPS:
                    out.append(f"{tag}: partitions {e.pid} and {other.p.id} overlap: both cover {show(w)}")
                    reported += 1
                else:
                    extra += 1
    if extra:
        out.append(f"{tag}: and {extra} more overlaps")

    # Gaps: every intended place lies in some leaf, or in a parent a lookup
    # refined (its children stand for it on the lookup's authority). An
    # intended wildcard parent that a recorded lookup listed stands for the
    # codes it found, on the same authority.
    for e in refined:
        for b in e.view.bases:
            cover.add(b, e.view)
    listed: dict = {}
    own = {e.pid for e in entries}
    for record in lookups.values():
        w = record.work
        # A lookup is evidence only for the partitions it names, all of
        # them in this target's ledger.
        if not w.partitions or not all(pid in own for pid in w.partitions):
            continue
        if w.kind == "lookup" and record.state == "answered" and record.found and w.request is not None and w.request.for_ is not None:
            path = tuple(w.expects.path)
            if (tuple(n for n, _ in path) == names[: len(path)] and len(path) < len(names) and names[len(path)] == w.request.for_[0]
                    and tuple(w.request.in_) == predicates(path) and w.request.for_[1] is ALL):
                listed[(len(path), tuple(c for _, c in path))] = record.found

    def expand(c: tuple) -> Optional[list]:
        k = next((i for i, v in enumerate(c[:-1]) if v is ALL), None)
        found = None if k is None else listed.get((k, tuple(c[:k])))
        return None if found is None else [c[:k] + (f,) + c[k + 1:] for f in found]

    region_views = [_View(r, width) for r in regions]
    for rv in region_views:
        for b in rv.bases:
            w = uncovered(b, cover, rv.index, expand=expand)
            if w is not None:
                out.append(f"{tag}: gap: {show(w)} is intended but no leaf partition covers it")

    # Obligations: what a region given as a partition names, held by a root.
    out.extend(f"{tag}: {m}" for m in hold_problems(
        [pattern for rv in region_views if rv.p.owed for pattern in owed_patterns(rv)],
        [e.view for e in entries if e.p.split_from is None], show))

    # Nothing beyond the intent.
    intended_index = PatternIndex()
    for rv in region_views:
        for b in rv.bases:
            intended_index.add(b, rv)
    for e in sorted(leaves, key=lambda x: x.pid):
        for b in e.view.bases:
            w = uncovered(b, intended_index, e.view.index)
            if w is not None:
                out.append(f"{tag}: partition {e.pid} covers {show(w)}, which was not intended")
    return out


def assert_conserved(intended: Any, ledger: Iterable, *, work: Iterable = ()) -> None:
    """Raise ``AssertionError`` listing every problem :func:`check_conservation`
    finds."""
    problems = check_conservation(intended, ledger, work=work)
    if problems:
        raise AssertionError("ledger not conserved:\n  " + "\n  ".join(problems))
