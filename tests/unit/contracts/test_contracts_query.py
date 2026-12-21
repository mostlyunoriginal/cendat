"""The query: shape checks, limits, scope conversion, clause application, JSON."""

import json

import pytest
from .contracts_helpers import ACS1, ACS5, COUNTY, PLACE, STATE, TRACT, query, target

from cendat.contracts import (
    ALL,
    NATION,
    Clause,
    Group,
    LevelRef,
    Options,
    Query,
    QueryError,
    QueryFileError,
    ScopeError,
    Target,
    Variables,
    applicable_clauses,
    canonical_json,
    clause_applies,
    scope_from_within,
)
from cendat.contracts import query as Q


def codes_of(error):
    return [i.code for i in error.issues]


# Measures and targets ----------------------------------------------------


def test_variables_keep_order_and_collapse_duplicates():
    assert Variables(names=["B", "A", "B"]).names == ("B", "A")


@pytest.mark.parametrize("names", [(), "B01001_001E", None, 5])
def test_variables_need_a_sequence_of_names(names):
    with pytest.raises(QueryError) as info:
        Variables(names=names)
    assert codes_of(info.value) == ["query.bad_value"]


def test_bad_names_are_all_reported_with_positions():
    with pytest.raises(QueryError) as info:
        Variables(names=("OK", "bad-name", "x" * 65, 7))
    assert codes_of(info.value) == ["query.bad_name"] * 3
    assert [i.path for i in info.value.issues] == [("names", 1), ("names", 2), ("names", 3)]
    assert all(i.field == "variables" for i in info.value.issues)


def test_group_name():
    assert Group(name="B01001").name == "B01001"
    with pytest.raises(QueryError) as info:
        Group(name="B01001 ")
    assert codes_of(info.value) == ["query.bad_name"]


def test_target_type_checks():
    with pytest.raises(QueryError) as info:
        Target(product="acs/acs5@2023", level="county", measures=["B01001_001E"])
    assert codes_of(info.value) == ["query.bad_value"] * 3
    assert [i.field for i in info.value.issues] == ["products", "levels", "variables"]


# Clauses -----------------------------------------------------------------


def test_clause_normalises_where():
    clause = Clause(where={"county": ["003", "001", "003"], "state": "10"})
    assert clause.where == (("county", ("001", "003")), ("state", ("10",)))
    assert clause.where_map["state"] == ("10",)
    assert clause.keys == ("county", "state")
    assert Clause(where={"county": "*"}).where == (("county", ALL),)
    assert Clause(where={"county": ALL}).where == (("county", ALL),)
    assert Clause(where={"county": ["*"]}).where == (("county", ALL),)
    assert Clause(where={"county": {"003", "001"}}).where == (("county", ("001", "003")),)
    assert Clause(where=(("state", ("10",)),)).where == (("state", ("10",)),)


def test_nation_is_one_clause_without_keys():
    assert NATION == (Clause(where=()),)
    assert NATION[0].where == () and NATION[0].levels is None


@pytest.mark.parametrize(
    "where, code, path",
    [
        ({"state": 10}, "query.bad_code", ("state",)),
        ({"state": [10]}, "query.bad_code", ("state", 0)),
        ({"state": ["10", 44]}, "query.bad_code", ("state", 1)),
        ({"state": ""}, "query.bad_code", ("state",)),
        ({"state": "1" * 21}, "query.bad_code", ("state",)),
        ({"state": ["10", "-4"]}, "query.bad_code", ("state", 1)),
        ({"state": b"10"}, "query.bad_code", ("state",)),
        ({"state": []}, "query.bad_scope", ("state",)),
        ({"state": [["10"]]}, "query.bad_scope", ("state", 0)),
        ({"state": {"a": "b"}}, "query.bad_scope", ("state",)),
        ({"state": ["*", "10"]}, "query.bad_scope", ("state",)),
        ({}, "query.bad_scope", ()),
        ({"": "10"}, "query.bad_scope", ("",)),
        ({5: "10"}, "query.bad_scope", ("5",)),
        ("state", "query.bad_scope", ()),
        ((("state",),), "query.bad_scope", (0,)),
    ],
)
def test_clause_shape_checks(where, code, path):
    with pytest.raises(QueryError) as info:
        Clause(where=where)
    assert codes_of(info.value) == [code]
    assert info.value.issues[0].path == path
    assert info.value.issues[0].field == "within"


