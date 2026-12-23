"""Identity values, issue codes and the exception hierarchy."""

import copy
import dataclasses
import pickle

import pytest

from cendat.contracts import (
    ALL,
    FAILURE_KINDS,
    ISSUE_CODES,
    CendatError,
    ConversionError,
    CredentialError,
    IncompleteResultError,
    Issue,
    LevelRef,
    MetadataUnavailableError,
    OperationCancelled,
    PlanLimitError,
    ProductRef,
    QueryError,
    QueryFileError,
    RunStateError,
    ScopeError,
    SelectionError,
    TransportPolicyError,
    child_partition_id,
    failure_code,
    intent_id,
    is_code,
    is_name,
    new_run_id,
    partition_id,
    work_id,
)
from cendat.contracts import errors as E
from cendat.contracts import ids


# ProductRef ---------------------------------------------------------------


def test_product_ref_text_forms():
    ref = ProductRef(dataset="acs/acs5", vintage=2023)
    assert str(ref) == "acs/acs5@2023"
    assert ref.api_path == "2023/acs/acs5"
    assert ProductRef.parse("acs/acs5@2023") == ref


@pytest.mark.parametrize(
    "dataset",
    ["", "ACS/acs5", "acs//acs5", "/acs", "acs/", "a/b/c/d/e/f/g", "_acs", "acs-5", "a" * 41, 5, None],
)
def test_product_ref_rejects_bad_dataset(dataset):
    with pytest.raises(QueryError) as info:
        ProductRef(dataset=dataset, vintage=2023)
    assert info.value.codes == ("query.bad_product",)
    assert info.value.issues[0].path == ("dataset",)


def test_product_ref_accepts_grammar_edges():
    ProductRef(dataset="a/b/c/d/e/f", vintage=1900)
    ProductRef(dataset="a" * 40, vintage=2199)
    ProductRef(dataset="0x_1", vintage=2000)


@pytest.mark.parametrize("vintage", [1899, 2200, "2023", 2023.0, True, None])
def test_product_ref_rejects_bad_vintage(vintage):
    with pytest.raises(QueryError) as info:
        ProductRef(dataset="acs/acs5", vintage=vintage)
    assert info.value.issues[0].path == ("vintage",)


def test_product_ref_reports_both_problems_at_once():
    with pytest.raises(QueryError) as info:
        ProductRef(dataset="BAD", vintage=1)
    assert len(info.value.issues) == 2


@pytest.mark.parametrize("text", ["acs/acs5", "acs/acs5@20x3", "a@b@2023", 5, "acs/acs5@20231"])
def test_product_ref_parse_rejects(text):
    with pytest.raises(QueryError):
        ProductRef.parse(text)


def test_product_refs_sort_by_dataset_then_vintage():
    refs = [
        ProductRef(dataset="b", vintage=2020),
        ProductRef(dataset="a", vintage=2021),
        ProductRef(dataset="a", vintage=2019),
    ]
    assert [str(r) for r in sorted(refs)] == ["a@2019", "a@2021", "b@2020"]


def test_contract_values_are_frozen_with_slots_and_keywords():
    ref = ProductRef(dataset="acs/acs5", vintage=2023)
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.vintage = 2022
    assert not hasattr(ref, "__dict__")
    with pytest.raises(TypeError):
        ProductRef("acs/acs5", 2023)


# LevelRef ----------------------------------------------------------------


def test_level_ref_three_fields_identify_a_level():
    a = LevelRef(name="place", sumlev="160", requires=("state",))
    b = LevelRef(name="place", sumlev="160", requires=("state", "county"))
    assert a != b
    assert a.hierarchy == ("state", "place")
    assert LevelRef(name="state (or part)", sumlev=None).requires == ()


def test_level_ref_list_becomes_tuple():
    assert LevelRef(name="county", sumlev="050", requires=["state"]).requires == ("state",)


@pytest.mark.parametrize(
    "kwargs, path",
    [
        ({"name": ""}, ("name",)),
        ({"name": " county"}, ("name",)),
        ({"name": "a\nb"}, ("name",)),
        ({"name": "x" * 201}, ("name",)),
        ({"name": "county", "sumlev": ""}, ("sumlev",)),
        ({"name": "county", "sumlev": "05 0"}, ("sumlev",)),
        ({"name": "county", "sumlev": 50}, ("sumlev",)),
        ({"name": "county", "requires": "state"}, ("requires",)),
        ({"name": "county", "requires": ("state", "state")}, ("requires",)),
        ({"name": "county", "requires": ("county",)}, ("requires",)),
        ({"name": "county", "requires": ("",)}, ("requires", 0)),
    ],
)
def test_level_ref_rejects(kwargs, path):
    with pytest.raises(QueryError) as info:
        LevelRef(**kwargs)
    assert info.value.issues[0].code == "query.bad_level"
    assert info.value.issues[0].path == path


