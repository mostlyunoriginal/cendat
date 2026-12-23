"""The rules of the ledger, checked from what is recorded.

A target's ledger is its root partitions, one per leaf of the walk of its
geography (:mod:`.scope_walk`), and the children split from them. No two
roots ask for the same place and nothing is excluded from a partition. The
only split is **explicit**: the children divide the parent's target codes,
each code once, under the parent's path, and each keeps the expected
places among its codes (:func:`split_problems`). It is made to batch a
leaf's codes within the URL budget, to ask again for the codes a reply
missed, and to divide an over-long request.

**What decides a leaf.** The work serving a leaf in one run is its
*primary* (the one request, or the join of its chunks, that asks for
exactly the leaf's pattern) and, on a wildcard leaf, its *checks*: each a
request (or a join of chunks) for named places the leaf expects
(:attr:`~.plan.Partition.expect`) that the primary reply did not show,
with an explicit path and explicit codes. A check is more evidence for the
same leaf, never a partition of its own. :func:`decide_leaves` derives a
leaf's outcome from its latest run's primary and checks: it is answered
(or empty) when the primary settled and every expectation a check covers
was settled by it (a row, or the service's own "none"); a check that did
not answer leaves it unresolved with that check's failure, and the rows of
the work that did answer (its *producers*) stay with it.
:func:`check_conservation` checks a whole ledger against what was
intended.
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


_NO_EXCLUSIONS = PatternIndex()


class _View:
    """A partition seen at its target's full width."""

    __slots__ = ("p", "bases", "expect")

    def __init__(self, p: Any, width: int) -> None:
        self.p = p
        self.bases = tuple(pad(b, width) for b in p.bases())
        self.expect = tuple(pad(a, width) for a in getattr(p, "expect", ()))

    @property
    def index(self) -> PatternIndex:
        """What the view excludes: nothing (for :func:`~.patterns.uncovered`)."""
        return _NO_EXCLUSIONS


def target_names(partitions: Iterable[Partition]) -> Any:
    """The parent level names of a target, from its longest path; or a
    problem text when some path does not follow them."""
    sequences = [p.names for p in partitions]
    names = max(sequences, key=len) if sequences else ()
    for seq in sequences:
        if seq != names[: len(seq)]:
            return f"path levels {' > '.join(seq) or '(none)'} do not follow {' > '.join(names)}"
    return names


# --------------------------------------------------------------------------
# The split rule
# --------------------------------------------------------------------------


def split_kind(parent: Partition, children: Sequence[Partition]) -> str:
    """The kind of a split: ``"explicit"``, the only one."""
    return "explicit"


def expect_within(expect: Sequence, codes: Any) -> tuple:
    """The expected places among ``codes`` (all of them for ``ALL``): what
    a child of an explicit split keeps of its parent's."""
    return tuple(a for a in expect if codes is ALL or a[-1] in codes)