def test_clause_duplicate_key_in_pairs():
    with pytest.raises(QueryError) as info:
        Clause(where=(("state", "10"), ("state", "44")))
    assert codes_of(info.value) == ["query.bad_scope"]


def test_clause_levels():
    assert Clause(where={"state": "10"}, levels=[COUNTY, COUNTY]).levels == (COUNTY,)
    assert Clause(where=(), levels=COUNTY).levels == (COUNTY,)
    with pytest.raises(QueryError) as info:
        Clause(where={"state": "10"}, levels=())
    assert codes_of(info.value) == ["query.bad_scope"]
    with pytest.raises(QueryError):
        Clause(where={"state": "10"}, levels=("county",))
    with pytest.raises(QueryError):
        Clause(where={"state": "10"}, levels="county")


def test_clause_reports_every_problem():
    with pytest.raises(QueryError) as info:
        Clause(where={"state": 10, "county": []}, levels=())
    assert sorted(codes_of(info.value)) == ["query.bad_code", "query.bad_scope", "query.bad_scope"]


def test_clause_describe():
    text = Clause(where={"state": "10", "county": ["001", "003"], "tract": "*"}, levels=(TRACT,)).describe()
    assert text == "{'county': ['001', '003'], 'state': '10', 'tract': '*'} for tract"


# Options ---------------------------------------------------------------


def test_options():
    assert Options(geometry=True).geoids is False  # a query records what was asked; the identifier is added where columns are computed
    with pytest.raises(QueryError) as info:
        Options(names="yes", geoids=1)
    assert codes_of(info.value) == ["query.bad_value", "query.bad_value"]
    assert all(i.field == "options" for i in info.value.issues)


# Query -----------------------------------------------------------------


def test_query_collapses_repeated_targets_keeping_the_first():
    t1, t2 = target(), target(level=TRACT)
    q = query(t1, t2, t1)
    assert q.targets == (t1, t2)
    assert q.levels == (COUNTY, TRACT)


def test_query_keeps_attributes_with_a_group_target():
    q = query(target(group="B01001"), options=Options(attributes=True))
    assert q.options.attributes


def test_query_scope_is_never_empty():
    with pytest.raises(QueryError) as info:
        Query(targets=(target(),), scope=())
    assert codes_of(info.value) == ["query.empty_scope"]


def test_query_needs_targets_and_right_types():
    with pytest.raises(QueryError) as info:
        Query(targets=(), scope=NATION)
    assert codes_of(info.value) == ["query.no_targets"]
    with pytest.raises(QueryError) as info:
        Query(targets=("x",), scope=("y",), options="z", schema=2)
    assert sorted(codes_of(info.value)) == ["query.bad_scope", "query.bad_value", "query.bad_value", "query.bad_value"]
    with pytest.raises(QueryError):
        Query(targets="x", scope="us")


def test_query_accepts_single_target_and_clause():
    q = Query(targets=target(), scope=NATION[0])
    assert len(q.targets) == 1 and q.scope == NATION


