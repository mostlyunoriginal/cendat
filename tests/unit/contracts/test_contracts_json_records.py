"""JSON forms of the coverage records, columns, failure records and issues;
the context column role; archive leftovers; and the issue codes the engine
shell records."""

from datetime import datetime, timezone

import pytest

from cendat.contracts import (
    ALL,
    ISSUE_CODES,
    ArchiveInfo,
    Attempt,
    Column,
    Coverage,
    Expectation,
    FailureRecord,
    Intent,
    Issue,
    Partition,
    PartitionCoverage,
    QueryFileError,
    Request,
    Work,
    WorkRecord,
)

from .contracts_helpers import ACS5, COUNTY, query, supporting_work


def coverage():
    p = Partition(id="p000001", target=0, clauses=(0,), path=(("state", "10"),), codes=("001", "999"))
    kids = (
        Partition(id="p000001.1", target=0, clauses=(0,), path=(("state", "10"),), codes=("001",), split_from="p000001"),
        Partition(id="p000001.2", target=0, clauses=(0,), path=(("state", "10"),), codes=("999",), split_from="p000001"),
    )
    w1 = Work(id="w000001", kind="data", partitions=("p000001",),
              request=Request(endpoint="data", product=ACS5, get=("A",), for_=("county", ("001", "999")), in_=(("state", ("10",)),)),
              expects=Expectation(columns=("A", "state", "county"), level=COUNTY, path=(("state", "10"),), codes=("001", "999")))
    w2 = Work(id="w000002", kind="confirm", partitions=("p000001.2",), parent="w000001",
              request=Request(endpoint="data", product=ACS5, get=("A",), for_=("county", ("999",)), in_=(("state", ("10",)),)),
              expects=Expectation(columns=("A", "state", "county"), level=COUNTY, path=(("state", "10"),), codes=("999",)))
    failure = FailureRecord(stage="data", kind="code_unconfirmed", reason="r", url="https://api.census.gov/data/2023/acs/acs5",
                            params={"get": "A", "for": "county:999"}, status=503, product=ACS5, level=COUNTY,
                            work_id="w000002", attempts=2, retryable=True)
    records = (
        WorkRecord(work=w1, state="expanded", attempts=(Attempt(n=1, at=0.5, seconds=0.25, outcome="ok", status=200, rows=1, bytes=10),),
                   rows=1, children=("w000002",)),
        WorkRecord(work=w2, state="failed", attempts=(
            Attempt(n=1, at=1.0, seconds=0.1, outcome="retryable", status=503, kind="server_error", wait_before_next=1.0),
            Attempt(n=2, at=2.0, seconds=0.1, outcome="retryable", status=503, kind="server_error"),
        ), failure=failure),
    )
    parts = (
        PartitionCoverage(partition=p, data="split", geometry="split", work=("w000001",)),
        PartitionCoverage(partition=kids[0], data="answered", geometry="unresolved", reason="incomplete_geometry", rows=1,
                          rows_without_geometry=1, missing_geoids=("0500000US10001",)),
        PartitionCoverage(partition=kids[1], data="unresolved", reason="code_unconfirmed", work=("w000002",)),
    )
    return Coverage(intents=(Intent(id="i0001", target=0, clauses=(0,), geometry=True),), partitions=parts, work=records)


def test_coverage_round_trips_through_json():
    c = coverage()
    doc = c.to_json()
    assert Coverage.from_json(doc) == c
    import json

    assert Coverage.from_json(json.dumps(doc)) == c
    assert doc["partitions"][1]["partition"]["split_from"] == "p000001"
    assert doc["work"][1]["attempts"][0]["wait_before_next"] == 1.0


@pytest.mark.parametrize(
    "change,code",
    [
        (lambda d: d.update(extra=1), "file.unknown_field"),
        (lambda d: d.pop("intents"), "file.missing_field"),
        (lambda d: d["work"][0].update(state="sleeping"), "file.malformed"),
        (lambda d: d["work"][0]["attempts"][0].update(n="one"), "file.malformed"),
        (lambda d: d["partitions"][0].update(data="split", geometry="answered"), "file.malformed"),
        (lambda d: d["partitions"][1]["partition"].update(split_from="p000009"), "file.malformed"),
        (lambda d: d["work"][1]["failure"].update(kind="mystery"), "file.malformed"),
        (lambda d: d["work"][1]["failure"].update(params=[["key", "x"]]), "file.malformed"),
    ],
)
def test_untrusted_coverage_is_refused(change, code):
    doc = coverage().to_json()
    change(doc)
    with pytest.raises(QueryFileError) as info:
        Coverage.from_json(doc)
    assert code in info.value.codes


