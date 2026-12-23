"""Rules for the engine and testing packages as a whole."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import cendat
import cendat.engine as engine
import cendat.testing as testing

# The checkout's root, found from this file (tests/unit/engine/...), not from
# the installed package. Files outside src/ and tests/ (the benchmark) are
# in the repository but not in the source distribution: they are checked
# when present and left out when absent.
ROOT = Path(__file__).resolve().parents[3]
BENCHMARK = ROOT / "benchmarks" / "storage_layouts.py"
ENGINE = sorted(Path(engine.__file__).parent.glob("*.py"))
TESTING = sorted(Path(testing.__file__).parent.glob("*.py"))
NEW_MODULES = ENGINE + TESTING + sorted(Path(__file__).parent.glob("*.py")) + ([BENCHMARK] if BENCHMARK.is_file() else [])


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, 0
        elif isinstance(node, ast.ImportFrom):
            yield node.module or "", node.level


# --------------------------------------------------------------------------
# The direction of imports, every import resolved (relative ones included)
# --------------------------------------------------------------------------

SRC = Path(cendat.__file__).resolve().parent
EVERY_MODULE = sorted(SRC.rglob("*.py"))


def _package_of(path, root):
    """The dotted package a file under ``root`` (the ``cendat`` folder)
    belongs to: its folder's, also for an ``__init__.py``."""
    return ".".join(("cendat",) + path.relative_to(root).parent.parts)


def _in_functions(tree):
    """The ids of the nodes inside a function's body: imports made only
    when it is called."""
    return {id(n) for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in ast.walk(f)}


