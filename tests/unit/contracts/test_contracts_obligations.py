"""What a query owes, computed from the query and the resolver's evidence:
the evidence refused when it cannot give it, and a ledger compared with it."""

from __future__ import annotations

import pytest

from cendat.contracts import (
    ALL,
    Attempt,
    Clause,
    Column,
    Expectation,
    FailureRecord,
    Group,
    Issue,
    LevelRef,
    ObligationError,
    Options,
    Partition,
    ProductRef,
    Query,
    QueryFileError,
    Request,
    Resolution,
    ResolutionListing,
    Target,
    Variables,
    Work,
    WorkRecord,
    column_problems,
    obligation_problems,
    obligations,
)
from cendat.contracts.obligations import read_resolution
from cendat.contracts.query import read_part

ACS5 = ProductRef(dataset="acs/acs5", vintage=2023)
OTHER = ProductRef(dataset="acs/acs1", vintage=2023)
COUNTY = LevelRef(name="county", sumlev="050", requires=("state",))


def query(*clauses, measures=Variables(names=("A",)), options=Options(), targets=1):
    products = (ACS5, OTHER)[:targets]
    return Query(targets=tuple(Target(product=p, level=COUNTY, measures=measures) for p in products),
                 scope=clauses or (Clause(where={"state": "10"}),), options=options)


def evidence(**kw):
    base = dict(wildcards=(("state",),), unique_rows=(True,), geometry=(True,))
    base.update(kw)
    return Resolution(**base)


def lookup(wid, pids, level, path, state="answered", found=("10",), product=ACS5):
    request = Request(endpoint="data", product=product, get=("NAME",), for_=(level, ALL), in_=tuple((n, (c,)) for n, c in path))
    work = Work(id=wid, kind="lookup", partitions=tuple(pids), request=request, expects=Expectation(path=path))
    failure = FailureRecord(stage="discovery", kind="lookup_failed", reason="r", work_id=wid) if state == "failed" else None
    outcome = {"answered": "ok", "empty": "empty"}.get(state, "fatal")
    return WorkRecord(work=work, state=state, attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome=outcome,
                                                                 kind=None if outcome in ("ok", "empty") else "server_error"),),
                      found=found if state == "answered" else (), failure=failure)


def data(wid, p, *, product=ACS5, level="county", target_partitions=None):
    request = Request(endpoint="data", product=product, get=("A",), for_=(level, p.codes),
                      in_=tuple((n, ALL if c is ALL else (c,)) for n, c in p.path))
    work = Work(id=wid, kind="data", partitions=target_partitions or (p.id,), request=request,
                expects=Expectation(path=p.path, codes=p.codes))
    return WorkRecord(work=work, state="answered", attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome="ok"),))


ROOT = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=ALL)


# -- the evidence ---------------------------------------------------------------


@pytest.mark.parametrize("kw", [
    dict(level="county", outcome="empty", found=("01",), work="w000001"),
    dict(level="county", outcome="unlistable"),
    dict(level="county", outcome="found", found=("01",)),
    dict(level="county", outcome="unlistable", reason="not.a.code"),
    dict(level="county", path=(("state", ALL),), outcome="failed", work="w000001"),
])
def test_a_listing_that_breaks_its_own_rules_cannot_be_built(kw):
    with pytest.raises(ValueError):
        ResolutionListing(target=0, **kw)


def test_resolution_evidence_is_checked_when_built_and_read():
    with pytest.raises(ValueError):
        Resolution(wildcards=(("not a level name!" * 30,),))
    with pytest.raises(ValueError):
        Resolution(unique_rows=("yes",))
    with pytest.raises(ValueError):
        Resolution(identifiers=(("POP",),))
    with pytest.raises(ValueError):
        twice = ResolutionListing(target=0, level="state", outcome="failed", work="w000001")
        Resolution(wildcards=((),), listings=(twice, twice))
    good = evidence(listings=(ResolutionListing(target=0, level="state", outcome="found", found=("10",), work="w000001"),),
                    members=(None,), attributes=((),), identifiers=(("NAME",),))
    assert read_part(read_resolution, good.to_json(), ()) == good
    bad = good.to_json()
    bad["listings"][0]["path"] = ["state"]
    with pytest.raises(QueryFileError):
        read_part(read_resolution, bad, ())
    with pytest.raises(QueryFileError):
        read_part(read_resolution, [], ())


@pytest.mark.parametrize("make, words", [
    (lambda: obligations(query(), evidence(wildcards=(("tract",),))), "do not fit its level"),
    (lambda: obligations(query(), evidence(unique_rows=(True, False))), "unique_rows"),
    (lambda: obligations(query(), evidence(members=(None, None))), "members"),
    (lambda: obligations(query(), evidence(wildcards=(("state",), ("state",)))), "describes 2 targets"),
    (lambda: obligations(query(Clause(where={"county": "003"})), evidence()), "no record of listing state under the whole nation"),
    (lambda: obligations(query(), evidence(), budget=0), "more than 0"),
    (lambda: obligations(query(), evidence(listings=(ResolutionListing(target=0, level="state", outcome="failed", work="w000001"),))),
     "does not make"),
    (lambda: obligations(query(), evidence(members=(("A",),), attributes=((),))), "group members"),
    (lambda: obligations(query(options=Options(names=True)), evidence(members=(None,), attributes=((),), identifiers=(("GEO_ID",),))),
     "did not offer"),
])
def test_evidence_that_cannot_give_what_is_owed_is_refused(make, words):
    with pytest.raises(ObligationError, match=words):
        make()