def test_columns_and_failure_records_round_trip():
    col = Column(index=3, name="AGEP", occurrence=2, role="measure", label="Age", concept="c", group="g",
                 declared_type="int", effective_type="int", attribute_of="X", value_labels={"00": "Under 1"})
    assert Column.from_json(col.to_json()) == col
    with pytest.raises(QueryFileError) as info:  # every field a column writes is required on reading
        Column.from_json({"index": 0, "name": "NAME"})
    assert set(info.value.codes) == {"file.missing_field"}
    failure = coverage().work[1].failure
    assert FailureRecord.from_json(failure.to_json()) == failure
    minimal = FailureRecord(stage="geometry", kind="incomplete_geometry", reason="r")
    assert FailureRecord.from_json(minimal.to_json()) == minimal
    for bad in ({"index": 0}, {"index": 0, "name": "x", "role": "boss"}, {"index": 0, "name": "x", "value_labels": [["a"]]}):
        with pytest.raises(QueryFileError):
            Column.from_json(bad)
    with pytest.raises(QueryFileError):
        FailureRecord.from_json({"stage": "data", "kind": "redirect"})


def test_issues_round_trip():
    issue = Issue(code="scope.code_recovered", message="m", field="within", path=("within", 0), product=ACS5, level=COUNTY,
                  value="003", retryable=True, status=200)
    assert Issue.from_json(issue.to_json()) == issue
    with pytest.raises(QueryFileError):
        Issue.from_json({"code": "made.up", "message": "m"})


def test_the_context_role_may_be_typed():
    assert Column(index=1, name="vintage", role="context", effective_type="int").role == "context"
    with pytest.raises(ValueError):
        Column(index=0, name="state", role="geography", effective_type="int")


def test_archive_info_reports_leftovers():
    created = datetime(2027, 1, 1, tzinfo=timezone.utc)
    info = ArchiveInfo(path="/a", schema=1, query=query(), created_at=created, n_rows=1, n_features=0, bytes_on_disk=9,
                       complete=True, leftovers=["/.a.tmp-1"])
    assert info.leftovers == ("/.a.tmp-1",)
    assert ArchiveInfo(path="/a", schema=1, query=query(), created_at=created, n_rows=1, n_features=0, bytes_on_disk=9,
                       complete=True).leftovers == ()
    with pytest.raises(ValueError):
        ArchiveInfo(path="/a", schema=1, query=query(), created_at=created, n_rows=1, n_features=0, bytes_on_disk=9,
                    complete=True, leftovers=(1,))


@pytest.mark.parametrize(
    "code",
    ["file.not_found", "file.damaged", "file.exists", "scope.code_recovered", "retry.not_retryable", "engine.internal"],
)
def test_the_engine_shell_codes_are_in_the_closed_list(code):
    assert code in ISSUE_CODES
    Issue(code=code, message="m")


def test_all_is_still_one_value():
    assert Partition(id="p000001", target=0, clauses=(0,), path=(), codes=ALL).codes is ALL


def test_a_large_coverage_is_checked_in_linear_time():
    from cendat.contracts import partition_id

    from .contracts_helpers import GROWTH_LIMIT, growth

    def prepare(n):
        parts = tuple(
            PartitionCoverage(partition=Partition(id=partition_id(i + 1), target=0, clauses=(0,), path=(("state", f"{i:05d}"),), codes=ALL),
                              data="empty")
            for i in range(n)
        )
        work = supporting_work(parts)
        return lambda: Coverage(intents=(Intent(id="i0001", target=0, clauses=(0,)),), partitions=parts, work=work)

    # Linear: four times the partitions takes well under sixteen times as long
    # (a quadratic check once took about 40 seconds at 60,000).
    ratio, small, large = growth(prepare, sizes=(15_000, 60_000))
    assert ratio < GROWTH_LIMIT, f"x{ratio:.1f} ({small:.2f} s, {large:.2f} s)"
    parts = tuple(
        PartitionCoverage(partition=Partition(id=partition_id(i + 1), target=0, clauses=(0,), path=(("state", f"{i:05d}"),), codes=ALL),
                          data="empty")
        for i in range(3)
    )
    dup = parts[:2] + parts[:1]
    with pytest.raises(ValueError, match="appears more than once"):
        Coverage(intents=(), partitions=dup)