def test_query_limits(monkeypatch):
    many = tuple(target(names=(f"V{i}",)) for i in range(501))
    with pytest.raises(QueryError) as info:
        Query(targets=many, scope=NATION)
    assert codes_of(info.value) == ["query.too_large"]

    with pytest.raises(QueryError) as info:
        Query(targets=(target(),), scope=NATION * 1001)
    assert codes_of(info.value) == ["query.too_large"]

    # a clause reads at most one code more than it holds, and refuses it
    with pytest.raises(QueryError) as info:
        Clause(where={"county": [f"{i:05d}" for i in range(10_001)]})
    assert codes_of(info.value) == ["query.too_large"]
    assert info.value.issues[0].path == ("county",)

    names = [f"V{i}" for i in range(25_001)]
    with pytest.raises(QueryError) as info:
        Query(targets=(target(names=names), target(level=TRACT, names=names)), scope=NATION)
    assert codes_of(info.value) == ["query.too_large"]

    monkeypatch.setattr(Q, "MAX_JSON_BYTES", 300)
    with pytest.raises(QueryError) as info:
        query(target(names=[f"VARIABLE_{i}" for i in range(30)]))
    assert codes_of(info.value) == ["query.too_large"]


def test_query_limits_are_inclusive():
    Query(targets=(target(),), scope=(Clause(where={"county": [f"{i:05d}" for i in range(10_000)]}),))


# within ----------------------------------------------------------------


@pytest.mark.parametrize("text", ["us", "US", "Us"])
def test_within_us(text):
    assert scope_from_within(text) == NATION


def test_within_shapes():
    assert scope_from_within({"state": "10"}) == (Clause(where={"state": ("10",)}),)
    assert scope_from_within({"state": ["10", "44"], "county": "*"})[0].where == (
        ("county", ALL),
        ("state", ("10", "44")),
    )
    clause = Clause(where={"state": "10"}, levels=(COUNTY,))
    assert scope_from_within(clause) == (clause,)
    listed = scope_from_within([{"state": "10"}, clause, "us"])
    assert listed == (Clause(where={"state": "10"}), clause, NATION[0])
    assert scope_from_within(({"state": "10"},)) == scope_from_within([{"state": "10"}])


@pytest.mark.parametrize(
    "within, code, path",
    [
        ([], "query.empty_scope", ("within",)),
        ((), "query.empty_scope", ("within",)),
        ({}, "query.bad_scope", ("within",)),
        ("nation", "query.bad_scope", ("within",)),
        (5, "query.bad_scope", ("within",)),
        (None, "query.bad_scope", ("within",)),
        ([[{"state": "10"}]], "query.bad_scope", ("within", 0)),
        ([{"state": "10"}, {"county": 3}], "query.bad_code", ("within", 1, "county")),
        ([{"state": "10"}, {"county": ["001", 3]}], "query.bad_code", ("within", 1, "county", 1)),
        ({"state": []}, "query.bad_scope", ("within", "state")),
        ({"state": [["10"]]}, "query.bad_scope", ("within", "state", 0)),
        ({"state": {"x": "y"}}, "query.bad_scope", ("within", "state")),
        ({"state": ["*", "10"]}, "query.bad_scope", ("within", "state")),
        ([{}], "query.bad_scope", ("within", 0)),
        (["nation"], "query.bad_scope", ("within", 0)),
    ],
)
def test_within_rejects(within, code, path):
    with pytest.raises(QueryError) as info:
        scope_from_within(within)
    assert codes_of(info.value) == [code]
    assert info.value.issues[0].path == path


def test_within_reports_every_problem_together():
    with pytest.raises(QueryError) as info:
        scope_from_within([{"state": 10}, {}, "x", {"county": ["1", ["2"]]}])
    assert [i.path for i in info.value.issues] == [
        ("within", 0, "state"),
        ("within", 1),
        ("within", 2),
        ("within", 3, "county", 1),
    ]


# Which clauses apply ---------------------------------------------------


def test_clause_applies_by_hierarchy_and_levels():
    c = Clause(where={"state": "10", "county": "003"})
    assert clause_applies(c, COUNTY) and clause_applies(c, TRACT)
    assert not clause_applies(c, STATE)
    assert clause_applies(Clause(where=()), STATE)
    limited = Clause(where=(), levels=(COUNTY,))
    assert clause_applies(limited, COUNTY) and not clause_applies(limited, TRACT)
    other_county = LevelRef(name="county", sumlev="050", requires=("state", "x"))
    assert not clause_applies(limited, other_county)


