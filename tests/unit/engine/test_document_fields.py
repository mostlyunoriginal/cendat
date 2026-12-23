"""Which fields each document type requires on reading: every field its
writer always writes is required, and only the fields written when they
are set may be left out. Checked on documents the reference engine makes."""

import json

import pytest

from cendat.contracts import Column, Coverage, FailureRecord, Filter, Issue, Plan, Query, QueryFileError, Selection, parse_where
from cendat.contracts.selection import selection_from_query
from cendat.testing import Fatal, ReferenceEngine, Retryable, Scenario, county_case, tract_case, wide_case

#: Object fields written only when they are set, and so optional on reading:
#: a work record's ``found`` and ``run``, a coverage's ``discoveries``, a
#: listing's ``evidence`` and ``history``, a work item's ``fragments``, a view
#: column's ``conflicts``, a failure's ``cause``, ``target_index`` and
#: ``partition_ids``, a column's ``added_for`` and a TIGERweb query's
#: ``out_fields``. No other field of any document may be left out.
OPTIONAL = {"found", "run", "discoveries", "evidence", "history", "fragments", "conflicts", "cause", "target_index",
            "partition_ids", "added_for", "out_fields"}
#: A listing of a walk (an entry of a coverage's ``discoveries``) always
#: writes the codes it found: there ``found`` is required.
REQUIRED_IN_LISTINGS = {"found"}


def _optional(key, path) -> bool:
    if "discoveries" in path and key in REQUIRED_IN_LISTINGS:
        return False
    return key in OPTIONAL


@pytest.fixture(scope="module")
def documents():
    from cendat.engine import Credential
    from cendat.testing import TEST_KEY

    case = county_case({"10": ["001", "003", "005"], "44": ["001", "003"]}, geometry=True,
                       codes={"10": ["001", "003", "999"], "44": ["001", "003"]})
    case.on("data", Fatal(), where={"state": "44"})
    wide = wide_case(60, {"10": ["001", "003"], "44": ["001"]})
    wide.on("data", Fatal(), where={"state": "44"}, chunk=2)
    again = county_case({"10": ["001", "003"]}, name="again")
    again.on("data", Retryable(), Retryable(), Retryable(), Retryable())
    tracts = tract_case()
    refused = tract_case("45", name="refused")
    refused.on("lookup", Fatal(kind="invalid_key", status=302))
    e = ReferenceEngine(Scenario(case, wide, again, tracts, refused), Credential(TEST_KEY))
    try:
        results = [e.start(c.query).result(timeout=10) for c in (case, wide, again, tracts, refused)]
        results.append(e.retry(results[2]).result(timeout=10))
        results.append(e.retry(results[1]).result(timeout=10))  # joins the kept fragments
        plan = e.plan(case.query)
    finally:
        e.close()
    view_column = Column(index=4, name="POP", conflicts=("label",))
    docs = [
        (Query, results[0].query.to_json()),
        (Selection, selection_from_query(results[0].query).to_json()),
        (Plan, plan.to_json()),
        (Filter, parse_where(["AGEP > 17", "`county subdivision` in ['1']"]).to_json()),
        (Column, view_column.to_json()),
    ]
    for r in results:
        docs.append((Coverage, r.coverage.to_json()))
        docs += [(FailureRecord, f.to_json()) for f in r.failures]
        docs += [(Issue, n.to_json()) for n in r.notices]
        docs += [(Column, c.to_json()) for s in r.sets for c in s.columns or ()]
    for r in results:
        r.close()
    return docs


def _objects(value, path=()):
    if isinstance(value, dict):
        if path[-1:] != ("where",):  # a clause's where maps level names to codes: data, not fields
            yield path, value
        for k, v in value.items():
            yield from _objects(v, path + (k,))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _objects(v, path + (i,))


def _dropped(document, path, key):
    doc = json.loads(json.dumps(document))
    target = doc
    for p in path:
        target = target[p]
    del target[key]
    return doc


def test_every_written_field_is_required_and_only_the_listed_ones_are_optional(documents):
    seen_optional = set()
    checked = 0
    for cls, document in documents:
        assert cls.from_json(document) is not None
        shapes = set()
        for path, obj in _objects(document):
            shape = (tuple(p for p in path if isinstance(p, str)), tuple(sorted(obj)))
            if shape in shapes:
                continue
            shapes.add(shape)
            for key in obj:
                doc = _dropped(document, path, key)
                if _optional(key, path) and not (cls is Plan and path == ()):
                    seen_optional.add(key)
                    # Never missing; but where it was evidence (a re-join's
                    # fragments, a lookup's codes found), the document
                    # without it may no longer be consistent.
                    try:
                        cls.from_json(doc)
                    except QueryFileError as error:
                        assert "file.missing_field" not in error.codes, (cls.__name__, path, key)
                    continue
                with pytest.raises(QueryFileError) as info:
                    cls.from_json(doc)
                if cls is Coverage and not path and key == "schema":
                    # The previous development format had no schema number.
                    assert info.value.codes == ("file.malformed",) and "development" in str(info.value)
                else:
                    assert "file.missing_field" in info.value.codes, (cls.__name__, path, key)
                checked += 1
    assert checked > 150
    # A join never names kept fragments now, so "fragments" is not written.
    assert seen_optional >= {"found", "run", "conflicts", "cause", "target_index", "partition_ids"}


def test_optional_fields_are_written_only_when_set(documents):
    for _cls, document in documents:
        for path, obj in _objects(document):
            for key in OPTIONAL & set(obj):
                if _optional(key, path):
                    assert obj[key] not in (None, [], ""), key
