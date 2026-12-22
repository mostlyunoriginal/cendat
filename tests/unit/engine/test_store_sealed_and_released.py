"""No open segment is ever published, sealed storage cannot be written
through what a result hands out, and a closed result lets go of its rows."""

import gc
import weakref

import pytest

from cendat.contracts import RunState, RunStateError
from cendat.engine import load_result
from cendat.engine import store as S
from cendat.engine.store import Block, Segment, SegmentBuilder
from cendat.testing import ReferenceEngine, Retryable, Scenario, county_case

from .test_store_published import segments_of

STATES = {"10": ["001", "003", "005"], "44": ["001", "003"]}


@pytest.fixture
def make(key):
    made = []

    def build(*cases):
        e = ReferenceEngine(Scenario(*cases), key)
        made.append(e)
        return e

    yield build
    for e in made:
        e.close()


def every_segment_sealed(result):
    segments = segments_of(result)
    return all(s.sealed and not isinstance(s.blocks, list) for s in segments)


# --------------------------------------------------------------------------
# Sealing that fails
# --------------------------------------------------------------------------


def test_a_builder_keeps_its_open_segment_until_encoding_succeeds(monkeypatch):
    b = SegmentBuilder(2)
    piece = b.append([("1", "10"), ("2", "10")], range(2), partition="p000001", work="w000001")
    calls = []
    original = Segment.seal

    def once(self):
        calls.append(1)
        if len(calls) == 1:
            raise MemoryError("injected while sealing")
        return original(self)

    monkeypatch.setattr(Segment, "seal", once)
    with pytest.raises(MemoryError):
        b.seal()
    assert b.open is piece.segment and not piece.segment.sealed  # nothing was lost
    b.seal()
    assert b.open is None and piece.segment.sealed and len(calls) == 2
    assert b.nbytes == piece.segment.nbytes + S.PIECE_BYTES


def test_a_failure_while_sealing_never_publishes_an_open_segment(make, monkeypatch):
    """The first seal of a three-county result
    raises; the run must not publish the open segment its pieces point at."""
    case = county_case({"10": ["001", "003", "005"]})
    calls = []
    original = Segment.seal

    def once(self):
        calls.append(1)
        if len(calls) == 1:
            raise MemoryError("injected while sealing")
        return original(self)

    monkeypatch.setattr(Segment, "seal", once)
    run = make(case).start(case.query)
    r = run.result(timeout=20)
    assert every_segment_sealed(r)
    assert run.state == RunState.COMPLETED and r.complete and r[0].n_rows == 3  # sealed by the second assembly


def test_publication_refuses_a_segment_left_open(make, monkeypatch):
    """Independently of the builder: whatever leaves a piece pointing at an
    open segment, no path publishes it; the result follows the rule for a
    result that cannot be assembled."""
    case = county_case({"10": ["001", "003", "005"]})
    monkeypatch.setattr(SegmentBuilder, "seal", lambda self: None)
    run = make(case).start(case.query)
    r = run.result(timeout=20)
    assert every_segment_sealed(r)
    assert run.state == RunState.INCOMPLETE and not r.complete and r[0].n_rows == 0
    assert {f.kind for f in r.failures} == {"exception"}


def test_the_check_names_every_open_segment():
    seg = Segment.open(2)
    seg.add(Block.of(1, [("1",), ("10",)], [[b"1"], [b"10"]]))
    piece = S.Piece(seg, 0, 1, "p000001", "w000001")
    from .test_store import COLUMNS, TARGET

    s = S.StoredSet(target=TARGET, columns=COLUMNS[:2], segments=[piece])
    assert S.open_segment_problems([s]) == ["set 0: the rows of p000001 are in a segment that was never sealed"]
    seg.seal()
    assert S.open_segment_problems([s]) == []


# --------------------------------------------------------------------------
# Sealed storage is read-only
# --------------------------------------------------------------------------


def _write_attempts(segment):
    """Every way to change a sealed segment's buffers in place."""
    out = []
    for column in segment.columns:
        for _name, buffer in column.buffers():
            out.append(buffer)
    return out


