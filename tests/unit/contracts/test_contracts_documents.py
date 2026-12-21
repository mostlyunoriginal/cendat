"""Untrusted documents: the same limits for a selection as for a query,
counting before building, bounded problem lists, mappings measured without
being serialised, and constructors that agree with the readers."""

import json

import pytest
from .contracts_helpers import ACS5, COUNTY, query, target

from cendat.contracts import (
    Attempt,
    Clause,
    Column,
    Feature,
    Filter,
    Issue,
    LevelRef,
    Options,
    Query,
    QueryError,
    QueryFileError,
    Selection,
    load_document,
    is_editable,
    selection_from_query,
)
from cendat.contracts import _json as J
from cendat.contracts import errors as E
from cendat.contracts import query as Q
from cendat.contracts import result as R
from cendat.contracts import selection as S


def codes_of(error):
    return [i.code for i in error.issues]


def levels(n):
    return [LevelRef(name=f"level {i}", sumlev=None, requires=("state",)) for i in range(n)]


def selection(**kw):
    return Selection(products=(ACS5,), levels=((ACS5, COUNTY),), **kw)


# --------------------------------------------------------------------------
# A selection has a query's limits
# --------------------------------------------------------------------------


def test_a_selection_document_with_too_many_clauses_is_refused_when_read():
    doc = selection(groups=((ACS5, "B01001"),), request="groups", scope=(Clause(where={"state": "10"}),)).to_json()
    doc["scope"] = doc["scope"] * (Q.MAX_CLAUSES + 1)
    with pytest.raises(QueryFileError) as info:
        Selection.from_json(doc)
    assert "query.too_large" in codes_of(info.value)


def test_a_selection_document_with_a_malformed_name_is_refused_when_read():
    doc = selection(groups=((ACS5, "B01001"),), request="groups").to_json()
    doc["groups"][0]["name"] = "B01001; drop"
    with pytest.raises(QueryFileError) as info:
        Selection.from_json(doc)
    assert codes_of(info.value) == ["query.bad_name"]


def test_a_selection_has_the_limits_of_a_query():
    # a clause too large to read is refused as it is made
    with pytest.raises(QueryError) as info:
        Clause(where={"county": [f"{i:05d}" for i in range(Q.MAX_CODES_PER_CLAUSE + 1)]})
    assert codes_of(info.value) == ["query.too_large"] and info.value.issues[0].path == ("county",)
    many = tuple((ACS5, f"V{i}") for i in range(Q.MAX_NAMES + 1))
    with pytest.raises(QueryError) as info:
        selection(variables=many, request="variables")
    assert "query.too_large" in codes_of(info.value)


def test_a_selection_document_has_the_size_limit_of_a_query(monkeypatch):
    monkeypatch.setattr(Q, "MAX_JSON_BYTES", 400)
    with pytest.raises(QueryError) as info:
        selection(variables=tuple((ACS5, f"VARIABLE_{i}") for i in range(30)), request="variables")
    assert codes_of(info.value) == ["query.too_large"]


# --------------------------------------------------------------------------
# Count before building
# --------------------------------------------------------------------------


def test_compile_counts_targets_before_making_any(monkeypatch):
    s = Selection(products=(ACS5,), levels=tuple((ACS5, lv) for lv in levels(30)),
                  groups=tuple((ACS5, f"G{i}") for i in range(30)), request="groups", scope=(Clause(where={"state": "10"}),))
    assert s.count_targets() == 900

    def no_targets(**kw):
        raise AssertionError("a target was made before counting")

    monkeypatch.setattr(S, "Target", no_targets)
    with pytest.raises(QueryError) as info:
        s.compile()
    assert codes_of(info.value) == ["query.too_large"] and "900" in str(info.value)


