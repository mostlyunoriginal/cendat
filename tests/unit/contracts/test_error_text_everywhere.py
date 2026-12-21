"""No public entry point of the contracts repeats a rejected text in full.

Each argument a user can type, or a file can supply, is given a refused
value built around a 40-character marker; the error raised must not hold
the marker in ``str(error)``, ``repr(error)`` or any issue's JSON. The rule
is enforced by :class:`~cendat.contracts.Issue` itself, so it also holds for
code that builds issues by hand."""

import json

import pytest

from cendat.contracts import (
    Budgets,
    CendatError,
    Clause,
    Condition,
    EngineSettings,
    Filter,
    Group,
    Issue,
    LevelRef,
    Options,
    ProductRef,
    Query,
    RetrySelector,
    RunSettings,
    Selection,
    Target,
    Variables,
    load_query,
    parse_condition,
    parse_where,
    save_query,
    scope_from_within,
)
from cendat.contracts import catalog as C
from cendat.contracts.query import applicable_clauses
from cendat.contracts import ids
from cendat.testing import ReferenceHarness

M = "MarkerTextMarkerTextMarkerTextMarkerText"  # 40 characters
BAD = M + "!"  # refused as a name, a code, a dataset, a summary level
LEVEL = M + "\n"  # refused as a level name (not printable)
ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
ACS1 = ProductRef(dataset="acs/acs1", vintage=2023)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))


def target():
    return Target(product=ACS5, level=COUNTY, measures=Variables(names=("B01001_001E",)))


def query():
    return Query(targets=(target(),), scope=(Clause(where={"state": "10"}),))


def condition_doc(**over):
    doc = {"kind": "condition", "left": {"kind": "column", "name": "A"}, "op": ">", "right": {"kind": "constant", "value": 1}}
    doc.update(over)
    return doc


def replaced(document, path, value):
    """A copy of ``document`` with the value at ``path`` replaced."""
    doc = json.loads(json.dumps(document))
    here = doc
    for part in path[:-1]:
        here = here[part]
    here[path[-1]] = value
    return doc


