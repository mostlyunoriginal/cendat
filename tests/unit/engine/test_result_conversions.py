"""A result's own conversions call the conversion and tabulation modules:
``to_polars``, ``to_pandas`` and ``tabulate`` pass every argument through,
a ``Tabulation`` makes its frames and its text with the module's functions,
and neither module (nor polars, nor pandas) is loaded until one is called."""

import inspect
import subprocess
import sys

import pytest

import cendat.contracts as contracts
from cendat.contracts import ConversionError, ResultExports, Tabulation
from cendat.contracts import errors as E

from .test_store import make_set, result_of


def _module(name):
    """The module a ``from name import x`` inside a method finds: the one in
    ``sys.modules`` (another test may have imported a second copy and left
    it as the package's attribute)."""
    import importlib

    return importlib.import_module(name)


def _parameters(function, skip):
    """``(name, kind, default)`` of each parameter after the first ``skip``."""
    return [(p.name, p.kind, p.default) for p in list(inspect.signature(function).parameters.values())[skip:]]


# --------------------------------------------------------------------------
# The result's methods call the modules
# --------------------------------------------------------------------------


@pytest.mark.parametrize("method, override", [("to_polars", "schema_overrides"), ("to_pandas", "dtypes")])
def test_the_frames_pass_every_argument_to_the_conversion(monkeypatch, method, override):
    convert = _module("cendat.convert")
    calls = []

    def fake(result, **kwargs):
        calls.append((result, kwargs))
        return "frames"

    monkeypatch.setattr(convert, method, fake)
    r = result_of([make_set()])
    given = dict(concat="union", typed=False, context=False, sentinels="null", sets=[0], allow_incomplete=True)
    given[override] = {"POP": "x"}
    assert getattr(r, method)(**given) == "frames"
    assert calls == [(r, given)]
    calls.clear()
    getattr(r, method)()
    defaults = {name: default for name, _, default in _parameters(getattr(ResultExports, method), 1)}
    assert calls == [(r, defaults)]


def test_tabulate_passes_the_variables_and_every_argument(monkeypatch):
    tabulate = _module("cendat.tabulate")
    calls = []

    def fake(result, *variables, **kwargs):
        calls.append((result, variables, kwargs))
        return "table"

    monkeypatch.setattr(tabulate, "tabulate", fake)
    r = result_of([make_set()])
    token, progress = object(), print
    given = dict(strat_by="state", weight_var="POP", weight_div=2.0, where="POP > 1", logic=any, digits=3, sets=[0],
                 allow_incomplete=True, cancel=token, progress=progress)
    assert r.tabulate("RATE", "county", **given) == "table"
    assert calls == [(r, ("RATE", "county"), given)]


def test_the_real_conversions_give_what_the_functions_give():
    from cendat.tabulate import tabulate

    r = result_of([make_set()])
    t = r.tabulate("POP")
    assert isinstance(t, Tabulation) and t == tabulate(r, "POP")
    assert [row[:2] for row in t.rows] == [(100, 2), (101, 2), (102, 2), (103, 1)]
    pl = pytest.importorskip("polars")
    from cendat.convert import to_polars

    assert r.to_polars(concat=True).equals(to_polars(r, concat=True))
    assert r.to_polars(concat=True)["POP"].dtype == pl.Int64
    pd = pytest.importorskip("pandas")
    from cendat.convert import to_pandas

    assert r.to_pandas(concat=True).equals(to_pandas(r, concat=True))
    assert isinstance(r.to_pandas()[0], pd.DataFrame)


def test_boundaries_on_frames_are_still_not_available():
    r = result_of([make_set()])
    with pytest.raises(ConversionError) as info:
        r.to_geopandas()
    assert info.value.codes == ("convert.not_available",)


@pytest.mark.parametrize("package, method", [("polars", "to_polars"), ("pandas", "to_pandas")])
def test_a_missing_package_is_named_by_the_results_method(monkeypatch, package, method):
    monkeypatch.setitem(sys.modules, package, None)  # ``import`` then raises ImportError
    r = result_of([make_set()])
    with pytest.raises(ConversionError) as info:
        getattr(r, method)()
    assert info.value.codes == ("convert.missing_package",)
    assert f'cendat[{package}]' in info.value.issues[0].message
    t = r.tabulate("POP")
    with pytest.raises(ConversionError) as info:
        getattr(t, method)()
    assert info.value.codes == ("convert.missing_package",) and f"cendat[{package}]" in str(info.value)


# --------------------------------------------------------------------------
# The protocol says exactly what the functions take
# --------------------------------------------------------------------------


