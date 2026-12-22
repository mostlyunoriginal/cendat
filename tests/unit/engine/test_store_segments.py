"""Rows consolidated into segments: replies appended to an open segment a
block at a time, sealed at its limits and encoded over all its rows; the index of pieces
that places each leaf's rows; reading across pieces; a retry sharing a
parent's sealed segments."""

import pytest

from cendat.contracts import Column, RunStateError, Target, Variables
from cendat.engine import store as S
from cendat.engine.store import (
    Block,
    BlockColumn,
    DictColumn,
    IntColumn,
    Piece,
    Segment,
    SegmentBuilder,
    StoredSet,
    TextColumn,
    retained_of,
)

from .helpers import ACS5, COUNTY

COLUMNS = (
    Column(index=0, name="POP", declared_type="int", effective_type="int"),
    Column(index=1, name="NAME", role="name"),
    Column(index=2, name="state", role="geography"),
    Column(index=3, name="county", role="geography"),
)
TARGET = Target(product=ACS5, level=COUNTY, measures=Variables(names=("POP",)))


def reply(state, n, start=0):
    return [(str(1000 + i), f"County {i} – ñ", state, f"{i:03d}") for i in range(start, start + n)]


def _block(*columns):
    return Block.of(len(columns[0]), columns, [S._utf8(c) for c in columns])


def test_a_block_holds_every_column_of_its_rows_as_text_and_reads_any_range():
    block = _block(["a", None, "ñé"], [None, "zz", ""])
    assert block.n_rows == 3 and block.width == 2 and not block.wide
    assert block.cells(0, 0, 3) == ["a", None, "ñé"] and block.cells(1, 0, 3) == [None, "zz", ""]
    assert block.cells(1, 1, 2) == ["zz"] and block.cells(0, 2, 2) == []
    assert block.span(0) == (0, 5) and block.span(1) == (5, 7)
    assert block.nbytes == len(block.blob) + 6 * 4 + S.BLOCK_BYTES == S.Block.size(3, 2, 7)
    with pytest.raises(TypeError):
        block.blob[0] = 1  # immutable


def test_blocks_of_either_width_of_offsets_read_and_join_as_one_column(monkeypatch):
    narrow = _block(["ab", None, "c"])
    monkeypatch.setattr(S, "_BLOCK_WIDE", 1)  # every block with text is wide now
    wide = _block([None, "d"])
    assert wide.wide and not narrow.wide and wide.cells(0, 0, 2) == [None, "d"]
    column = BlockColumn([narrow, wide], S.array("q", [0, 3, 5]), 0)
    assert column.cells(0, 5) == ["ab", None, "c", None, "d"] and column.cells(2, 4) == ["c", None]
    for wide_text in (False, True):
        parts = list(S.text_parts([narrow, wide], 0, wide_text))
        ends = S.array("Q" if wide_text else "I", [e for offsets, _ in parts for e in offsets])
        text = b"".join(bytes(t) for _, t in parts)
        null = S.NULL64 if wide_text else S.NULL32
        assert S.TextColumn(ends, text, null).cells(0, 5) == ["ab", None, "c", None, "d"]
    assert column.type_errors("int") == 3 and list(column.bad_rows("int")) == [0, 2, 4]


def test_replies_are_appended_to_one_segment_and_encoded_when_it_is_sealed():
    b = SegmentBuilder(4)
    first = b.append(reply("10", 3), range(4), partition="p000001", work="w000001")
    second = b.append(reply("44", 4), [0, None, 2, 3], partition="p000002", work="w000002")
    assert first.segment is second.segment and not first.segment.sealed
    assert (first.first, first.n_rows, second.first, second.n_rows) == (0, 3, 3, 4)
    # an open segment reads, a page of it included
    s = StoredSet(target=TARGET, columns=COLUMNS, segments=[first, second])
    assert s.page(2, 5).rows == (("1002", "County 2 – ñ", "10", "002"), ("1000", None, "44", "000"), ("1001", None, "44", "001"))
    assert second.cells(1) == [None] * 4 and first.type_errors(0, "int") == 0 and first.type_errors(1, "int") == 3
    open_bytes = b.nbytes
    b.seal()
    seg = first.segment
    assert seg.sealed and b.open is None and seg.n_rows == 7
    # each column in its smallest form: few rows make a dictionary dearer than the text
    assert [type(c) for c in seg.columns] == [IntColumn, TextColumn, IntColumn, TextColumn]
    assert s.page(0, 7).rows == StoredSet(target=TARGET, columns=COLUMNS, segments=[first, second]).page(0, 7).rows
    assert s.page(2, 5).rows[1] == ("1000", None, "44", "000")
    assert b.nbytes == seg.nbytes + 2 * S.PIECE_BYTES and b.nbytes < open_bytes
    with pytest.raises(RunStateError):
        seg.add(_block(["1"], ["x"], ["10"], ["001"]))
    with pytest.raises(RunStateError):
        seg.take(S.Segment.open(4))
    b.seal()  # nothing open: nothing happens
    assert b.open is None