def entry_points(tmp_path):
    q = query().to_json()
    sel = Selection(years=(2023,), products=(ACS5,)).to_json()
    level_json = COUNTY.to_json()
    cases = {
        # identifiers
        "ProductRef.dataset": lambda: ProductRef(dataset=BAD, vintage=2023),
        "ProductRef.vintage": lambda: ProductRef(dataset="acs/acs5", vintage=BAD),
        "ProductRef.parse": lambda: ProductRef.parse(BAD),
        "ProductRef.parse vintage": lambda: ProductRef.parse("acs/acs5@" + BAD),
        "LevelRef.name": lambda: LevelRef(name=LEVEL),
        "LevelRef.sumlev": lambda: LevelRef(name="county", sumlev=BAD),
        "LevelRef.requires": lambda: LevelRef(name="county", requires=(LEVEL,)),
        "LevelRef.requires text": lambda: LevelRef(name="county", requires=BAD),
        # query values
        "Variables.names": lambda: Variables(names=(BAD,)),
        "Variables.names text": lambda: Variables(names=BAD),
        "Group.name": lambda: Group(name=BAD),
        "Target.product": lambda: Target(product=BAD, level=COUNTY, measures=Variables(names=("B01001_001E",))),
        "Target.level": lambda: Target(product=ACS5, level=BAD, measures=Variables(names=("B01001_001E",))),
        "Target.measures": lambda: Target(product=ACS5, level=COUNTY, measures=BAD),
        "Clause code": lambda: Clause(where={"state": BAD}),
        "Clause codes": lambda: Clause(where={"state": ["10", BAD]}),
        "Clause key": lambda: Clause(where={LEVEL: "10"}),
        "Clause key with bad code": lambda: Clause(where={LEVEL: BAD}),
        "Clause where": lambda: Clause(where=BAD),
        "Clause levels": lambda: Clause(where={"state": "10"}, levels=(BAD,)),
        "Options": lambda: Options(names=BAD),
        "Query.targets": lambda: Query(targets=(BAD,), scope=(Clause(where={"state": "10"}),)),
        "Query.scope": lambda: Query(targets=(target(),), scope=(BAD,)),
        "Query.options": lambda: Query(targets=(target(),), scope=(Clause(where={"state": "10"}),), options=BAD),
        "scope_from_within key": lambda: scope_from_within({LEVEL: "10"}),
        "scope_from_within code": lambda: scope_from_within({"state": BAD}),
        "scope_from_within": lambda: scope_from_within(BAD),
        # query documents
        "Query.from_json text": lambda: Query.from_json(BAD),
        "Query.from_json unknown field": lambda: Query.from_json(dict(q, **{BAD: 1})),
        "Query.from_json dataset": lambda: Query.from_json(replaced(q, ("targets", 0, "product", "dataset"), BAD)),
        "Query.from_json level": lambda: Query.from_json(replaced(q, ("targets", 0, "level", "name"), LEVEL)),
        "Query.from_json sumlev": lambda: Query.from_json(replaced(q, ("targets", 0, "level", "sumlev"), BAD)),
        "Query.from_json code": lambda: Query.from_json(replaced(q, ("scope", 0, "where", "state"), [BAD])),
        "Query.from_json key": lambda: Query.from_json(replaced(q, ("scope", 0, "where"), {LEVEL: ["10"]})),
        "Query.from_json measures": lambda: Query.from_json(replaced(q, ("targets", 0, "measures"), {"kind": BAD})),
        "Query.from_json names": lambda: Query.from_json(replaced(q, ("targets", 0, "measures", "names"), [BAD])),
        "Query.from_json levels": lambda: Query.from_json(replaced(q, ("scope", 0, "levels"), [dict(level_json, name=LEVEL)])),
        # selections
        "Selection.years": lambda: Selection(years=(BAD,)),
        "Selection.products": lambda: Selection(products=(BAD,)),
        "Selection.levels": lambda: Selection(products=(ACS5,), levels=((ACS5, BAD),)),
        "Selection.groups": lambda: Selection(products=(ACS5,), groups=((ACS5, BAD),)),
        "Selection.variables": lambda: Selection(products=(ACS5,), variables=((ACS5, BAD),)),
        "Selection.request": lambda: Selection(request=BAD),
        "Selection.scope": lambda: Selection(scope=(BAD,)),
        "Selection.options": lambda: Selection(options=BAD),
        "Selection.with_variables": lambda: Selection(products=(ACS5,)).with_variables([(ACS5, BAD)]),
        "Selection.with_products": lambda: Selection().with_products([BAD]),
        "Selection.from_json": lambda: Selection.from_json(dict(sel, **{BAD: 1})),
        "Selection.from_json years": lambda: Selection.from_json(replaced(sel, ("years",), [BAD])),
        "Selection.from_json request": lambda: Selection.from_json(replaced(sel, ("request",), BAD)),
        "Selection group of a product not selected": lambda: Selection(products=(ACS5,), groups=((ACS1, M),), request="groups"),
        "Selection variable of a product not selected": lambda: Selection(products=(ACS5,), variables=((ACS1, M),),
                                                                          request="variables"),
        "Selection level of a product not selected": lambda: Selection(products=(ACS5,), levels=((ACS1, LevelRef(name=M)),)),
        # scopes that fit no target
        "applicable_clauses applies to nothing": lambda: applicable_clauses((Clause(where={M: "10"}),), (COUNTY,)),
        "applicable_clauses limited to a level": lambda: applicable_clauses(
            (Clause(where={"state": "10", M: "1"}, levels=(COUNTY,)),), (COUNTY,)),
        "applicable_clauses with codes": lambda: applicable_clauses(
            (Clause(where={"state": ["10", "11"], M: ["1", "2"]}),), (COUNTY,)),
        # filters
        "parse_condition column": lambda: parse_condition(f"`{LEVEL}` > 1"),
        "parse_condition operator": lambda: parse_condition(f"{M} ? 1"),
        "parse_condition tail": lambda: parse_condition(f"A > 1 {M}"),
        "parse_condition text": lambda: parse_condition(f"A > '{M}"),
        "parse_condition number": lambda: parse_condition(f"A > 0{'1' * 40}"),
        "parse_condition ratio": lambda: parse_condition(f"{M} / {M} > '{M}'"),
        "parse_condition kinds": lambda: parse_condition(f"{M} in '{M}'"),
        "parse_where": lambda: parse_where([f"{M} ? 1", "A > 1"], logic=BAD),
        "Condition.from_json op": lambda: Condition.from_json(condition_doc(op=BAD)),
        "Condition.from_json column": lambda: Condition.from_json(condition_doc(left={"kind": "column", "name": LEVEL})),
        "Condition.from_json kind": lambda: Condition.from_json(condition_doc(kind=BAD)),
        "Condition.from_json node": lambda: Condition.from_json(condition_doc(left={"kind": BAD})),
        "Filter.from_json logic": lambda: Filter.from_json({"schema": 1, "kind": "filter", "logic": BAD, "conditions": []}),
        "Filter.bind": lambda: parse_where([f"{M} > 1"]).bind({"A": "int"}),
        "Filter.bind types": lambda: parse_where(["A > 1"]).bind({"A": BAD}),
        "Filter.bind mismatch": lambda: parse_where([f"{M} > 1"]).bind({M: "string"}),
        "Filter.evaluate missing": lambda: parse_where([f"{M} > 1"]).evaluate({}),
        "Filter.evaluate mismatch": lambda: parse_where([f"{M} > 1"]).evaluate({M: BAD}),
        "Filter.evaluate text in a number": lambda: parse_where([f"'x' in {M}"]).evaluate({M: 5}),
        "Filter.bind evaluate text in a number": lambda: parse_where([f"'x' in {M}"]).bind({M: "int"}).evaluate((5,)),
        "Filter.bind evaluate kind": lambda: parse_where([f"{M} > 1"]).bind({M: "int"}).evaluate(("x",)),
        # catalog functions
        "normalize_years": lambda: C.normalize_years([BAD]),
        "normalize_groups": lambda: C.normalize_groups([BAD.encode()]),
        "normalize_within": lambda: C.normalize_within(COUNTY, {M: "10"}),
        "normalize_within code": lambda: C.normalize_within(COUNTY, {"state": BAD}),
        "compile_patterns": lambda: C.compile_patterns("(" + M),
        "compile_patterns name": lambda: C.compile_patterns(5, name=M),
        "compile_patterns refused": lambda: C.compile_patterns(M + "(a|aa)" * 18),
        "normalize_years huge": lambda: C.normalize_years([10**4400]),
        "check_search_filters kind": lambda: C.check_search_filters(M, products=None, years=None, groups=None),
        "check_match_in": lambda: C.check_match_in("variables", M),
        # query files
        "load_query missing": lambda: load_query(tmp_path / M),
        "load_query NUL": lambda: load_query(str(tmp_path / M) + "\0"),
        "load_query content": lambda: load_query(write(tmp_path / "bad.json", json.dumps(replaced(q, ("targets", 0, "measures", "names"), [BAD])))),
        "load_query not JSON": lambda: load_query(write(tmp_path / "text.json", BAD)),
        "save_query folder": lambda: save_query(query(), tmp_path / M / "q.json"),
        "save_query NUL": lambda: save_query(query(), str(tmp_path / M) + "\0"),
        # settings
        "RunSettings.max_workers": lambda: RunSettings(max_workers=BAD),
        "RunSettings.timeout": lambda: RunSettings(timeout=BAD),
        "RunSettings.budgets": lambda: RunSettings(budgets=BAD),
        "Budgets.rows": lambda: Budgets(rows=BAD),
        "EngineSettings": lambda: EngineSettings(max_in_flight=BAD),
        "RetrySelector.what": lambda: RetrySelector(what=BAD),
        "RetrySelector.partitions": lambda: RetrySelector(partitions=(BAD,)),
        # issues read back
        "Issue.from_json": lambda: Issue.from_json({"code": BAD}),
    }
    return cases


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def check(fn):
    try:
        fn()
    except CendatError as error:
        shown = (str(error), repr(error), json.dumps([i.to_json() for i in error.issues], ensure_ascii=False))
        return [out for out in shown if M in out]
    except Exception as error:  # noqa: BLE001 - reported below
        return [f"not the library's own error: {type(error).__name__}"]
    return ["no error"]


