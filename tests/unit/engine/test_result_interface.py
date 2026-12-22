"""The ``Result`` and ``TableView`` interfaces are everything a front end
may call on a result and on a combined view, statically and at run time,
and the concrete result and view offer no more than they declare, apart
from a short list of members kept for engines.

The drift between protocol and concrete class is guarded by the structural
tests here, which need nothing but the package. The one test that runs a
type checker is skipped where mypy is not installed (CI's test jobs install
only the test dependencies): it confirms what the structural tests already
imply, that a checker accepts the members on values typed by the
protocols."""

import importlib.util
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

import cendat
from cendat.contracts import ResultExports, RunStateError, ViewExports, signature_problems
from cendat.engine import PlanPolicy, Result, TableView
from cendat.engine.store import StoredResult, StoredView

from .test_store import make_set, result_of

#: Public members of the stored result that are not part of the interface a
#: front end may use, each with the reason.
ENGINE_ONLY = {
    "lease": "a retry takes it through Engine.retry; front ends never lease rows",
    "segments_of": "the storage of one partition's rows, read by engines and the archive writer",
    "fragments_of": "the kept fragments of one partition, read by engines and the archive writer",
    "holders": "the shared storage the result keeps alive, for engines",
    "resolution": "the evidence of what was resolved, from which engines and the loader compute what the query owes",
}

#: Public members of the stored view that are not part of the interface.
VIEW_ENGINE_ONLY: dict = {}



def declared(protocol):
    """The public members a protocol declares, through its protocol bases."""
    names = set()
    for cls in protocol.__mro__:
        if cls is object or not getattr(cls, "_is_protocol", False) or cls.__module__ == "typing":
            continue
        names.update(n for n in vars(cls) if not n.startswith("_"))
        names.update(n for n in getattr(cls, "__annotations__", {}) if not n.startswith("_"))
    return names


def public(obj):
    return {n for n in dir(obj) if not n.startswith("_")}


@pytest.fixture
def stored():
    r = result_of([make_set()])
    yield r
    r.close()


def test_result_includes_the_exports():
    exports = declared(ResultExports)
    assert exports == {"to_records", "to_csv", "to_polars", "to_pandas", "to_geopandas", "tabulate"}
    assert exports <= declared(Result)
    assert ResultExports in Result.__mro__
    assert {"policy", "closed", "retained_bytes", "held_bytes"} <= declared(Result)


def test_view_includes_the_view_exports():
    exports = declared(ViewExports)
    assert exports == {"to_records", "to_csv"}
    assert exports <= declared(TableView)
    assert ViewExports in TableView.__mro__


def test_every_public_member_of_the_stored_result_is_declared_or_engine_only(stored):
    on_result = declared(Result)
    offered = public(stored)
    assert offered - on_result == set(ENGINE_ONLY), "declare it on Result, or list it here with a reason"
    assert on_result <= offered
    assert set(ENGINE_ONLY) <= offered  # no stale entry
    assert set(ENGINE_ONLY) & on_result == set()


def test_every_public_member_of_the_stored_view_is_declared_or_engine_only(stored):
    on_view = declared(TableView)
    offered = public(stored.view())
    assert offered - on_view == set(VIEW_ENGINE_ONLY), "declare it on TableView, or list it here with a reason"
    assert on_view <= offered
    assert set(VIEW_ENGINE_ONLY) <= offered


def test_the_stored_result_conforms_by_signature_and_at_run_time(stored):
    assert signature_problems(stored, Result) == []
    assert isinstance(stored, Result) and isinstance(stored, StoredResult)
    assert isinstance(stored.policy, PlanPolicy) and stored.policy.version == stored.policy_version
    assert stored.closed is False
    assert isinstance(stored.retained_bytes, int) and stored.retained_bytes > 0
    assert isinstance(stored.held_bytes, int) and stored.held_bytes > stored.retained_bytes


def test_the_stored_view_conforms_by_signature_and_at_run_time(stored):
    view = stored.view()
    assert signature_problems(view, TableView) == []
    assert isinstance(view, TableView) and isinstance(view, StoredView)
    assert view.set_indices == (0,) and view.set_states == ("data",) and view.unlearned_sets == ()


def test_closed_says_whether_the_result_was_closed():
    r = result_of([make_set()])
    r.close()
    assert r.closed is True


def _closed_kept_by_a_lease():
    r = result_of([make_set()])
    lease = r.lease()
    r.close()
    return r, lease


def _released():
    r = result_of([make_set()])
    r.close()
    return r