def split_problems(parent: Partition, children: Sequence[Partition], *, names: Sequence[str]) -> list:
    """Every way the split of ``parent`` into ``children`` breaks the
    explicit rule: at least two children, each keeping the parent's path,
    clauses and the expected places among its codes, their codes dividing
    the parent's exactly. Empty when the split is exact. ``names`` are the
    target's parent level names."""
    names = tuple(names)
    show = lambda p: show_pattern(names, p)  # noqa: E731
    width = len(names) + 1
    out: list = []
    P = parent
    for c in children:
        if tuple(c.clauses) != tuple(P.clauses):
            out.append(f"partition {c.id} (split from {P.id}) names clauses {list(c.clauses)}, not its parent's {list(P.clauses)}")
    if P.codes is ALL:
        out.append(f"partition {P.id} asks for every code; only explicit codes are split")
        return bounded(out)
    if len(children) < 2:
        out.append(f"partition {P.id} is split explicitly into {len(children)} child; an explicit split has at least two")
    counts: Counter = Counter()
    valid = []
    for c in children:
        if c.path != P.path or c.codes is ALL:
            out.append(f"partition {c.id} (split from {P.id}) is not part of an explicit split: it must keep its parent's path and name some of its codes")
            continue
        valid.append(c)
        counts.update(c.codes)
    values = pad(tuple(v for _, v in P.path) + (ALL,), width)[:-1]
    owners: dict = {}
    for c in valid:
        for code in c.codes:
            if counts[code] > 1:
                owners.setdefault(code, []).append(c.id)
    for code in sorted(owners)[:MAX_REPORTED_OVERLAPS]:
        ids = sorted(owners[code])
        out.append(f"partitions {ids[0]} and {ids[1]} overlap: both cover {show(values + (code,))}")
    shown_children = show_ids(c.id for c in children)
    for code in sorted(set(P.codes) - set(counts))[:MAX_REPORTED_OVERLAPS]:
        out.append(f"partition {P.id} is split, but none of its children ({shown_children}) covers {show(values + (code,))}")
    own = set(P.codes)
    expected_by_code: dict = {}
    for a in P.expect:
        expected_by_code.setdefault(a[-1], []).append(a)
    for c in valid:
        for code in c.codes:
            if code not in own:
                out.append(f"partition {c.id} (split from {P.id}) covers {show(values + (code,))}, which its parent does not cover")
        if tuple(c.expect) != tuple(a for code in c.codes for a in expected_by_code.get(code, ())):
            out.append(f"partition {c.id} (split from {P.id}) expects {[list(a) for a in c.expect][:3]}, not the places of its "
                       f"parent among its codes")
    return bounded(out)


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


def predicates(path: Sequence) -> tuple:
    """A path as a request's ``in`` predicates."""
    return tuple((name, ALL if code is ALL else (code,)) for name, code in path)


def _units(items: Sequence) -> list:
    """The producers among one run's data records of a leaf: each join (its
    chunks are part of it), and each data or confirmation item that is no
    join's chunk, in record order."""
    joins = [r for r in items if r.work.kind == "join"]
    chunks = {d for j in joins for d in j.work.depends_on}
    return [r for r in items if r.work.kind == "join" or r.work.id not in chunks]


def is_primary(record: Any, partition: Partition) -> bool:
    """Whether a data, confirmation or join record asks for exactly the
    partition's pattern."""
    w = record.work
    return tuple(w.expects.path) == tuple(partition.path) and w.expects.codes == partition.codes


def check_addresses(record: Any) -> tuple:
    """The full addresses a check asks for: its explicit path's codes, then
    each of its codes."""
    w = record.work
    values = tuple(c for _, c in w.expects.path)
    codes = w.expects.codes
    if codes is None or codes is ALL or any(v is ALL for v in values):
        return ()
    return tuple(values + (c,) for c in codes)


def check_problem(record: Any, partition: Partition) -> Optional[str]:
    """Why a record that does not ask for its partition's pattern is not a
    check of it, or None. Checks ask for explicit places the leaf expects.
    On a named leaf a replacement checks one code at a time. A refusal
    records the missing codes together in one unsent check."""
    w = record.work
    addresses = check_addresses(record)
    refused = w.kind == "confirm" and record.state == "limit_exceeded" and not record.attempts
    if partition.codes is not ALL and not (w.parent and (len(addresses) == 1 or refused)):
        return f"work {w.id} asks for a path or codes other than those of partition {partition.id}"
    expected = set(partition.expect)
    if not addresses or any(a not in expected for a in addresses):
        return f"work {w.id} asks for places partition {partition.id} does not expect"
    if w.kind != "join" and w.request is not None and w.request.endpoint == "data":
        if w.request.for_ is None or w.request.for_[1] != w.expects.codes or tuple(w.request.in_) != predicates(w.expects.path):
            return f"work {w.id} asks for other places than it expects"
    return None


@dataclass(frozen=True)
class LeafWork:
    """One leaf's work in the run that decides it: the ``primary`` record
    (a request or a join) and its ``checks`` (each a request or a join), in
    record order."""

    primary: Any
    checks: tuple = ()