def test_is_editable_answers_false_instead_of_raising():
    # 300 targets, each a different level and group: as a selection that is
    # 300 x 300 combinations, far past the limit on targets.
    q = query(*(target(level=lv, group=f"G{i}") for i, lv in enumerate(levels(300))), scope=(Clause(where={"state": "10"}),))
    assert is_editable(q) is False
    assert is_editable("not a query") is False
    with pytest.raises(E.SelectionError) as info:
        selection_from_query(q)
    assert codes_of(info.value) == ["selection.not_editable"]


# --------------------------------------------------------------------------
# Bounded problem lists; mappings measured as they are walked
# --------------------------------------------------------------------------


def test_a_reader_stops_listing_problems_and_counts_the_rest():
    doc = query().to_json()
    doc["targets"] = [{"product": {"dataset": "BAD", "vintage": 1}, "level": doc["targets"][0]["level"],
                       "measures": doc["targets"][0]["measures"]}] * 500
    with pytest.raises(QueryFileError) as info:
        Query.from_json(doc)
    issues = info.value.issues
    assert len(issues) == E.MAX_ISSUES + 1
    assert E.omitted_count(issues[-1]) == 1000 - E.MAX_ISSUES and "not listed" in issues[-1].message


def test_constructors_stop_listing_problems_too():
    with pytest.raises(QueryError) as info:
        Clause(where={"county": [f"bad code {i}!" for i in range(5000)]})
    assert len(info.value.issues) == E.MAX_ISSUES + 1 and E.omitted_count(info.value.issues[-1]) == 5000 - E.MAX_ISSUES


class CountingList(list):
    visited = 0

    def __iter__(self):
        for item in super().__iter__():
            CountingList.visited += 1
            yield item


def test_a_large_mapping_is_refused_without_being_serialised(monkeypatch):
    def no_dumps(*a, **k):
        raise AssertionError("serialised")

    monkeypatch.setattr(J.json, "dumps", no_dumps)
    CountingList.visited = 0
    huge = {"schema": 1, "items": CountingList(["x" * 100] * 1_000_000)}
    with pytest.raises(QueryFileError) as info:
        load_document(huge, limit_bytes=10_000, what="query")
    assert codes_of(info.value) == ["query.too_large"] and CountingList.visited < 200
    assert load_document({"a": (1, 2.5, None, True, "é")}, limit_bytes=100, what="x") == {"a": [1, 2.5, None, True, "é"]}


@pytest.mark.parametrize(
    "value",
    [{1: "a"}, {"a": float("nan")}, {"a": object()}, {"a": b"x"}, {"a": 10**5000}, {"a": "\ud800"}, {"\ud800": 1}],
)
def test_a_mapping_of_anything_but_plain_json_is_refused(value):
    with pytest.raises(QueryFileError):
        load_document(value, limit_bytes=10**6, what="x")


def test_a_mapping_that_refers_to_itself_is_refused():
    loop = {}
    loop["self"] = [loop]
    with pytest.raises(QueryFileError):
        load_document(loop, limit_bytes=10**9, what="x")


# --------------------------------------------------------------------------
# Construction and reading agree
# --------------------------------------------------------------------------


@pytest.mark.parametrize("schema", [1.0, True, "1"])
def test_a_schema_is_a_whole_number_for_constructors_as_for_readers(schema):
    with pytest.raises(QueryError):
        Selection(schema=schema)
    with pytest.raises(QueryError):
        Query(schema=schema, targets=(target(),), scope=(Clause(where={"state": "10"}),))
    for doc in (Selection().to_json(), query().to_json()):
        doc["schema"] = schema
        with pytest.raises(QueryFileError):
            (Selection if "years" in doc else Query).from_json(doc)


@pytest.mark.parametrize("name", ["state\u200b", "state\x85", "\u00a0state", "st\ud800ate", "line\u2028break"])
def test_level_names_are_printable_as_documented(name):
    with pytest.raises(QueryError):
        LevelRef(name=name)
    doc = query().to_json()
    doc["targets"][0]["level"]["name"] = name
    with pytest.raises(QueryFileError):
        Query.from_json(json.dumps(doc))


