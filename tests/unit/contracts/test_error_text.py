"""An error never repeats a rejected text in full: not in its message, its
issues or its ``repr``. The rule is generic (it knows nothing of keys): a
rejected text shows at most its first characters, an ellipsis and its
length."""

import ast
import inspect
import json

import pytest

from cendat.contracts import CendatError, Issue, LevelRef, ProductRef, QueryError, VariableRecord
from cendat.contracts import catalog as C
from cendat.contracts.errors import TEXT_SHOWN, VALUE_LIMIT, describe_value, shown_text
from cendat.testing import TEST_KEY, ReferenceHarness
from cendat.testing import catalog as T

ARG = "ArgumentTextArgumentTextArgumentTextArgu"  # 40 characters
ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))


def test_the_argument_is_forty_characters():
    assert len(ARG) == 40 and len(ARG.lower()) == 40


def test_a_long_text_shows_its_start_an_ellipsis_and_its_length():
    assert shown_text("B01001_001E") == "B01001_001E"
    assert shown_text("x" * TEXT_SHOWN) == "x" * TEXT_SHOWN
    assert shown_text(ARG) == f"'{ARG[:24]}\u2026' (40 characters)"
    assert describe_value(ARG) == shown_text(ARG)
    assert describe_value("y" * 12_345).endswith("(12,345 characters)")


def test_values_that_are_not_text_are_described_as_before():
    assert describe_value(5) == "5" and describe_value(None) == "None" and describe_value(2023.0) == "2023.0"
    assert describe_value([1, 2]) == "[1, 2]" and describe_value((1,)) == "(1,)"
    assert len(repr(ACS5)) <= VALUE_LIMIT and describe_value(ACS5) == repr(ACS5)


def test_text_inside_a_list_a_mapping_or_bytes_is_shortened_too():
    for value in ([ARG], (ARG, 1), {ARG: 1}, {"k": ARG}, {ARG}, ARG.encode(), [ARG.encode()], [[ARG]]):
        assert ARG not in describe_value(value) and ARG.encode().decode() not in describe_value(value)
    assert describe_value(["a", "b"]) == "['a', 'b']"
    assert describe_value(list(range(20))).endswith("\u2026]")


def test_an_issue_built_from_a_long_text_does_not_hold_it():
    issue = Issue(code="query.bad_value", message="m", value=describe_value(TEST_KEY))
    assert TEST_KEY not in json.dumps(issue.to_json())


# --------------------------------------------------------------------------
# Every raise site of the catalog code, with a 40-character argument
# --------------------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 10.0
        return self.now


class Cancelled:
    cancelled = True


def contract_cases():
    return {
        "check_kind": [lambda: C.check_kind(ARG)],
        "check_logic": [lambda: C.check_logic(ARG)],
        "check_match_in": [lambda: C.check_match_in("variables", ARG)],
        "compile_patterns": [
            lambda: C.compile_patterns("(" + ARG),
            lambda: C.compile_patterns(["ok", "(" + ARG]),
            lambda: C.compile_patterns("(ab)+" + ARG),
            lambda: C.compile_patterns(ARG.encode()),
            lambda: C.compile_patterns([ARG.encode()]),
            lambda: C.compile_patterns(ARG * 26),
            lambda: C.compile_patterns([ARG] * (C.MAX_PATTERNS + 1)),
            lambda: C.compile_patterns(type("Odd", (), {"__iter__": lambda self: ARG})()),
        ],
        "SearchDeadline.check": [lambda: C.search_records("variables", [VariableRecord(product=ACS5, name="V1", label="x")], patterns=ARG, clock=Clock())],
        "check_cancel": [lambda: C.check_cancel(Cancelled())],
        "bounded_items": [lambda: C.bounded_items([ARG] * 3, 2), lambda: C.bounded_items(5, 2)],
        "normalize_years": [lambda: C.normalize_years(ARG), lambda: C.normalize_years([2023, ARG])],
        "normalize_groups": [lambda: C.normalize_groups(ARG.encode()), lambda: C.normalize_groups([ARG.encode()])],
        "check_search_filters": [
            lambda: C.check_search_filters(ARG, products=None, years=None, groups=None),
            lambda: C.check_search_filters("variables", products=[ARG], years=None, groups=None),
            lambda: C.check_search_filters("variables", products=[[ARG]], years=None, groups=None),
            lambda: C.check_search_filters("variables", products=ARG.encode(), years=None, groups=None),
            lambda: C.check_search_filters("levels", products=[ACS5], years=[ARG], groups=None),
            lambda: C.check_search_filters("products", products=None, years=[ARG], groups=None),
            lambda: C.check_search_filters("variables", products=[ACS5], years=None, groups=[ARG.encode()]),
        ],
        "normalize_within": [
            lambda: C.normalize_within(COUNTY, {ARG: "001"}),
            lambda: C.normalize_within(COUNTY, {"state": [ARG.encode()]}),
        ],
    }


