"""What a result owes comes from its query; a ledger, or a saved file, is
evidence, never authority.

Each test here is a counterexample that once made a result say "complete"
with something missing, or let a saved result decide what a retry sends,
and the behavior that now prevents it: refused at load, fetched again,
reported as a problem, or left unresolved.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from cendat.contracts import (
    ALL,
    Attempt,
    Clause,
    ConversionError,
    Expectation,
    FailureRecord,
    Intent,
    Issue,
    Partition,
    PartitionCoverage,
    Progress,
    QueryFileError,
    Request,
    RunSettings,
    RunState,
    Work,
    WorkRecord,
    check_conservation,
)
from cendat.engine import Credential, load_result
from cendat.engine import ledger as L
from cendat.engine.archive import save_result
from cendat.engine.store import Segment, StoredSet
from cendat.testing import TEST_KEY, Drop, Fatal, ReferenceEngine, Rows, Scenario, county_case

from .fixtures.archives import make_golden_archives as G
from .helpers import ACS5

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "fixtures" / "archives"
RUN1, RUN2 = "r-0000000000000001", "r-0000000000000002"
INTENT = (Intent(id="i0001", target=0, clauses=(0,)),)


def part(pid, path=(("state", "10"),), codes=ALL, **kw):
    return Partition(id=pid, target=0, clauses=(0,), path=path, codes=codes, **kw)


def lookup(wid, pid, level, path, found, *, state="answered", in_=None, run=None):
    request = Request(endpoint="data", product=ACS5, get=("NAME",), for_=(level, ALL),
                      in_=in_ if in_ is not None else tuple((n, (c,)) for n, c in path))
    work = Work(id=wid, kind="lookup", partitions=(pid,), request=request, expects=Expectation(path=path))
    outcome = {"answered": "ok", "empty": "empty"}[state]
    return WorkRecord(work=work, state=state, attempts=(Attempt(n=1, at=0.0, seconds=0.0, outcome=outcome),),
                      found=tuple(found) if state == "answered" else (), run=run)


def data(wid, p, state, *, kind="data", depends_on=(), columns=(), run=None):
    request = None if kind == "join" else Request(endpoint="data", product=ACS5, get=("A",), for_=("county", p.codes),
                                                  in_=tuple((n, ALL if c is ALL else (c,)) for n, c in p.path))
    work = Work(id=wid, kind=kind, partitions=(p.id,), request=request, depends_on=tuple(depends_on),
                expects=Expectation(columns=tuple(columns), path=p.path, codes=p.codes))
    failure = None
    if state == "failed":
        failure = FailureRecord(stage="data", kind="server_error", reason="r", work_id=wid)
    attempts = () if kind == "join" else (
        Attempt(n=1, at=0.0, seconds=0.0, outcome="ok" if state == "answered" else "fatal",
                kind=None if state == "answered" else "server_error"),)
    return WorkRecord(work=work, state=state, attempts=attempts, failure=failure, run=run)


@pytest.fixture
def engines():
    made = []

    def build(*cases, **kw):
        e = ReferenceEngine(Scenario(*cases), Credential(TEST_KEY), **kw)
        made.append(e)
        return e

    yield build
    for e in made:
        e.close()


def rows_of(result, i=0):
    s = result.sets[i]
    return list(s.page(0, s.n_rows).rows) if s.columns is not None else []


# --------------------------------------------------------------------------
# What is owed: conservation compares with obligations, assertions apart
# --------------------------------------------------------------------------


def test_a_refinement_that_loses_an_independently_supplied_explicit_county_is_reported():
    p = part("p000001", path=(("state", ALL),))
    explicit = part("p000099", path=(("state", "44"),), codes=("003",))
    lk = lookup("w000001", p.id, "state", (), ("10",))
    kids = L.split_refined(p, lk)
    problems = check_conservation([[p, explicit]], [p, *kids], work=[lk])
    assert any("state=44 <target>=003" in m and "no root partition holds it" in m for m in problems), problems


def test_a_lookup_serving_a_partition_that_does_not_exist_is_evidence_of_nothing():
    only10 = part("p000001", path=(("state", "10"),))
    stray = lookup("w000001", "p999999", "state", (), ("10",))
    problems = check_conservation({0: [((("state", ALL),), ALL)]}, [only10], work=[stray])
    assert any("gap" in m for m in problems), problems


def test_two_roots_for_one_county_are_not_what_the_query_owes():
    from cendat.contracts import Options, Query, Resolution, Target, Variables, obligation_problems, obligations

    from .helpers import COUNTY

    query = Query(targets=(Target(product=ACS5, level=COUNTY, measures=Variables(names=("A",))),),
                  scope=(Clause(where={"state": "10", "county": "001"}),), options=Options())
    owed = obligations(query, Resolution(wildcards=(("state",),), unique_rows=(True,), geometry=(True,)))
    a = part("p000001", codes=("001",))
    b = part("p000002", codes=("001",))
    work = [data("w000001", a, "answered"), data("w000002", b, "answered")]
    problems = obligation_problems(owed, [a, b], work)
    assert any("p000002" in m and "does not owe" in m for m in problems), problems
    assert obligation_problems(owed, [a], work[:1]) == ()


def test_a_listing_for_another_state_does_not_leave_a_branch_empty():
    p = part("p000001", path=(("state", "10"), ("county", ALL)), codes=ALL, excluding=(("10", "001", ALL),))
    wrong = lookup("w000001", p.id, "county", (("state", "10"),), ("001",), in_=(("state", ("44",)),))
    assert not L.listing_leaves_nothing(p, wrong, names=("state", "county"))
    right = lookup("w000001", p.id, "county", (("state", "10"),), ("001",))
    assert L.listing_leaves_nothing(p, right, names=("state", "county"))


def test_an_unresolved_nationwide_branch_with_an_assertion_is_not_settled_by_its_own_listing():
    p = part("p000001", path=(("state", ALL),), asserted=((("44", "003")),), state="unresolved",
             reason=Issue(code="failure.lookup_failed", message="x"))
    listed = lookup("w000002", p.id, "state", (), ("10", "44"), run=RUN2)
    cov = L.build_coverage(INTENT, [p], [listed])
    assert cov.partitions[0].data == "unresolved" and not cov.complete
    # Refined as the listing allows, the assertion is carried to the child for 44.
    kids = L.split_refined(p, listed)
    assert [k.asserted for k in kids] == [(), (("44", "003"),)]


def test_an_assertion_below_a_wildcard_is_spread_over_the_codes_a_listing_finds():
    # County 003 in every state, owed while the states could not be listed.
    p = part("p000001", path=(("state", ALL),), asserted=((ALL, "003"),), state="unresolved",
             reason=Issue(code="failure.lookup_failed", message="x"))
    listed = lookup("w000002", p.id, "state", (), ("10", "44"), run=RUN2)
    kids = L.split_refined(p, listed)
    assert [(k.path, k.asserted) for k in kids] == [((("state", "10"),), (("10", "003"),)), ((("state", "44"),), (("44", "003"),))]
    assert check_conservation([[p]], [p, *kids], work=[listed]) == ()
    dropped = [dataclasses.replace(kids[0], asserted=()), kids[1]]
    assert any("drops the assertion" in m for m in check_conservation([[p]], [p, *dropped], work=[listed]))


# --------------------------------------------------------------------------
# Joins, rows and geometry
# --------------------------------------------------------------------------


def test_an_answered_join_after_a_failed_chunk_is_not_evidence():
    p = part("p000001")
    chunks = [data("w000001", p, "answered", columns=("A", "state", "county")),
              data("w000002", p, "failed", columns=("B", "state", "county"))]
    join = data("w000003", p, "answered", kind="join", depends_on=("w000001", "w000002"),
                columns=("A", "B", "state", "county"))
    decided = L.decide_leaves([p], chunks + [join])["p000001"]
    assert decided.data == "unresolved"
    with pytest.raises(ValueError):
        L.build_coverage(INTENT, [p], chunks + [join], rows={"p000001": 1})


def test_an_empty_leaf_cannot_claim_rows():
    with pytest.raises(ValueError):
        PartitionCoverage(partition=part("p000001"), data="empty", rows=100)


def test_answered_data_with_its_geometry_changed_to_empty_is_refused_at_load(tmp_path):
    def edit(m):
        pc = next(pc for pc in m["coverage"]["partitions"] if pc["data"] == "answered")
        pc["geometry"] = "empty"
    with pytest.raises(QueryFileError) as info:
        load_result(_edited(tmp_path, "complete_geometry", edit))
    assert {i.code for i in info.value.issues} == {"file.damaged"}


def _twice(name: str):
    case = county_case({"10": ["001", "003"]}, name=name)
    universe = case.universes[0]
    header = tuple(c.name for c in case.columns[0])
    rows = [tuple(row[universe.position(n)] for n in header) for row in universe.select([("state", ("10",))])]
    return case, Rows(header, tuple(rows) + (rows[0],))


def test_an_aggregate_reply_that_repeats_a_place_is_malformed(engines):
    """Aggregate data has one row per place: a reply naming a place twice is
    refused where replies are checked, sent again within the retry budget,
    and then recorded as a malformed reply."""
    case, twice = _twice("twice")
    case.on("data", twice, twice)
    e = engines(case)
    r = e.start(case.query, settings=RunSettings(retries=1)).result(timeout=30)
    assert not r.complete and r[0].n_rows == 0
    assert [f["kind"] for f in r.failures] == ["malformed_reply"]
    record = next(w for w in r.coverage.work if w.work.kind == "data")
    assert [a.outcome for a in record.attempts] == ["retryable", "retryable"]
    assert "repeats a place" in r.failures[0]["reason"]


def test_a_place_twice_that_passes_the_reply_checks_is_still_not_published(engines, monkeypatch):
    """The check before publication stays the last line of defence. No route
    in the reference engine combines valid replies into a repeated place:
    each reply is refused if it repeats one, a join refuses a chunk that
    repeats one and pairs the chunks' places one to one, and rows of
    carved-out places are dropped before they are stored. So it is reached
    here by switching the reply check off: the leaf is still set aside."""
    from cendat.testing import engine as reference

    monkeypatch.setattr(reference._Execution, "_one_per_place", lambda self, target: False)
    case, twice = _twice("twice-unchecked")
    case.on("data", twice)
    e = engines(case)
    r = e.start(case.query).result(timeout=30)
    assert not r.complete and r[0].n_rows == 0
    assert [f["kind"] for f in r.failures] == ["exception"]


def test_an_explicit_code_beside_an_unrestricted_clause_stays_owed_when_its_listing_fails(engines):
    case = county_case(scope=(Clause(where=()), Clause(where={"county": "003"})))
    case.on("lookup", Fatal()).on("data", Drop(("003",)))
    e = engines(case)
    r = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=30)
    assert not r.complete
    assert {f["kind"] for f in r.failures} == {"lookup_failed"}
    counties = {(row[-2], row[-1]) for row in rows_of(r)}
    assert all(c != "003" for _, c in counties)  # the wildcard reply's 003 rows belong to the owed branch
    owed = [pc for pc in r.coverage.partitions if pc.is_leaf and pc.data == "unresolved"]
    assert [pc.partition.codes for pc in owed] == [("003",)]


# --------------------------------------------------------------------------
# A saved result is evidence: edits that loaded before are refused
# --------------------------------------------------------------------------


def _edited(tmp_path, name, edit):
    dst = tmp_path / name
    shutil.copytree(GOLDEN / name, dst, ignore=shutil.ignore_patterns("__pycache__"))
    m = json.loads((dst / "manifest.json").read_text(encoding="utf-8"))
    edit(m)
    (dst / "manifest.json").write_text(json.dumps(m, separators=(",", ":")), encoding="utf-8")
    return dst


def _geoid_role(m):
    for col in m["sets"][0]["columns"]:
        if col["name"] == "GEO_ID":
            col["role"] = "measure"


def _work_rows(m):
    next(w for w in m["coverage"]["work"] if w.get("rows"))["rows"] = 1


def _reverse_partitions(m):
    m["coverage"]["partitions"].reverse()


def _no_failures(m):
    m["failures"] = []


def _state_data(m):
    m["sets"][0]["state"] = "data"


def _number_as_text(m):
    for seg in m["sets"][0]["segments"]:
        for col in seg["columns"]:
            values = col.get("values")
            if isinstance(values, list) and values and all(isinstance(x, str) and x.lstrip("-").isdigit() for x in values):
                values[0] = "unavailable"
                return
    raise AssertionError("no numeric dictionary")


def _narrowed_query(m):
    for clause in m["query"]["scope"]:
        if "state" in clause["where"]:
            clause["where"]["state"] = ["10"]


def _fragment_measures_exchanged(m):
    cols = m["sets"][0]["fragments"][0]["columns"]
    meas = [x for x in cols if x["role"] == "measure"]
    meas[0]["name"], meas[1]["name"] = meas[1]["name"], meas[0]["name"]


def _fragment_from_failed_work(m):
    failed = next(w["work"]["id"] for w in m["coverage"]["work"] if w["state"] == "failed")
    frag = m["sets"][0]["fragments"][0]
    frag["work"] = failed
    frag["id"] = "f" + failed[1:]
    frag["segment"]["work"] = failed


@pytest.mark.parametrize("name, edit", [
    ("complete_geometry", _geoid_role),
    ("complete_geometry", _work_rows),
    ("complete_geometry", _reverse_partitions),
    ("incomplete", _no_failures),
    ("incomplete", _state_data),
    ("incomplete", _number_as_text),
    ("complete_geometry", _narrowed_query),
    ("incomplete", _fragment_measures_exchanged),
    ("incomplete", _fragment_from_failed_work),
], ids=lambda x: getattr(x, "__name__", x))
def test_an_edited_saved_result_is_refused(tmp_path, name, edit):
    with pytest.raises(QueryFileError) as info:
        r = load_result(_edited(tmp_path, name, edit))
        r.close()
    assert {i.code for i in info.value.issues} == {"file.damaged"}, info.value


def test_a_saved_result_edited_to_owe_boundaries_is_refused_and_a_retry_never_asks_for_them(tmp_path, engines):
    states = {"10": ["001", "003", "005"]}
    failing = county_case(states, geometry=False, geoids=False, name="one_state")
    failing.on("data", Fatal())
    e = engines(failing)
    r = e.start(failing.query).result(timeout=30)
    folder = tmp_path / "failed"
    save_result(r, folder)
    r.close()
    m = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    for intent in m["coverage"]["intents"]:
        intent["geometry"] = True
    for s in m["sets"]:
        s["columns"] = None
    (folder / "manifest.json").write_text(json.dumps(m, separators=(",", ":")), encoding="utf-8")
    with pytest.raises(QueryFileError) as info:
        load_result(folder)
    assert {i.code for i in info.value.issues} == {"file.damaged"}


def test_a_null_plan_digest_makes_a_retry_run_the_query_afresh_sending_only_what_it_plans(tmp_path):
    folder = _edited(tmp_path, "complete_geometry", lambda m: m.update(plan_digest=None))
    e = G.engine(fault=False, prefix="0000000f")
    try:
        parent = load_result(folder)
        run = e.retry(parent)
        child = run.result(timeout=30)
        sent = [(s.kind, dict(s.path).get("state")) for s in e.sent if s.run_id == run.id]
        # The whole query, once: data and boundaries for each of its two states, nothing else.
        assert sorted(sent) == [("data", "10"), ("data", "44"), ("geometry_page", "10"), ("geometry_page", "44")]
        assert child.complete and child.parent_run_id == parent.run_id
        parent.close()
        child.close()
    finally:
        e.close()


def test_a_typed_read_of_a_cell_that_is_not_its_type_raises_the_conversion_error():
    from cendat.contracts import Column

    columns = (Column(index=0, name="A", role="measure", declared_type="int", effective_type="int"),)
    seg = Segment.from_rows([("12",), ("x",)], [0], partition="p000001", work="w000001")
    s = StoredSet(target=county_case().query.targets[0], columns=columns, segments=[seg])
    with pytest.raises(ConversionError):
        s.page(0, 2, typed=True)


# --------------------------------------------------------------------------
# Storage, events, overwrite, work done
# --------------------------------------------------------------------------


def test_closing_a_result_while_its_rows_are_checked_cannot_release_them(monkeypatch):
    r = load_result(GOLDEN / "complete_geometry")
    original = L._rows_in_extent
    closed = []

    def closing(*args, **kwargs):
        if not closed:
            r.close()
            closed.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(L, "_rows_in_extent", closing)
    assert L.rows_problems(r) == ()
    assert closed


def test_the_last_progress_describes_the_result_as_published(engines, monkeypatch):
    case = county_case({"10": ["001"]}, name="rebuilt")
    e = engines(case)
    original = L.rows_problems
    calls = []

    def once(result):
        calls.append(1)
        if len(calls) == 1:
            leaf = next(pc for pc in result.coverage.partitions if pc.is_leaf and pc.data == "answered")
            return ((leaf.id, "injected for the test"),)
        return original(result)

    monkeypatch.setattr(L, "rows_problems", once)
    events = []
    run = e.start(case.query, on_event=events.append)
    r = run.result(timeout=30)
    assert run.wait(5)
    import time

    deadline = time.monotonic() + 5
    while not any(type(x).__name__ == "RunFinished" for x in events) and time.monotonic() < deadline:
        time.sleep(0.01)
    progress = [x for x in events if isinstance(x, Progress)]
    assert r[0].n_rows == 0 and progress[-1].rows == 0


def test_overwrite_refuses_a_folder_whose_manifest_does_not_read_in_full(tmp_path, engines):
    case = county_case({"10": ["001"]}, name="small")
    r = engines(case).start(case.query).result(timeout=30)
    target = tmp_path / "looks-like-an-archive"
    (target / "sets").mkdir(parents=True)
    (target / "sets" / "0000.bin").write_bytes(b"someone else's data")
    (target / "manifest.json").write_text(json.dumps({"kind": "cendat-result", "schema": 1}), encoding="utf-8")
    with pytest.raises(QueryFileError) as info:
        r.save(target, overwrite=True)
    assert {i.code for i in info.value.issues} == {"file.exists"}
    assert (target / "sets" / "0000.bin").read_bytes() == b"someone else's data"
    # A real archive with a file its inventory does not list is not replaced either.
    other = tmp_path / "copy"
    shutil.copytree(GOLDEN / "complete_geometry", other)
    (other / "sets" / "0009.bin").write_bytes(b"not listed")
    with pytest.raises(QueryFileError):
        r.save(other, overwrite=True)
    assert (other / "sets" / "0009.bin").exists() and (other / "manifest.json").exists()
    r.close()


def _comparisons(n, monkeypatch):
    """The pattern comparisons placing the rows of one leaf with ``n``
    explicit codes cost."""
    from cendat.contracts import patterns

    calls = [0]
    contains, any_superset = L.pattern_contains, patterns.PatternIndex.any_superset

    def counted_contains(*a):
        calls[0] += 1
        return contains(*a)

    def counted_superset(self, *a):
        calls[0] += 1
        return any_superset(self, *a)

    monkeypatch.setattr(L, "pattern_contains", counted_contains)
    monkeypatch.setattr(patterns.PatternIndex, "any_superset", counted_superset)
    codes = tuple(f"{k:03d}" for k in range(1, n + 1))
    p = part("p000001", codes=codes)
    seg = Segment.from_rows([("10", c) for c in codes], [0, 1], partition=p.id, work="w000001")
    assert L._rows_in_extent(p, [seg], [0, 1], 2) is None
    monkeypatch.undo()
    return calls[0]


def test_placing_rows_costs_a_few_lookups_per_row_whatever_the_number_of_codes(monkeypatch):
    counts = [_comparisons(n, monkeypatch) for n in (40, 80, 160)]
    # Linear: four times the codes, at most about four times the work (the
    # old scan grew with the square: 820, 3,240, 12,880 comparisons).
    assert counts[2] <= 4.5 * counts[0], counts
    assert counts[2] < 2_000, counts


def test_a_problem_list_is_bounded_and_never_repeats_a_child_list():
    from cendat.contracts import split_problems

    n = 400
    p = part("p000001", codes=tuple(f"{k:04d}" for k in range(2 * n)))
    kids = [part(f"p000001.{k + 1}", codes=(f"{k:04d}",), split_from="p000001") for k in range(n)]
    problems = split_problems(p, kids, names=("state",))
    assert problems and all(len(m) < 600 for m in problems), max(map(len, problems))
    many = part("p000002", codes=tuple(f"{k:05d}" for k in range(5_000)))
    few = [part("p000002.1", codes=("00000",), split_from="p000002"), part("p000002.2", codes=("00001",), split_from="p000002")]
    assert len(split_problems(many, few, names=("state",))) <= 2_001


def test_an_explicit_code_under_an_unlisted_parent_is_owed_until_every_parent_is_accounted_for(engines, tmp_path):
    """County 003 under every state, the listing of states failing, and the
    wildcard reply keeping 003 in state 10 but not in 44: a row for 003
    somewhere does not satisfy "003 in every state". The code is an
    outstanding discovery obligation until the states are listed; then it
    is one assertion per state, each settled on its own. Not complete
    through a retry whose listing fails again, a save and a load; complete
    once 44's 003 is accounted for."""
    case = county_case(scope=(Clause(where=()), Clause(where={"county": "003"})))
    universe = case.universes[0]
    header = tuple(c.name for c in case.columns[0])
    rows = [tuple(row[universe.position(n)] for n in header) for row in universe.select([])]
    without = tuple(r for r in rows if (r[-2], r[-1]) != ("44", "003"))
    assert len(without) == len(rows) - 1 and any((r[-2], r[-1]) == ("10", "003") for r in without)
    # The wildcard reply keeps 003 in state 10 and lacks it in 44; the listing of states fails twice.
    case.on("lookup", Fatal(), Fatal()).on("data", Rows(header, without), codes="*")
    e = engines(case)
    settings = RunSettings(retries=0)
    first = e.start(case.query, settings=settings).result(timeout=30)
    assert not first.complete
    second = e.retry(first, settings=settings).result(timeout=30)  # the listing fails again
    assert not second.complete
    folder = tmp_path / "owed"
    second.save(folder)
    with load_result(folder) as loaded:
        assert not loaded.complete
        third = e.retry(loaded, settings=settings).result(timeout=30)  # the listing answers now
    assert third.complete
    places = {(row[-2], row[-1]) for row in rows_of(third)}
    assert ("10", "003") in places and ("44", "003") in places
    for r in (first, second, third):
        r.close()