def test_text_that_cannot_be_written_is_refused_by_constructors():
    with pytest.raises(ValueError):
        Column(index=0, name="X\ud800")
    with pytest.raises(ValueError):
        Column(index=0, name="X", value_labels={"1": "\udcff"})
    with pytest.raises(QueryFileError):
        Column.from_json('{"index": 0, "name": "X\\ud800"}')


def test_issues_keep_their_text_writable_and_small():
    issue = Issue(code="query.bad_value", message="m\ud800" + "x" * 20_000, path=("a\ud800",) * 40, value="\udcff")
    assert len(issue.message) == E.MESSAGE_LIMIT and len(issue.path) == E.PATH_LIMIT
    back = Issue.from_json(json.dumps(issue.to_json()))
    assert back == issue


def test_a_column_too_large_to_read_back_cannot_be_built(monkeypatch):
    monkeypatch.setattr(R, "MAX_RECORD_JSON_BYTES", 2_000)
    monkeypatch.setattr(R, "_RECORD_JSON_BYTES", 2_000)
    small = Column(index=0, name="A", value_labels={str(i): "x" for i in range(20)})
    assert Column.from_json(small.to_json()) == small
    with pytest.raises(ValueError):
        Column(index=0, name="A", value_labels={str(i): "label " * 5 for i in range(200)})


def test_a_time_too_large_for_a_float_is_refused_both_ways():
    with pytest.raises(ValueError):
        Attempt(n=1, at=10**400, seconds=0, outcome="ok")
    doc = Attempt(n=1, at=0.0, seconds=0.0, outcome="ok").to_json()
    doc["at"] = 10**400
    from cendat.contracts.coverage import read_attempt
    from cendat.contracts.query import read_part

    with pytest.raises(QueryFileError):
        read_part(read_attempt, doc, ())


@pytest.mark.parametrize(
    "geojson",
    ["null", '{"type": "Point"}', '{"type": "Point", "coordinates": [1]}', "{", '{"type": "Point", "coordinates": [1, 2]}',
     '{"type": "GeometryCollection", "geometries": [{"type": "Point", "coordinates": [1.5, 2]}]}',
     '{"type": "Polygon", "coordinates": [[]]}', '{"type": "Polygon", "coordinates": [[[0, 0]]]}',
     '{"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1]]]}', '{"type": ["Polygon"], "coordinates": []}'],
)
def test_a_feature_holds_a_boundary(geojson):
    with pytest.raises(ValueError):
        Feature(geoid="1", geojson=geojson, bounds=(0, 0, 1, 1))
    good = '{"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]]]}'
    assert Feature(geoid="1", geojson=good, bounds=(0, 0, 1, 1)).geometry()["type"] == "MultiPolygon"


def test_options_are_required_and_a_whole_selection_round_trips():
    s = selection(groups=((ACS5, "B01001"),), request="groups", options=Options(names=True))
    assert Selection.from_json(json.dumps(s.to_json())) == s
    for key in s.to_json():
        doc = s.to_json()
        doc.pop(key)
        with pytest.raises(QueryFileError) as info:
            Selection.from_json(doc)
        assert codes_of(info.value) == ["file.missing_field"]


def test_filter_documents_from_constructors_read_back():
    f = Filter(conditions=())
    assert Filter.from_json(f.to_json()) == f


def test_a_partition_may_leave_out_only_what_it_writes_when_set():
    from cendat.contracts import ALL, Partition
    from cendat.contracts.plan import _read_partition
    from cendat.contracts.query import read_part

    p = Partition(id="p000001.1", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL, split_from="p000001",
                  excluding=(("10", "003"),), found_by="w000002")
    doc = p.to_json()
    assert read_part(_read_partition, doc, ()) == p
    for key in doc:
        short = dict(doc)
        short.pop(key)
        if key in ("found_by", "excluding"):
            read_part(_read_partition, short, ())
        else:
            with pytest.raises(QueryFileError) as info:
                read_part(_read_partition, short, ())
            assert codes_of(info.value) == ["file.missing_field"]