def test_applicable_clauses():
    scope = (Clause(where={"state": "10"}), Clause(where=(), levels=(TRACT,)))
    assert applicable_clauses(scope, (COUNTY, TRACT)) == ((0,), (0, 1))


def test_level_unrestricted_with_suggestion():
    scope = (Clause(where={"state": "10", "county": "003"}),)
    with pytest.raises(ScopeError) as info:
        applicable_clauses(scope, (STATE, COUNTY))
    (issue,) = info.value.issues
    assert issue.code == "scope.level_unrestricted"
    assert issue.level == STATE
    assert "{'state': '10'} for state" in issue.message


def test_clause_applies_to_nothing():
    scope = (Clause(where={"state": "10"}), Clause(where={"tract": "1"}))
    with pytest.raises(ScopeError) as info:
        applicable_clauses(scope, (COUNTY,))
    assert codes_of(info.value) == ["scope.clause_applies_to_nothing"]
    assert info.value.issues[0].path == ("within", 1)


def test_key_not_in_hierarchy_for_a_named_level():
    scope = (Clause(where={"county": "003"}, levels=(PLACE,)), Clause(where={"state": "10"}))
    with pytest.raises(ScopeError) as info:
        applicable_clauses(scope, (PLACE,))
    assert codes_of(info.value) == ["scope.key_not_in_hierarchy"]
    assert info.value.issues[0].level == PLACE
    assert info.value.issues[0].path == ("within", 0, "levels", 0)


def test_scope_errors_are_raised_together():
    scope = (Clause(where={"county": "003"}, levels=(PLACE,)), Clause(where={"block": "1"}))
    with pytest.raises(ScopeError) as info:
        applicable_clauses(scope, (STATE, PLACE))
    assert sorted(codes_of(info.value)) == [
        "scope.clause_applies_to_nothing",
        "scope.key_not_in_hierarchy",
        "scope.level_unrestricted",
        "scope.level_unrestricted",
    ]


def test_two_levels_sharing_a_name_are_told_apart():
    county_a = LevelRef(name="county", sumlev="050", requires=("state",))
    county_b = LevelRef(name="county", sumlev="155", requires=("state", "place"))
    scope = (Clause(where={"state": "10"}, levels=(county_a,)), Clause(where={"state": "44"}, levels=(county_b,)))
    assert applicable_clauses(scope, (county_a, county_b)) == ((0,), (1,))


# JSON ------------------------------------------------------------------


def full_query():
    return Query(
        targets=(
            target(),
            target(product=ACS1, level=TRACT, group="B01001"),
            target(level=LevelRef(name="state (or part)", sumlev=None, requires=("us",))),
        ),
        scope=(
            Clause(where={"state": "10", "county": "*"}),
            Clause(where=(), levels=(LevelRef(name="state (or part)", sumlev=None, requires=("us",)),)),
            Clause(where={"state": ["10", "44"]}, levels=(TRACT, COUNTY)),
        ),
        options=Options(names=True, attributes=True),
    )


def test_query_json_round_trip_and_tagging():
    q = full_query()
    doc = q.to_json()
    assert doc["targets"][1]["measures"] == {"kind": "group", "name": "B01001"}
    assert doc["targets"][0]["measures"] == {"kind": "variables", "names": ["B01001_001E"]}
    assert doc["scope"][0]["where"] == {"county": "*", "state": ["10"]}
    assert doc["scope"][1]["where"] == {}
    assert json.loads(json.dumps(doc)) == doc  # plain JSON types only
    for data in (doc, canonical_json(doc), canonical_json(doc).encode("utf-8")):
        assert Query.from_json(data) == q