def test_obligations_take_a_query_and_its_evidence():
    with pytest.raises(TypeError):
        obligations("not a query", evidence())
    owed = obligations(query(), evidence(members=(None,), attributes=((),), identifiers=(("NAME", "GEO_ID"),)))
    assert owed.roots_of(0) == owed.roots and owed.columns == ((("A", None), ("state", None), ("county", None)),)


# -- a ledger against the computation ---------------------------------------------


def test_a_ledger_without_the_owed_root_or_with_a_request_for_elsewhere_is_reported():
    owed = obligations(query(), evidence())
    assert obligation_problems(owed, [ROOT], [data("w000001", ROOT)]) == ()
    assert any("which the ledger does not hold" in m for m in obligation_problems(owed, [], []))
    problems = "\n".join(obligation_problems(owed, [ROOT], [data("w000001", ROOT, product=OTHER), data("w000002", ROOT, level="tract")]))
    assert "asks acs/acs1@2023 for target 0" in problems and "asks for tract, not county" in problems
    listed = lookup("w000003", ("p000001",), "tract", (("state", "10"),))
    assert any("is not a parent of county" in m for m in obligation_problems(owed, [ROOT], [listed]))
    stray = Partition(id="p000002", target=3, clauses=(0,), path=(("state", "44"),), codes=ALL)
    assert any("which the query does not have" in m for m in obligation_problems(owed, [ROOT, stray], [data("w000004", stray)]))


def test_work_serving_two_targets_is_reported():
    owed = obligations(query(targets=2), evidence(wildcards=(("state",), ("state",)), unique_rows=(), geometry=()))
    second = Partition(id="p000002", target=1, clauses=(0,), path=(("state", "10"),), codes=ALL)
    both = data("w000001", ROOT, target_partitions=("p000001", "p000002"))
    assert any("more than one target" in m for m in obligation_problems(owed, [ROOT, second], [both]))


def test_the_resolvers_listings_must_be_the_lookups_on_record():
    q = query(Clause(where={"county": "003"}))
    listing = ResolutionListing(target=0, level="state", outcome="found", found=("10",), work="w000001")
    owed = obligations(q, evidence(listings=(listing,)))
    roots = list(owed.roots)
    record = lookup("w000001", [p.id for p in roots], "state", ())
    assert not [m for m in obligation_problems(owed, roots, [record]) if "listing" in m]
    assert any("not a lookup on record" in m for m in obligation_problems(owed, roots, []))
    other = lookup("w000001", [p.id for p in roots], "state", (), product=OTHER)
    assert any("asked for something else" in m for m in obligation_problems(owed, roots, [other]))
    failed = lookup("w000001", [p.id for p in roots], "state", (), state="failed")
    assert any("came to found" in m for m in obligation_problems(owed, roots, [failed]))


def test_a_result_that_did_not_finish_resolving_settles_nothing():
    owed = obligations(query(), Resolution())
    placeholder = Partition(id="p000001", target=0, clauses=(0,), path=(), codes=ALL, state="unresolved",
                            reason=Issue(code="failure.cancelled", message="x"))
    assert owed.roots == () and obligation_problems(owed, [placeholder], []) == ()
    problems = "\n".join(obligation_problems(owed, [ROOT], [data("w000001", ROOT)]))
    assert "settles nothing" in problems and "made only lookups" in problems
    assert any("one partition per target" in m for m in obligation_problems(owed, [], []))


# -- columns ---------------------------------------------------------------------


def test_a_groups_columns_are_its_members_in_order_with_roles_from_their_names():
    q = query(measures=Group(name="B01001"), options=Options(geometry=True))
    columns = (Column(index=0, name="B01001_001E", role="measure"), Column(index=1, name="NAME", role="name"),
               Column(index=2, name="GEO_ID", role="geoid", added_for="geometry"),
               Column(index=3, name="state", role="geography"), Column(index=4, name="county", role="geography"))
    assert column_problems(q, 0, columns) == []
    wrong = columns[:1] + (Column(index=1, name="NAME", role="measure"),) + columns[2:]
    assert any("has the role 'measure'" in m for m in column_problems(q, 0, wrong))
    owed = (("B01001_001E", None), ("NAME", None), ("GEO_ID", "geometry"), ("state", None), ("county", None))
    assert column_problems(q, 0, columns, owed) == []
    assert column_problems(q, 0, columns, owed[1:]) and column_problems(q, 0, None) == []
    numbered = (Column(index=1, name="B01001_001E", role="measure"),) + columns[1:]
    assert any("numbered" in m for m in column_problems(q, 0, numbered))
    unmarked = columns[:2] + (Column(index=2, name="GEO_ID", role="geoid"),) + columns[3:]
    assert any("marked as fetched" in m for m in column_problems(q, 0, unmarked, owed))