def test_every_public_entry_point_keeps_the_marker_out(tmp_path):
    problems = {name: found for name, fn in entry_points(tmp_path).items() if (found := check(fn))}
    assert problems == {}


def test_the_reference_catalog_keeps_the_marker_out():
    h = ReferenceHarness()
    try:
        cat = h.engine.catalog
        cases = {
            "group_schema": lambda: cat.group_schema(ACS5, M),
            "levels unknown product": lambda: cat.levels(ProductRef(dataset=M.lower(), vintage=2023)),
            "codes unknown level": lambda: cat.codes(ACS5, LevelRef(name=M)),
            "codes within": lambda: cat.codes(ACS5, COUNTY, within={M: "10"}),
            "search kind": lambda: cat.search(M),
            "search pattern": lambda: cat.search("variables", products=[ACS5], patterns=["(" + M]),
            "search refused pattern": lambda: cat.search("variables", products=[ACS5], patterns=["(" + M + ")+"]),
            "search years": lambda: cat.search("products", years=[M]),
            "search groups": lambda: cat.search("variables", products=[ACS5], groups=[M.encode()]),
            "search products": lambda: cat.search("variables", products=[M]),
            "search match_in": lambda: cat.search("variables", products=[ACS5], match_in=M),
        }
        problems = {name: found for name, fn in cases.items() if (found := check(fn))}
        assert problems == {}
    finally:
        h.close()


