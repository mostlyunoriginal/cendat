"""A reply that fails while sealing leaves only the earlier replies' rows."""

import pytest

from cendat.engine import load_result
from cendat.engine import store as S
from cendat.testing import ReferenceEngine, Rows, Scenario, county_case


def _fail_first_encoding(monkeypatch):
    original = S.Segment._encoded

    def fail(self):
        monkeypatch.setattr(S.Segment, "_encoded", original)
        raise MemoryError("injected while sealing")

    monkeypatch.setattr(S.Segment, "_encoded", fail)


def _check_first_state(result):
    assert not result.complete
    (failure,) = result.failures
    assert failure.kind == "exception" and "injected while sealing" in failure.reason
    table = result[0]
    assert table.column("state") == ("10", "10")
    records = result.to_records(allow_incomplete=True)
    assert [(r["state"], r["county"]) for r in records] == [
        ("10", "001"),
        ("10", "003"),
    ]
    (piece,) = table.pieces
    segment = piece.segment
    state = next(c.index for c in table.columns if c.name == "state")
    assert segment.sealed and segment.n_rows == piece.n_rows == table.n_rows == 2
    assert segment.cells(state) == ["10", "10"]


@pytest.mark.parametrize("threshold", ["bytes", "rows"])
def test_failed_seal_leaves_only_committed_rows_in_memory_and_on_disk(
    key, monkeypatch, tmp_path, threshold
):
    states = {"10": ["001", "003"], "44": ["001", "003"]}
    case = county_case(states, variables=("B01001_001E",), geoids=False)
    if threshold == "rows":
        monkeypatch.setattr(S, "SEGMENT_ROWS", 4)
    else:
        # Two replies together reach the normal byte limit, each alone fits.
        header = ("B01001_001E", "NAME", "state", "county")
        name = "x" * (S.SEGMENT_BYTES // 4)
        for state, counties in states.items():
            rows = tuple(("1", name, state, c) for c in counties)
            case.on("data", Rows(header, rows), where={"state": state})
    _fail_first_encoding(monkeypatch)
    folder = tmp_path / "partial"
    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=60) as result:
            assert result._account.outstanding() == {}
            result.save(folder)
            _check_first_state(result)
    with load_result(folder) as loaded:
        _check_first_state(loaded)


def test_failed_commit_of_several_segments_restores_the_builder(monkeypatch):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 4)
    builder = S.SegmentBuilder(1)
    first = builder.append([("a",), ("b",)], [0], partition="p1", work="w1")
    before = builder.nbytes
    staged = S.StagedRows(1, [0])
    # A full private segment followed by two rows that fill the shared one.
    staged.write(staged.prepare([("x",)] * 4))
    staged.write(staged.prepare([("y",)] * 2))
    _fail_first_encoding(monkeypatch)
    with pytest.raises(MemoryError, match="injected while sealing"):
        builder.commit(staged, partition="p2", work="w2")
    assert builder.segments == [first.segment]
    assert builder.nbytes == before and builder.pieces == 1
    assert first.segment.cells(0) == ["a", "b"]
    second = builder.append([("c",), ("d",)], [0], partition="p3", work="w3")
    assert first.segment is second.segment and first.segment.sealed
    assert first.segment.cells(0) == ["a", "b", "c", "d"]


def test_failed_plain_seal_restores_the_offsets_even_with_a_live_view(monkeypatch):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 2)
    builder = S.SegmentBuilder(1)
    first = builder.append([("a",)], [0], partition="p1", work="w1")
    views = []

    def fail(segment):
        segment.seal_plain()
        # A failing call can still hold the read-only view while unwinding.
        views.append(segment.starts)
        raise MemoryError("injected after exporting offsets")

    with monkeypatch.context() as patch:
        patch.setattr(S.Segment, "seal", fail)
        with pytest.raises(MemoryError, match="injected after exporting offsets"):
            builder.append([("b",)], [0], partition="p2", work="w2")
    assert builder.open is first.segment and not first.segment.sealed
    assert list(first.segment.starts) == [0, 1]
    assert len(first.segment.columns[0]) == 1
    second = builder.append([("c",)], [0], partition="p3", work="w3")
    assert second.segment.cells(0) == ["a", "c"]


def test_failed_third_reply_restores_both_open_blocks_and_the_archive(key, monkeypatch, tmp_path):
    case = county_case({"10": ["001", "003"], "11": ["001", "003"], "44": ["001", "003"]})
    monkeypatch.setattr(S, "SEGMENT_ROWS", 6)
    _fail_first_encoding(monkeypatch)
    folder = tmp_path / "two-replies"

    def check(result):
        assert not result.complete and len(result.failures) == 1
        assert "injected while sealing" in result.failures[0].reason
        table = result[0]
        assert table.n_rows == 4
        assert table.column("state") == ("10", "10", "11", "11")
        assert table.column("county") == ("001", "003", "001", "003")
        assert sum(p.n_rows for p in table.pieces) == 4
        assert {p.segment.n_rows for p in table.pieces} == {4}

    with ReferenceEngine(Scenario(case), key) as engine:
        with engine.start(case.query).result(timeout=60) as result:
            check(result)
            result.save(folder)
    with load_result(folder) as loaded:
        check(loaded)


def test_rollback_restores_offsets_and_counters_of_a_multiblock_segment(monkeypatch):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 6)
    builder = S.SegmentBuilder(1)
    first = builder.append([("a",), ("b",)], [0], partition="p1", work="w1")
    second = builder.append([("c",), ("d",)], [0], partition="p2", work="w2")
    segment = first.segment
    assert segment is second.segment and len(segment.blocks) == 2
    before = builder.nbytes, segment.nbytes, builder.pieces
    _fail_first_encoding(monkeypatch)
    with pytest.raises(MemoryError, match="injected while sealing"):
        builder.append([("x",), ("y",)], [0], partition="p3", work="w3")
    assert (builder.nbytes, segment.nbytes, builder.pieces) == before
    assert list(segment.starts) == [0, 2, 4] and len(segment.blocks) == 2
    assert segment.cells(0) == ["a", "b", "c", "d"]
    assert builder.append([("e",), ("f",)], [0], partition="p4", work="w4").segment is segment
    assert segment.cells(0) == ["a", "b", "c", "d", "e", "f"]
