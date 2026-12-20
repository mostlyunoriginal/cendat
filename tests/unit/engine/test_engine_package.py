"""Rules for the engine and testing packages as a whole."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("path", ENGINE, ids=lambda p: p.name)
def test_the_engine_imports_only_the_standard_library_and_the_contracts(path):
    stdlib = set(sys.stdlib_module_names)
    for module, level in _imports(path):
        if level:
            assert level == 1, f"{path.name} imports from outside its package"
            continue
        top = module.split(".")[0]
        assert top in stdlib or module == "cendat.contracts" or module.startswith("cendat.contracts."), f"{path.name} imports {module}"


@pytest.mark.parametrize("path", TESTING, ids=lambda p: p.name)
def test_the_testing_package_imports_only_the_standard_library_the_contracts_and_the_engine(path):
    stdlib = set(sys.stdlib_module_names)
    allowed = ("cendat.contracts", "cendat.engine")
    for module, level in _imports(path):
        if level:
            assert level == 1, f"{path.name} imports from outside its package"
            continue
        top = module.split(".")[0]
        assert top in stdlib or any(module == a or module.startswith(a + ".") for a in allowed), f"{path.name} imports {module}"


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
#: also what exports and tabulation return and reading a saved query.
EXPORTED = {
    "ArchiveInfo", "Budgets", "CancelToken", "Column", "Credential", "Engine", "EngineSettings", "EventCallback",
    "ExportInfo", "FailureRecord", "Feature", "Fragment", "GeometrySet", "Page", "PartitionRetry", "PlanPolicy", "Result",
    "ResultSet", "RetryEligibility", "RetrySelector", "Run", "RunSettings", "RunState", "TableView", "Tabulation",
    "archive_info", "load_query", "load_result", "retry_eligibility",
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