def test_an_issue_built_by_hand_holds_no_long_text():
    issue = Issue(code="query.bad_scope", message="m", field="within", path=("within", 0, M), value=M)
    assert M not in json.dumps(issue.to_json()) and M not in repr(issue)
    assert issue.value == f"'{M[:24]}\u2026' (40 characters)" and issue.path[2] == issue.value


def test_an_issue_reads_back_as_it_was_written():
    issue = Issue(code="query.bad_scope", message="m", field="within", path=("within", M), value=M)
    again = Issue.from_json(issue.to_json())
    assert again == issue and again.to_json() == issue.to_json()
    assert again.with_prefix("a").path[1:] == issue.path
    short = Issue(code="query.bad_value", message="m", value="county subdivision")
    assert short.value == "county subdivision"


@pytest.mark.parametrize("value", [M, "x" * 25, "x" * 1000])
def test_shortening_is_applied_once(value):
    issue = Issue(code="query.bad_value", message="m", value=value, path=("within", value))
    for _ in range(3):
        issue = Issue.from_json(issue.to_json()).with_prefix()
    assert issue.value == f"'{value[:24]}\u2026' ({len(value):,} characters)" == issue.path[1]


def test_the_identifier_builders_do_not_repeat_what_they_refuse():
    # They are given the engine's own numbers and ids, never user text, so
    # a wrong argument is a programming error (ValueError); its text still
    # follows the rule.
    for call in (lambda: ids.intent_id(BAD), lambda: ids.work_id(BAD), lambda: ids.fragment_id(BAD),
                 lambda: ids.child_partition_id(BAD, 1), lambda: ids.child_partition_id("p000001", BAD)):
        with pytest.raises(ValueError) as info:
            call()
        assert M not in str(info.value)
