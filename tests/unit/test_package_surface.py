"""What ``import cendat`` gives: the names of the package root, where each
is defined, and what importing them loads.

The root's exports are lazy: ``import cendat`` alone loads no other module
of the package, and a name is imported from the module that defines it the
first time it is used. What an import loads is checked in a fresh
interpreter each time, never in this process, where other tests have
already imported most of the package.
"""

import importlib
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

import cendat
from cendat.engine import create_engine
from cendat.engine.clock import VirtualClock
from cendat.testing import TEST_KEY
from cendat.testing.catalog_kit import MetadataService
from cendat.testing.transport import FakeTransport
from cendat.testing.world import ACS5_2023, World
from helper.recorded import Replay

#: The public surface of the package root. Changing it is a deliberate edit
#: of this list.
EXPORTS = [
    "CenDatHelper", "STRICT_MODES",
    "Result", "ResultSet", "CenDatResponse", "Tabulation", "load_result", "archive_info",
    "Query", "Clause", "Options", "Listing", "Plan", "ProductRef", "LevelRef", "load_query",
    "Run", "RunSettings", "RetrySelector", "Credential",
    "Reporter", "ConsoleReporter", "GroupDescription",
    "CendatError", "QueryError", "QueryFileError", "SelectionError", "ScopeError", "MetadataUnavailableError",
    "CredentialError", "PlanLimitError", "IncompleteResultError", "ConversionError", "OperationCancelled",
    "RunStateError",
    "__version__",
]  # fmt: skip

#: Each export, and the module that defines it (with the name it has there,
#: when that differs).
DEFINED_IN = {
    "CenDatHelper": "cendat.helper",
    "STRICT_MODES": "cendat.helper",
    "Result": "cendat.contracts.result",
    "ResultSet": "cendat.contracts.result",
    "CenDatResponse": ("cendat.contracts.result", "Result"),
    "Tabulation": "cendat.contracts.convert",
    "load_result": "cendat.engine.archive",
    "archive_info": "cendat.engine.archive",
    "Query": "cendat.contracts.query",
    "Clause": "cendat.contracts.query",
    "Options": "cendat.contracts.query",
    "Listing": "cendat.contracts.records",
    "Plan": "cendat.contracts.plan",
    "ProductRef": "cendat.contracts.ids",
    "LevelRef": "cendat.contracts.ids",
    "load_query": "cendat.contracts.queryfile",
    "Run": "cendat.engine.run",
    "RunSettings": "cendat.contracts.settings",
    "RetrySelector": "cendat.contracts.settings",
    "Credential": "cendat.engine.credential",
    "Reporter": "cendat.report",
    "ConsoleReporter": "cendat.report",
    "GroupDescription": "cendat.describe",
    **{name: "cendat.contracts.errors" for name in (
        "CendatError", "QueryError", "QueryFileError", "SelectionError", "ScopeError", "MetadataUnavailableError",
        "CredentialError", "PlanLimitError", "IncompleteResultError", "ConversionError", "OperationCancelled",
        "RunStateError")},
}  # fmt: skip

#: The checkout's root, or the unpacked source distribution's: found from
#: this file (tests/unit/...), not from the installed package.
ROOT = Path(__file__).resolve().parents[2]
POP = "B01001_001E"


def _defined(name):
    where = DEFINED_IN[name]
    module, attribute = where if isinstance(where, tuple) else (where, name)
    return getattr(importlib.import_module(module), attribute)


def _fresh(code):
    """What ``code`` prints in a new interpreter (the environment, and so
    ``PYTHONPATH``, inherited)."""
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@pytest.fixture
def result():
    """A small complete result, from a helper on the synthetic world of the
    test kit."""
    clock = VirtualClock()
    transport = FakeTransport(MetadataService(World()), clock=clock)
    engine = create_engine(transport=transport, clock=clock)
    try:
        with cendat.CenDatHelper(years=2023, key=TEST_KEY, engine=engine, reporter=None) as h:
            made = h.set_products(ACS5_2023).set_geos("040").set_variables(POP).get_data()
        yield made
        made.close()
    finally:
        transport.lift_all()
        engine.close(5)


# --------------------------------------------------------------------------
# The names
# --------------------------------------------------------------------------


def test_the_exports_are_exactly_the_listed_names():
    assert sorted(cendat.__all__) == sorted(EXPORTS)
    assert len(cendat.__all__) == len(set(cendat.__all__))
    assert set(DEFINED_IN) == set(EXPORTS) - {"__version__"}


@pytest.mark.parametrize("name", sorted(DEFINED_IN))
def test_each_export_is_the_object_of_its_defining_module(name):
    assert getattr(cendat, name) is _defined(name)


def test_the_response_type_is_the_result_protocol_and_is_never_constructed(result):
    assert cendat.CenDatResponse is cendat.Result
    assert isinstance(result, cendat.CenDatResponse) and result.complete
    with pytest.raises(TypeError):
        cendat.CenDatResponse([])


def test_the_modules_of_0_9_are_gone_and_their_names_are_the_new_ones():
    for module in ("cendat.CenDatHelper", "cendat.CenDatResponse"):
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module(module)
    from cendat import CenDatHelper, CenDatResponse

    import cendat.helper

    assert CenDatHelper is cendat.helper.CenDatHelper is cendat.CenDatHelper
    assert CenDatResponse is cendat.Result


