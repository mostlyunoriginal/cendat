"""Result storage: column encodings, segments, result sets, views,
geometry, fragments and the result."""

import json

import pytest

from cendat.contracts import (
    ALL,
    Column,
    Coverage,
    Feature,
    Group,
    IncompleteResultError,
    Intent,
    Page,
    Partition,
    PartitionCoverage,
    QueryError,
    Result,
    ResultSet,
    RunStateError,
    TableView,
    Target,
    Variables,
)
from cendat.engine import Segment, StoredFragment, StoredResult, StoredSet, effective_columns, encode_column
from cendat.engine.store import DictColumn, IntColumn, TextColumn, convert, parses_float, parses_int

from .helpers import ACS5, COUNTY, query, supporting_work

# --------------------------------------------------------------------------
# Encodings
# --------------------------------------------------------------------------


def roundtrip(cells):
    col = encode_column(list(cells))
    assert len(col) == len(cells)
    assert col.cells(0, len(cells)) == list(cells)
    for a, b in ((0, 0), (1, 3), (len(cells) - 1, len(cells))):
        assert col.cells(a, b) == list(cells)[a:b]
    return col


def test_few_distinct_values_become_a_dictionary():
    col = roundtrip(["01", None, "01", "02"] * 100)
    assert isinstance(col, DictColumn) and col.codes.itemsize == 1


def test_many_distinct_values_use_two_byte_codes():
    cells = [str(i % 600) for i in range(3000)]
    col = roundtrip(cells)
    assert isinstance(col, DictColumn) and col.codes.itemsize == 2


def test_canonical_integers_become_integers():
    cells = [str(i * 7919 - 50_000) for i in range(500)] + [None]
    col = roundtrip(cells)
    assert isinstance(col, IntColumn) and col.data.itemsize == 4
    assert col.ints(0, 3) == [-50000, -42081, -34162]
    big = roundtrip([str(2**40 + i) for i in range(300)])
    assert isinstance(big, IntColumn) and big.data.itemsize == 8


@pytest.mark.parametrize(
    "special",
    ["007", "+5", "1_000", "-0", " 5", str(2**63), str(-(2**31)), str(-(2**63)), "١٢"],
)
def test_text_that_is_not_a_canonical_integer_stays_exact(special):
    cells = [str(i) for i in range(400)] + [special]
    col = roundtrip(cells)
    assert not isinstance(col, IntColumn) or special == str(-(2**31))


def test_text_keeps_unicode_nulls_and_empty_strings():
    cells = [f"Cañón {i} – “x”" if i % 3 else (None if i % 2 else "") for i in range(300)]
    col = roundtrip(cells)
    assert isinstance(col, TextColumn)
    assert col.nbytes > 0 and dict(col.buffers()).keys() == {"ends", "blob"}


def test_small_segments_always_use_a_dictionary_and_all_null_columns_work():
    assert isinstance(roundtrip(["a", "b", "c"]), DictColumn)
    assert isinstance(roundtrip([None] * 500), DictColumn)
    assert roundtrip([]).cells(0, 0) == []


def test_wide_text_offsets_are_used_past_two_gigabytes():
    col = TextColumn.encode(["ab", None, "c"])
    assert col.null_bit == 1 << 31
    wide = TextColumn(col.ends.__class__("Q", [2, 2 | (1 << 63), 3]), col.blob, 1 << 63)
    assert wide.cells(0, 3) == ["ab", None, "c"]


@pytest.mark.parametrize("text,is_int,is_float", [
    ("12", True, True), ("-3", True, True), ("+4", True, True), ("1.5", False, True), (".5", False, True),
    ("1e3", False, True), ("1e999", False, False), ("nan", False, False), ("inf", False, False),
    ("9223372036854775807", True, True), ("9223372036854775808", False, True), ("1,000", False, False),
    ("", False, False), ("N", False, False),
])
def test_parsing_rules(text, is_int, is_float):
    assert parses_int(text) is is_int and parses_float(text) is is_float


def test_type_errors_by_encoding():
    assert encode_column([str(i) for i in range(500)]).type_errors("int") == 0
    d = encode_column(["1", "x", "1", None] * 50)
    assert d.type_errors("int") == 50 and d.type_errors("float") == 50
    assert encode_column(["1", "2", "3"]).type_errors("float") == 0
    t = encode_column([f"{i}.5" for i in range(400)] + ["bad"])
    assert t.type_errors("float") == 1 and t.type_errors("int") == 401
    assert convert(["1", None], "int") == [1, None] and convert(["1.5"], "float") == [1.5] and convert(["x"], "string") == ["x"]


# --------------------------------------------------------------------------
# Sets
# --------------------------------------------------------------------------

