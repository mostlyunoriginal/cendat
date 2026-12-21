"""Driving today's engine over a world of :mod:`.scope_oracles` and
comparing what it returns with the oracles.

* :class:`TreeCase` is a test-kit :class:`~cendat.testing.Case` over a
  :class:`~.scope_oracles.Tree`. Every listing and every data reply is
  answered from the tree by this module (not from the kit's universe), so a
  parent with no children is listed and then answers "no data"; the faults
  of one run are keyed by the exact request (the level listed and its exact
  parent path; the places left out of a target-wildcard data reply), so the
  order in which the engine sends does not change them. Every send and what
  was answered is kept in :attr:`TreeCase.trace`.
* :func:`run_case` runs the engine (the test kit's ``ReferenceEngine``),
  first with the faults armed, then retries with nothing wrong, and a fresh
  run with nothing wrong, and returns what each produced.
* :func:`compare` is **the one comparison** of a result with the oracles,
  for every test of this package. A scope the engine refuses with a typed
  ``ScopeError`` before sending anything is, for now, a failure like any
  other: the line that would accept it is marked ``REFUSAL HOOK``.

This module reads the engine's result (its rows, whether it says complete,
and the extent of what it reports unresolved), but decides nothing about
what a clause means with the engine's code: that is :mod:`.scope_oracles`.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from cendat.contracts import ALL, Clause, LevelRef, Options, PlanPolicy, Query, Target, Variables
from cendat.contracts.errors import ScopeError
from cendat.engine import Credential, RunSettings
from cendat.testing import ACS5_2023, TEST_KEY, Auto, Case, Empty, Fatal, ReferenceEngine, Rows, Scenario, TableUniverse
from cendat.testing.builders import set_columns

from . import scope_oracles as O

#: Level names, outermost first; a world of depth d uses the first d.
LEVEL_NAMES = ("state", "county", "tract", "block group", "level5", "level6", "level7")
#: Seconds any one run may take before the test fails instead of waiting.
RUN_TIMEOUT = 20.0

#: Whether a scope refused outright with a typed ``ScopeError`` before
#: anything is sent counts as a correct outcome. For now it does not.
ACCEPT_REFUSALS = False

#: Whether an empty reply to a wildcard request (target codes ``*``, or a
#: parent left ``*``) counts as the service answering that it has none of a
#: named place the request covers. The rule may be set either way. With
#: False (a named expectation is checked even when the wildcard reply was
#: empty), oracle B demands an answer for exactly that place, and a run that settles a named place on an
#: empty wildcard reply fails even when every reply was truthful. With True,
#: such a reply is evidence for every named place it covers: only oracle B's
#: verdicts change (``Verdict.unmet``, ``TreeCase.answered_none``); the rows
#: oracle (A) does not, so a named place that exists and is missing from a
#: complete result fails either way.
EMPTY_WILDCARD_SETTLES_NAMED = False


# --------------------------------------------------------------------------
# Faults of one run
# --------------------------------------------------------------------------


@dataclass
class Faults:
    """What goes wrong while armed. ``listings`` maps ``(level, parent
    codes)`` (the exact listing: the level listed, and the codes of its
    parents outermost first) to what it answers: ``"fail"`` (a final
    failure), ``"empty"`` (HTTP 204: a false "nothing here") or a tuple of
    codes to leave out of a truthful answer (a short listing). ``drop`` is a
    set of places left out of every reply to a data request whose target
    level is a wildcard (fault model 3)."""

    listings: dict = field(default_factory=dict)
    drop: frozenset = frozenset()
    #: What the first listings sent answer, in the order they are sent; a
    #: listing past them falls to ``listings``.
    sequence: tuple = ()
    _taken: int = 0

    def listing(self, level: str, parents: tuple) -> Any:
        if self._taken < len(self.sequence):
            self._taken += 1
            return self.sequence[self._taken - 1]
        return self.listings.get((level, parents))

    def describe(self) -> str:
        text = f"listings={dict(sorted(self.listings.items()))} drop={sorted(self.drop)}"
        return text + (f" sequence={list(self.sequence)}" if self.sequence else "")


@dataclass(frozen=True)
class Sent:
    """One send and what was answered: its kind (``lookup``, ``data``,
    ``confirm``), the run phase, the level of its ``for`` and what it asked
    there (codes or ALL), its ``in`` pairs, the places (data) or codes
    (lookup) the answer held, and whether it failed."""

    phase: str
    kind: str
    level: str
    codes: Any
    within: tuple
    answered: frozenset
    failed: bool


class TreeCase(Case):
    """A case over a tree (see the module docstring)."""

    def __init__(self, tree: O.Tree, clauses: Sequence[dict], *, wildcards: Sequence[str] = (), measures: int = 1,
                 geoids: bool = False, name: str = "tree") -> None:
        self.tree = tree
        self.oracle_clauses = tuple(dict(c) for c in clauses)
        levels = tree.levels
        level = LevelRef(name=levels[-1], sumlev=None, requires=levels[:-1])
        self.measure_names = tuple(f"B{k + 1:05d}_001E" for k in range(measures))
        target = Target(product=ACS5_2023, level=level, measures=Variables(names=self.measure_names))
        scope = tuple(Clause(where=tuple((k, v if isinstance(v, str) else list(v)) for k, v in c.items())) for c in clauses)
        query = Query(targets=(target,), scope=scope, options=Options(geoids=geoids))
        columns = set_columns(level, self.measure_names, geoids=geoids)
        names = self.measure_names + (("GEO_ID",) if geoids else ()) + levels
        rows = [tuple(self._value(p, n) for n in names) for p in sorted(tree.places)]
        super().__init__(query, columns=(columns,), universes=(TableUniverse(names, rows),),
                         levels=(tuple(wildcards),), name=name)
        self.faults = Faults()
        self.armed = False
        self.phase = "first"
        self.trace: list = []
        self._tlock = threading.RLock()

    # -- values ----------------------------------------------------------------

    def _value(self, place: tuple, name: str) -> str:
        if name in self.tree.levels:
            return place[self.tree.levels.index(name)]
        if name == "GEO_ID":
            return "X" + "-".join(place)
        if name == "NAME":
            return "Place " + "/".join(place)
        return str(sum((i + 1) * 31 * int.from_bytes(c.encode(), "big") for i, c in enumerate(place)) % 99_991 + len(name))

    # -- answers ---------------------------------------------------------------

    @staticmethod
    def _accepts(codes: Any, code: str) -> bool:
        return codes is ALL or code in codes

    def next_outcome(self, kind: str, target: int, path: tuple = (), codes: Any = None, chunk: Optional[int] = None,
                     request: Any = None) -> Any:
        if kind not in ("lookup", "data", "confirm") or request is None or request.for_ is None:
            return Auto()
        levels = self.tree.levels
        level, wanted = request.for_
        within = tuple(request.in_)
        k = levels.index(level)
        given = {n: c for n, c in within}
        if kind == "lookup":
            parents = tuple(given[n][0] for n in levels[:k])  # a listing's parents are explicit
            found = set(self.tree.children(parents))
            with self._tlock:
                fault = self.faults.listing(level, parents) if self.armed else None
            failed = False
            if fault == "fail":
                found, failed = set(), True
            elif fault == "empty":
                found = set()
            elif isinstance(fault, tuple):
                found -= set(fault)
            self._log(Sent(self.phase, kind, level, wanted, within, frozenset(found), failed))
            if failed:
                return Fatal()
            if not found:
                return Empty()
            header = tuple(request.get) + tuple(n for n, _ in within) + (level,)
            out = [tuple("" for _ in request.get) + parents + (c,) for c in sorted(found)]
            return Rows(header, tuple(out))
        # data or confirmation: the places its predicates select
        places = []
        for p in sorted(self.tree.places):
            if not self._accepts(wanted, p[k]):
                continue
            if any(n in levels and not self._accepts(c, p[levels.index(n)]) for n, c in within):
                continue
            places.append(p)
        if self.armed and kind == "data" and wanted is ALL:
            places = [p for p in places if p not in self.faults.drop]
        self._log(Sent(self.phase, kind, level, wanted, within, frozenset(places), False))
        if not places:
            return Empty()
        header = tuple(request.get) + tuple(n for n, _ in within) + (level,)
        geo = tuple(n for n, _ in within) + (level,)
        out = []
        for p in places:
            out.append(tuple(self._value(p, n) for n in request.get) + tuple(p[levels.index(n)] for n in geo))
        return Rows(header, tuple(out))

    def _log(self, entry: Sent) -> None:
        with self._tlock:
            self.trace.append(entry)

    # -- evidence --------------------------------------------------------------

    def answered_none(self, phases: Sequence[str], candidates: Sequence[tuple] = ()) -> frozenset:
        """Places the service was asked for exactly and answered it has none
        of, in the given phases: a data or confirmation request with every
        parent explicit and one code each, the place's code among its target
        codes, and an answer without that place, when it asked for that code
        alone or the whole explicit batch came back empty. With
        :data:`EMPTY_WILDCARD_SETTLES_NAMED`, also each of ``candidates`` (the
        named places) that an empty reply to a wildcard request covers."""
        levels = self.tree.levels
        out = set()
        for s in self.trace:
            if s.phase not in phases or s.kind not in ("data", "confirm") or s.failed:
                continue
            if EMPTY_WILDCARD_SETTLES_NAMED and not s.answered and self.is_wildcard(s):
                out |= {c for c in candidates if self.covers(s, c)}
            if s.codes is ALL:
                continue
            given = dict(s.within)
            if any(n not in given or given[n] is ALL or len(given[n]) != 1 for n in levels[:-1]):
                continue
            parents = tuple(given[n][0] for n in levels[:-1])
            for code in s.codes:
                place = parents + (code,)
                if place in s.answered:
                    continue
                if len(s.codes) == 1 or not s.answered:
                    out.add(place)
        return frozenset(out)

    def is_wildcard(self, s: Sent) -> bool:
        """Whether a send leaves its target codes or a parent ``*``."""
        return s.codes is ALL or any(c is ALL for _, c in s.within)

    def covers(self, s: Sent, place: tuple) -> bool:
        """Whether a data or confirmation send's predicates select
        ``place``."""
        levels = self.tree.levels
        if s.codes is not ALL and place[-1] not in s.codes:
            return False
        return all(n not in levels or c is ALL or place[levels.index(n)] in c for n, c in s.within)

    def shown(self, phases: Sequence[str]) -> frozenset:
        """Every place some data or confirmation reply showed, in the given
        phases."""
        out: set = set()
        for s in self.trace:
            if s.phase in phases and s.kind in ("data", "confirm"):
                out |= s.answered
        return frozenset(out)


# --------------------------------------------------------------------------
# Reading a result
# --------------------------------------------------------------------------


def result_places(result: Any, levels: Sequence[str]) -> list:
    """The addresses of the result's rows, in order, duplicates kept."""
    s = result.sets[0]
    n = s.n_rows
    if n == 0 or s.columns is None:
        return []
    names = [c.name for c in s.columns]
    pos = [names.index(x) for x in levels]
    rows = s.page(0, n).rows
    return [tuple(r[i] for i in pos) for r in rows]


