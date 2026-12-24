"""The world, its expected answers, the fault vocabulary and the reference
engine's acceptance harness, tested on their own."""

from __future__ import annotations

import collections

import pytest

from cendat.contracts import ALL, Clause, EngineSettings, Options, Query, RunSettings, RunState, Target, Variables
from cendat.testing import Fault, ReferenceHarness, Sent, World
from cendat.testing.harness import AcceptanceHarness, FaultHandle
from cendat.testing.world import ACS5_2022, ACS5_2023, CASE_NAMES, COUNTY, LARGE_2023, MICRO, TRACT, case_query, expected_answer


@pytest.fixture
def h():
    harness = ReferenceHarness()
    yield harness
    harness.close()


def county_query(*clauses, **options):
    target = Target(product=ACS5_2023, level=COUNTY, measures=Variables(names=("B01001_001E",)))
    return Query(targets=(target,), scope=tuple(clauses), options=Options(**options))


# --------------------------------------------------------------------------
# The world and its expected answers
# --------------------------------------------------------------------------


def test_the_world_lists_places_children_rows_and_boundaries():
    w = World()
    assert w.places(ACS5_2023, "state") == (("10",), ("44",), ("72",))
    assert ("44", "007") in w.places(ACS5_2023, "county") and w.places(MICRO, "tract") == ()
    assert len(w.places(LARGE_2023, "tract")) == 8 * w.large_tracts
    assert w.children(ACS5_2023, ("44",)) == ("001", "003", "005", "007")
    assert w.children(ACS5_2023, ("44", "007")) == ("000100", "000400")
    assert w.children(ACS5_2023, ("99",)) == () and w.children(ACS5_2023, ("10", "001", "000100")) == ()
    row = w.row(ACS5_2023, COUNTY, ("10", "001"), ("B01001_001E", "NAME", "GEO_ID", "state", "county"))
    assert row[1:] == ("County 10/001", "0500000US10001", "10", "001")
    assert w.feature(ACS5_2023, COUNTY, ("10", "999")) is None
    assert w.feature(ACS5_2022, COUNTY, ("72", "009")) is None and w.feature(ACS5_2023, COUNTY, ("72", "009")) is not None
    assert w.copies(MICRO, ("44", "003")) == 2 and w.copies(ACS5_2023, ("44", "003")) == 1


def test_expected_answers_enumerate_places_by_brute_force():
    w = World()
    q = county_query(Clause(where={"state": "10", "county": ["001", "999"]}), Clause(where={"state": "44"}), names=True)
    te = expected_answer(w, "x", q).targets[0]
    assert te.places == {("10", "001"), ("10", "999")} | {("44", c) for c in ("001", "003", "005", "007")}
    assert te.named == {("10", "001"), ("10", "999")}
    assert te.columns == ("B01001_001E", "NAME", "state", "county") and len(te.rows) == 5
    assert ("72", "001") in te.universe and ("72", "001") not in te.places
    gap = expected_answer(w, "gap", case_query("boundary_gap"))
    assert not gap.complete_possible and "0500000US72009" not in gap.targets[0].geoids
    micro = expected_answer(w, "micro", case_query("micro")).targets[0]
    assert len(micro.rows) == len(set(micro.rows)) + 2
    limited = Query(targets=(Target(product=ACS5_2023, level=TRACT, measures=Variables(names=("B01001_001E",))),),
                    scope=(Clause(where={"state": "10"}), Clause(where={"state": "44"}, levels=(COUNTY,))))
    assert {p[0] for p in expected_answer(w, "t", limited).targets[0].places} == {"10"}
    with pytest.raises(KeyError):
        case_query("nothing")


def test_every_named_case_is_a_query():
    assert all(isinstance(case_query(n), Query) for n in CASE_NAMES)


# --------------------------------------------------------------------------
# Faults
# --------------------------------------------------------------------------


def test_a_fault_is_checked_when_made():
    with pytest.raises(ValueError):
        Fault("nothing", "fail")
    with pytest.raises(ValueError):
        Fault("data", "explode")
    with pytest.raises(ValueError):
        Fault("data", "fail", times=0)
    with pytest.raises(ValueError):
        Fault("data", "withhold")
    f = Fault("data", "fail", path={"state": "*"}, codes="001", touching="003")
    assert f.path == (("state", ALL),) and f.codes == ("001",) and f.touching == ("003",)