def test_the_buffers_of_a_sealed_segment_cannot_be_written():
    seg = Segment.from_rows([(str(10**6 + i), f"t{i}", "10", f"{i % 3:03d}") for i in range(300)], range(4))
    assert [c.kind for c in seg.columns] == ["int", "text", "dict", "dict"]
    for buffer in _write_attempts(seg):
        with pytest.raises(TypeError):
            buffer[0] = 0
    b = SegmentBuilder(2)
    b.append([("1", "10")], range(2), partition="p000001", work="w000001")
    open_segment = b.open
    b.seal()
    for buffer in _write_attempts(open_segment):
        with pytest.raises(TypeError):
            buffer[0] = 0


def test_a_retry_cannot_change_its_parents_rows_through_a_shared_piece(make):
    case = county_case(STATES)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    parent = e.start(case.query).result(timeout=10)
    child = e.retry(parent).result(timeout=10)
    shared = [p for p in child[0].pieces if any(p.segment is q.segment for q in parent[0].pieces)]
    assert shared
    before = parent[0].page(0, parent[0].n_rows).rows
    buffers = _write_attempts(shared[0].segment)
    assert buffers
    for buffer in buffers:
        with pytest.raises(TypeError):
            buffer[0] = 0
    with pytest.raises(AttributeError):
        shared[0].first = 1  # nor is the index of a shared piece changed
    with pytest.raises(RunStateError):
        shared[0].segment.add(Block.of(1, [("1",)] * 7, [[b"1"]] * 7))
    assert parent[0].page(0, parent[0].n_rows).rows == before
    child.close()
    parent.close()


# --------------------------------------------------------------------------
# A closed result lets go of its rows
# --------------------------------------------------------------------------


def _collected(ref):
    gc.collect()
    return ref() is None


def _released_answers(r):
    """A closed, released result still answers policy, closed and
    retained_bytes, and refuses reads."""
    assert r.closed is True and r.retained_bytes == 0 and r.policy is not None
    with pytest.raises(RunStateError):
        r[0].page(0, 1)
    with pytest.raises(RunStateError):
        r.view()


def test_a_closed_fresh_result_releases_its_segments(make):
    case = county_case(STATES, geometry=True)
    e = make(case)
    run = e.start(case.query)
    r = run.result(timeout=10)
    ref = weakref.ref(r[0].pieces[0].segment)
    geometry = r[0].geometry
    assert geometry.n_features == 5
    del run
    e.close()
    r.close()
    _released_answers(r)
    assert _collected(ref)
    assert r[0].pieces == () and r[0].fragments == () and r[0].n_rows == 5  # its count is kept
    with pytest.raises(RunStateError):
        geometry.feature("0500000US10001")


def test_a_retry_keeps_shared_rows_until_it_is_closed_itself(make):
    case = county_case(STATES)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    parent = e.start(case.query).result(timeout=10)
    run = e.retry(parent)
    child = run.result(timeout=10)
    shared = next(p.segment for p in child[0].pieces if any(p.segment is q.segment for q in parent[0].pieces))
    ref = weakref.ref(shared)
    del shared, run
    e.close()
    parent.close()
    _released_answers(parent)
    assert not _collected(ref)  # the child still reads these rows
    assert child[0].page(0, child[0].n_rows).rows
    child.close()
    _released_answers(child)
    assert _collected(ref)


def test_a_closed_loaded_result_releases_its_segments(make, tmp_path):
    case = county_case(STATES, geometry=True)
    e = make(case)
    e.start(case.query).result(timeout=10).save(tmp_path / "a")
    e.close()
    loaded = load_result(tmp_path / "a")
    ref = weakref.ref(loaded[0].pieces[0].segment)
    loaded.close()
    _released_answers(loaded)
    assert _collected(ref)