def leaf_work(records: Sequence, order: Mapping, partition: Optional[Partition] = None) -> tuple:
    """``(LeafWork or None, problems)`` for the data, confirmation and join
    records of one partition: the latest run's primary and checks.
    ``problems`` names every run with more than one primary, and a run with
    checks but no primary. Without ``partition`` every producer is taken as
    a primary."""
    by_run: dict = {}
    for r in records:
        by_run.setdefault(r.run, []).append(r)
    problems = []
    found: dict = {}
    for run, items in by_run.items():
        units = _units(items)
        primaries = [u for u in units if partition is None or is_primary(u, partition)]
        checks = [u for u in units if u not in primaries]
        label = "a record without a run" if run is None else f"run {run}"
        if len(primaries) > 1:
            ids = ", ".join(r.work.id for r in items)
            problems.append(f"{label} has more than one request deciding the partition ({ids}); one request batch serves one leaf")
        if not primaries:
            problems.append(f"{label} has checks of the partition ({', '.join(r.work.id for r in checks)}) but no request for it")
            continue
        found[run] = LeafWork(primaries[-1], tuple(checks))
    if not found:
        return None, problems
    latest = max(found, key=lambda run: order.get(run, -1))
    return found[latest], problems


def deciding_work(records: Sequence, order: Mapping, partition: Optional[Partition] = None) -> tuple:
    """``(decider, problems)``: the latest run's primary record of one
    partition (:func:`leaf_work`), and the problems found."""
    lw, problems = leaf_work(records, order, partition)
    return (lw.primary if lw is not None else None), problems


