"""Rules for the package as a whole: imports, immutability, text."""

import ast
import dataclasses
import subprocess
import sys
from pathlib import Path

import pytest

import cendat.contracts as contracts

PACKAGE_DIR = Path(contracts.__file__).parent
MODULES = sorted(PACKAGE_DIR.glob("*.py"))


def test_the_package_has_the_expected_modules():
    names = {p.stem for p in MODULES}
    assert {
        "__init__",
        "ids",
        "records",
        "selection",
        "query",
        "errors",
        "events",
        "plan",
        "coverage",
        "settings",
        "filters",
        "result",
    } <= names


#: What a contract may import inside a function only, when it is called: the
#: conversion and tabulation modules (which import the contracts alone).
CALLED_LATE = ("cendat.convert", "cendat.tabulate")


def _late(name):
    return any(name == m or name.startswith(m + ".") for m in CALLED_LATE)


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_imports_only_the_standard_library_and_itself(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    inside = {id(n) for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) for n in ast.walk(f)}
    stdlib = set(sys.stdlib_module_names)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib or (_late(alias.name) and id(node) in inside), f"{path.name} imports {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                assert node.level == 1, f"{path.name} imports from outside the package"
                continue
            top = (node.module or "").split(".")[0]
            assert (top in stdlib or node.module.startswith("cendat.contracts")
                    or (_late(node.module) and id(node) in inside)), f"{path.name} imports {node.module}"


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_imports_neither_the_engine_nor_the_testing_package(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
        for name in names:
            assert not name.startswith(("cendat.engine", "cendat.testing", "cendat.CenDat")), f"{path.name} imports {name}"


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_nothing_is_evaluated_as_code(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            assert name not in {"eval", "exec", "literal_eval", "__import__"}, f"{path.name} calls {name}"
            if isinstance(func, ast.Name):
                assert name != "compile", f"{path.name} calls compile"


@pytest.mark.parametrize("path", MODULES, ids=lambda p: p.name)
def test_text_stands_on_its_own(path):
    text = path.read_text(encoding="utf-8")
    for word in ("DECISIONS", "PLAN.md", "WP3", "WP5", "Codex", "decision 1", "(E1", "F02"):
        assert word not in text, f"{path.name} mentions {word!r}"


def test_importing_cendat_does_not_import_the_contracts():
    code = "import sys, cendat; print('cendat.contracts' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


def _contract_classes():
    seen = []
    for name in contracts.__all__:
        value = getattr(contracts, name)
        if isinstance(value, type) and dataclasses.is_dataclass(value):
            seen.append(value)
    return seen


@pytest.mark.parametrize("cls", _contract_classes(), ids=lambda c: c.__name__)
def test_contract_types_are_frozen_slotted_keyword_only(cls):
    params = cls.__dataclass_params__
    assert params.frozen, cls
    assert "__slots__" in cls.__dict__, cls
    assert all(f.kw_only for f in dataclasses.fields(cls)), cls


def _walk(value, path="value", depth=0):
    assert depth < 50
    assert not isinstance(value, (list, dict, set, bytearray)), f"{path} is a {type(value).__name__}"
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            _walk(getattr(value, field.name), f"{path}.{field.name}", depth + 1)
    elif isinstance(value, tuple):
        for i, item in enumerate(value):
            _walk(item, f"{path}[{i}]", depth + 1)
    elif isinstance(value, contracts.FrozenMap):
        for key, item in value.items():
            _walk(item, f"{path}[{key!r}]", depth + 1)


def test_values_built_from_lists_and_dicts_hold_none(tmp_path):
    from .contracts_helpers import ACS5, COUNTY, simple_plan

    q = contracts.Query(
        targets=[contracts.Target(product=ACS5, level=COUNTY, measures=contracts.Variables(names=["A", "B"]))],
        scope=contracts.scope_from_within([{"state": ["10", "44"], "county": "*"}, {"state": {"06"}}]),
    )
    s = contracts.selection_from_query(q)
    plan_doc = simple_plan(q).to_json()
    plan = contracts.Plan.from_json(plan_doc)
    reply = contracts.Reply(outcome="document", document={"a": [1, {"b": [2]}]})
    record = contracts.VariableRecord(product=ACS5, name="X", label="x", groups=["G"], value_labels={"1": "a"})
    failure = contracts.FailureRecord(stage="data", kind="redirect", reason="r", params={"get": "NAME"})
    for value in (q, s, plan, reply, record, failure, contracts.Query.from_json(q.to_json())):
        _walk(value)