def test_a_lease_keeps_the_rows_until_it_is_released(make):
    case = county_case(STATES)
    r = make(case).start(case.query).result(timeout=10)
    ref = weakref.ref(r[0].pieces[0].segment)
    lease = r.lease()
    r.close()
    assert not _collected(ref) and r.retained_bytes > 0
    assert lease.segments_of(r[0].pieces[0].partition) if r[0].pieces else True
    lease.release()
    _released_answers(r)
    assert _collected(ref)


# --------------------------------------------------------------------------
# What is published can be saved
# --------------------------------------------------------------------------

STATES_WITH_BLANK = {"10": ["001", "003"], "44": ["001"]}


def _blank_case(make, blank):
    """A case whose reply for state 10 is scripted once: its rows as the
    universe has them, but the second county code ``blank``. Without
    identifiers, so nothing else in the reply contradicts the code."""
    from cendat.testing import Rows

    clean_case = county_case(STATES_WITH_BLANK, geoids=False)
    clean = make(clean_case).start(clean_case.query).result(timeout=10)
    names = [c.name for c in clean[0].columns]
    rows = [r for r in clean[0].page(0, clean[0].n_rows).rows if r[names.index("state")] == "10"]
    rows[1] = tuple(blank if n == "county" else v for n, v in zip(names, rows[1]))
    case = county_case(STATES_WITH_BLANK, geoids=False)
    case.on("data", Rows(header=tuple(names), rows=tuple(rows)), where={"state": "10"})
    return case


def _published_holds_only_codes_and_round_trips(r, folder):
    from cendat.contracts import is_code

    for s in r:
        names = [c.name for c in s.columns or () if c.role == "geography"]
        for name in names:
            assert all(is_code(c) for c in s.column(name))
    assert r.complete == r.coverage.complete
    rows = [s.page(0, s.n_rows).rows if s.columns is not None else () for s in r]
    r.save(folder)
    with load_result(folder) as loaded:
        assert loaded.complete == r.complete and loaded.run_id == r.run_id
        assert [s.page(0, s.n_rows).rows if s.columns is not None else () for s in loaded] == rows


@pytest.mark.parametrize("retries", [None, 0])
@pytest.mark.parametrize("blank", ["   ", " "])
def test_a_blank_geography_code_never_reaches_a_published_result(make, tmp_path, blank, retries):
    """End to end, whichever defence catches it (the reply checks, or the
    check at publication): no published row holds a geography cell that is
    not a code, completeness agrees with the coverage, and what is published
    saves and loads equal."""
    from cendat.contracts import RunSettings

    case = _blank_case(make, blank)
    settings = RunSettings() if retries is None else RunSettings(retries=retries)
    r = make(case).start(case.query, settings=settings).result(timeout=10)
    _published_holds_only_codes_and_round_trips(r, tmp_path / "a")


@pytest.mark.parametrize("blank", ["   ", " "])
def test_publication_sets_aside_a_leaf_with_a_blank_code(make, tmp_path, monkeypatch, blank):
    """The second line of defence on its own: with the reply checks' code
    rule reduced to "not null or empty" (as it was before it refused blank
    codes), the blank code reaches assembly, and publication sets its
    leaf's rows aside: state 44's row is published, state 10's leaf ends
    unresolved with an ``exception`` failure, and the result saves and
    loads."""
    from cendat.engine import checks

    def lenient(code, what):
        return checks.ReplyProblem("malformed_reply", "null or empty") if code is None or code == "" else None

    monkeypatch.setattr(checks, "_code_problem", lenient)
    case = _blank_case(make, blank)
    r = make(case).start(case.query).result(timeout=10)
    assert r[0].n_rows == 1 and r[0].column("state") == ("44",)
    assert not r.complete and r[0].state == "partial"
    (leaf,) = [pc for pc in r.coverage.partitions if pc.is_leaf and pc.unresolved]
    assert leaf.partition.path == (("state", "10"),) and leaf.reason == "exception"
    assert [f.kind for f in r.failures] == ["exception"]
    _published_holds_only_codes_and_round_trips(r, tmp_path / "a")