def asks_for_problems(record: Any, partition: Partition) -> list:
    """Whether a data, confirmation or join item asks for exactly its
    partition's pattern, or is a check of it (:func:`check_problem`)."""
    w = record.work
    if not is_primary(record, partition):
        problem = check_problem(record, partition)
        return [] if problem is None else [problem]
    if w.kind != "join" and w.request is not None and w.request.endpoint == "data":
        if w.request.for_ is None or w.request.for_[1] != partition.codes or tuple(w.request.in_) != predicates(partition.path):
            return [f"work {w.id} asks for a path or codes other than those of partition {partition.id}"]
    return []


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
    """(data outcome, reason, unresolved columns) from one request or join."""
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
    columns still missing, the work whose replies hold its rows
    (``producers``: the primary and the checks that answered, in record
    order; kept by an unresolved leaf too) and the work that decided it
    (``work``: its primary). ``checks`` maps each expected place a check
    covers to the check that settled it, or to None when none did."""

    data: str
    reason: Optional[str] = None
    columns: tuple = ()
    producers: tuple = ()
    work: Optional[str] = None
    checks: tuple = ()


def settle_expectations(lw: LeafWork, records: Mapping) -> tuple:
    """``(settled, reason)`` of a wildcard leaf's checks: ``settled`` maps
    each place some check asks for to whether a check settled it (a row,
    or the service's own "none"), and ``reason`` is the failure of the
    first check that did not. A check asking for one place settles it when
    it answered or found nothing; a check asking for several settles them
    all when it found nothing, and when it answered settles each place it
    asks for that no check of its own was made for (a place it did not show
    is asked for again alone)."""
    singles: dict = {}
    batches: dict = {}
    for c in lw.checks:
        for a in check_addresses(c):
            (singles if len(check_addresses(c)) == 1 else batches).setdefault(a, []).append(c)
    settled: dict = {}
    reason = None
    for a in sorted(set(singles) | set(batches), key=lambda x: tuple(code_sort_key(c) for c in x)):
        c = (singles.get(a) or batches.get(a))[-1]
        d, why, _ = _decide(c, records)
        ok = d in ("answered", "empty")
        settled[a] = c.work.id if ok else None
        if not ok and reason is None:
            reason = why
    return settled, reason


def decide_leaves(partitions: Iterable[Partition], work: Iterable) -> dict:
    """Each leaf's :class:`LeafDecision`, by id: the one derivation of a
    leaf's data outcome, which building coverage uses and checking it
    repeats.

    A leaf is decided by its own current work (:func:`leaf_work`): the
    latest run's primary (a join stands only with every chunk it combines,
    :func:`join_problems`) and its checks. The leaf is answered or empty
    when the primary settled and every check settled the places it asks
    for (:func:`settle_expectations`); otherwise unresolved, with the
    failure of the primary or of the first check that did not settle. A
    leaf made when its parent's reply arrived without some codes is the one
    child left without work of its own: that reply settled it. A sibling's
    work or an older run's never decides a leaf. Otherwise the state the
    resolver gave it (a resolved leaf without work is ``not_attempted``).
    """
    ordered = ledger_order(partitions)
    by_id = {p.id: p for p in ordered}
    split = parents_of(ordered)
    work = tuple(work)
    records = {r.work.id: r for r in work}
    order = run_order(work)
    data: dict = {}
    for r in work:
        if r.work.kind in DATA_WORK_KINDS and len(r.work.partitions) == 1:
            data.setdefault(r.work.partitions[0], []).append(r)
    children: dict = {}
    for p in ordered:
        if p.split_from is not None:
            children.setdefault(p.split_from, []).append(p.id)
    idle_of: dict = {}
    out: dict = {}
    for p in ordered:
        if p.id in split:
            continue
        own = data.get(p.id)
        lw = leaf_work(own, order, p)[0] if own else None
        if lw is not None:
            d, reason, columns = _decide(lw.primary, records)
            # Failed replacements can leave a previously validated reply
            # in storage. The latest failure still decides retry eligibility.
            failure = None
            if d == "unresolved" and len(own) > 1:
                older = [r for r in _units(own) if r.run != lw.primary.run and r.state in ("answered", "empty", "expanded")
                         and is_primary(r, p)]
                if older:
                    selected = max(older, key=lambda r: order[r.run])
                    failure = (d, reason, columns)
                    lw = leaf_work([r for r in own if r.run == selected.run], order, p)[0]
                    d, reason, columns = _decide(lw.primary, records)
            producers = [lw.primary.work.id] if d == "answered" else []
            settled: dict = {}
            if d != "unresolved" and lw.checks:
                settled, why = settle_expectations(lw, records)
                answered = [c.work.id for c in lw.checks if c.work.id in settled.values()
                            and _decide(c, records)[0] == "answered"]
                producers += answered
                if why is not None:
                    d, reason, columns = "unresolved", why, ()
                elif d == "empty" and answered:
                    d = "answered"
            if failure:
                d, reason, columns = failure
            out[p.id] = LeafDecision(d, reason, columns, tuple(producers), lw.primary.work.id,
                                     tuple(sorted(settled.items(), key=lambda kv: tuple(code_sort_key(c) for c in kv[0]))))
            continue
        parent = p.split_from
        if parent is not None and parent in by_id:
            pdec = deciding_work(data.get(parent, ()), order, by_id[parent])[0] if data.get(parent) else None
            if pdec is not None and pdec.state == "expanded":
                if parent not in idle_of:
                    idle_of[parent] = [k for k in children.get(parent, ()) if k not in data]
                if idle_of[parent] == [p.id]:
                    out[p.id] = LeafDecision("answered", None, (), (pdec.work.id,), pdec.work.id)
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
    ``owed`` is set for a region given as a partition: its expected places
    are obligations a root must hold."""

    __slots__ = ("path", "codes", "expect", "owed")

    def __init__(self, path: tuple, codes: Any, expect: tuple = (), owed: bool = False) -> None:
        self.path = path
        self.codes = codes
        self.expect = expect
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
        return _Intended(partition.path, partition.codes, partition.expect, owed=True)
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