def test_query_digest_is_canonical_and_stable():
    q = full_query()
    assert q.digest().startswith("sha256:") and len(q.digest()) == 7 + 64
    reordered = json.dumps(q.to_json(), indent=4, sort_keys=False)
    assert Query.from_json(reordered).digest() == q.digest()
    assert query(options=Options(names=True)).digest() != query().digest()


def test_wildcard_and_list_holding_star_are_distinct_in_json():
    doc = query().to_json()
    doc["scope"][0]["where"]["county"] = ["*", "001"]
    with pytest.raises(QueryFileError) as info:
        Query.from_json(doc)
    assert codes_of(info.value) == ["query.bad_scope"]


@pytest.mark.parametrize(
    "drop",
    [
        lambda d: d.pop("options"),
        lambda d: d["options"].pop("geometry"),
        lambda d: d["targets"][0]["level"].pop("sumlev"),
        lambda d: d["targets"][0]["level"].pop("requires"),
        lambda d: d["scope"][0].pop("levels"),
    ],
)
def test_from_json_requires_every_field_it_writes(drop):
    doc = query().to_json()
    drop(doc)
    with pytest.raises(QueryFileError) as info:
        Query.from_json(doc)
    assert codes_of(info.value) == ["file.missing_field"]


@pytest.mark.parametrize(
    "mutate, code",
    [
        (lambda d: d.update(extra=1), "file.unknown_field"),
        (lambda d: d["targets"][0].update(note="x"), "file.unknown_field"),
        (lambda d: d["targets"][0]["measures"].update(names=[], kind="variables", extra=1), "file.unknown_field"),
        (lambda d: d["options"].update(colour=True), "file.unknown_field"),
        (lambda d: d.pop("targets"), "file.missing_field"),
        (lambda d: d["targets"][0]["product"].pop("vintage"), "file.missing_field"),
        (lambda d: d.update(schema=2), "file.newer_schema"),
        (lambda d: d.update(schema=0), "file.malformed"),
        (lambda d: d.update(schema="1"), "file.malformed"),
        (lambda d: d.pop("schema"), "file.missing_field"),
        (lambda d: d["targets"][0]["product"].update(vintage=True), "file.malformed"),
        (lambda d: d["targets"][0]["product"].update(vintage=2023.0), "file.malformed"),
        (lambda d: d["targets"][0]["measures"].update(kind="table"), "file.malformed"),
        (lambda d: d["targets"][0].update(measures=["B01001_001E"]), "file.malformed"),
        (lambda d: d["scope"][0].update(where=[["state", ["10"]]]), "file.malformed"),
        (lambda d: d["scope"][0]["where"].update(state=[10]), "file.malformed"),
        (lambda d: d["scope"][0]["where"].update(state=["1x/"]), "query.bad_code"),
        (lambda d: d["targets"][0]["measures"].update(names=["bad name"]), "query.bad_name"),
        (lambda d: d.update(scope=[]), "query.empty_scope"),
        (lambda d: d["options"].update(names=1), "file.malformed"),
        (lambda d: d.update(targets={}), "file.malformed"),
    ],
)
def test_from_json_rejects_untrusted_input(mutate, code):
    doc = query().to_json()
    mutate(doc)
    with pytest.raises(QueryFileError) as info:
        Query.from_json(doc)
    assert code in codes_of(info.value)
    assert isinstance(info.value, QueryError)


def test_from_json_reports_problems_with_paths():
    doc = query(target(), target(level=TRACT)).to_json()
    doc["targets"][1]["measures"]["names"] = ["ok", "bad-1"]
    doc["scope"][0]["where"]["state"] = ["10", "4 4", "x/"]
    with pytest.raises(QueryFileError) as info:
        Query.from_json(doc)
    paths = [i.path for i in info.value.issues]
    assert ("targets", 1, "measures", "names", 1) in paths
    assert ("scope", 0, "state", 2) in paths