def test_a_segment_is_sealed_at_its_row_limit_and_a_reply_is_never_split(monkeypatch):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 10)
    b = SegmentBuilder(4)
    pieces = [b.append(reply("10", 4, 4 * k), range(4), partition=f"p00000{k + 1}", work=f"w00000{k + 1}") for k in range(5)]
    segments = []
    for p in pieces:
        if not segments or segments[-1] is not p.segment:
            segments.append(p.segment)
    # 4 + 4 fit; a third reply would pass 10, so it starts the next segment
    assert [s.n_rows for s in segments] == [8, 8, 4] and [s.sealed for s in segments] == [True, True, False]
    big = b.append(reply("10", 25), range(4), partition="p000009", work="w000009")
    assert big.first == 0 and big.n_rows == 25 and big.segment.sealed  # alone, and sealed at once
    assert pieces[4].segment.sealed


def test_a_segment_is_sealed_at_its_size_limit(monkeypatch):
    probe = SegmentBuilder(4)
    probe.append(reply("10", 3), range(4), partition="p000001", work="w000001")
    monkeypatch.setattr(S, "SEGMENT_BYTES", probe.open._held + 1)  # one reply's blocks do not reach it, two do
    b = SegmentBuilder(4)
    p1 = b.append(reply("10", 3), range(4), partition="p000001", work="w000001")
    assert not p1.segment.sealed
    p2 = b.append(reply("10", 3, 3), range(4), partition="p000002", work="w000002")
    assert p2.segment is p1.segment and p1.segment.sealed and b.open is None


def test_columns_are_encoded_over_every_row_of_a_sealed_segment():
    b = SegmentBuilder(2)
    pieces = []
    for k in range(40):  # 40 replies of 5 rows: each alone would be a dictionary of 5
        rows = [(str(k * 5 + i), "10") for i in range(5)]
        pieces.append(b.append(rows, range(2), partition=f"p{k + 1:06d}", work=f"w{k + 1:06d}"))
    b.seal()
    seg = pieces[0].segment
    assert all(p.segment is seg for p in pieces)
    assert isinstance(seg.columns[0], IntColumn) and isinstance(seg.columns[1], DictColumn)
    s = StoredSet(target=TARGET, columns=COLUMNS[:1] + COLUMNS[2:3], segments=pieces)
    assert s.column(0, 197, 200, typed=True) == (197, 198, 199)


def test_a_budget_refusal_stores_nothing():
    b = SegmentBuilder(4)
    b.append(reply("10", 3), range(4), partition="p000001", work="w000001")
    before = (b.nbytes, b.open.n_rows, b.pieces)
    assert b.append(reply("44", 50), range(4), partition="p000002", work="w000002", room=before[0] + 10) is None
    assert (b.nbytes, b.open.n_rows, b.pieces) == before
    assert b.open.columns[1].cells(0, 3) == [f"County {i} – ñ" for i in range(3)]


def test_the_index_not_the_order_of_arrival_decides_the_order_of_rows():
    b = SegmentBuilder(4)
    later = b.append(reply("44", 2), range(4), partition="p000002", work="w000001")
    sooner = b.append(reply("10", 3), range(4), partition="p000001", work="w000002")
    b.seal()
    s = StoredSet(target=TARGET, columns=COLUMNS, segments=[sooner, later])  # ledger order
    assert [r[2] for r in s.page(0, 5).rows] == ["10", "10", "10", "44", "44"]
    assert s.geoid(0) is None and s.column("state", 2, 4) == ("10", "44")
    assert [len(p) for p in s.batches(2)] == [2, 2, 1]
    # the pieces are two spans of one segment, read in the index's order
    assert s._rows.segments == [sooner.segment, sooner.segment] and list(s._rows.firsts) == [2, 0]