COLUMNS = (
    Column(index=0, name="POP", declared_type="int", effective_type="int"),
    Column(index=1, name="RATE", declared_type="float", effective_type="float"),
    Column(index=2, name="NAME", role="name"),
    Column(index=3, name="GEO_ID", role="geoid"),
    Column(index=4, name="NAME", occurrence=2, role="name"),
    Column(index=5, name="state", role="geography"),
    Column(index=6, name="county", role="geography"),
)
TARGET = Target(product=ACS5, level=COUNTY, measures=Variables(names=("POP", "RATE")))


def rows(state, n, start=0):
    return [
        (str(100 + i), f"{i}.5", f"C{i}", f"0500000US{state}{i:03d}", f"C{i}", state, f"{i:03d}")
        for i in range(start, start + n)
    ]


def make_set(features=None, segs=None):
    segs = segs if segs is not None else [
        Segment.from_rows(rows("10", 3), range(7), partition="p000001", work="w000001"),
        Segment.from_rows(rows("44", 4), range(7), partition="p000002", work="w000002"),
    ]
    return StoredSet(target=TARGET, columns=COLUMNS, segments=segs, features=features)


def test_a_set_implements_the_result_set_interface_and_reads_pages_across_segments():
    s = make_set()
    assert isinstance(s, ResultSet) and s.n_rows == 7 and "rows=7" in repr(s)
    page = s.page(2, 5)
    assert isinstance(page, Page) and (page.start, page.stop) == (2, 5)
    assert [r[3] for r in page.rows] == ["0500000US10002", "0500000US44000", "0500000US44001"]
    assert s.page(5, 100).stop == 7 and len(s.page(9, 12)) == 0
    assert s.page(0, 2, columns=["POP", 6]).rows == (("100", "000"), ("101", "001"))
    typed = s.page(0, 1, typed=True).rows[0]
    assert typed[:2] == (100, 0.5) and typed[2] == "C0"


def test_column_batches_and_geoid():
    s = make_set()
    assert s.column("POP", typed=True) == (100, 101, 102, 100, 101, 102, 103)
    assert s.column(0, 3, 4) == ("100",)
    assert [len(p) for p in s.batches(3)] == [3, 3, 1]
    assert [p.start for p in s.batches(3, columns=["county"], typed=True)] == [0, 3, 6]
    assert s.geoid(3) == "0500000US44000"
    assert [s.geoid(i) for i in range(7)] == list(s.column("GEO_ID"))


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.page(-1, 2),
        lambda s: s.page(3, 2),
        lambda s: s.page(0, 2, columns=["NOPE"]),
        lambda s: s.page(0, 2, columns=["NAME"]),
        lambda s: s.page(0, 2, columns=[99]),
        lambda s: s.page(0, 2, columns=[True]),
        lambda s: s.page(0, 2, columns=[1.5]),
        lambda s: s.page("0", 2),
        lambda s: s.column("NAME"),
        lambda s: list(s.batches(0)),
        lambda s: list(s.batches(True)),
        lambda s: s.geoid(7),
        lambda s: s.geoid(-1),
    ],
)
def test_bad_reads_raise_query_error(call):
    with pytest.raises(QueryError) as info:
        call(make_set())
    assert info.value.codes == ("query.bad_value",)


def test_a_repeated_name_is_read_by_index():
    s = make_set()
    assert s.column(4) == s.column(2)


def test_a_set_whose_columns_were_never_learned_cannot_be_read():
    s = StoredSet(target=TARGET, columns=None)
    assert s.n_rows == 0
    for call in (lambda: s.page(0, 1), lambda: s.column(0), lambda: list(s.batches()), lambda: s.geoid(0)):
        with pytest.raises(QueryError):
            call()


def test_a_set_without_geoids_has_none():
    cols = (Column(index=0, name="POP"), Column(index=1, name="state", role="geography"))
    s = StoredSet(target=TARGET, columns=cols, segments=[Segment.from_rows([("1", "10")], range(2), partition="p000001", work="w000001")])
    assert s.geoid(0) is None


def test_segments_map_reply_columns_by_position_and_fill_missing_with_nulls():
    seg = Segment.from_rows([("a", "1"), ("b", "2")], [1, None, 0], partition="p000001", work="w000001")
    assert [c.cells(0, 2) for c in seg.columns] == [["1", "2"], [None, None], ["a", "b"]]
    assert seg.type_errors(0, "int") == 0 and seg.type_errors(2, "int") == 2 and "rows=2" in repr(seg)
    with pytest.raises(ValueError):
        Segment((encode_column(["a"]),), 2, "p000001", "w000001")
    empty = Segment.from_rows([], [0, 1], partition="p000001", work="w000001")
    assert empty.n_rows == 0