def test_level_ref_summary_level_width_is_not_assumed():
    for sumlev in ("01", "050", "97000", "123456789"):
        LevelRef(name="x", sumlev=sumlev)


# Codes, names and ALL ---------------------------------------------------


@pytest.mark.parametrize("code", ["001", "10", "A", "0400000US10", "a-b_c.d e", "1" * 20])
def test_codes_accepted(code):
    assert is_code(code)


@pytest.mark.parametrize("code", ["", " 01", "-1", "*", "1" * 21, 1, None, "01/02", "x\n"])
def test_codes_rejected(code):
    assert not is_code(code)


def test_names():
    assert is_name("B01001_001E") and is_name("x" * 64)
    assert not is_name("x" * 65) and not is_name("B01001-001E") and not is_name("")


def test_all_is_a_singleton_that_survives_copy_and_pickle():
    assert repr(ALL) == "ALL" and str(ALL) == "*"
    assert copy.copy(ALL) is ALL and copy.deepcopy(ALL) is ALL
    assert pickle.loads(pickle.dumps(ALL)) is ALL
    assert type(ALL)() is ALL
    assert ids.code_sort_key(ALL) > ids.code_sort_key("999")


def test_sorted_pairs_and_view():
    assert ids.sorted_pairs({"b": 1, "a": 2}) == (("a", 2), ("b", 1))
    assert ids.sorted_pairs([("b", 1), ["a", 2]]) == (("a", 2), ("b", 1))
    with pytest.raises(ValueError):
        ids.sorted_pairs([("a", 1), ("a", 2)])
    with pytest.raises(ValueError):
        ids.sorted_pairs([("a", 1, 2)])
    view = ids.mapping_view((("a", 1),))
    assert view["a"] == 1
    with pytest.raises(TypeError):
        view["b"] = 2


def test_identifiers():
    assert intent_id(7) == "i0007"
    assert work_id(123) == "w000123"
    assert partition_id(4) == "p000004"
    assert child_partition_id("p000004", 2) == "p000004.2"
    assert child_partition_id("p000004.2", 1) == "p000004.2.1"
    run = new_run_id()
    assert ids.RUN_ID_RE.fullmatch(run) and new_run_id() != run
    with pytest.raises(ValueError):
        work_id(-1)
    with pytest.raises(ValueError):
        intent_id(True)
    with pytest.raises(ValueError):
        child_partition_id("w000001", 1)


# Issues ----------------------------------------------------------------


def test_issue_codes_are_a_closed_list():
    assert "query.bad_code" in ISSUE_CODES
    assert "failure.lookup_failed" in ISSUE_CODES
    with pytest.raises(ValueError, match="unknown issue code"):
        Issue(code="query.made_up", message="x")
    # Every constant in errors.py is in the list, and nothing else is.
    constants = {
        v for k, v in vars(E).items() if k.isupper() and isinstance(v, str) and "." in v
    }
    assert constants | {failure_code(k) for k in FAILURE_KINDS} == set(ISSUE_CODES)


@pytest.mark.parametrize(
    "code",
    [
        "query.bad_code",
        "query.bad_scope",
        "query.bad_name",
        "query.too_large",
        "query.empty_scope",
        "query.bad_pattern",
        "selection.no_products",
        "selection.product_required",
        "selection.no_levels",
        "selection.no_measures",
        "selection.no_scope",
        "selection.not_editable",
        "selection.edit_failed",
        "selection.product_not_selected",
        "selection.empty",
        "selection.ambiguous_level",
        "selection.unknown_product",
        "selection.unknown_level",
        "selection.unknown_variable",
        "selection.unknown_group",
        "listing.required",
        "options.unsupported",
        "scope.level_unrestricted",
        "scope.clause_applies_to_nothing",
        "scope.key_not_in_hierarchy",
        "scope.code_returned_nothing",
        "scope.parent_not_listable",
        "plan.too_large",
        "plan.too_many_columns",
        "plan.lookup_failed",
        "retry.incompatible",
        "convert.missing_package",
        "type.fallback_text",
        "type.widened",
    ],
)
def test_every_code_the_design_names_is_in_the_list(code):
    assert code in ISSUE_CODES