def check_conservation(intended: Any, ledger: Iterable) -> tuple:
    """Check that a ledger covers exactly what was intended, once.

    ``intended`` maps each target index to its intended regions, each a
    ``(path, codes)`` pair in the form a :class:`~.plan.Partition` uses
    (``"*"`` may stand for ``ALL``), or a partition. A sequence is read as
    target 0, 1, 2 ...

    ``ledger`` holds :class:`~.plan.Partition` or
    :class:`~.coverage.PartitionCoverage` values, split children included.

    A region given as a partition also owes its expected places: each must
    be expected by a root of the ledger with that region's path and codes.

    Returns one precise message per problem, empty when the ledger is
    conserved: a gap (an intended place no leaf covers); an expected place
    no root holds; an overlap (two leaves sharing a place); a place covered
    beyond what was intended; a split that breaks its rule; a partition
    without exactly one outcome; an unknown or cyclic ``split_from``; a
    duplicate id; a partition that can be requested but has an explicit
    code below a wildcard. At most :data:`MAX_PROBLEMS` messages, then one
    saying how many more.
    """
    if isinstance(intended, Mapping):
        intended_by_target = {int(k): [_normalize_region(r) for r in v] for k, v in intended.items()}
    else:
        intended_by_target = {i: [_normalize_region(r) for r in v] for i, v in enumerate(intended)}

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
        problems.extend(_check_target(target, intended_by_target[target], by_target.get(target, []), cyclic))
        if len(problems) > MAX_PROBLEMS:
            break
    return tuple(bounded(problems))


def _child_key(pid: str) -> tuple:
    return tuple(int(x) for x in pid[1:].split("."))


def _check_target(target: int, regions: list, entries: list, cyclic: set) -> list:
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
    for e in sorted(entries, key=lambda x: x.pid):
        if not e.children or e.pid in cyclic:
            continue
        out.extend(f"{tag}: {m}" for m in split_problems(e.p, [c.p for c in e.children], names=names))

    leaves = [e for e in entries if not e.children and e.pid not in cyclic]
    cover = PatternIndex()
    for e in leaves:
        for b in e.view.bases:
            cover.add(b, e.view)

    # Overlaps between leaves.
    reported = extra = examined = 0
    stopped = False
    for e in sorted(leaves, key=lambda x: x.pid):
        if stopped:
            break
        for b in e.view.bases:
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
                if w is None:
                    continue
                if reported < MAX_REPORTED_OVERLAPS:
                    out.append(f"{tag}: partitions {e.pid} and {other.p.id} overlap: both cover {show(w)}")
                    reported += 1
                else:
                    extra += 1
    if extra:
        out.append(f"{tag}: and {extra} more overlaps")

    # Gaps: every intended place lies in some leaf.
    region_views = [_View(r, width) for r in regions]
    for rv in region_views:
        for b in rv.bases:
            w = uncovered(b, cover)
            if w is not None:
                out.append(f"{tag}: gap: {show(w)} is intended but no leaf partition covers it")

    # Expected places: what a region given as a partition expects, held by
    # a root with its pattern.
    roots = {(tuple(e.view.bases)): e for e in entries if e.p.split_from is None}
    lost = 0
    for rv in region_views:
        if not rv.p.owed:
            continue
        root = roots.get(tuple(rv.bases))
        held = set(root.view.expect) if root is not None else set()
        for a in rv.expect:
            if a not in held:
                lost += 1
                if lost <= MAX_PROBLEMS:
                    out.append(f"{tag}: {show(a)} is expected (a clause names it) but no root partition expects it")

    # Nothing beyond the intent.
    intended_index = PatternIndex()
    for rv in region_views:
        for b in rv.bases:
            intended_index.add(b, rv)
    for e in sorted(leaves, key=lambda x: x.pid):
        for b in e.view.bases:
            w = uncovered(b, intended_index)
            if w is not None:
                out.append(f"{tag}: partition {e.pid} covers {show(w)}, which was not intended")
    return out


def assert_conserved(intended: Any, ledger: Iterable) -> None:
    """Raise ``AssertionError`` listing every problem :func:`check_conservation`
    finds."""
    problems = check_conservation(intended, ledger)
    if problems:
        raise AssertionError("ledger not conserved:\n  " + "\n  ".join(problems))
