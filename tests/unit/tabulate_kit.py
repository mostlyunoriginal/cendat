"""Results with chosen cells, for the tabulation tests.

A result is made the way a front end gets one: the reference engine runs a
query over a scenario whose rows are the cells a test chooses. Each
:class:`S` is one result set (one target of the query): its measure
columns with their declared types, and its rows. Every set is of counties
in state ``10`` (county codes ``001``, ``002``, ... in row order); rows
given as ``lost`` are in state ``44``, whose request fails, so the set is
``partial`` and those rows never arrive.
"""

from __future__ import annotations

import pytest

from cendat.contracts import Clause, Column, LevelRef, Options, ProductRef, Query, Target, Variables
from cendat.engine import Credential
from cendat.testing import TEST_KEY, Case, Fatal, ReferenceEngine, Scenario, TableUniverse

COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))
#: How long a test waits for its run; a guard against a hang only.
WAIT = 60.0


def _text(value):
    """A cell as the API sends it: text, or None for a null."""
    if value is None or isinstance(value, str):
        return value
    return repr(value) if isinstance(value, float) else str(value)


class S:
    """One result set. ``columns`` is ``"A:int T:string W:float"``: each
    measure with its declared type (which is its effective type when every
    cell parses). ``rows`` are tuples in that order (numbers or text; None
    is a null)."""

    def __init__(self, columns, rows=(), *, vintage=2023, dataset="acs/acs5", lost=(), fail_all=False):
        self.spec = tuple(tuple(c.split(":")) for c in columns.split())
        self.rows = [tuple(r) for r in rows]
        self.lost = [tuple(r) for r in lost]
        self.product = ProductRef(dataset=dataset, vintage=vintage)
        self.fail_all = fail_all
        for r in self.rows + self.lost:
            assert len(r) == len(self.spec), r

    def target(self):
        return Target(product=self.product, level=COUNTY, measures=Variables(names=tuple(n for n, _ in self.spec)))

    def columns(self):
        out = [Column(index=k, name=n, role="measure", declared_type=t, effective_type=t) for k, (n, t) in enumerate(self.spec)]
        out.append(Column(index=len(out), name="state", role="geography"))
        out.append(Column(index=len(out), name="county", role="geography"))
        return tuple(out)

    def universe(self):
        names = tuple(n for n, _ in self.spec) + ("state", "county")
        rows = [tuple(_text(v) for v in r) + ("10", f"{i + 1:03d}") for i, r in enumerate(self.rows)]
        rows += [tuple(_text(v) for v in r) + ("44", f"{i + 1:03d}") for i, r in enumerate(self.lost)]
        return TableUniverse(names, rows)


class Maker:
    """Makes results; closes every engine it made at the end of the test."""

    def __init__(self):
        self.engines = []

    def __call__(self, *sets):
        query = Query(targets=tuple(s.target() for s in sets), scope=(Clause(where={"state": ["10", "44"]}),),
                      options=Options(names=False, geoids=False))
        case = Case(query, columns=[s.columns() for s in sets], universes=[s.universe() for s in sets],
                    levels=(("state",),) * len(sets))
        for k, s in enumerate(sets):
            if s.fail_all:
                case.on("data", *[Fatal()] * 4, target=k)
            elif s.lost:
                case.on("data", *[Fatal()] * 4, target=k, where={"state": "44"})
        engine = ReferenceEngine(Scenario(case), Credential(TEST_KEY))
        self.engines.append(engine)
        return engine.start(query).result(timeout=WAIT)

    def close(self):
        for e in self.engines:
            e.close()


@pytest.fixture
def make():
    maker = Maker()
    yield maker
    maker.close()


def table(t):
    """A tabulation's columns and rows, for comparing two tables."""
    return t.columns, t.rows


# --------------------------------------------------------------------------
# A double, for the two cases the engine cannot be made to produce
# --------------------------------------------------------------------------


class DoubleSet:
    """One set held in memory: ``columns`` are ``(name, type)`` or
    ``(name, occurrence, type)`` (None: a schema never learned), ``rows``
    typed tuples in that order."""

    def __init__(self, columns, rows=(), *, vintage=2023, dataset="acs/acs5", state="data"):
        from cendat.contracts import Target

        self.target = Target(product=ProductRef(dataset=dataset, vintage=vintage), level=COUNTY,
                             measures=Variables(names=("X",)))
        self.state = state
        self.rows = [tuple(r) for r in rows]
        if columns is None:
            self.columns = None
            return
        out = []
        for spec in columns:
            name, occurrence, kind = spec if len(spec) == 3 else (spec[0], 1, spec[1])
            out.append(Column(index=len(out), name=name, occurrence=occurrence, role="measure",
                              declared_type=kind, effective_type=kind))
        self.columns = tuple(out)


class DoubleView:
    """Exactly what ``tabulate`` reads of a view: the context columns, then
    the union of the sets' columns by name and occurrence; ``column_sources``,
    ``n_rows`` and typed ``batches``."""

    def __init__(self, sets, indices):
        from types import SimpleNamespace

        self._sets, self._indices = sets, indices
        context = [Column(index=k, name=n, role="context", effective_type=t)
                   for k, (n, t) in enumerate((("product", "string"), ("vintage", "int"), ("sumlev", "string"),
                                               ("desc", "string")))]
        keys = list(dict.fromkeys((c.name, c.occurrence) for s in sets for c in s.columns or ()))
        first = {}
        for s in sets:
            for c in s.columns or ():
                first.setdefault((c.name, c.occurrence), c)
        self.columns = tuple(context) + tuple(
            Column(index=4 + k, name=n, occurrence=o, role="measure", effective_type=first[(n, o)].effective_type)
            for k, (n, o) in enumerate(keys))
        self._keys = keys
        self.n_rows = sum(len(s.rows) for s in sets)
        self._page = SimpleNamespace

    def _own(self, s, j):
        if j < 4:
            return None
        key = self._keys[j - 4]
        for k, c in enumerate(s.columns or ()):
            if (c.name, c.occurrence) == key:
                return k
        return None

    def column_sources(self, j):
        return tuple((i, None if self._own(s, j) is None else s.columns[self._own(s, j)])
                     for i, s in zip(self._indices, self._sets))

    def batches(self, size=10_000, *, columns=None, typed=False):
        assert typed
        rows = []
        for s in self._sets:
            t = s.target
            context = (t.product.dataset, t.product.vintage, t.level.sumlev, t.level.name)
            for r in s.rows:
                rows.append(tuple(context[j] if j < 4 else (None if self._own(s, j) is None else r[self._own(s, j)])
                                  for j in columns))
        for start in range(0, len(rows), size):
            yield self._page(rows=tuple(rows[start:start + size]))


class DoubleResult:
    """Exactly what ``tabulate`` reads of a result: ``sets``, ``closed``
    and ``view``."""

    closed = False

    def __init__(self, *sets):
        self.sets = tuple(sets)

    def view(self, sets=None):
        indices = list(range(len(self.sets))) if sets is None else list(sets)
        return DoubleView([self.sets[i] for i in indices], indices)