def test_failure_code():
    assert failure_code("cancelled") == "failure.cancelled"
    with pytest.raises(ValueError):
        failure_code("nope")


def test_issue_validation_and_value_shortening():
    issue = Issue(code="query.bad_code", message="m", value="x" * 200, path=["within", 1])
    assert issue.value == "'" + "x" * 24 + "\u2026' (200 characters)"
    assert len(Issue(code="query.bad_code", message="m", value=E.describe_value([10**30] * 5)).value) == 80
    assert issue.path == ("within", 1)
    assert issue.with_prefix("a", 0).path == ("a", 0, "within", 1)
    for bad in (
        {"message": ""},
        {"message": "m", "field": "elsewhere"},
        {"message": "m", "path": (1.5,)},
        {"message": "m", "path": (True,)},
        {"message": "m", "product": "acs/acs5@2023"},
        {"message": "m", "level": "county"},
        {"message": "m", "value": 5},
        {"message": "m", "retryable": 1},
        {"message": "m", "status": "500"},
    ):
        with pytest.raises(ValueError):
            Issue(code="query.bad_code", **bad)


def test_issue_to_json():
    ref = ProductRef(dataset="acs/acs5", vintage=2023)
    level = LevelRef(name="county", sumlev="050", requires=("state",))
    doc = Issue(code="selection.unknown_level", message="m", product=ref, level=level, status=404).to_json()
    assert doc["product"] == {"dataset": "acs/acs5", "vintage": 2023}
    assert doc["level"]["requires"] == ["state"]
    assert doc["status"] == 404


# Exceptions ------------------------------------------------------------

EXCEPTIONS = [
    QueryError,
    QueryFileError,
    SelectionError,
    ScopeError,
    MetadataUnavailableError,
    CredentialError,
    PlanLimitError,
    IncompleteResultError,
    ConversionError,
    OperationCancelled,
    RunStateError,
    TransportPolicyError,
]


@pytest.mark.parametrize("cls", EXCEPTIONS)
def test_every_exception_carries_issues_and_pickles(cls):
    issues = (
        Issue(code="query.bad_code", message="First problem."),
        Issue(code="query.bad_name", message="Second problem."),
    )
    error = cls(issues)
    assert isinstance(error, CendatError)
    assert error.issues == issues
    assert str(error) == "First problem. (and 1 more)"
    again = pickle.loads(pickle.dumps(error))
    assert type(again) is cls and again.issues == issues


def test_query_file_error_is_a_query_error():
    assert issubclass(QueryFileError, QueryError)


def test_exception_needs_issues():
    with pytest.raises(TypeError):
        QueryError(())
    with pytest.raises(TypeError):
        QueryError(["text"])
    assert str(QueryError(Issue(code="query.bad_code", message="Only."))) == "Only."


def test_metadata_unavailable_partial_and_retryable():
    error = MetadataUnavailableError(
        Issue(code="metadata.unavailable", message="m", retryable=True), partial="what was read"
    )
    assert error.partial == "what was read" and error.retryable
    assert pickle.loads(pickle.dumps(error)).partial == "what was read"
    assert not MetadataUnavailableError(Issue(code="metadata.unavailable", message="m")).retryable


def test_incomplete_result_carries_result():
    error = IncompleteResultError(Issue(code="result.incomplete", message="m"), result="R")
    assert error.result == "R"


def test_problems_collector():
    problems = E.Problems("within")
    assert not problems
    problems.add("query.bad_scope", "m", path=("within",), value=["x"])
    problems.extend([Issue(code="query.bad_code", message="n")], prefix=("p",))
    assert len(problems) == 2
    assert problems.issues[0].field == "within" and problems.issues[0].value == "['x']"
    assert problems.issues[1].path == ("p",)
    with pytest.raises(ScopeError):
        problems.raise_if_any(ScopeError)
    E.Problems().raise_if_any()


def test_issue_fields_include_where_and_targets():
    Issue(code="query.bad_filter", message="m", field="where", path=("where", 0))
    Issue(code="query.bad_value", message="m", field="targets", path=("targets", 2))
