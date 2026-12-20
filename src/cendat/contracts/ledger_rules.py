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
* **refinement**: on the authority of a recorded lookup that answered for
  the parent's first wildcard position under the parent's path, one child
  per code the lookup found there (less the codes excluded there), each
  keeping the parent's target codes and deeper wildcards; an assertion
  whose code the lookup did not find becomes a carved child of its own.

Children inherit the exclusions and assertions that fall inside them.
:func:`split_problems` checks one split; :func:`check_conservation` checks a
whole ledger against what was intended. :func:`deciding_work` says which
work decides a leaf: its latest run's.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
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
#: The most candidate pairs an overlap pass examines. A ledger built so
#: that every leaf shares places with every other would otherwise take time
#: in the square of its size; past this the pass stops and says so.
MAX_OVERLAP_CANDIDATES = 1_000_000


def _stopped(examined: int, found: int) -> str:
    return (f"the overlap check stopped after examining {examined:,} candidate pairs, "
            f"having found {found:,} overlap(s); the ledger is not accepted")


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
    return out


def _same(actual: Iterable, expected: Iterable) -> bool:
    return set(actual) == set(expected)


def _inherit_problems(child: _View, parent_id: str, excl: Iterable, asserted: Iterable, show: Any) -> list:
    out = []
    excl = set(excl)
    mine = set(child.excluding)
    for e in _sort_patterns(excl - mine):
        out.append(f"partition {child.p.id} (split from {parent_id}) does not exclude {show(e)}, which falls inside it and is excluded from its parent")
    for e in _sort_patterns(mine - excl):
        out.append(f"partition {child.p.id} (split from {parent_id}) excludes {show(e)}, which its split does not exclude")
    asserted = set(asserted)
    have = set(child.asserted)
    for a in _sort_patterns(asserted - have):
        out.append(f"partition {child.p.id} (split from {parent_id}) drops the assertion {show(a)}")
    for a in _sort_patterns(have - asserted):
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
    for code in sorted(set(P.codes) - set(counts)):
        out.append(
            f"partition {P.id} is split, but none of its children ({', '.join(sorted(v.p.id for v in views))}) covers {show(values + (code,))}"
        )
    for v in valid:
        for code in v.p.codes:
            if code not in P.codes:
                out.append(f"partition {v.p.id} (split from {P.id}) covers {show(values + (code,))}, which its parent does not cover")
        mine = set(v.p.codes)
        out.extend(
            _inherit_problems(
                v,
                P.id,
                (e for e in pv.excluding if e[-1] in mine),
                (a for a in pv.asserted if a[-1] in mine),
                show,
            )
        )
    return out


def _carve_problems(pv: _View, views: list, show: Any) -> list:
    P = pv.p
    out = []
    whole = pv.bases[0]
    remainders = [v for v in views if v.p.path == P.path and v.p.codes is ALL]
    if len(remainders) != 1:
        if not remainders:
            out.append(
                f"partition {P.id} is split, but none of its children ({', '.join(sorted(v.p.id for v in views))}) "
                f"covers {show(whole)}: a carve-out keeps one remainder with its parent's path and every code"
            )
        else:
            out.append(f"partition {P.id} has {len(remainders)} remainders ({', '.join(v.p.id for v in remainders)}); a carve-out has exactly one")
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
        excl = []
        for e, _ in pv.index.intersecting(q):
            w = pattern_intersection(e, q)
            if w is not None:
                excl.append(w)
        out.extend(_inherit_problems(v, P.id, excl, (a for a in pv.asserted if pattern_contains(q, a) and a != q), show))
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
        expected = set(pv.excluding) | carved_set
        mine = set(r.excluding)
        lacking = _sort_patterns(expected - mine)
        for e in lacking[:MAX_REPORTED_OVERLAPS]:
            what = "carved out beside it" if e in carved_set else "excluded from its parent"
            out.append(f"partition {r.p.id} (the remainder of {P.id}) does not exclude {show(e)}, which is {what}; the two overlap")
        if len(lacking) > MAX_REPORTED_OVERLAPS:
            out.append(f"partition {r.p.id} (the remainder of {P.id}) fails to exclude {len(lacking) - MAX_REPORTED_OVERLAPS:,} more patterns")
        for e in _sort_patterns(mine - expected)[:MAX_REPORTED_OVERLAPS]:
            out.append(f"partition {r.p.id} (the remainder of {P.id}) excludes {show(e)}, which no child covers")
        keep = [a for a in pv.asserted if not index.any_superset(a)]
        if not _same(r.asserted, keep):
            for a in _sort_patterns(set(keep) - set(r.asserted)):
                out.append(f"partition {r.p.id} (the remainder of {P.id}) drops the assertion {show(a)}")
            for a in _sort_patterns(set(r.asserted) - set(keep)):
                out.append(f"partition {r.p.id} (the remainder of {P.id}) asserts {show(a)}, which its parent does not assert outside the carved children")
    return out