@pytest.mark.parametrize(
    "text",
    [
        '{"schema": 1, "schema": 1}',
        '{"schema": NaN}',
        '{"schema": 1, "x": Infinity}',
        '{"schema": 1, "x": -Infinity}',
        '{"schema": 1, "x": 1e999}',
        "[1, 2]",
        "not json",
        '{"schema": 1,}',
        "[" * 100_000 + "]" * 100_000,
        "",
    ],
)
def test_from_json_rejects_malformed_text(text):
    with pytest.raises(QueryFileError):
        Query.from_json(text)


def test_from_json_rejects_bad_bytes_types_and_size(monkeypatch):
    with pytest.raises(QueryFileError):
        Query.from_json(b"\xff\xfe{}")
    with pytest.raises(QueryFileError):
        Query.from_json(12)
    with pytest.raises(QueryFileError):
        Query.from_json({"schema": 1, "x": float("nan")})
    with pytest.raises(QueryFileError):
        Query.from_json({"schema": 1, "x": object()})
    with pytest.raises(QueryFileError) as info:
        Query.from_json(" " * 5_000_001)
    assert codes_of(info.value) == ["query.too_large"]
    with pytest.raises(QueryFileError) as info:
        Query.from_json(b" " * 5_000_001)
    assert codes_of(info.value) == ["query.too_large"]


def test_older_schemas_are_migrated_step_by_step(monkeypatch):
    from cendat.contracts import _json

    doc = query().to_json()  # written as schema 1

    def to_two(document):
        return dict(document, schema=2)

    monkeypatch.setitem(Q.QUERY_MIGRATIONS, 1, to_two)
    migrated = _json.check_schema(dict(doc), current=2, migrations=Q.QUERY_MIGRATIONS, what="query")
    assert migrated["schema"] == 2
    monkeypatch.delitem(Q.QUERY_MIGRATIONS, 1)
    with pytest.raises(QueryFileError, match="No migration"):
        _json.check_schema(dict(doc), current=2, migrations=Q.QUERY_MIGRATIONS, what="query")


# Codes and level selectors are sets -------------------------------------------


def test_clause_codes_are_stored_sorted_so_order_does_not_matter():
    a = Clause(where={"county": ["003", "001", "003"]})
    b = Clause(where={"county": ["001", "003"]})
    assert a.where == (("county", ("001", "003")),) and a == b
    qa = query(scope=(Clause(where={"state": ["44", "10"]}),))
    qb = query(scope=(Clause(where={"state": ["10", "44"]}),))
    assert qa == qb and qa.digest() == qb.digest()
    assert scope_from_within({"state": ["44", "10"]}) == scope_from_within({"state": ["10", "44"]})


def test_clause_level_selectors_are_stored_sorted():
    a = Clause(where=(), levels=(TRACT, COUNTY, TRACT))
    b = Clause(where=(), levels=(COUNTY, TRACT))
    assert a == b and a.levels == b.levels
    assert query(target(), target(level=TRACT), scope=(a,)).digest() == query(target(), target(level=TRACT), scope=(b,)).digest()


def test_order_that_carries_meaning_is_kept():
    assert Variables(names=("B", "A")).names == ("B", "A")
    t1, t2 = target(), target(level=TRACT)
    assert query(t1, t2).targets == (t1, t2) and query(t2, t1).targets == (t2, t1)
    c1, c2 = Clause(where={"state": "44"}), Clause(where={"state": "10"})
    assert query(scope=(c1, c2)).scope == (c1, c2)
    assert query(scope=(c1, c2)).digest() != query(scope=(c2, c1)).digest()


def test_target_problems_in_a_query_use_the_targets_field():
    with pytest.raises(QueryError) as info:
        Query(targets=(target(), "x"), scope=NATION)
    assert info.value.issues[0].field == "targets" and info.value.issues[0].path == ("targets", 1)
    with pytest.raises(QueryError) as info:
        Query(targets=(), scope=NATION)
    assert info.value.issues[0].field == "targets"