def reference_cases(cat):
    unknown = ProductRef(dataset=ARG.lower(), vintage=2023)
    return {
        "ScenarioCatalog._wait": [lambda: cat.products(cancel=Cancelled())],
        "ScenarioCatalog._read": [lambda: cat.levels(unknown), lambda: cat.variables(ARG), lambda: cat.groups([ARG])],
        "ScenarioCatalog.group_schema": [
            lambda: cat.group_schema(ACS5, ARG),
            lambda: cat.group_schema(ACS5, TEST_KEY),
            lambda: cat.group_schema(ACS5, [ARG]),
            lambda: cat.group_schema(unknown, "B01001"),
        ],
        "ScenarioCatalog.codes": [
            lambda: cat.codes(ACS5, LevelRef(name=ARG)),
            lambda: cat.codes(ACS5, COUNTY, within={ARG: "10"}),
            lambda: cat.codes(ACS5, COUNTY, pattern="(" + ARG),
            lambda: cat.codes(unknown, COUNTY),
        ],
        "ScenarioCatalog.level_record": [
            lambda: cat.level_record(ACS5, LevelRef(name=ARG)),
            lambda: cat.level_record(ACS5, ARG),
            lambda: cat.level_record(unknown, COUNTY),
        ],
        "ScenarioCatalog.parent_level": [
            lambda: cat.parent_level(ACS5, COUNTY, ARG),
            lambda: cat.parent_level(ACS5, LevelRef(name=ARG, requires=("state",)), "state"),
        ],
        "ScenarioCatalog.listing_column": [
            lambda: cat.listing_column(ACS5, LevelRef(name=ARG)),
            lambda: cat.listing_column(unknown, COUNTY),
        ],
        "ScenarioCatalog.search": [
            lambda: cat.search(ARG),
            lambda: cat.search("variables", products=[ACS5], patterns=["(" + ARG]),
            lambda: cat.search("variables", products=[ACS5], patterns=["(" + TEST_KEY]),
            lambda: cat.search("products", years=[ARG]),
            lambda: cat.search("products", years=2023.0),
            lambda: cat.search("variables", products=[[ARG]]),
            lambda: cat.search("variables", products=[ACS5], groups=[ARG.encode()]),
            lambda: cat.search("products", match_in=ARG),
            lambda: cat.search("products", logic=ARG),
        ],
    }


def functions_that_raise(module):
    """The functions and methods of ``module`` with a ``raise`` statement,
    by qualified name."""
    tree = ast.parse(inspect.getsource(module))
    found = set()

    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                visit(child, prefix + child.name + ".")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(isinstance(n, ast.Raise) for n in ast.walk(child)):
                    found.add(prefix + child.name)
            else:
                visit(child, prefix)

    visit(tree, "")
    return found


def assert_not_repeated(fn, *texts):
    with pytest.raises(CendatError) as info:
        fn()
    error = info.value
    shown = (str(error), repr(error), json.dumps([i.to_json() for i in error.issues], ensure_ascii=False))
    for text in texts:
        for out in shown:
            assert text not in out, out
    return error


def test_every_raise_site_of_the_contract_catalog_keeps_the_argument_out():
    cases = contract_cases()
    # _regex_nodes raises nothing of its own; _regex_compiled raises only inside the
    # module (pattern_problem catches it); pattern_problem reports, never raises
    assert functions_that_raise(C) <= set(cases) | {"_regex_nodes", "_regex_compiled"}
    for name, calls in cases.items():
        for call in calls:
            assert_not_repeated(call, ARG)


def test_every_raise_site_of_the_reference_catalog_keeps_the_argument_out():
    h = ReferenceHarness()
    try:
        cases = reference_cases(h.engine.catalog)
        assert functions_that_raise(T) <= set(cases)
        for calls in cases.values():
            for call in calls:
                assert_not_repeated(call, ARG, ARG.lower(), TEST_KEY)
    finally:
        h.close()


def test_a_key_pasted_as_a_group_or_a_pattern_is_not_repeated():
    h = ReferenceHarness()
    try:
        cat = h.engine.catalog
        error = assert_not_repeated(lambda: cat.group_schema(ACS5, TEST_KEY), TEST_KEY)
        assert error.codes == ("selection.unknown_group",) and error.issues[0].value == shown_text(TEST_KEY)
        error = assert_not_repeated(lambda: cat.search("variables", products=[ACS5], patterns=["(" + TEST_KEY]), TEST_KEY)
        assert isinstance(error, QueryError) and error.codes == ("query.bad_pattern",)
    finally:
        h.close()