def _covers(partition: Any, levels: Sequence[str], address: tuple) -> bool:
    """Whether ``address`` lies in the partition's extent: its path and
    codes (a level its path does not name is open), less its exclusions."""
    for name, code in partition.path:
        if code is not ALL and address[levels.index(name)] != code:
            return False
    if partition.codes is not ALL and address[-1] not in partition.codes:
        return False
    for entry in partition.excluding:
        inside = all(v is ALL or address[levels.index(name)] == v for (name, _), v in zip(partition.path, entry[:-1]))
        if inside and (entry[-1] is ALL or address[-1] == entry[-1]):
            return False
    return True


def owed_by(result: Any, levels: Sequence[str]) -> Any:
    """A predicate: whether the result reports ``address`` among what is
    unresolved (it lies in the extent of an unresolved leaf partition).
    This is the one place that reads the engine's account of what is owed:
    when the rebuild records owed discovery apart from partitions, it is
    read here."""
    owed = [pc.partition for pc in result.coverage.partitions if pc.is_leaf and pc.data == "unresolved"]
    return lambda address: any(_covers(p, levels, address) for p in owed)


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------


@dataclass
class Outcome:
    """What one scenario produced: the results of the first run, each retry
    and a fresh healthy run (None where a run raised; the exception kept),
    and how many requests each retry sent."""

    case: TreeCase
    first: Any = None
    retries: list = field(default_factory=list)
    retry_sends: list = field(default_factory=list)
    fresh: Any = None
    errors: dict = field(default_factory=dict)


