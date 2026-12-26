"""A segment sealed by a commit that then failed is opened again as it was:
nothing of its sealed form is read afterwards."""

import pytest

from cendat.engine import store as S


def _staged(rows):
    out = S.StagedRows(2, range(2))
    out.write(out.prepare(rows))
    return out


def _refuse(_pieces):
    raise RuntimeError("the pieces could not be installed")


@pytest.fixture
def restored(monkeypatch):
    """A builder whose second commit filled and sealed the open segment, and
    failed; and the segment's token before it."""
    monkeypatch.setattr(S, "SEGMENT_ROWS", 6)
    sealed = []
    seal = S.Segment._sealed_as
    monkeypatch.setattr(S.Segment, "_sealed_as", lambda self, block: sealed.append(block) or seal(self, block))
    builder = S.SegmentBuilder(2)
    builder.commit(_staged([(f"a{i}", "10") for i in range(3)]), partition="p000001", work="w000001")
    token = builder.open.token
    with pytest.raises(RuntimeError):
        builder.commit(_staged([(f"FAILED{i}", "10") for i in range(3)]), partition="p000002", work="w000002", publish=_refuse)
    assert len(sealed) == 1 and sealed[0] is not None  # it was encoded, not only closed
    return builder, token


def test_a_later_replys_rows_are_its_own(restored):
    builder, _token = restored
    segment = builder.open
    assert not segment.sealed and segment.sealed_block is None and segment.encoded_by is None and segment.n_rows == 3
    (piece,) = builder.commit(_staged([("c0", "10"), ("c1", "10")]), partition="p000003", work="w000003")
    assert piece.cells(0) == ["c0", "c1"] and segment.cells(0) == ["a0", "a1", "a2", "c0", "c1"]
    with segment.reading([0]) as (column,):
        assert column.cells(3, 5) == ["c0", "c1"]


def test_what_was_found_of_the_sealed_form_is_not_kept_for_the_open_one(restored):
    builder, token = restored
    assert builder.open.token != token


def test_a_segment_can_be_read_at_every_moment_of_its_sealing(monkeypatch):
    """Its sealed form is there before its rows go."""
    segment = S.Segment.from_rows([("a", "10")], range(2))
    opened = S.Segment.open(2)
    opened.add(S.Block.of(1, [("a",), ("10",)], [[b"a"], [b"10"]]))
    seen = []
    hold = S.Segment._hold

    def watched(self, block):
        seen.append(self.blocks is not None)
        hold(self, block)

    monkeypatch.setattr(S.Segment, "_hold", watched)
    opened.seal()
    assert seen == [True] and opened.cells(0) == segment.cells(0) == ["a"]