def test_effective_types_fall_back_to_text_and_say_how_many_cells():
    segs = [Segment.from_rows([("1", "2.5", "x", "x", "x", "10", "001"), ("n/a", "x", "y", "y", "y", "10", "003")], range(7),
                              partition="p000001", work="w000001")]
    cols, fallbacks = effective_columns(COLUMNS, segs)
    assert cols[0].effective_type == "string" and cols[1].effective_type == "string"
    assert fallbacks == (("POP", 1), ("RATE", 1))
    good, none = effective_columns(COLUMNS, [Segment.from_rows(rows("10", 2), range(7), partition="p000001", work="w000001")])
    assert none == () and good[0].effective_type == "int" and good[1].effective_type == "float"
    untyped = (Column(index=0, name="POP", declared_type="int", effective_type="string"),)
    upgraded, _ = effective_columns(untyped, [Segment.from_rows([("1",)], [0], partition="p000001", work="w000001")])
    assert upgraded[0].effective_type == "int"


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------


def result_of(sets, complete=True):
    intents = tuple(Intent(id=f"i{i + 1:04d}", target=i, clauses=(0,)) for i in range(len(sets)))
    parts = tuple(
        PartitionCoverage(partition=Partition(id=f"p{i + 1:06d}", target=i, clauses=(0,), path=(), codes=ALL),
                          data="answered" if complete else "unresolved", reason=None if complete else "server_error",
                          rows=s.n_rows if complete else 0)
        for i, s in enumerate(sets)
    )
    from datetime import datetime, timezone

    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    q = query()
    if len(sets) > 1:
        from cendat.contracts import Query

        q = Query(targets=tuple(s.target for s in sets), scope=q.scope)
    return StoredResult(run_id="r-00000000000000aa", parent_run_id=None, query=q, plan_digest="sha256:00",
                        catalog_generation=1, started_at=now, finished_at=now, sets=tuple(sets),
                        coverage=Coverage(intents=intents, partitions=parts, work=supporting_work(parts)))


def other_set():
    target = Target(product=ACS5.__class__(dataset="acs/acs5", vintage=2022), level=COUNTY, measures=Group(name="B01001"))
    cols = (
        Column(index=0, name="POP", declared_type="int", effective_type="string"),
        Column(index=1, name="EXTRA", declared_type="int", effective_type="int"),
        Column(index=2, name="product"),
        Column(index=3, name="state", role="geography"),
        Column(index=4, name="county", role="geography"),
    )
    seg = Segment.from_rows([("x", "5", "mine", "10", "009"), ("7", "6", "mine", "10", "011")], range(5), partition="p000001", work="w000001")
    return StoredSet(target=target, columns=cols, segments=[seg])


def test_a_view_stacks_sets_with_context_columns_and_a_union_of_columns():
    r = result_of([make_set(), other_set()])
    v = r.view()
    assert isinstance(v, TableView) and v.n_rows == 9 and "rows=9" in repr(v)
    names = [c.name for c in v.columns]
    assert names[:4] == ["product_ctx", "vintage", "sumlev", "desc"]
    assert names[4:] == ["POP", "RATE", "NAME", "GEO_ID", "NAME", "state", "county", "EXTRA", "product"]
    assert v.columns[1].effective_type == "int" and v.columns[1].role == "context"
    assert v.columns[4].effective_type == "string"  # int in one set, text in the other
    page = v.page(6, 9)
    assert page.rows[0][:4] == ("acs/acs5", "2023", "050", "county")
    assert page.rows[1][:4] == ("acs/acs5", "2022", "050", "county")
    assert page.rows[1][4] == "x" and page.rows[1][5] is None and page.rows[1][-1] == "mine"
    typed = v.page(6, 9, typed=True)
    assert typed.rows[0][1] == 2023 and typed.rows[2][4] == "7" and typed.rows[2][-2] == 6 and typed.rows[0][5] == 3.5
    assert v.row_id(0) == (0, 0) and v.row_id(8) == (1, 1)
    assert v.column("EXTRA") == (None,) * 7 + ("5", "6")
    assert [len(p) for p in v.batches(4, columns=["vintage", 5])] == [4, 4, 1]
    with pytest.raises(QueryError):
        v.row_id(9)
    with pytest.raises(QueryError):
        v.column("NAME")


def test_a_view_of_chosen_sets_names_rows_by_the_result_set_index():
    r = result_of([make_set(), other_set()])
    v = r.view([1])
    assert v.n_rows == 2 and v.row_id(1) == (1, 1)
    assert [c.name for c in v.columns][:4] == ["product_ctx", "vintage", "sumlev", "desc"]
    for bad in ([2], [0, 0], "0", 3, [True]):
        with pytest.raises(QueryError):
            r.view(bad)