def test_a_fault_matches_requests_as_the_transport_sees_them():
    sent = Sent("data", ACS5_2023, "county", (("state", "10"),), ("001", "003"), ("B01001_001E",), True)
    wild = Sent("data", ACS5_2023, "county", (("state", ALL),), ALL, ("B01001_001E",), True)
    assert Fault("data", "fail", path={"state": "10"}).matches(sent)
    assert Fault("data", "fail", path={"state": "10"}).matches(wild)  # a wildcard covers the code
    assert not Fault("data", "fail", path={"state": "44"}).matches(sent)
    assert not Fault("lookup", "fail").matches(sent)
    assert not Fault("data", "fail", product=ACS5_2022).matches(sent)
    assert not Fault("data", "fail", level="tract").matches(sent)
    assert Fault("data", "fail", codes=("003", "001")).matches(sent) and not Fault("data", "fail", codes=("001",)).matches(sent)
    assert Fault("data", "fail", touching=("003",)).matches(sent) and not Fault("data", "fail", touching=("005",)).matches(sent)
    assert Fault("data", "fail", touching=("005",)).matches(wild)
    assert Fault("data", "fail", columns=("B01001_001E",)).matches(sent)
    assert not Fault("data", "fail", columns=("NAME",)).matches(sent)


@pytest.mark.parametrize(
    "fault, kind",
    [
        (Fault("data", "fail", path={"state": "44"}), "server_error"),
        (Fault("data", "fail_final", path={"state": "44"}), "error_object"),
        (Fault("data", "malformed", path={"state": "44"}), "malformed_reply"),
        (Fault("data", "wrong_columns", path={"state": "44"}), "schema_mismatch"),
        (Fault("data", "echo_key", path={"state": "44"}), "credential_echo"),
        (Fault("data", "refuse_key", path={"state": "44"}), "invalid_key"),
        # A wildcard request cannot be divided: what an over-long URL
        # produces is, for it, a final unexpected status.
        (Fault("data", "too_long", path={"state": "44"}), "unexpected_status"),
        (Fault("data", "html", path={"state": "44"}), "malformed_reply"),
        (Fault("data", "short_header", path={"state": "44"}), "schema_mismatch"),
        # Aggregate data has one row per place: a place twice is malformed.
        (Fault("data", "repeat_row", path={"state": "44"}), "malformed_reply"),
    ],
)
def test_each_fault_fails_a_data_request_as_its_kind(h, fault, kind):
    handle = h.inject(fault)
    assert isinstance(handle, FaultHandle)
    result = h.engine.start(h.query("counties"), settings=RunSettings(retries=0)).result(timeout=10)
    assert {f["kind"] for f in result.failures} == {kind} and handle.hits == 1


def test_an_empty_reply_and_a_withheld_code_are_answers(h):
    h.inject(Fault("data", "empty", path={"state": "44"}, times=1))
    result = h.engine.start(h.query("counties")).result(timeout=10)
    assert result.complete and {r[-2] for r in result[0].page(0, result[0].n_rows).rows} == {"10"}
    handle = h.inject(Fault("data", "withhold", path={"state": "10"}, withhold=("001", "003", "005")))
    result = h.engine.start(h.query("counties_listed")).result(timeout=10)
    assert handle.hits == 0, "a withholding fault never leaves a reply empty"


@pytest.mark.parametrize("behavior", ["fail", "malformed", "wrong_columns", "echo_key", "empty", "withhold"])
def test_geometry_and_lookup_faults_leave_their_obligations_unresolved(h, behavior):
    extra = {"withhold": ("0500000US44001",)} if behavior == "withhold" else {}
    h.inject(Fault("geometry", behavior, path={"state": "44"}, **extra))
    result = h.engine.start(h.query("geometry"), settings=RunSettings(retries=0)).result(timeout=10)
    assert result.data_complete and not result.complete
    if behavior in ("fail", "malformed", "wrong_columns", "empty"):
        h.inject(Fault("lookup", behavior if behavior != "malformed" else "wrong_columns", path={"state": "44"}))
        tracts = h.engine.start(h.query("tracts"), settings=RunSettings(retries=0)).result(timeout=10)
        assert tracts.complete == (behavior == "empty") and tracts[0].n_rows == 0