def test_a_closed_result_still_says_what_memory_it_holds():
    r, lease = _closed_kept_by_a_lease()
    assert r.closed and r.retained_bytes > 0  # a lease keeps the rows in memory
    ledger = r.held_bytes - r.retained_bytes
    lease.release()
    assert r.retained_bytes == 0  # released
    assert r.held_bytes == ledger > 0
    assert _released().retained_bytes == 0


def test_a_closed_result_is_still_a_result():
    r, lease = _closed_kept_by_a_lease()
    assert isinstance(r, Result)
    lease.release()
    assert isinstance(r, Result)
    assert isinstance(_released(), Result)


def _declared_values(protocol):
    """The members a runtime check reads as values: every declared member
    that is not a method (attributes and properties)."""
    out = set()
    for name in declared(protocol):
        static = inspect.getattr_static(protocol, name, None)
        if static is None or isinstance(static, property):
            out.add(name)
    return out


@pytest.mark.parametrize("how", ["closed_kept_by_a_lease", "released"])
def test_no_declared_value_of_a_closed_result_raises(how):
    """Python 3.11's runtime check reads every declared value; none may
    raise on a closed or released result, so that the check never does."""
    if how == "released":
        r, lease = _released(), None
    else:
        r, lease = _closed_kept_by_a_lease()
    values = _declared_values(Result)
    assert {"complete", "column_names", "policy", "closed", "retained_bytes", "held_bytes", "sets", "coverage"} <= values
    raised = {}
    for name in sorted(values):
        try:
            getattr(r, name)
        except RunStateError as exc:  # pragma: no cover - reported by the assertion below
            raised[name] = exc.codes
    assert raised == {}
    assert r.closed is True
    if lease is not None:
        lease.release()


def _rebuilt(obj, names, extra=None):
    """An object of a new class with ``names`` read from ``obj``."""
    members = {n: getattr(obj, n) for n in names}
    members.update(extra or {})
    return type("Imitation", (), {n: (staticmethod(v) if callable(v) and not n.startswith("__") else v)
                                  for n, v in members.items()})()


SEQUENCE = dict(__len__=lambda self: 1, __iter__=lambda self: iter(()), __getitem__=lambda self, i: None)


@pytest.mark.parametrize("missing", ["to_csv", "to_records", "tabulate", "policy", "closed", "retained_bytes", "held_bytes", "view"])
def test_the_runtime_check_asks_for_each_member(stored, missing):
    names = declared(Result)
    assert isinstance(_rebuilt(stored, names, SEQUENCE), Result)
    assert not isinstance(_rebuilt(stored, names - {missing}, SEQUENCE), Result)


@pytest.mark.parametrize("missing", ["to_csv", "to_records", "set_indices", "set_states", "unlearned_sets", "page"])
def test_the_runtime_check_of_a_view_asks_for_each_member(stored, missing):
    names = declared(TableView)
    view = stored.view()
    assert isinstance(_rebuilt(view, names), TableView)
    assert not isinstance(_rebuilt(view, names - {missing}), TableView)


@pytest.mark.parametrize("name", ["policy", "closed", "retained_bytes", "held_bytes"])
def test_the_properties_are_declared_read_only(name):
    prop = inspect.getattr_static(Result, name)
    assert isinstance(prop, property) and prop.fset is None


USE = '''
from typing import Iterator
from cendat.engine import ExportInfo, PlanPolicy, Result, TableView, Tabulation


def use(r: Result) -> None:
    info: ExportInfo = r.to_csv("x.csv", allow_incomplete=True, spreadsheet_safe=True)
    rows: Iterator[dict] = r.to_records(sets=[0], context=False)
    table: Tabulation = r.tabulate("A", strat_by="B")
    policy: PlanPolicy = r.policy
    closed: bool = r.closed
    held: int = r.held_bytes
    retained: int = r.retained_bytes
    view: TableView = r.view([0])
    written: ExportInfo = view.to_csv("v.csv", context=False, allow_incomplete=True)
    view_rows: Iterator[dict] = view.to_records(typed=False)
    states: tuple = view.set_states
    print(info, rows, table, policy, closed, held, retained, written, view_rows, states, view.set_indices, view.unlearned_sets,
          r.to_polars(), r.to_pandas(), r.to_geopandas())
'''

ASSIGN = '''
from cendat.engine import Result


def change(r: Result) -> None:
    r.policy = r.policy
    r.retained_bytes = 0
    r.held_bytes = 0
'''


def mypy(tmp_path, source):
    path = tmp_path / "use.py"
    path.write_text(source, encoding="utf-8")
    src = str(Path(cendat.__file__).resolve().parent.parent)
    env = {**os.environ, "MYPYPATH": src}
    env.pop("CENSUS_API_KEY", None)
    done = subprocess.run(
        [sys.executable, "-m", "mypy", "--no-incremental", "--cache-dir", os.devnull, "--follow-imports=silent",
         "--no-error-summary", "--strict-optional", str(path)],
        capture_output=True, text=True, env=env, cwd=tmp_path, timeout=300,
    )
    return done.returncode, done.stdout + done.stderr


