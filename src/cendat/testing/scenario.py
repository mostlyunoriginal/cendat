"""Scenarios: what the reference engine's world looks like and how its
requests are answered.

A :class:`Scenario` holds catalog records and one :class:`Case` per query
the engine can run. A case says:

* how the query resolves: always from its own clauses, by the shared
  scope merge (each target's ``levels`` entry names the parents the API
  lets stay a wildcard; every other parent is listed by a lookup answered
  from the universe), so that what the query owes can be computed again
  from the query; a listing the metadata says cannot be made is named by
  :class:`Unlistable` (:meth:`Case.cannot_list`), and its branch stays
  owed with ``scope.parent_not_listable``. (Partitions given already
  resolved are not offered: a ledger the query does not give could not be
  checked against it.)
* each target's **columns** and its **universe**: the rows that exist, from
  which the scenario's transport
  (:class:`~cendat.testing.scenario_transport.ScenarioTransport`) answers
  every data request, lookup and confirmation, by what the request asks;
* each target's **features** (boundaries), keyed by ``GEO_ID``, and its
  identifier **layout** where its ``GEO_ID`` values follow one;
* **scripts**: for requests that match a rule, the outcomes of their next
  attempts, in order, consumed across runs, matched against the engine's
  view of each request (its kind, target, parent path, codes and chunk).
  Anything unscripted is answered from the universe (:class:`Auto`).
* optionally a **source** (:class:`Scenario`): a function making the case of
  a query no case holds yet.

Outcomes are plain values: :class:`Auto`, :class:`Rows`, :class:`Drop`,
:class:`Empty`, :class:`EmptyTable`, :class:`Retryable`, :class:`Fatal`,
:class:`TooLong`,
:class:`Stall` (until cancelled or its :class:`Gate` is released),
:class:`InternalError` and, for boundaries, :class:`MissingFeatures` and
:class:`Features`. Tests
coordinate with a run through gates, never by sleeping.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional, Sequence

from cendat.contracts import ALL, Column, Feature, LevelRecord, Query

# --------------------------------------------------------------------------
# Outcomes
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Auto:
    """Answer from the universe."""


@dataclass(frozen=True)
class Rows:
    """This exact table, HTTP 200: a header and rows of text or ``None``.
    With no rows it is a table without data, whose header is checked like
    any other before anything settles as empty."""

    header: tuple
    rows: tuple


@dataclass(frozen=True)
class Drop:
    """Answer from the universe, without the rows whose code at the target
    level is one of ``codes``: a reply that silently lacks some codes."""

    codes: tuple


@dataclass(frozen=True)
class Empty:
    """No content: HTTP 204, no header, the only reply that is empty
    without a header to check. (A table with a header and no rows is
    :class:`EmptyTable`, or :class:`Rows` with no rows.)"""


@dataclass(frozen=True)
class EmptyTable:
    """HTTP 200: a table holding exactly the header the request asks for
    and no rows. Checked like any table, then an empty answer."""


@dataclass(frozen=True)
class Retryable:
    """A failure that trying again may cure."""

    kind: str = "server_error"
    status: Optional[int] = 503
    retry_after: Optional[float] = None


@dataclass(frozen=True)
class Fatal:
    """A final failure."""

    kind: str = "error_object"
    status: Optional[int] = 400


@dataclass(frozen=True)
class TooLong:
    """What an over-long URL produced: a batched request is subdivided."""

    status: int = 414


@dataclass(frozen=True)
class InternalError:
    """An error inside the engine itself while handling the reply."""

    message: str = "an internal error injected by the scenario"


@dataclass(frozen=True)
class MissingFeatures:
    """Answer a boundary request without the features of these rows."""

    geoids: tuple


@dataclass(frozen=True)
class Features:
    """Answer a boundary request with exactly these features, as received:
    ``(geoid, GeoJSON geometry text)`` pairs, checked like any reply (a
    ``"null"`` geometry is no boundary)."""

    items: tuple


class Gate:
    """A point where a run waits until the test releases it or the run is
    cancelled. :meth:`wait_entered` lets a test act at exactly that point.

    By default a hold ends by itself after a real-time safety net (the
    ``timeout`` of :meth:`enter`), so a test that forgets to release cannot
    hang. ``safety_net=False`` removes it: the hold lasts until
    :meth:`release`, as a send that never returns would; the test must
    release it itself."""

    def __init__(self, name: str = "gate", *, safety_net: bool = True) -> None:
        self.name = name
        self.safety_net = safety_net
        self._lock = threading.Lock()
        self._entered = threading.Event()
        self._released = threading.Event()
        self._wakers: list = []
        self.entries = 0

    def __repr__(self) -> str:
        return f"Gate({self.name!r}, entered={self.entered}, released={self.released})"

    @property
    def entered(self) -> bool:
        return self._entered.is_set()

    @property
    def released(self) -> bool:
        return self._released.is_set()

    def wait_entered(self, timeout: float = 5.0) -> bool:
        """Wait until a run is held at the gate."""
        return self._entered.wait(timeout)

    def wait_released(self, timeout: float) -> bool:
        """Wait until the gate is released; whether it is."""
        return self._released.wait(timeout)

    def release(self) -> None:
        with self._lock:
            self._released.set()
            wakers = list(self._wakers)
        for w in wakers:
            w.set()

    def enter(self, cancel: Any, timeout: float = 30.0, until: Optional[Callable[[], bool]] = None) -> bool:
        """Hold the caller until released (True), or until ``cancel`` (a
        token with ``cancelled`` and ``on_cancel``, or None) is cancelled or
        ``until()`` becomes true (False; ``until`` is looked at every few
        milliseconds, for a deadline on an injected clock). ``timeout`` is a
        safety net, in real seconds, for a test that forgets to release."""
        wake = threading.Event()
        with self._lock:
            self.entries += 1
            self._wakers.append(wake)
            if self._released.is_set():
                wake.set()
        remove = cancel.on_cancel(wake.set) if cancel is not None else (lambda: None)
        self._entered.set()
        try:
            # The flag is also read directly: a cancel whose callbacks are
            # delayed (another callback blocks) still ends the wait.
            waited = 0.0
            while not wake.wait(0.05) and (waited < timeout or not self.safety_net):
                waited += 0.05
                if cancel is not None and cancel.cancelled:
                    break
                if until is not None and until():
                    break
        finally:
            remove()
            with self._lock:
                self._wakers.remove(wake)
        return not (cancel is not None and cancel.cancelled) and self._released.is_set()


@dataclass(frozen=True)
class Stall:
    """Hold the send at ``gate`` until released, then answer with ``then``.

    By default the transport drops the held send when its run is cancelled
    (it returns at once, a connection error the run never reads: the run
    has stopped waiting). With ``ignore_cancel`` the send stays on the wire
    until the gate is released, whatever happens to its run, as a stuck
    connection would: the engine must keep its place and report it until
    it returns."""

    gate: Gate
    then: Any = Auto()
    ignore_cancel: bool = False


OUTCOMES = (Auto, Rows, Drop, Empty, EmptyTable, Retryable, Fatal, TooLong, InternalError, MissingFeatures, Features, Stall)


# --------------------------------------------------------------------------
# Paths, codes, and listings that cannot be made
# --------------------------------------------------------------------------


def _path(value: Any) -> tuple:
    if isinstance(value, dict):
        value = tuple(value.items())
    return tuple((name, ALL if code in ("*", ALL) else code) for name, code in value)


def _codes(value: Any) -> Any:
    if value in ("*", ALL):
        return ALL
    if isinstance(value, str):
        return (value,)
    return tuple(sorted(set(value)))


@dataclass(frozen=True)
class Unlistable:
    """A listing the metadata says cannot be made: the codes of ``level``
    under ``path`` (explicit ``(name, code)`` pairs, outermost first) for
    target ``target``. A clause query that needs it leaves that branch
    unresolved with ``scope.parent_not_listable``, decided from the
    metadata: nothing is sent, and trying again cannot change it."""

    level: str
    path: tuple = ()
    target: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", _path(self.path))


# --------------------------------------------------------------------------
# Universes
# --------------------------------------------------------------------------


class TableUniverse:
    """Rows held in memory: ``names`` are every column, geography included;
    ``rows`` are tuples in the same order."""

    def __init__(self, names: Sequence[str], rows: Sequence[Sequence]) -> None:
        self.names = tuple(names)
        self.rows = [tuple(r) for r in rows]
        self._pos = {n: i for i, n in enumerate(self.names)}

    def select(self, where: Sequence) -> Iterator[tuple]:
        """Rows whose codes satisfy every ``(name, codes or ALL)`` in
        ``where``, in the universe's order."""
        keys = [(self._pos[n], c) for n, c in where if n in self._pos]
        for row in self.rows:
            if all(c is ALL or row[p] in c for p, c in keys):
                yield row

    def position(self, name: str) -> Optional[int]:
        return self._pos.get(name)