def _cendat_imports(path, root=None):
    """Every name of ``cendat`` that ``path`` imports, absolute, with
    whether the import is inside a function: ``import a.b`` gives ``a.b``;
    ``from m import n`` gives ``m.n`` (``m`` when ``n`` is ``*``), with a
    relative ``m`` resolved against the file's package."""
    root = SRC if root is None else root
    package = _package_of(path, root).split(".")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    inside = _in_functions(tree)
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [(alias.name, id(node) in inside) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = ".".join(package[: len(package) - (node.level - 1)] + ([node.module] if node.module else []))
            else:
                base = node.module or ""
            names += [(base if alias.name == "*" else f"{base}.{alias.name}", id(node) in inside) for alias in node.names]
    return [(n, late) for n, late in names if n == "cendat" or n.startswith("cendat.")]


def _cendat_names(path, root=None):
    return [n for n, _ in _cendat_imports(path, root)]


def _within(name, *packages):
    return any(name == p or name.startswith(p + ".") for p in packages)


#: The modules that make data frames and frequency tables of a result:
#: the contracts and the engine import them inside a function only, so
#: loading either loads neither of them (nor polars, nor pandas).
CALLED_LATE = ("cendat.convert", "cendat.tabulate")


#: The modules of the 1.0 helper: the helper itself imports the engine, the
#: contracts and its two companions; the reporter and the group description
#: import only the contracts.
HELPER = "helper.py"
HELPER_COMPANIONS = ("report.py", "describe.py")


def _boundary_problems(root):
    """Every import across a boundary in the package at ``root``: the
    contracts import only the contracts; the engine only the contracts and
    itself; either may import the conversion and tabulation modules, inside
    a function only; those modules import only the contracts (and their
    own package); the helper imports the engine, the contracts, the
    reporter and the group description, which import only the contracts;
    nothing imports the helper but the package's ``__init__``; nothing
    outside the test kit imports the test kit."""
    problems = []
    for path in sorted(root.rglob("*.py")):
        where = path.relative_to(root).as_posix()
        for name, late in _cendat_imports(path, root):
            called_late = late and _within(name, *CALLED_LATE)
            if _within(name, "cendat.helper") and where not in (HELPER, "__init__.py"):
                problems.append(f"{where} imports {name}")
            elif where.startswith("contracts/") and not (_within(name, "cendat.contracts") or called_late):
                problems.append(f"{where} imports {name}")
            elif where.startswith("engine/") and not (_within(name, "cendat.contracts", "cendat.engine") or called_late):
                problems.append(f"{where} imports {name}")
            elif where.startswith("convert/") and not _within(name, "cendat.contracts", "cendat.convert"):
                problems.append(f"{where} imports {name}")
            elif where == "tabulate.py" and not _within(name, "cendat.contracts"):
                problems.append(f"{where} imports {name}")
            elif where == HELPER and not _within(name, "cendat.contracts", "cendat.engine", "cendat.report", "cendat.describe"):
                problems.append(f"{where} imports {name}")
            elif where in HELPER_COMPANIONS and not _within(name, "cendat.contracts"):
                problems.append(f"{where} imports {name}")
            elif not where.startswith("testing/") and _within(name, "cendat.testing"):
                problems.append(f"{where} imports {name}")
    return problems


def test_imports_point_one_way_contracts_then_engine_then_the_test_kit():
    assert {p.relative_to(SRC).parts[0] for p in EVERY_MODULE} >= {"contracts", "engine", "testing", "convert", "tabulate.py",
                                                                    HELPER, *HELPER_COMPANIONS}
    assert _boundary_problems(SRC) == []


@pytest.mark.parametrize(
    "where, line, wrong",
    [
        ("engine/x.py", "from cendat.convert import to_polars", False),
        ("engine/x.py", "from cendat.tabulate import tabulate", False),
        ("engine/x.py", "import cendat.convert", False),
        ("engine/x.py", "from cendat import testing", True),
        ("engine/x.py", "from cendat import CenDatHelper", True),
        ("contracts/x.py", "from cendat.tabulate import format_tabulation", False),
        ("contracts/x.py", "from cendat.engine import store", True),
        ("convert/x.py", "from cendat.engine.store import StoredView", True),
        ("convert/x.py", "from cendat.tabulate import tabulate", True),
        ("convert/x.py", "from cendat.contracts import Column", False),
        ("convert/x.py", "from . import _common", False),
        ("tabulate.py", "from cendat.engine import store", True),
        ("tabulate.py", "import cendat.testing", True),
        ("tabulate.py", "from cendat.convert import to_polars", True),
        ("tabulate.py", "from cendat.contracts.filters import parse_where", False),
    ],
)
def test_the_conversion_modules_are_imported_late_and_import_only_the_contracts(tmp_path, where, line, wrong):
    """Inside a function, where the engine and the contracts may import the
    conversion and tabulation modules; at module level they may not."""
    root = tmp_path / "cendat"
    path = root / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("from __future__ import annotations\n\n\ndef f():\n    " + line + "\n", encoding="utf-8")
    assert bool(_boundary_problems(root)) is wrong, _cendat_imports(path, root)
    if where.startswith(("engine/", "contracts/")) and not wrong:
        path.write_text("from __future__ import annotations\n\nif True:\n    " + line + "\n", encoding="utf-8")
        assert _boundary_problems(root), "a module-level import of a conversion module is refused"


@pytest.mark.parametrize(
    "where, line, wrong",
    [
        ("contracts/x.py", "from cendat.engine import ledger", True),
        ("contracts/x.py", "from .. import engine", True),
        ("contracts/x.py", "from .records import LevelRecord", False),
        ("engine/x.py", "from .. import testing", True),
        ("engine/x.py", "from cendat import testing", True),
        ("engine/x.py", "import cendat.testing.scenario", True),
        ("engine/x.py", "from cendat.testing.scenario import Case", True),
        ("engine/x.py", "from cendat import CenDatHelper", True),
        ("engine/x.py", "from . import ledger", False),
        ("engine/x.py", "from ..contracts import Query", False),
        ("engine/x.py", "from cendat.engine.store import Segment", False),
        ("CenDatHelper.py", "from .testing import ReferenceEngine", True),
        ("CenDatHelper.py", "from .engine import Credential", False),
        ("testing/x.py", "from .scenario import Case", False),
        ("testing/x.py", "from cendat.engine.core import CoreEngine", False),
        ("helper.py", "from cendat.engine import create_engine", False),
        ("helper.py", "from .report import ConsoleReporter", False),
        ("helper.py", "from .describe import GroupDescription", False),
        ("helper.py", "from cendat.contracts import Selection", False),
        ("helper.py", "from cendat.testing import TEST_KEY", True),
        ("helper.py", "from .CenDatHelper import CenDatHelper", True),
        ("helper.py", "from cendat.convert import to_polars", True),
        ("report.py", "from cendat.contracts import RunFinished", False),
        ("report.py", "from cendat.engine import Run", True),
        ("report.py", "from .helper import CenDatHelper", True),
        ("describe.py", "from cendat.engine.store import StoredView", True),
        ("engine/x.py", "from cendat.helper import CenDatHelper", True),
        ("engine/x.py", "from cendat.report import ConsoleReporter", True),
        ("engine/x.py", "from .. import report", True),
        ("contracts/x.py", "from ..helper import CenDatHelper", True),
        ("convert/x.py", "import cendat.helper", True),
        ("CenDatHelper.py", "from .helper import CenDatHelper", True),
        ("__init__.py", "from .helper import CenDatHelper", False),
    ],
)
def test_the_boundary_check_finds_a_wrong_import_in_any_form(tmp_path, where, line, wrong):
    root = tmp_path / "cendat"
    path = root / where
    path.parent.mkdir(parents=True)
    path.write_text("from __future__ import annotations\n\nif True:\n    " + line + "\n", encoding="utf-8")
    assert bool(_boundary_problems(root)) is wrong, _cendat_names(path, root)


# --------------------------------------------------------------------------
# The conversion package is imported late as the package, never a module of it
# --------------------------------------------------------------------------

CONVERT = "cendat.convert"


def _late_convert_children(root):
    """Every import inside a function, in the package at ``root``, that
    names a module of ``cendat.convert`` rather than the package (``import
    cendat.convert._polars``, ``from cendat.convert._common import values``,
    ``from cendat.convert import _pandas``), as ``file:line imports name``.
    Two threads converting for the first time then take the import locks
    of the same modules in the same order, which keeps them from
    deadlocking in the import system."""
    folder = root / "convert"
    children = {p.stem for p in folder.glob("*.py") if p.stem != "__init__"}
    children |= {p.parent.name for p in folder.glob("*/__init__.py")}
    problems = []
    for path in sorted(root.rglob("*.py")):
        where = path.relative_to(root).as_posix()
        package = _package_of(path, root).split(".")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        inside = _in_functions(tree)
        for node in ast.walk(tree):
            if id(node) not in inside:
                continue
            named = []
            if isinstance(node, ast.Import):
                named = [alias.name for alias in node.names if alias.name.startswith(CONVERT + ".")]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = ".".join(package[: len(package) - (node.level - 1)] + ([node.module] if node.module else []))
                else:
                    base = node.module or ""
                if base.startswith(CONVERT + "."):
                    named = [base]
                elif base == CONVERT:
                    named = [f"{base}.{alias.name}" for alias in node.names if alias.name in children]
            problems += [f"{where}:{node.lineno} imports {name}" for name in named]
    return problems


def test_the_conversion_package_is_imported_inside_a_function_only_as_the_package():
    assert (SRC / "convert" / "_polars.py").is_file()
    assert _late_convert_children(SRC) == []


@pytest.mark.parametrize(
    "where, line, wrong",
    [
        ("engine/x.py", "from cendat.convert import to_polars", False),
        ("engine/x.py", "import cendat.convert", False),
        ("engine/x.py", "from cendat import convert", False),
        ("engine/x.py", "from .. import convert", False),
        ("engine/x.py", "from cendat.contracts.convert import not_available", False),
        ("engine/x.py", "import cendat.convert._polars", True),
        ("engine/x.py", "import cendat.convert._pandas as P", True),
        ("engine/x.py", "from cendat.convert._common import values", True),
        ("engine/x.py", "from cendat.convert import _pandas", True),
        ("engine/x.py", "from cendat.convert import to_pandas, _common", True),
        ("engine/x.py", "from ..convert import _polars", True),
        ("engine/x.py", "from ..convert._polars import to_polars", True),
        ("contracts/x.py", "from cendat.convert._polars import to_polars", True),
        ("convert/x.py", "from . import _common", True),
        ("convert/x.py", "from ._common import values", True),
        ("x.py", "from .convert import _polars", True),
        ("x.py", "from .convert import to_polars", False),
    ],
)
def test_the_late_import_check_finds_a_module_of_the_conversion_package(tmp_path, where, line, wrong):
    """Inside a function a module of the conversion package is refused, with
    the file and line; at module level the check says nothing (the import
    direction is checked above)."""
    root = tmp_path / "cendat"
    for name in ("__init__", "_common", "_polars", "_pandas"):
        (root / "convert").mkdir(parents=True, exist_ok=True)
        (root / "convert" / f"{name}.py").write_text("", encoding="utf-8")
    path = root / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("from __future__ import annotations\n\n\ndef f():\n    " + line + "\n", encoding="utf-8")
    problems = _late_convert_children(root)
    assert bool(problems) is wrong, problems
    if wrong:
        assert all(p.startswith(f"{where}:5 imports cendat.convert") for p in problems), problems
    path.write_text("from __future__ import annotations\n\nif True:\n    " + line + "\n", encoding="utf-8")
    assert _late_convert_children(root) == []


def test_the_engine_runs_without_the_test_kit_in_a_fresh_interpreter():
    modules = sorted(p.stem for p in ENGINE if p.stem != "__init__")
    code = ("import importlib, sys\n"
            f"for m in {modules!r}: importlib.import_module('cendat.engine.' + m)\n"
            "print(sorted(m for m in sys.modules if m.startswith('cendat.testing')))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert "core" in modules and out.stdout.strip() == "[]"


#: The one module of the engine that imports the HTTP library: the transport.
HTTP_MODULES = {"http.py"}


@pytest.mark.parametrize("path", ENGINE, ids=lambda p: p.name)
def test_the_engine_imports_only_the_standard_library_and_the_contracts(path):
    """And ``requests``, in the transport alone; and, inside a function
    only, the conversion and tabulation modules."""
    stdlib = set(sys.stdlib_module_names)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    inside = _in_functions(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [(alias.name, 0) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [(node.module or "", node.level)]
        else:
            continue
        for module, level in modules:
            if level:
                assert level == 1, f"{path.name} imports from outside its package"
                continue
            top = module.split(".")[0]
            if path.name in HTTP_MODULES and top == "requests":
                continue
            if id(node) in inside and _within(module, *CALLED_LATE):
                continue
            assert top in stdlib or module == "cendat.contracts" or module.startswith("cendat.contracts."), f"{path.name} imports {module}"


@pytest.mark.parametrize("path", TESTING, ids=lambda p: p.name)
def test_the_testing_package_imports_only_the_standard_library_the_contracts_and_the_engine(path):
    """And, in its adapter of the fake services, ``requests`` and the
    ``urllib3`` it carries (to build a real response)."""
    stdlib = set(sys.stdlib_module_names)
    allowed = ("cendat.contracts", "cendat.engine")
    for module, level in _imports(path):
        if level:
            assert level == 1, f"{path.name} imports from outside its package"
            continue
        top = module.split(".")[0]
        if path.name in HTTP_MODULES and top in ("requests", "urllib3"):
            continue
        assert top in stdlib or any(module == a or module.startswith(a + ".") for a in allowed), f"{path.name} imports {module}"


def test_only_the_transport_and_its_test_adapter_import_the_http_library():
    for path in ENGINE + TESTING:
        tops = {module.split(".")[0] for module, level in _imports(path) if not level}
        assert not (tops & {"requests", "urllib3"}) or path.name in HTTP_MODULES, path
    engine_http = {module.split(".")[0] for module, level in _imports(Path(engine.__file__).parent / "http.py") if not level}
    assert "requests" in engine_http and "urllib3" not in engine_http


@pytest.mark.parametrize("path", ENGINE + TESTING, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_nothing_imports_the_old_helper(path):
    for module, _ in _imports(path):
        assert "CenDatHelper" not in module and "CenDatResponse" not in module


@pytest.mark.parametrize("path", [p for p in NEW_MODULES if p.name != "test_engine_package.py"], ids=lambda p: f"{p.parent.name}/{p.name}")
def test_text_stands_on_its_own(path):
    text = path.read_text(encoding="utf-8")
    for word in ("DECISIONS", "PLAN.md", "WP3", "WP5", "Codex", "decision 1", "(E1", "F02", "HANDOFF"):
        assert word not in text, f"{path.name} mentions {word!r}"


@pytest.mark.parametrize("path", ENGINE + TESTING, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_nothing_is_evaluated_as_code(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
            name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
            assert name not in {"eval", "exec", "literal_eval", "__import__"}, f"{path.name} calls {name}"


def test_importing_cendat_loads_neither_new_package():
    code = "import sys, cendat; print(any(m.startswith(('cendat.engine', 'cendat.testing')) for m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def test_importing_the_engine_does_not_load_the_testing_package():
    code = "import sys, cendat.engine; print(sorted(m for m in sys.modules if m.startswith('cendat.testing')))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


def test_public_names_exist():
    for name in engine.__all__:
        assert hasattr(engine, name)
    for name in testing.__all__:
        assert hasattr(testing, name)


@pytest.mark.parametrize("path", ENGINE + TESTING, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_only_the_public_surface_of_the_contracts_is_imported(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("cendat.contracts"):
            assert not any(part.startswith("_") for part in node.module.split(".")), f"{path.name} imports {node.module}"
            for alias in node.names:
                assert not alias.name.startswith("_"), f"{path.name} imports {alias.name} from {node.module}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("cendat.contracts"):
                    assert not any(part.startswith("_") for part in alias.name.split(".")), f"{path.name} imports {alias.name}"


#: What a front end needs, and nothing else: since the interface package,
#: also what exports and tabulation return and reading a saved query; the
#: reader of its own files in a saved result, with their name rule; the
#: transport over HTTP; the catalog that reads the Census metadata; and the
#: values a read by position and an ordering of a view take and return.
EXPORTED = {
    "ArchiveInfo", "Budgets", "CancelToken", "CatalogMetadata", "CatalogScan", "Column", "Credential", "Engine", "EngineSettings",
    "EventCallback", "ExportInfo", "FailureRecord", "Feature", "Fragment", "GeometrySet", "HttpTransport", "KeyCheck",
    "MetadataCatalog", "OrderKey",
    "Page", "PartitionRetry", "PlanPolicy", "PositionPage", "ProductBatch", "Result",
    "ResultSet", "RetryEligibility", "RetrySelector", "Run", "RunSettings", "RunState", "TableView", "Tabulation",
    "app_name_problem", "archive_info", "create_engine", "load_query", "load_result", "read_app_files",
    "retry_eligibility",
}  # fmt: skip


def test_the_engine_exports_exactly_what_a_front_end_needs():
    assert set(engine.__all__) == EXPORTED and len(engine.__all__) == len(EXPORTED)


@pytest.mark.parametrize(
    "module, names",
    [
        ("cendat.engine.store", ("Segment", "StoredFragment", "StoredGeometry", "StoredResult", "StoredSet", "StoredView",
                                 "effective_columns", "encode_column", "ResultLease", "lease_result")),
        ("cendat.engine.run", ("RunControl", "legal_transition")),
        ("cendat.engine.dispatch", ("EventDispatcher",)),
        ("cendat.engine.clock", ("Clock", "VirtualClock")),
        ("cendat.engine.archive", ("save_result", "estimate_archive_bytes")),
        ("cendat.engine.checks", ("check_table", "check_lookup", "check_features")),
        ("cendat.engine.ledger", ("split_explicit", "retry_needs", "rows_problems")),
        ("cendat.engine.core", ("CoreEngine", "PLANS_KEPT")),
        ("cendat.engine.metadata", ("MetadataSource", "QueryFacts", "TargetFacts", "unknown_query")),
        ("cendat.engine.resolve", ("_Context", "_evidence")),
        ("cendat.engine.attempts", ("attempt", "send", "Outcome")),
        ("cendat.engine.budget", ("Account", "Reservation", "Refused", "admit_plan")),
        ("cendat.engine.execute", ("_Execution", "_join_rows")),
        ("cendat.engine.driver", ("_Driver",)),
        ("cendat.engine.work", ("SendDefect", "SentRequest", "_WorkState")),
        ("cendat.engine.planner", ("make_plan", "default_capability")),
        ("cendat.engine.inflight", ("Wire", "hold")),
    ],
)
def test_internals_stay_in_their_modules_and_say_so(module, names):
    import importlib

    mod = importlib.import_module(module)
    for name in names:
        assert hasattr(mod, name), f"{module}.{name}"
        assert not (hasattr(engine, name) and getattr(engine, name) is getattr(mod, name)), f"cendat.engine re-exports {name}"
    assert "nternal to engines" in " ".join(mod.__doc__.split())


def test_nothing_of_the_testing_package_is_reachable_from_the_engine_or_the_package():
    import cendat

    for owner in (engine, cendat):
        for name in testing.__all__:
            value = getattr(testing, name)
            assert not any(getattr(owner, n, None) is value for n in dir(owner) if not n.startswith("__")), (owner.__name__, name)
    assert "Not a stable API" in testing.__doc__


def test_the_synthetic_key_is_a_constant_of_the_testing_package_only():
    from cendat.testing import harness

    assert testing.TEST_KEY is harness.TEST_KEY
    src = Path(engine.__file__).resolve().parents[1]
    holders = [p for p in src.rglob("*.py") if testing.TEST_KEY in p.read_text(encoding="utf-8")]
    assert [p.relative_to(src).as_posix() for p in holders] == ["testing/harness.py"]