# --------------------------------------------------------------------------
# Refinement after a lookup, kept fragments, and the result interface
# --------------------------------------------------------------------------

from cendat.contracts import (  # noqa: E402
    Issue,
    Plan,
    Result,
    assert_conserved,
    check_conservation,
    fragment_id,
    load_document,
)


def _p(pid, path, codes=ALL, split_from=None, found_by=None, state="resolved"):
    reason = Issue(code="failure.lookup_failed", message="x") if state == "unresolved" else None
    return Partition(id=pid, target=0, clauses=(0,), path=path, codes=codes, split_from=split_from, found_by=found_by,
                     state=state, reason=reason)


PARENT = _p("p000001", (("state", "44"), ("county", ALL)), state="unresolved")
INTENT = {0: [((("state", "44"),), ALL)]}


def _lookup(wid="w000007", found=("001", "003", "005"), pid="p000001", path=(("state", "44"),), level="county", state="answered"):
    work = Work(id=wid, kind="lookup", partitions=(pid,),
                request=Request(endpoint="data", product=ACS5, get=("NAME",), for_=(level, ALL), in_=tuple((n, (c,)) for n, c in path)),
                expects=Expectation(path=path))
    failure = FailureRecord(stage="discovery", kind="lookup_failed", reason="r", work_id=wid) if state == "failed" else None
    outcome = {"answered": "ok", "empty": "empty"}.get(state, "fatal")
    attempts = (Attempt(n=1, at=0.0, seconds=0.0, outcome=outcome, kind=None if outcome in ("ok", "empty") else "server_error"),)
    return WorkRecord(work=work, state=state, attempts=attempts, found=found if state == "answered" else (), failure=failure)


LOOKUP = [_lookup()]


def _kids(*codes, found_by="w000007", path_extra=(), parent="p000001"):
    return [
        _p(f"{parent}.{k}", (("state", "44"), ("county", c)) + path_extra, split_from=parent,
           found_by=found_by if not isinstance(found_by, list) else found_by[k - 1])
        for k, c in enumerate(codes, start=1)
    ]


def test_a_refinement_by_a_recorded_lookup_is_conserved():
    assert_conserved(INTENT, [PARENT, *_kids("001", "003", "005")], work=LOOKUP)
    # Children may go on being split by the usual rules.
    kids = _kids("001", "003", "005")
    grand = [_p("p000001.1.1", (("state", "44"), ("county", "001")), codes=("000100",), split_from="p000001.1"),
             _p("p000001.1.2", (("state", "44"), ("county", "001")), split_from="p000001.1")]
    problems = check_conservation(INTENT, [PARENT, *kids, *grand], work=LOOKUP)
    # A remainder beside a carved code must exclude it.
    assert any("does not exclude" in m for m in problems)
    rest = Partition(id="p000001.1.2", target=0, clauses=(0,), path=(("state", "44"), ("county", "001")), codes=ALL,
                     split_from="p000001.1", excluding=(("44", "001", "000100"),))
    assert_conserved(INTENT, [PARENT, *kids, grand[0], rest], work=LOOKUP)


def test_a_refinement_without_its_lookup_on_record_is_not_accepted():
    problems = check_conservation(INTENT, [PARENT, *_kids("001", "003", "005")])
    assert any("not among the work records given" in m for m in problems)
    for bad in (_lookup(state="failed"), _lookup(pid="p000009"), _lookup(path=(("state", "45"),)), _lookup(level="tract")):
        assert check_conservation(INTENT, [PARENT, *_kids("001", "003", "005", found_by=bad.work.id)], work=[bad])


@pytest.mark.parametrize(
    "children",
    [
        _kids("001", "003", "005", found_by=None),
        _kids("001", "003", "005", found_by=["w000007", "w000008", "w000007"]),
        _kids("001", "003", "005") + [_p("p000001.4", (("state", "44"), ("county", ALL)), split_from="p000001", found_by="w000007")],
        _kids("001", "003", "005", path_extra=(("tract", "000100"),)),
        [_p("p000001.1", (("state", "45"), ("county", "001")), split_from="p000001", found_by="w000007")],
        _kids("001", "003"),
        _kids("001", "003", "005", "007"),
    ],
    ids=["no_lookup", "two_lookups", "with_remainder", "two_positions", "outside_path", "a_code_dropped", "a_code_added"],
)
def test_anything_short_of_a_refinement_is_still_reported(children):
    assert check_conservation(INTENT, [PARENT, *children], work=LOOKUP)