def test_the_version_is_the_one_in_pyproject():
    pyproject = ROOT / "pyproject.toml"
    if not pyproject.is_file():
        pytest.skip(f"no pyproject.toml at {ROOT.as_posix()}")
    with pyproject.open("rb") as f:
        version = tomllib.load(f)["project"]["version"]
    assert isinstance(cendat.__version__, str) and cendat.__version__ == version


def test_dir_lists_every_export_and_an_unknown_name_is_an_ordinary_attribute_error():
    assert set(cendat.__all__) <= set(dir(cendat))
    assert not hasattr(cendat, "no_such_name")
    with pytest.raises(AttributeError) as info:
        cendat.no_such_name  # noqa: B018
    assert str(info.value) == "module 'cendat' has no attribute 'no_such_name'"


def test_no_export_is_or_gives_access_to_the_test_kit():
    """Resolving every export loads nothing of ``cendat.testing``, and no
    export is one of its public objects."""
    code = ("import sys, cendat\n"
            "for n in cendat.__all__: getattr(cendat, n)\n"
            "print(sorted(m for m in sys.modules if m.startswith('cendat.testing')))")
    assert _fresh(code) == "[]"
    testing = importlib.import_module("cendat.testing")
    kit = {id(getattr(testing, n)) for n in testing.__all__}
    assert not [n for n in cendat.__all__ if id(getattr(cendat, n)) in kit]


# --------------------------------------------------------------------------
# What an import loads, each in a fresh interpreter
# --------------------------------------------------------------------------

THIRD_PARTY = ("requests", "urllib3", "polars", "pandas", "geopandas", "sqlite3")


def test_import_cendat_loads_no_other_module_of_the_package_and_no_library():
    code = ("import sys, cendat\n"
            "print(sorted(m for m in sys.modules if m == 'cendat' or m.startswith('cendat.')))\n"
            f"print(sorted(m for m in {THIRD_PARTY!r} if m in sys.modules))")
    assert _fresh(code).splitlines() == ["['cendat']", "[]"]


def test_the_query_names_load_only_the_contracts():
    code = ("import sys\n"
            "from cendat import Query, QueryError, Listing\n"
            "print(sorted(m for m in ('cendat.engine', 'cendat.helper', 'requests') if m in sys.modules))")
    assert _fresh(code) == "[]"


def test_the_helper_loads_no_data_frame_library():
    code = ("import sys\n"
            "from cendat import CenDatHelper\n"
            "print(sorted(m for m in ('polars', 'pandas', 'geopandas') if m in sys.modules))")
    assert _fresh(code) == "[]"


def test_import_star_binds_exactly_the_exports():
    code = ("before = set(globals())\n"
            "from cendat import *\n"
            "import cendat\n"
            "print(sorted(set(globals()) - before - {'before', 'cendat'}) == sorted(cendat.__all__))")
    assert _fresh(code) == "True"


def test_eight_threads_touching_different_exports_at_once_get_the_defining_objects():
    names = ["CenDatHelper", "Query", "Run", "Reporter", "GroupDescription", "load_result", "Tabulation", "QueryError"]
    code = ("import importlib, threading, cendat\n"
            f"names = {names!r}\n"
            f"where = {dict((n, DEFINED_IN[n]) for n in names)!r}\n"
            "barrier = threading.Barrier(len(names))\n"
            "got, errors = {}, []\n"
            "def touch(name):\n"
            "    try:\n"
            "        barrier.wait(10)\n"
            "        got[name] = getattr(cendat, name)\n"
            "    except BaseException as exc:\n"
            "        errors.append(f'{name}: {exc!r}')\n"
            "threads = [threading.Thread(target=touch, args=(n,)) for n in names]\n"
            "for t in threads: t.start()\n"
            "for t in threads: t.join(60)\n"
            "wrong = [n for n in names if got.get(n) is not getattr(importlib.import_module(where[n]), n)]\n"
            "print(errors, wrong)")
    assert _fresh(code) == "[] []"



# --------------------------------------------------------------------------
# The example in the package's docstring
# --------------------------------------------------------------------------


def _docstring_example():
    """The indented block after the first ``::`` of ``cendat.__doc__``."""
    lines = cendat.__doc__.split("::\n", 1)[1].splitlines()
    block = []
    for line in lines:
        if line.strip() and not line.startswith(" "):
            break
        block.append(line)
    return textwrap.dedent("\n".join(block)).strip() + "\n"


def test_the_docstring_example_runs_on_the_recorded_replies(monkeypatch):
    """Run as written, on the recorded real replies: the helper the example
    imports is given an engine over the recordings and no reporter."""
    pl = pytest.importorskip("polars")
    real = cendat.CenDatHelper
    replayed = Replay()
    try:
        def helper(*args, **kwargs):
            return real(*args, engine=replayed.engine(), reporter=None, **kwargs)

        monkeypatch.setattr(cendat, "CenDatHelper", helper)
        names = {"my_key": TEST_KEY}
        exec(compile(_docstring_example(), "<cendat.__doc__>", "exec"), names)  # noqa: S102
        replayed.check()
    finally:
        replayed.close()
    frame = names["frame"]
    assert isinstance(frame, pl.DataFrame), type(frame)
    assert frame.height == 3 and sorted(frame["county"].to_list()) == ["001", "003", "005"]
    assert set(frame["state"].to_list()) == {"10"}
    assert frame.schema[POP].is_integer() and frame[POP].null_count() == 0