class SyntheticUniverse:
    """A large universe generated on demand: ``levels`` are the geography
    names, outermost first, ``fanout`` how many codes each has under its
    parent; ``value(i, name)`` gives a measure cell for row ``i``; ``top``
    the codes of the first level (each once, one per ``fanout[0]``)."""

    def __init__(self, levels: Sequence[str], fanout: Sequence[int], measures: Sequence[str], *,
                 value: Optional[Callable[[int, str], Optional[str]]] = None, geoid_prefix: Optional[str] = None,
                 names: bool = True, top: Optional[Sequence[str]] = None) -> None:
        self.levels = tuple(levels)
        self.top = tuple(top) if top is not None else None
        self.fanout = tuple(fanout)
        if self.top is not None and (len(set(self.top)) != len(self.top) or not self.fanout or len(self.top) != self.fanout[0]):
            # A repeated code would answer a wildcard with each place twice
            # and an explicit selection of that code once.
            raise ValueError("top names each code of the first level once, as many as fanout[0]")
        self.measures = tuple(measures)
        self.geoid_prefix = geoid_prefix
        self.with_names = names
        extra = (("NAME",) if names else ()) + (("GEO_ID",) if geoid_prefix else ())
        self.names = self.measures + extra + self.levels
        self._pos = {n: i for i, n in enumerate(self.names)}
        self.value = value or (lambda i, name: str((i * 7919 + len(name) * 104729) % 100_000))
        self.widths = tuple(2 if k == 0 else 3 if k == 1 else 6 for k in range(len(levels)))
        #: Per level asked for by explicit codes: each code's position.
        self._positions: dict = {}

    @property
    def n_rows(self) -> int:
        n = 1
        for f in self.fanout:
            n *= f
        return n

    def code(self, level: int, k: int) -> str:
        if level == 0 and self.top is not None:
            return self.top[k]
        return f"{k + 1:0{self.widths[level]}d}"

    def select(self, where: Sequence) -> Iterator[tuple]:
        wanted = dict(where)
        yield from self._walk(0, (), 0, wanted)

    def _walk(self, depth: int, codes: tuple, base: int, wanted: dict) -> Iterator[tuple]:
        if depth == len(self.levels):
            i = base
            row = [self.value(i, m) for m in self.measures]
            if self.with_names:
                row.append(f"Area {'/'.join(codes)}")
            if self.geoid_prefix:
                row.append(self.geoid_prefix + "".join(codes))
            row.extend(codes)
            yield tuple(row)
            return
        name = self.levels[depth]
        allowed = wanted.get(name, ALL)
        if allowed is ALL:
            ks: Any = range(self.fanout[depth])
        elif isinstance(allowed, str):  # one text: every code it contains, as ``in`` reads it
            ks = [k for k in range(self.fanout[depth]) if self.code(depth, k) in allowed]
        else:
            # Only the codes asked for, in the universe's order: a request
            # for a few codes costs a few visits, not one per code there is.
            positions = self._positions.get(depth)
            if positions is None:
                positions = self._positions[depth] = {self.code(depth, k): k for k in range(self.fanout[depth])}
            ks = sorted({positions[c] for c in allowed if c in positions})
        for k in ks:
            code = self.code(depth, k)
            yield from self._walk(depth + 1, codes + (code,), base * self.fanout[depth] + k, wanted)

    def position(self, name: str) -> Optional[int]:
        return self._pos.get(name)


