"""What a caller can hold: every published result holds sealed segments
only, and a sealed segment is read safely from several threads at once."""

import threading

import pytest

from cendat.contracts import Column, RunSettings, RunState, RunStateError, Target, Variables
from cendat.engine import load_result
from cendat.engine import store as S
from cendat.engine.store import Segment, SegmentBuilder, StoredSet
from cendat.testing import Gate, ReferenceEngine, Retryable, Scenario, Stall, county_case

from .helpers import ACS5, COUNTY

STATES = {"10": ["001", "003", "005"], "44": ["001", "003"], "50": ["001"]}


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


def segments_of(result):
    """Every segment a result's rows and fragments are in."""
    out = [p.segment for s in result.sets for p in s.pieces]
    out += [f.segment for s in result.sets for f in s.fragments]
    return out


def all_sealed(result):
    segments = segments_of(result)
    return bool(segments) and all(s.sealed for s in segments)


def test_a_fresh_run_publishes_sealed_segments(make):
    case = county_case(STATES)
    r = make(case).start(case.query).result(timeout=10)
    assert r.complete and all_sealed(r)


def test_a_cancelled_run_publishes_sealed_segments(make):
    case = county_case(STATES)
    gate = Gate()
    case.on("data", Stall(gate), where={"state": "44"})
    run = make(case).start(case.query, settings=RunSettings(max_workers=1))
    assert gate.wait_entered(5)
    run.cancel()
    r = run.result(timeout=10)
    assert run.state == RunState.CANCELLED and r[0].n_rows == 3 and all_sealed(r)


def test_a_retry_publishes_sealed_segments_and_shares_its_parents(make, tmp_path):
    case = county_case(STATES)
    case.on("data", *[Retryable()] * 4, where={"state": "44"})
    e = make(case)
    parent = e.start(case.query).result(timeout=10)
    assert not parent.complete and all_sealed(parent)
    child = e.retry(parent).result(timeout=10)
    assert child.complete and all_sealed(child)
    shared = {id(s) for s in segments_of(parent)} & {id(s) for s in segments_of(child)}
    assert shared  # the parent's settled pieces, in the parent's sealed segment
    child.save(tmp_path / "c")
    with load_result(tmp_path / "c") as loaded:
        assert loaded.complete and all_sealed(loaded)


def test_a_sealed_segment_refuses_to_change():
    seg = Segment.from_rows([("1", "10")], range(2))
    other = Segment.open(2)
    block = S.Block.of(1, [("2",), ("10",)], [[b"2"], [b"10"]])
    for change in (lambda: seg.add(block), lambda: seg.take(other), lambda: other.take(seg)):
        with pytest.raises(RunStateError) as info:
            change()
        assert info.value.codes == ("run.bad_state",)


THREADS = 8
ROUNDS = 25