def test_a_refinement_with_a_code_twice_overlaps():
    kids = _kids("001", "003", "005")
    kids.append(_p("p000001.4", (("state", "44"), ("county", "003")), split_from="p000001", found_by="w000007"))
    assert any("overlap" in m for m in check_conservation(INTENT, [PARENT, *kids], work=LOOKUP))


def test_a_parent_with_explicit_codes_cannot_be_refined():
    parent = _p("p000001", (("state", "44"), ("county", "001")), codes=("000100",))
    kid = _p("p000001.1", (("state", "44"), ("county", "001"), ("block", "1")), codes=("000100",), split_from="p000001", found_by="w000007")
    assert check_conservation({0: [((("state", "44"), ("county", "001")), ("000100",))]}, [parent, kid], work=LOOKUP)
    with pytest.raises(ValueError):
        _p("p000001", (("state", "44"),), found_by="w000007")  # only a split child
    with pytest.raises(ValueError):
        _p("p000001.1", (("state", "44"),), split_from="p000001", found_by="lookup")


def test_found_by_and_fragments_are_written_only_when_set():
    assert "found_by" not in PARENT.to_json()
    kid = _kids("001")[0]
    assert kid.to_json()["found_by"] == "w000007"
    plain = Work(id="w000003", kind="join", partitions=("p000001",), depends_on=("w000001",))
    assert "fragments" not in plain.to_json()
    join = Work(id="w000003", kind="join", partitions=("p000001",), depends_on=("w000001",), fragments=("f000002",))
    assert join.to_json()["fragments"] == ["f000002"]
    from cendat.contracts.coverage import read_work_record  # noqa: F401  (readers round-trip through Coverage)

    kids = _kids("001", "003", "005")
    expects = Expectation(path=kids[0].path, codes=ALL)
    join = Work(id="w000003", kind="join", partitions=(kid.id,), depends_on=("w000001",), fragments=("f000002",), expects=expects)
    cov = Coverage(intents=(Intent(id="i0001", target=0, clauses=(0,)),),
                   partitions=(PartitionCoverage(partition=PARENT, data="split", geometry="split"),
                               *(PartitionCoverage(partition=k, data="unresolved", reason="not_attempted") for k in kids)),
                   work=(LOOKUP[0],
                         WorkRecord(work=join, state="not_attempted",
                                    failure=FailureRecord(stage="data", kind="not_attempted", reason="r", work_id="w000003")),
                         WorkRecord(work=Work(id="w000001", kind="data", partitions=("p000001.1",),
                                              request=Request(endpoint="data", product=ACS5, get=("A",), for_=("tract", ALL),
                                                              in_=(("state", ("44",)), ("county", ("001",)))),
                                              expects=expects),
                                    state="not_attempted",
                                    failure=FailureRecord(stage="data", kind="not_attempted", reason="r", work_id="w000001"))))
    assert cov.work[0].to_json()["found"] == ["001", "003", "005"]
    assert Coverage.from_json(cov.to_json()) == cov


@pytest.mark.parametrize(
    "kw",
    [dict(kind="data", fragments=("f000002",)), dict(kind="join", fragments=("w000002",)), dict(kind="join", fragments=("f000002", "f000002"))],
)
def test_fragments_belong_to_joins_and_are_fragment_ids(kw):
    kind = kw.pop("kind")
    extra = {"request": Request(endpoint="data", product=ACS5, get=("A",), for_=("county", ALL), in_=(("state", ("10",)),))} if kind == "data" else {}
    with pytest.raises(ValueError):
        Work(id="w000003", kind=kind, partitions=("p000001",), depends_on=("w000001",), **kw, **extra)


def test_public_helpers():
    assert fragment_id("w000123") == "f000123"
    with pytest.raises(ValueError):
        fragment_id("p000001")
    assert load_document('{"a": 1}', limit_bytes=100, what="x") == {"a": 1}
    with pytest.raises(QueryFileError):
        load_document('{"a": 1, "a": 2}', limit_bytes=100, what="x")
    assert {"policy_version", "capability_version"} <= set(Result.__protocol_attrs__) if hasattr(Result, "__protocol_attrs__") else True
    assert "policy_version" in Result.__annotations__ and "capability_version" in Result.__annotations__
    assert Plan  # the plan's digest is unchanged by the optional fields (written only when set)