def test_metadata_faults_end_a_run_before_its_plan(h):
    h.inject(Fault("metadata", "fail_final"))
    run = h.engine.start(h.query("counties"))
    assert run.wait(10) and run.state == RunState.FAILED


# --------------------------------------------------------------------------
# The harness
# --------------------------------------------------------------------------


def test_the_reference_harness_is_an_acceptance_harness(h):
    assert isinstance(h, AcceptanceHarness)
    with pytest.raises(KeyError):
        h.query("nothing")
    with pytest.raises(TypeError):
        h.inject("a fault")
    q = county_query(Clause(where={"state": "72"}))
    h.add_case("mine", q)
    h.add_case("mine", q)
    with pytest.raises(ValueError):
        h.add_case("mine", h.query("counties"))
    assert h.key_text() and h.expected("mine").targets[0].places == {("72", "001"), ("72", "009")}


def test_sends_are_recorded_and_counted_on_the_wire(h):
    result = h.engine.start(h.query("tracts"), settings=RunSettings(max_workers=1)).result(timeout=10)
    kinds = collections.Counter(s.kind for s in h.sends())
    assert kinds["metadata"] == 1 and kinds["lookup"] == 1 and kinds["data"] == 4 and result.complete
    assert all(s.keyed for s in h.sends() if s.kind in ("lookup", "data"))
    assert h.in_flight() == 0 and h.peak_in_flight() == 1 and h.peak_in_flight(reset=True) == 1


def test_a_held_catalog_holds_every_engine_until_lifted(h):
    first = h.hold_catalog()
    second = h.hold_catalog()
    other = h.make_engine(EngineSettings(max_in_flight=2))
    assert other.catalog.gate is second.gate
    second.lift()
    assert other.catalog.gate is first.gate and h.engine.catalog.gate is first.gate
    first.lift()
    assert other.catalog.gate is None and first.hits == 0 and not first.entered
    assert not first.wait_entered(0.01)
    assert other.catalog.levels(ACS5_2023)


def test_paging_of_boundaries_is_not_implemented_so_rows_past_the_first_page_are_reported_without_boundaries():
    """Paging of boundaries is not implemented in the reference engine: it
    asks for one page of a leaf's boundaries and does not follow
    ``exceededTransferLimit``. The live boundary services return up to
    100,000 features a page, so a leaf seldom passes one page by count (an
    engine may still want smaller pages, to bound the size of a reply);
    here the fake services' page is two features. Today's behaviour, which
    this test pins and which changes when paging is built: the first page's
    features are kept, the rows past it are reported as without boundaries
    with their reason, the result is not complete, and nothing is silently
    lost."""
    h = ReferenceHarness(max_records=2)
    try:
        r = h.engine.start(h.query("geometry")).result(timeout=10)
        pages = [s for s in h.sends() if s.kind == "geometry"]
        assert len(pages) == 2 and all(s.status == 200 and s.document["exceededTransferLimit"] for s in pages)
        assert sorted(f.geoid for f in r[0].geometry.features()) == [
            "0500000US10001", "0500000US10003", "0500000US44001", "0500000US44003"]
        assert r.data_complete and not r.complete
        leaves = [pc for pc in r.coverage.partitions if pc.is_leaf]
        assert [(pc.data, pc.geometry, pc.rows_without_geometry, pc.reason) for pc in leaves] == [
            ("answered", "unresolved", 1, "incomplete_geometry"), ("answered", "unresolved", 2, "incomplete_geometry")]
        assert [(f["stage"], f["kind"], f["reason"]) for f in r.failures] == [
            ("geometry", "incomplete_geometry", "3 row(s) of set 0 have no boundaries.")]
        held = {r[0].geoid(k) for k in range(r[0].n_rows)}
        assert len(held) == 7 and r.coverage.summary().rows_without_geometry == 3
        r.close()
    finally:
        h.close()


def test_the_metadata_of_every_product_a_query_names_is_read(h):
    h.engine.start(h.query("two_products")).result(timeout=10)
    assert [s.url for s in h.sends() if s.kind == "metadata"] == [
        "https://api.census.gov/data/2023/acs/acs5/geography.json", "https://api.census.gov/data/2023/test/micro/geography.json"]