def _nbytes_reads(n, engines, monkeypatch):
    """How often storing the replies of ``n`` leaves reads a segment's size."""
    calls = [0]
    size = Segment.nbytes

    def counted(self):
        calls[0] += 1
        return size.fget(self)

    case = county_case({f"{10 + k}": ["001"] for k in range(n)}, name=f"many{n}")
    e = engines(case)
    monkeypatch.setattr(Segment, "nbytes", property(counted))
    r = e.start(case.query).result(timeout=60)
    monkeypatch.undo()
    assert r.complete and r[0].n_rows == n
    r.close()
    return calls[0]


def test_storing_replies_keeps_a_running_total_of_what_is_retained(engines, monkeypatch):
    small, large = _nbytes_reads(20, engines, monkeypatch), _nbytes_reads(40, engines, monkeypatch)
    # Twice the leaves, about twice the reads (summing every segment on each
    # append grew with the square).
    assert large <= 2.5 * small, (small, large)


def test_the_segments_of_a_leaf_are_found_through_an_index(engines, monkeypatch):
    from cendat.engine.store import StoredSet as Set

    case = county_case({f"{10 + k}": ["001"] for k in range(30)}, name="index")
    r = engines(case).start(case.query).result(timeout=60)
    leaves = [pc.id for pc in r.coverage.partitions if pc.is_leaf]
    reads = [0]
    segments = Set.segments

    def counted(self):
        reads[0] += 1
        return segments.fget(self)

    monkeypatch.setattr(Set, "segments", property(counted))
    for pid in leaves:
        assert len(r.segments_of(pid)) == 1
    monkeypatch.undo()
    assert reads[0] <= len(r.sets), reads
    r.close()