def test_pieces_that_follow_each_other_are_read_as_one_span():
    b = SegmentBuilder(4)
    pieces = [b.append(reply("10", 2, 2 * k), range(4), partition=f"p{k + 1:06d}", work=f"w{k + 1:06d}") for k in range(50)]
    b.seal()
    s = StoredSet(target=TARGET, columns=COLUMNS, segments=pieces)
    assert len(s._rows.segments) == 1 and s.n_rows == 100
    spans = list(s._rows.spans(37, 63))
    assert spans == [(pieces[0].segment, 37, 63)]


def test_type_errors_are_counted_within_a_piece_and_found_once():
    b = SegmentBuilder(1)
    good = b.append([("1",), ("2",)], [0], partition="p000001", work="w000001")
    bad = b.append([("x",), ("3",), ("y",)], [0], partition="p000002", work="w000002")
    assert good.type_errors(0, "int") == 0 and bad.type_errors(0, "int") == 2
    more = b.append([("z",)], [0], partition="p000003", work="w000003")  # the open segment grew
    assert more.type_errors(0, "int") == 1 and bad.type_errors(0, "int") == 2
    b.seal()
    assert [p.type_errors(0, "int") for p in (good, bad, more)] == [0, 2, 1]
    assert good.segment.type_errors(0, "int") == 3


def test_a_labelled_segment_is_the_one_piece_of_its_rows():
    seg = Segment.from_rows(reply("10", 3), range(4), partition="p000001", work="w000001")
    piece = Piece.of(seg)
    assert (piece.segment, piece.first, piece.n_rows, piece.partition, piece.work) == (seg, 0, 3, "p000001", "w000001")
    assert Piece.of(piece) is piece and "rows 0 to 3" in repr(piece)
    with pytest.raises(TypeError):
        Piece.of("rows")
    assert "open" in repr(Segment.open(2)) and "rows=3" in repr(seg)
    assert seg.cells(2) == ["10", "10", "10"]


def test_what_pieces_retain_counts_each_segment_once():
    b = SegmentBuilder(4)
    pieces = [b.append(reply("10", 3, 3 * k), range(4), partition=f"p{k + 1:06d}", work=f"w{k + 1:06d}") for k in range(4)]
    b.seal()
    assert retained_of(pieces) == pieces[0].segment.nbytes + 4 * S.PIECE_BYTES == b.nbytes


def test_a_text_column_sealed_from_an_open_one_keeps_every_cell():
    b = SegmentBuilder(1)
    cells = [None if i % 7 == 0 else f"text {i} – ñ" for i in range(300)]
    p = b.append([(c,) for c in cells], [0], partition="p000001", work="w000001")
    b.seal()
    assert isinstance(p.segment.columns[0], TextColumn) and p.cells(0) == cells


def test_a_reply_that_fills_segments_while_staged_is_a_piece_in_each(monkeypatch):
    monkeypatch.setattr(S, "SEGMENT_ROWS", 6)
    b = SegmentBuilder(4)
    small = b.append(reply("10", 3), range(4), partition="p000001", work="w000001")
    staged = S.StagedRows(4, range(4))
    rows = reply("44", 8)
    for a in range(0, 8, 3):  # blocks of 3, 3 and 2 rows: the third starts a second segment
        staged.write(staged.prepare(rows[a:a + 3]))
    assert [s.n_rows for s in staged.segments] == [6, 2] and staged.segments[0].sealed
    assert b.growth(staged) <= staged.nbytes
    before = b.nbytes
    large, rest = b.commit(staged, partition="p000002", work="w000002")
    assert large.segment.sealed and (large.first, large.n_rows) == (0, 6) and large.segment is not small.segment
    # the last segment's blocks join the open one, which the room allowed
    assert rest.segment is small.segment and (rest.first, rest.n_rows) == (3, 2)
    assert b.nbytes - before <= staged_bytes(rows, 3) and b.pieces == 3
    assert b.nbytes == large.segment.nbytes + small.segment.nbytes + 3 * S.PIECE_BYTES
    before = b.nbytes
    assert b.append(reply("44", 9), range(4), partition="p000004", work="w000004", room=before + 10) is None
    assert b.nbytes == before
    b.seal()
    s = StoredSet(target=TARGET, columns=COLUMNS, segments=[small, large, rest])
    assert [r[3] for r in s.page(0, s.n_rows).rows] == ["000", "001", "002"] + [f"{i:03d}" for i in range(8)]


def staged_bytes(rows, size):
    """What staging ``rows`` in batches of ``size`` reserves."""
    staged = S.StagedRows(4, range(4))
    for a in range(0, len(rows), size):
        staged.write(staged.prepare(rows[a:a + size]))
    return staged.nbytes