def test_a_sealed_segment_reads_the_same_from_several_threads():
    """Readers race to count the rows that do not parse, and read typed
    columns, on one sealed segment: every answer is the one a single thread
    gives (a sealed segment keeps nothing it computes for a reader)."""
    columns = (Column(index=0, name="A", declared_type="int", effective_type="string"),
               Column(index=1, name="B", declared_type="float", effective_type="string"),
               Column(index=2, name="C", declared_type="int", effective_type="int"),
               Column(index=3, name="state", role="geography"))
    rows = [(str(i) if i % 7 else "x", f"{i}.5" if i % 11 else "n/a", str(i), "10") for i in range(3000)]
    b = SegmentBuilder(4)
    pieces = [b.append(rows[k:k + 30], range(4), partition=f"p{k // 30 + 1:06d}", work=f"w{k // 30 + 1:06d}")
              for k in range(0, 3000, 30)]
    b.seal()
    seg = pieces[0].segment
    s = StoredSet(target=Target(product=ACS5, level=COUNTY, measures=Variables(names=("A", "B", "C"))), columns=columns,
                  segments=pieces)
    questions = [(j, kind) for j in range(3) for kind in ("int", "float")]

    def answers():
        per_piece = [tuple(p.type_errors(j, kind) for p in pieces) for j, kind in questions]
        return per_piece, tuple(seg.type_errors(j, kind, 100, 2900) for j, kind in questions), s.column("C", typed=True)

    expected = answers()
    assert sum(expected[0][0]) == 3000 // 7 + 1  # column A, read as int: "x" every seventh row
    wrong = []
    for _ in range(ROUNDS):
        start = threading.Barrier(THREADS)

        def read():
            start.wait(10)
            try:
                got = answers()
            except Exception as exc:  # noqa: BLE001 - a read that raises is a wrong answer
                got = exc
            if got != expected:
                wrong.append(got)

        threads = [threading.Thread(target=read) for _ in range(THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert not any(t.is_alive() for t in threads)
    assert wrong == []
    assert answers() == expected


@pytest.fixture(params=["as this Python needs", "one each"])
def views(request, monkeypatch):
    """The way readers of a sealed buffer get their views on this Python, and
    the way they do where threads run without the interpreter lock, which is
    right on every build."""
    if request.param == "one each":
        monkeypatch.setattr(S, "ONE_VIEW", False)


@pytest.mark.parametrize("form", ["fresh", "loaded", "mapped"])
def test_one_result_read_by_several_threads_stays_readable(make, tmp_path, views, form):
    """Eight readers of one open result, as a run left it or read back from a
    folder (into memory, or as maps of its files): pages, columns and typed
    columns. Every read is right, none raises, and the result can still be
    read afterwards, and closed."""
    case = county_case({s: [f"{c:03d}" for c in range(1, 60, 2)] for s in ("01", "10", "44")})
    result = make(case).start(case.query).result(timeout=10)
    names = range(len(result[0].columns))
    if form != "fresh":
        result.save(tmp_path / "saved")
    outcomes = []
    for _ in range(4):
        opened = result if form == "fresh" else load_result(tmp_path / "saved", map_files=form == "mapped")
        rows = opened[0]
        assert {c.kind for p in rows.pieces for c in p.segment.columns} == {"text", "dict", "int"}

        def read():
            return (rows.page(0, 90).rows, rows.page(10, 40, typed=True).rows, [rows.column(j) for j in names],
                    [rows.column(j, typed=True) for j in names])

        expected = read()
        assert len(expected[0]) == 90
        start = threading.Barrier(THREADS)

        def reader():
            start.wait(10)
            for _ in range(ROUNDS):
                try:
                    outcomes.append(read() == expected)
                except Exception as exc:  # noqa: BLE001 - every outcome is looked at below
                    outcomes.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=reader) for _ in range(THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        assert not any(t.is_alive() for t in threads)
        assert set(outcomes) == {True}, set(outcomes)
        assert read() == expected
        if form != "fresh":
            opened.close()
    assert len(outcomes) == 4 * THREADS * ROUNDS


def test_a_mapped_result_closes_while_an_exception_keeps_a_readers_view(make, tmp_path, monkeypatch):
    """The frames of an exception hold what a read had in hand, a view of the
    file perhaps. The result closes all the same, and nothing of it can be
    read any more."""
    monkeypatch.setattr(S, "ONE_VIEW", False)  # each reader has a view of its own
    case = county_case(STATES)
    make(case).start(case.query).result(timeout=10).save(tmp_path / "saved")
    opened = load_result(tmp_path / "saved", map_files=True)
    column = opened[0].pieces[0].segment.columns[0]
    _name, kept = column.buffers()[0]
    held = kept.tolist()
    opened.close()
    assert opened.closed and kept.tolist() == held  # the map is there while the view is
    with pytest.raises(TypeError):
        column.buffers()
    with pytest.raises(RunStateError):
        opened[0].page(0, 1)