@pytest.mark.skipif(importlib.util.find_spec("mypy") is None, reason="mypy is not installed")
def test_a_type_checker_accepts_the_interfaces_on_values_typed_by_them(tmp_path):
    code, out = mypy(tmp_path, USE)
    assert code == 0, out
    code, out = mypy(tmp_path, ASSIGN)
    assert code == 1 and 'Property "policy" defined in "Result" is read-only' in out, out
    assert 'Property "retained_bytes" defined in "Result" is read-only' in out, out
    assert 'Property "held_bytes" defined in "Result" is read-only' in out, out


#: Each concrete class assigned to the interface it implements. A protocol
#: that declares a plain attribute where the class has a read-only property
#: (or a nested type the class does not give) fails here, where a value
#: already typed by the protocol would not.
CONCRETE = '''
from typing import Iterator, Optional

from cendat.engine import Fragment, GeometrySet, Result, ResultSet, Run, TableView
from cendat.engine.store import StoredFragment, StoredGeometry, StoredResult, StoredSet, StoredView


def run_result(run: Run) -> Result:
    finished: Result = run.result(timeout=1.0)  # typed: no cast
    return finished


def assign(r: StoredResult, s: StoredSet, v: StoredView, g: StoredGeometry, f: StoredFragment) -> None:
    result: Result = r
    rows: ResultSet = s
    view: TableView = v
    geometry: GeometrySet = g
    fragment: Fragment = f
    first: ResultSet = r[0]
    each: Iterator[ResultSet] = iter(r)
    stacked: TableView = r.view()
    checked: Result = r.raise_for_incomplete()
    held: Optional[GeometrySet] = s.geometry
    print(result, rows, view, geometry, fragment, first, each, stacked, checked, held)
'''


@pytest.mark.skipif(importlib.util.find_spec("mypy") is None, reason="mypy is not installed")
def test_a_type_checker_accepts_each_concrete_class_as_its_interface(tmp_path):
    code, out = mypy(tmp_path, CONCRETE)
    assert code == 0, out


@pytest.mark.parametrize("protocol", ["Result", "ResultSet", "TableView", "GeometrySet", "Fragment"])
def test_every_value_an_interface_declares_is_read_only(protocol):
    """A front end reads these; none is declared as a plain attribute it
    could be expected to assign."""
    import cendat.engine as engine

    cls = getattr(engine, protocol)
    for name in sorted(_declared_values(cls)):
        prop = inspect.getattr_static(cls, name)
        assert isinstance(prop, property) and prop.fset is None, f"{protocol}.{name}"


def _every_kind(r):
    """The result, a set, a view, the set's boundaries and a fragment."""
    s = r[0]
    return {"Result": r, "ResultSet": s, "TableView": r.view(),
            "GeometrySet": s.geometry, "Fragment": s.fragments[0] if s.fragments else None}


@pytest.mark.parametrize("state", ["open", "closed_kept_by_a_lease", "released"])
def test_the_runtime_checks_hold_open_and_closed(state):
    import cendat.engine as engine
    from cendat.engine.store import StoredFragment
    from cendat.engine.store import Segment, StoredSet

    from .test_store import COLUMNS, TARGET, feature, make_set, rows

    seg = Segment.from_rows(rows("10", 2), range(7), partition="p000001", work="w000009")
    frag = StoredFragment("w000009", "p000001", COLUMNS, seg)
    s = StoredSet(target=TARGET, columns=COLUMNS, segments=make_set().segments, fragments=(frag,),
                  features={"0500000US10000": feature("0500000US10000", 1)})
    r = result_of([s])
    found = _every_kind(r)  # held by the caller from before the close
    lease = None
    if state == "closed_kept_by_a_lease":
        lease = r.lease()
        r.close()
    elif state == "released":
        r.close()
    for name, value in found.items():
        assert value is not None and isinstance(value, getattr(engine, name)), (state, name)
    if lease is not None:
        lease.release()


NOT_ANY = '''
from cendat.engine import Run


def wrong(run: Run) -> None:
    held: int = run.result()
    print(held)
'''


@pytest.mark.skipif(importlib.util.find_spec("mypy") is None, reason="mypy is not installed")
def test_a_runs_result_is_typed_as_a_result_not_any(tmp_path):
    """Assigning ``Any`` to anything compiles; a typed result does not
    compile where it is not one."""
    code, out = mypy(tmp_path, NOT_ANY)
    assert code == 1 and 'expression has type "Result", variable has type "int"' in out, out