# --------------------------------------------------------------------------
# Scripts
# --------------------------------------------------------------------------


@dataclass
class Rule:
    """Outcomes for the next attempts of requests that match: ``kind`` (one
    of ``metadata``, ``lookup``, ``data``, ``confirm``, ``geometry``), the
    target, a parent path that the request's path must contain, its codes at
    the target level, and for column chunks the chunk number (1, 2 ...)."""

    kind: str
    target: Optional[int]
    where: tuple
    codes: Any
    chunk: Optional[int]
    outcomes: list = field(default_factory=list)

    def matches(self, kind: str, target: int, path: tuple, codes: Any, chunk: Optional[int]) -> bool:
        if kind != self.kind or (self.target is not None and target != self.target):
            return False
        own = dict(path)
        if any(own.get(name) != code for name, code in self.where):
            return False
        if self.codes is not None and codes != self.codes:
            return False
        if self.chunk is not None and chunk != self.chunk:
            return False
        return True


RULE_KINDS = ("metadata", "lookup", "data", "confirm", "geometry")


class Case:
    """One query the engine can run, and everything needed to answer it."""

    def __init__(
        self,
        query: Query,
        *,
        columns: Sequence[Sequence[Column]],
        universes: Sequence[Any],
        unlistable: Sequence[Unlistable] = (),
        levels: Optional[Sequence[Sequence[str]]] = None,
        features: Optional[Sequence[Optional[dict]]] = None,
        conflicting: Sequence[str] = (),
        layouts: Optional[Sequence[Any]] = None,
        capabilities: Optional[Sequence[Any]] = None,
        chunking: Optional[Sequence[bool]] = None,
        name: str = "case",
    ) -> None:
        self.query = query
        self.name = name
        self.columns = tuple(tuple(c) for c in columns)
        #: Listings the metadata says cannot be made (:meth:`cannot_list`).
        self.unlistable = {(u.target, u.level, u.path) for u in unlistable}
        self.levels = tuple(tuple(w) for w in levels) if levels is not None else ((),) * len(query.targets)
        self.universes = tuple(universes)
        self.features = tuple(features) if features is not None else (None,) * len(query.targets)
        self.conflicting = frozenset(conflicting)
        #: Each target's identifier layout (an
        #: :class:`~cendat.engine.checks.IdentifierLayout`) or None: where one
        #: is given, a reply's ``GEO_ID`` must agree with its own codes.
        self.layouts = tuple(layouts) if layouts is not None else (None,) * len(query.targets)
        #: Each target's boundary capability entry (a
        #: :class:`~cendat.contracts.planning.GeometryCapability`, or None
        #: where boundaries are not available); None: the default layer for
        #: every target.
        self.capabilities = tuple(capabilities) if capabilities is not None else None
        #: Whether each target's product is qualified for asking its columns
        #: in chunks; None: every one is.
        self.chunking = tuple(chunking) if chunking is not None else None
        self.rules: list = []
        self._lock = threading.Lock()
        if not (len(self.columns) == len(self.universes) == len(self.features) == len(self.levels) == len(self.layouts)
                == len(query.targets)):
            raise ValueError("a case has columns, a universe, features, levels and layouts for every target")
        if any(x is not None and len(x) != len(query.targets) for x in (self.capabilities, self.chunking)):
            raise ValueError("a case's capabilities and chunking have one entry per target")

    def __repr__(self) -> str:
        return f"Case({self.name!r}, targets={len(self.query.targets)})"

    def on(self, kind: str, *outcomes: Any, target: Optional[int] = 0, where: Any = (), codes: Any = None,
           chunk: Optional[int] = None) -> "Case":
        """Script the next attempts of matching requests. Returns the case."""
        if kind not in RULE_KINDS:
            raise ValueError(f"kind is one of {RULE_KINDS}")
        for o in outcomes:
            if not isinstance(o, OUTCOMES):
                raise TypeError(f"not an outcome: {o!r}")
        with self._lock:
            self.rules.append(Rule(kind, target, _path(where), None if codes is None else _codes(codes), chunk, list(outcomes)))
        return self

    def next_outcome(self, kind: str, target: int, path: tuple = (), codes: Any = None, chunk: Optional[int] = None,
                     request: Any = None) -> Any:
        """The scripted outcome of the next attempt of such a request, or
        :class:`Auto`: the first rule that matches. ``request`` is the
        request being sent. Safe from several threads; called once per
        attempt."""
        with self._lock:
            for rule in self.rules:
                if rule.outcomes and rule.matches(kind, target, path, codes, chunk):
                    return rule.outcomes.pop(0)
        return Auto()

    def cannot_list(self, level: str, path: Any = (), *, target: int = 0) -> "Case":
        """Say that the codes of ``level`` under ``path`` cannot be listed
        (see :class:`Unlistable`). Returns the case."""
        with self._lock:
            self.unlistable.add((target, level, _path(path)))
        return self

    def is_unlistable(self, target: int, level: str, path: tuple) -> bool:
        """Whether the metadata says this listing cannot be made."""
        return (target, level, tuple(path)) in self.unlistable

    def level_record(self, target: int) -> LevelRecord:
        """The target's level, with the parents the API lets stay a
        wildcard."""
        t = self.query.targets[target]
        return LevelRecord(product=t.product, level=t.level, wildcard=self.levels[target])

    def wildcards(self, target: int) -> frozenset:
        return frozenset(self.levels[target])

    def capability(self, target: int) -> Any:
        """The target's boundary capability entry, or None when boundaries
        are not available for it."""
        from cendat.engine.planner import default_capability

        if self.capabilities is None:
            return default_capability(self.query.targets[target])
        return self.capabilities[target]

    def feature(self, target: int, geoid: str) -> Optional[Feature]:
        table = self.features[target]
        return None if table is None else table.get(geoid)