@pytest.mark.parametrize("module, name", [("cendat.convert", "to_polars"), ("cendat.convert", "to_pandas"),
                                          ("cendat.tabulate", "tabulate")])
def test_the_protocol_declares_exactly_the_functions_arguments(module, name):
    import importlib

    function = getattr(importlib.import_module(module), name)
    assert _parameters(getattr(ResultExports, name), 1) == _parameters(function, 1)
    from cendat.engine.store import StoredResult

    assert _parameters(getattr(StoredResult, name), 1) == _parameters(function, 1)


def test_the_protocol_tabulate_accepts_the_built_in_logic():
    parameters = inspect.signature(ResultExports.tabulate).parameters
    assert parameters["logic"].annotation == "Any"  # "all", "any", and the built-ins all and any


# --------------------------------------------------------------------------
# Tabulation
# --------------------------------------------------------------------------


def _table():
    return Tabulation(columns=("SEX", "n", "pct", "cumn", "cumpct"), rows=[("1", 3, 60.0, 3, 60.0), ("2", 2, 40.0, 5, 100.0)])


def test_a_tabulation_prints_as_the_module_formats_it():
    from cendat.tabulate import format_tabulation

    t = _table()
    assert str(t) == format_tabulation(t) and str(t).startswith("shape: (2, 5)")


def test_a_tabulations_frames_are_the_modules():
    from cendat.tabulate import tabulation_to_pandas, tabulation_to_polars

    t = _table()
    pytest.importorskip("polars")
    assert t.to_polars().equals(tabulation_to_polars(t))
    assert t.to_polars()["SEX"].to_list() == ["1", "2"]
    pytest.importorskip("pandas")
    assert t.to_pandas().equals(tabulation_to_pandas(t))


@pytest.mark.parametrize("columns", [("A", "A", "n", "pct", "cumn", "cumpct"), ("n", "n", "pct", "cumn", "cumpct")])
def test_a_tabulation_with_two_columns_of_one_name_is_refused(columns):
    with pytest.raises(ValueError):
        Tabulation(columns=columns, rows=())


# --------------------------------------------------------------------------
# Loading the engine or the contracts loads neither module
# --------------------------------------------------------------------------


@pytest.mark.parametrize("package", ["cendat.engine", "cendat.contracts"])
def test_loading_the_engine_or_the_contracts_loads_no_conversion_module(package):
    code = (f"import sys, {package}\n"
            "print(sorted(m for m in sys.modules if m.split('.')[0] in ('polars', 'pandas', 'numpy')\n"
            "             or m in ('cendat.convert', 'cendat.tabulate') or m.startswith('cendat.convert.')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


# --------------------------------------------------------------------------
# The notice code and the exports
# --------------------------------------------------------------------------


def test_a_set_left_out_of_a_tabulation_has_its_own_notice_code():
    from cendat.tabulate import LEFT_OUT_CODE

    assert LEFT_OUT_CODE == E.CONVERT_SET_LEFT_OUT == "convert.set_left_out"
    assert LEFT_OUT_CODE in E.NOTICE_CODES and LEFT_OUT_CODE in E.ISSUE_CODES
    assert E.Issue(code=LEFT_OUT_CODE, message="Set 1 is left out.").code == "convert.set_left_out"


def test_the_contracts_export_the_sentinel_table():
    sentinels = _module("cendat.contracts.sentinels")

    for name in ("Sentinel", "SENTINELS", "sentinels_for", "is_sentinel"):
        assert name in contracts.__all__ and getattr(contracts, name) is getattr(sentinels, name)
    assert contracts.is_sentinel(-666666666, "acs/acs5") and not contracts.sentinels_for("dec/pl")


@pytest.mark.parametrize("package", ["polars", "pandas"])
def test_a_missing_package_reads_the_same_from_both_modules(monkeypatch, package):
    tabulate, common = _module("cendat.tabulate"), _module("cendat.convert._common")
    monkeypatch.setitem(sys.modules, package, None)
    with pytest.raises(ConversionError) as info:
        getattr(tabulate, f"tabulation_to_{package}")(_table())
    assert info.value.issues == common.missing_package(package).issues
    assert f'pip install "cendat[{package}]"' in info.value.issues[0].message


def test_the_sentinel_option_values_have_a_name_of_their_own():
    convert, sentinels = _module("cendat.contracts.convert"), _module("cendat.contracts.sentinels")
    assert convert.SENTINEL_MODES == ("keep", "null") and not hasattr(convert, "SENTINELS")
    assert contracts.SENTINELS is sentinels.SENTINELS