def _sent_since(engine: ReferenceEngine, mark: int) -> int:
    return sum(1 for s in engine.sent[mark:] if s.kind != "metadata")


def run_case(case: TreeCase, faults: Faults, *, retries: int = 2, settings: Optional[RunSettings] = None,
             fresh: bool = True) -> Outcome:
    """The first run with ``faults`` armed, then ``retries`` retries with
    nothing wrong, each of the previous result; then, with ``fresh``, a new
    run with nothing wrong on another engine. Every run is bounded by
    :data:`RUN_TIMEOUT`."""
    settings = settings or RunSettings(retries=0, max_workers=4)
    out = Outcome(case)
    engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
    try:
        case.faults, case.armed, case.phase = faults, True, "first"
        try:
            out.first = engine.start(case.query, settings=settings).result(timeout=RUN_TIMEOUT)
        except Exception as exc:  # noqa: BLE001 - kept and reported by compare
            out.errors["first"] = exc
        case.armed = False
        parent = out.first
        for i in range(retries):
            if parent is None:
                break
            case.phase = f"retry{i + 1}"
            mark = len(engine.sent)
            try:
                r = engine.retry(parent, settings=settings).result(timeout=RUN_TIMEOUT)
            except Exception as exc:  # noqa: BLE001
                out.errors[case.phase] = exc
                break
            out.retries.append(r)
            out.retry_sends.append(_sent_since(engine, mark))
            parent = r
    finally:
        engine.close()
    if fresh:
        case.phase = "fresh"
        other = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
        try:
            out.fresh = other.start(case.query, settings=settings).result(timeout=RUN_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            out.errors["fresh"] = exc
        finally:
            other.close()
    return out


# --------------------------------------------------------------------------
# The comparison
# --------------------------------------------------------------------------


@dataclass
class Verdict:
    """What :func:`compare` found about one result: its rows (by address),
    whether it says complete, the problems with its rows against oracle A
    (``rows``), and the named codes of oracle B it leaves unmet
    (``unmet``)."""

    places: list
    complete: bool
    rows: list
    unmet: list = field(default_factory=list)

    @property
    def problems(self) -> list:
        named = [f"named codes with no row, no negative answer and not owed: {self.unmet}"] if self.unmet else []
        return list(self.rows) + named

    @property
    def ok(self) -> bool:
        return not self.problems

    def summary(self, expected: int) -> str:
        state = "complete" if self.complete else "incomplete"
        return f"{len(set(self.places))} of {expected} places, {state}"


def compare(case: TreeCase, result: Any, *, phases: Sequence[str], error: Optional[BaseException] = None,
            tolerate_missing: frozenset = frozenset()) -> Verdict:
    """The one comparison of a result with oracles A and B.

    * Rows: each place at most once, and only places of oracle A; when the
      result says complete, exactly oracle A's places; when it says
      incomplete, every place of oracle A it lacks lies in what it reports
      unresolved. Places in ``tolerate_missing`` may be missing either way:
      places a fault hid that no client could know of (only fault model 3
      passes any).
    * An internal error of the engine (a failure of kind ``exception``) is
      not an answer, complete or not.
    * Named codes: oracle B, with negative evidence from the sends of
      ``phases`` (the runs this result continues).
    """
    tree, clauses = case.tree, case.oracle_clauses
    if result is None:
        if isinstance(error, ScopeError) and ACCEPT_REFUSALS:  # REFUSAL HOOK: the one line that would accept a refusal
            return Verdict([], False, [])
        return Verdict([], False, [f"the run raised {type(error).__name__}: {error}"])
    levels = tree.levels
    expected = O.places_in_scope(tree, clauses)
    places = result_places(result, levels)
    held = set(places)
    complete = bool(result.complete)
    problems = []
    twice = sorted({p for p in places if places.count(p) > 1})
    if twice:
        problems.append(f"places held twice: {twice}")
    outside = sorted(held - expected)
    if outside:
        problems.append(f"places outside the scope: {outside}")
    missing = sorted(expected - held - set(tolerate_missing))
    owed = owed_by(result, levels)
    if complete and missing:
        problems.append(f"complete, but missing {missing}")
    elif not complete:
        unaccounted = [p for p in missing if not owed(p)]
        if unaccounted:
            problems.append(f"incomplete, and missing {unaccounted} that nothing unresolved accounts for")
    internal = sorted({f.kind for f in result.failures if f.kind == "exception"})
    if internal:
        problems.append("the run ended in an internal error of the engine (failure kind 'exception'), not an answer")
    named = O.named_obligations(tree, clauses)
    unmet = O.unmet_obligations(named, rows=held, answered_none=case.answered_none(phases, named),
                                complete=complete, owed=owed)
    return Verdict(places, complete, problems, unmet)


def convergence(outcome: Outcome, *, first_tolerate: frozenset = frozenset(), check_first: bool = True,
                require_retry: bool = True, named: bool = True) -> tuple:
    """Whether a scenario ended right, as ``(problems, summary)``:

    * the first run is a correct answer or a correct incomplete one
      (:func:`compare`, places in ``first_tolerate`` excused);
    * the first healthy retry is complete and right, and holds the same
      places as the fresh healthy run (with ``require_retry`` false, only
      when the first run said incomplete);
    * a second retry sends nothing;
    * the fresh healthy run is complete and right.

    With ``named`` false, oracle B is not demanded of each result outright;
    the retry must only leave no named code unmet that the fresh run meets
    (the generated properties of rows and retries use this, so that one
    family of missing evidence does not mask the others; oracle B outright
    has its own properties).
    """
    case = outcome.case
    n = len(O.places_in_scope(case.tree, case.oracle_clauses))
    problems = [f"{name} raised {type(exc).__name__}: {exc}" for name, exc in outcome.errors.items()]
    parts = []
    v0 = compare(case, outcome.first, phases=("first",), error=outcome.errors.get("first"), tolerate_missing=first_tolerate)
    parts.append(f"first run {v0.summary(n)}")
    def own(v: Verdict) -> list:
        return v.problems if named else v.rows

    if check_first:
        problems += [f"first run: {p}" for p in own(v0)]
    fresh = compare(case, outcome.fresh, phases=("fresh",), error=outcome.errors.get("fresh"))
    problems += [f"fresh run: {p}" for p in own(fresh)]
    if not fresh.complete:
        problems.append("fresh run: not complete")
    must_retry = require_retry or (outcome.first is not None and not outcome.first.complete)
    if must_retry and outcome.retries:
        v1 = compare(case, outcome.retries[0], phases=phases_of(outcome, 1))
        parts.append(f"retry {v1.summary(n)}")
        problems += [f"retry: {p}" for p in own(v1)]
        worse = sorted(set(v1.unmet) - set(fresh.unmet))
        if worse and not named:
            problems.append(f"retry: named codes unmet that the fresh run meets: {worse}")
        if not v1.complete:
            problems.append("retry: a retry with nothing wrong is not complete")
        if set(v1.places) != set(fresh.places):
            problems.append(f"retry: holds {sorted(set(v1.places))}, the fresh run {sorted(set(fresh.places))}")
        if len(outcome.retry_sends) > 1:
            parts.append(f"second retry sent {outcome.retry_sends[1]}")
            if outcome.retry_sends[1]:
                problems.append(f"second retry: sent {outcome.retry_sends[1]} requests, not none")
    elif must_retry:
        problems.append("no retry was made")
    parts.append(f"oracle {n}")
    return problems, "; ".join(parts)


def phases_of(outcome: Outcome, n_retries: int) -> tuple:
    """The phases a result after ``n_retries`` retries continues."""
    return ("first",) + tuple(f"retry{i + 1}" for i in range(n_retries))


def describe(outcome: Outcome, faults: Faults) -> str:
    return O.describe(outcome.case.tree, outcome.case.oracle_clauses,
                      f"wildcards={sorted(outcome.case.levels[0])} faults: {faults.describe()}")


__all__ = ["ACCEPT_REFUSALS", "EMPTY_WILDCARD_SETTLES_NAMED", "Faults", "LEVEL_NAMES", "Outcome", "PlanPolicy", "TreeCase", "Verdict", "compare",
           "convergence", "owed_by", "phases_of", "result_places", "run_case"]