def test_context_names_step_aside_repeatedly():
    from cendat.engine.store import _context_names

    assert _context_names({"product", "product_ctx", "vintage"}) == ["product_ctx_", "vintage_ctx", "sumlev", "desc"]


# --------------------------------------------------------------------------
# Geometry and fragments
# --------------------------------------------------------------------------


def feature(geoid, x):
    geojson = json.dumps({"type": "Point", "coordinates": [x, 1]})
    return Feature(geoid=geoid, geojson=geojson, bounds=(x, 1, x + 1, 2))


def test_geometry_links_rows_and_features_both_ways():
    features = {"0500000US10000": feature("0500000US10000", 1), "0500000US44003": feature("0500000US44003", 5),
                "0500000US99999": feature("0500000US99999", 9)}
    s = make_set(features=features)
    g = s.geometry
    assert (g.n_features, g.matched_rows, g.unmatched_rows) == (2, 2, 5) and g.crs == "EPSG:4326"
    assert g.bounds == (1.0, 1.0, 6.0, 2.0) and "features=2" in repr(g)
    assert g.rows("0500000US44003") == (6,) and g.rows("nothing") == ()
    assert s.geoid(6) == "0500000US44003" and g.feature(s.geoid(6)).geoid == "0500000US44003"
    assert g.feature("0500000US99999") is None
    assert sorted(f.geoid for f in g.features()) == ["0500000US10000", "0500000US44003"]
    assert make_set(features={}).geometry.bounds is None


def test_a_fragment_is_readable_but_apart_from_rows():
    seg = Segment.from_rows([("1", "10", "001"), ("2", "10", "003")], range(3), partition="p000001", work="w000002")
    cols = (Column(index=0, name="B"), Column(index=1, name="state", role="geography"), Column(index=2, name="county", role="geography"))
    f = StoredFragment("w000002", "p000001", cols, seg)
    assert f.n_rows == 2 and f.page(1, 5).rows == (("2", "10", "003"),) and f.cells("county") == ["001", "003"]
    assert "rows=2" in repr(f)
    s = StoredSet(target=TARGET, columns=COLUMNS, fragments=(f,), state="unresolved")
    assert s.n_rows == 0 and s.fragments == (f,)


# --------------------------------------------------------------------------
# The result
# --------------------------------------------------------------------------


def test_a_result_implements_the_interface():
    r = result_of([make_set()])
    assert isinstance(r, Result)
    assert len(r) == 1 and r[0].n_rows == 7 and list(r) == [r[0]]
    assert r.column_names == ("POP", "RATE", "NAME", "GEO_ID", "state", "county")
    assert r.complete and r.data_complete and r.raise_for_incomplete() is r
    assert "complete" in repr(r) and r.retained_bytes > 0
    assert r.segments_of("p000002")[0].work == "w000002" and r.segments_of("p999999") == ()
    assert r.fragments_of("p000001") == ()


def test_raise_for_incomplete_carries_the_result():
    r = result_of([make_set()], complete=False)
    with pytest.raises(IncompleteResultError) as info:
        r.raise_for_incomplete()
    assert info.value.result is r and info.value.codes == ("result.incomplete",)
    with pytest.raises(IncompleteResultError):
        r.raise_for_incomplete(geometry=False)


def test_geometry_alone_raises_only_when_asked():
    s = make_set()
    intents = (Intent(id="i0001", target=0, clauses=(0,), geometry=True),)
    pc = PartitionCoverage(partition=Partition(id="p000001", target=0, clauses=(0,), path=(), codes=ALL), data="answered",
                           geometry="unresolved", reason="incomplete_geometry", rows=7, rows_without_geometry=2)
    from datetime import datetime, timezone

    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    r = StoredResult(run_id="r-00000000000000aa", parent_run_id=None, query=query(), plan_digest=None, catalog_generation=1,
                     started_at=now, finished_at=now, sets=(s,), coverage=Coverage(intents=intents, partitions=(pc,), work=supporting_work((pc,))))
    assert r.raise_for_incomplete(geometry=False) is r
    with pytest.raises(IncompleteResultError) as info:
        r.raise_for_incomplete()
    assert "boundaries" in str(info.value)


def test_a_closed_result_refuses_to_read_rows():
    r = result_of([make_set()])
    with r:
        assert r[0].page(0, 1)
    assert r.closed
    r.close()
    for call in (lambda: r[0].page(0, 1), lambda: r.view(), lambda: r.save("/nowhere"), lambda: r.estimate_archive_bytes()):
        with pytest.raises(RunStateError):
            call()