class Scenario:
    """Catalog records and the cases an engine can run."""

    def __init__(self, *cases: Case, products: Sequence = (), levels: Sequence = (), groups: Sequence = (),
                 variables: Sequence = (), capability_version: int = 1, requires_key: bool = True,
                 source: Optional[Callable[[Query], Case]] = None) -> None:
        self.cases = list(cases)
        #: Makes the case of a query no case holds yet (None: such a query
        #: is not in the scenario).
        self.source = source
        self.products = tuple(products)
        self.levels = tuple(levels)
        self.groups = tuple(groups)
        self.variables = tuple(variables)
        self.capability_version = capability_version
        self.requires_key = requires_key
        self._lock = threading.Lock()
        self._index: dict = {}  # query digest -> the first case with it
        self._indexed: list = []  # the cases the index was built from

    def add(self, case: Case) -> Case:
        self.cases.append(case)
        return case

    def case_for(self, query: Query) -> Optional[Case]:
        """The first case whose query is ``query`` (by digest); else the case
        :attr:`source` makes for it (kept from then on), or None."""
        digest = query.digest()
        with self._lock:
            if self._indexed != self.cases:
                self._index = {}
                for case in self.cases:
                    self._index.setdefault(case.query.digest(), case)
                self._indexed = list(self.cases)
            found = self._index.get(digest)
            if found is not None or self.source is None:
                return found
            case = self.source(query)
            self.cases.append(case)
            self._index[digest] = case
            self._indexed = list(self.cases)
            return case