def test_a_retry_under_a_changed_catalog_is_incompatible_and_sends_nothing(engines):
    from cendat.contracts import RunStateError

    case = county_case({"10": ["001", "003"], "44": ["001"]}, name="changing")
    case.on("data", Fatal(), where={"state": "44"})
    e = engines(case)
    r = e.start(case.query, settings=RunSettings(retries=0)).result(timeout=30)
    assert not r.complete
    # The catalog now gives the target's first column another type.
    first = case.columns[0][0]
    case.columns = ((dataclasses.replace(first, declared_type="float"),) + case.columns[0][1:],)
    before = len(e.sent)
    run = e.retry(r)
    with pytest.raises(RunStateError) as info:
        run.result(timeout=30)
    assert info.value.codes == ("retry.incompatible",) and "run its query again" in str(info.value)
    assert len(e.sent) == before
    r.close()


# --------------------------------------------------------------------------
# A parent that cannot be listed; one row per place as the product says
# --------------------------------------------------------------------------


def test_a_branch_whose_parent_cannot_be_listed_stays_owed_through_a_retry_a_save_and_a_load(engines, tmp_path):
    """County 003 under every state, where the metadata says the states
    cannot be listed, beside every county of state 10: the branch stays
    owed with its reason, state 10 is returned, the result is not complete,
    a retry sends nothing and says why, and all of it survives a save and
    a load."""
    case = county_case(scope=(Clause(where={"state": "10"}), Clause(where={"county": "003"})))
    case.cannot_list("state")
    e = engines(case)
    first = e.start(case.query).result(timeout=30)
    owed = [pc for pc in first.coverage.partitions if pc.is_leaf and pc.unresolved]
    assert [(pc.partition.path, pc.partition.codes, pc.reason) for pc in owed] == [
        ((("state", ALL),), ("003",), "scope.parent_not_listable")]
    assert not first.complete and [(f["stage"], f["kind"]) for f in first.failures] == [("discovery", "parent_not_listable")]
    assert {row[-2] for row in rows_of(first)} == {"10"} and len(rows_of(first)) == 3
    assert not [s for s in e.sent if s.kind == "lookup"]
    assert first.retry_eligibility().answer == "no"
    assert first.resolution.listings[0].outcome == "unlistable"
    before = len(e.sent)
    again = e.retry(first).result(timeout=30)
    assert len(e.sent) == before and not again.complete
    assert any(n.code == "retry.not_retryable" for n in again.notices)
    folder = tmp_path / "unlistable"
    again.save(folder)
    with load_result(folder) as loaded:
        assert not loaded.complete and [pc.reason for pc in loaded.coverage.partitions if pc.is_leaf and pc.unresolved] == [
            "scope.parent_not_listable"]
        third = e.retry(loaded).result(timeout=30)
    assert len(e.sent) == before and not third.complete
    for r in (first, again, third):
        r.close()


def _repeated(kind, chunking, engines):
    from cendat.contracts import ProductRecord

    case = county_case({"10": ["001", "003"]}, name=f"repeat-{kind}")
    case.chunking = (chunking,)
    universe = case.universes[0]
    header = tuple(c.name for c in case.columns[0])
    rows = [tuple(row[universe.position(n)] for n in header) for row in universe.select([("state", ("10",))])]
    case.on("data", Rows(header, tuple(rows) + (rows[0],)))
    product = ProductRecord.make(ref=case.query.targets[0].product, title="A product", kind=kind)
    e = ReferenceEngine(Scenario(case, products=(product,)), Credential(TEST_KEY))
    try:
        r = e.start(case.query).result(timeout=30)
        return r.complete, r[0].n_rows, r.resolution.unique_rows
    finally:
        e.close()


def test_one_row_per_place_is_what_the_product_record_says_not_its_chunking_qualification(engines):
    # Microdata, though qualified for chunking: its repeated rows are kept.
    assert _repeated("microdata", True, engines) == (True, 3, (False,))
    # Aggregate, though not qualified for chunking: the reply naming a place
    # twice is refused as malformed and asked again, and the second reply is
    # the one kept.
    assert _repeated("aggregate", False, engines) == (True, 2, (True,))