def _refinement_problems(pv: _View, views: list, names: tuple, lookups: Mapping, show: Any) -> list:
    P = pv.p
    out: list = []
    named = {v.p.found_by for v in views}
    if len(named) != 1 or None in named:
        out.append(f"partition {P.id} is refined, but its children do not all name one lookup ({', '.join(sorted(str(n) for n in named))})")
        return out
    (wid,) = named
    record = lookups.get(wid)
    if record is None:
        out.append(f"partition {P.id} is refined on the authority of lookup {wid}, which is not among the work records given")
        return out
    w = record.work
    if w.kind != "lookup" or record.state != "answered" or not record.found:
        out.append(f"partition {P.id} is refined by {wid}, which is not an answered lookup with the codes it found")
        return out
    if P.id not in w.partitions:
        out.append(f"partition {P.id} is refined by lookup {wid}, which was not made for it")
        return out
    first = pv.bases[0]
    k = next((i for i, v in enumerate(first[:-1]) if v is ALL), None)
    if k is None:
        out.append(f"partition {P.id} is refined, but it has no wildcard parent position to list")
        return out
    expected_path = tuple((names[i], first[i]) for i in range(k))
    request = w.request
    if request is None or request.for_ != (names[k], ALL) or tuple(w.expects.path) != expected_path:
        out.append(
            f"partition {P.id} is refined by lookup {wid}, which did not list {names[k]} under "
            f"{' '.join(f'{n}={c}' for n, c in expected_path) or 'the whole nation'}"
        )
        return out
    found = set(record.found)
    expected: dict = {}
    for f in sorted(found):
        bases = tuple(b[:k] + (f,) + b[k + 1:] for b in pv.bases if not pv.index.any_superset(b[:k] + (f,) + b[k + 1:]))
        if not bases:
            continue  # excluded there: covered elsewhere
        excl = [pattern_intersection(e, b) for b in bases for e, _ in pv.index.intersecting(b)]
        asserted = [a for a in pv.asserted if any(pattern_contains(b, a) and a != b for b in bases)]
        expected[bases] = (excl, asserted, f"found {f}")
    unfound = [a for a in pv.asserted if a[k] is not ALL and a[k] not in found and not pv.index.any_superset(a)]
    for a in outermost(unfound):
        excl = [pattern_intersection(e, a) for e, _ in pv.index.intersecting(a)]
        asserted = [b for b in pv.asserted if pattern_contains(a, b) and b != a]
        expected[(a,)] = (excl, asserted, f"asserted {a[k]}, which the lookup did not find")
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
        out.extend(_inherit_problems(v, P.id, [e for e in excl if e is not None], asserted, show))
    for key in expected:
        if key not in seen:
            out.append(
                f"partition {P.id} is split, but none of its children ({', '.join(sorted(v.p.id for v in views))}) "
                f"covers {show(key[0])} ({expected[key][2]} by {wid})"
            )
    return out


def listing_leaves_nothing(partition: Partition, record: Any, *, names: Sequence[str]) -> bool:
    """Whether ``record`` is a lookup made for ``partition`` that listed its
    first wildcard parent position under its explicit path above it and left
    nothing of it: every code it found is carved out of the partition there
    entirely, and no assertion of the partition names a code it did not
    find. On the lookup's authority the partition is then empty: the
    refinement it allows has no children. This settles a branch the engine
    had to list although its shape could be asked for (the API would not
    take that wildcard). A lookup that found nothing at all settles only a
    partition made at run time by a split: a root partition may have
    absorbed a narrower branch's lookup while the scope was merged, and that
    lookup's answer is not about the whole of it. ``names`` are the target's
    parent level names."""
    w = getattr(record, "work", None)
    if w is None or w.kind != "lookup" or partition.id not in w.partitions:
        return False
    if record.state == "empty" or (record.state == "answered" and not record.found):
        if partition.split_from is None:
            return False
    elif record.state != "answered":
        return False
    names = tuple(names)
    pv = _View(partition, len(names) + 1)
    first = pv.bases[0]
    k = next((i for i, v in enumerate(first[:-1]) if v is ALL), None)
    if k is None:
        return False
    request = w.request
    expected_path = tuple((names[i], first[i]) for i in range(k))
    if request is None or request.for_ != (names[k], ALL) or tuple(w.expects.path) != expected_path:
        return False
    found = set(record.found) if record.state == "answered" else set()
    for f in found:
        if any(not pv.index.any_superset(b[:k] + (f,) + b[k + 1:]) for b in pv.bases):
            return False
    return not any(a[k] is not ALL and a[k] not in found and not pv.index.any_superset(a) for a in pv.asserted)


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
    """An intended region, shaped like a partition for :class:`_View`."""

    __slots__ = ("path", "codes", "excluding", "asserted")

    def __init__(self, path: tuple, codes: Any, excluding: tuple = ()) -> None:
        self.path = path
        self.codes = codes
        self.excluding = excluding
        self.asserted = ()

    @property
    def names(self) -> tuple:
        return tuple(n for n, _ in self.path)

    def bases(self) -> tuple:
        values = tuple(c for _, c in self.path)
        return (values + (ALL,),) if self.codes is ALL else tuple(values + (c,) for c in self.codes)


def _normalize_region(region: Any) -> Any:
    partition = region if isinstance(region, Partition) else getattr(region, "partition", None)
    if isinstance(partition, Partition):
        return _Intended(partition.path, partition.codes, partition.excluding)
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
    covered by partitions for the codes it found, on the same authority.

    Returns one precise message per problem, empty when the ledger is
    conserved: a gap (an intended place no leaf covers); an overlap (two
    leaves sharing a place, exclusions considered); a place covered beyond
    what was intended; a split that breaks its rule; a partition without
    exactly one outcome; an unknown or cyclic ``split_from``; a duplicate
    id; a partition that can be requested but has an explicit code below a
    wildcard.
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
            ids = ", ".join(sorted(e.pid for e in by_target[target]))
            problems.append(f"target {target}: nothing was intended, but the ledger holds {ids}")
            continue
        problems.extend(
            _check_target(target, intended_by_target[target], by_target.get(target, []), cyclic, lookups)
        )
    return tuple(problems)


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
    for record in lookups.values():
        w = record.work
        if w.kind == "lookup" and record.state == "answered" and record.found and w.request is not None and w.request.for_ is not None:
            path = tuple(w.expects.path)
            if tuple(n for n, _ in path) == names[: len(path)] and len(path) < len(names) and names[len(path)] == w.request.for_[0]:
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
