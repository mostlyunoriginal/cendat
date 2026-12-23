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
from cendat.engine.store import Segment, StoredFragment, StoredResult, StoredSet, effective_columns, encode_column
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
    cells = [f"value number {i % 300:04d}" for i in range(20_000)]
    col = roundtrip(cells)
    assert isinstance(col, DictColumn) and col.codes.itemsize == 2


@pytest.mark.parametrize("distinct, width", [(256, 1), (257, 2)])
def test_dictionary_preserves_null_and_empty_text_across_code_widths(distinct, width):
    values = [f"value {i}" for i in range(distinct - 2)] + [None, ""]
    col = roundtrip(values * 16)
    assert isinstance(col, DictColumn) and col.codes.itemsize == width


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


def test_a_column_takes_its_smallest_form_and_all_null_columns_work():
    # three distinct texts: a dictionary would hold each one and a code besides
    small = roundtrip(["a", "b", "c"])
    assert isinstance(small, TextColumn) and small.nbytes == 3 + 3 * 4
    assert isinstance(roundtrip(["a", "b", "a"] * 40), DictColumn)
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
    assert fallbacks == (("POP", 1, 0), ("RATE", 1, 0))
    good, none = effective_columns(COLUMNS, [Segment.from_rows(rows("10", 2), range(7), partition="p000001", work="w000001")])
    assert none == () and good[0].effective_type == "int" and good[1].effective_type == "float"
    untyped = (Column(index=0, name="POP", declared_type="int", effective_type="string"),)
    upgraded, _ = effective_columns(untyped, [Segment.from_rows([("1",)], [0], partition="p000001", work="w000001")])
    assert upgraded[0].effective_type == "int"


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------


def result_of(sets, complete=True, holders=()):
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
                        coverage=Coverage(intents=intents, partitions=parts, work=supporting_work(parts)), holders=holders)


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
    geojson = json.dumps({"type": "Polygon", "coordinates": [[[x, 1], [x + 1, 1], [x + 1, 2], [x, 1]]]})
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


# --------------------------------------------------------------------------
# Long integers
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,is_int,value",
    [
        ("9" * 5000, False, None),
        ("-" + "9" * 5000, False, None),
        ("0" * 5000 + "7", True, 7),
        ("+" + "0" * 5000 + "9223372036854775807", True, 2**63 - 1),
        ("-" + "0" * 5000 + "9223372036854775808", True, -(2**63)),
        ("0" * 5000 + "9223372036854775808", False, None),
        ("0" * 5000, True, 0),
        ("-" + "0" * 30, True, 0),
        ("1" + "0" * 19, False, None),
    ],
    ids=["5000-digits", "negative-5000-digits", "zeros-then-7", "zeros-then-max", "zeros-then-min", "zeros-then-over",
         "all-zeros", "negative-zeros", "20-digits"],
)
def test_integer_checks_never_depend_on_unbounded_conversion(text, is_int, value):
    assert parses_int(text) is is_int
    if is_int:
        assert convert([text, None], "int") == [value, None]
    col = encode_column([text] * 3 + [str(i) for i in range(300)])
    assert col.cells(0, 1) == [text]  # raw text is kept exactly


def test_a_declared_integer_measure_with_a_5000_digit_cell_falls_back_to_text():
    huge = "9" * 5000
    seg = Segment.from_rows([(huge, "0.5", "C", "0500000US10001", "C", "10", "001"), *rows("10", 2, start=2)], range(7),
                            partition="p000001", work="w000001")
    columns, fallbacks = effective_columns(COLUMNS, [seg])
    assert columns[0].effective_type == "string" and fallbacks == (("POP", 0, 1),)  # a whole number too large to read
    long_zero = Segment.from_rows([("0" * 5000 + "12", "0.5", "C", "0500000US10001", "C", "10", "001")], range(7),
                                  partition="p000001", work="w000001")
    columns, fallbacks = effective_columns(COLUMNS, [long_zero])
    assert columns[0].effective_type == "int" and fallbacks == ()
    s = StoredSet(target=TARGET, columns=columns, segments=[long_zero])
    assert s.column(0, typed=True) == (12,) and s.column(0) == ("0" * 5000 + "12",)


# --------------------------------------------------------------------------
# Reads, close and leases
# --------------------------------------------------------------------------


class Holder:
    """Counts acquire and release, like the files of a loaded archive."""

    def __init__(self):
        self.count = 0
        self.closed = False

    def acquire(self):
        self.count += 1

    def release(self):
        self.count -= 1
        if self.count <= 0:
            self.closed = True


class BlockingColumn:
    """A column whose reads wait at a gate, to hold a read in progress."""

    kind = "text"

    def __init__(self, inner):
        import threading

        self.inner = inner
        self.entered = threading.Event()
        self.release = threading.Event()

    def __len__(self):
        return len(self.inner)

    def cells(self, a, b):
        self.entered.set()
        assert self.release.wait(10)
        return self.inner.cells(a, b)

    def type_errors(self, kind):
        return 0


def test_a_close_during_a_read_waits_for_the_read_before_releasing_storage():
    import threading

    base = Segment.from_rows(rows("10", 3), range(7), partition="p000001", work="w000001")
    blocking = BlockingColumn(base.columns[0])
    seg = Segment((blocking,) + base.columns[1:], 3, "p000001", "w000001")
    holder = Holder()
    r = result_of([make_set(segs=[seg])], holders=(holder,))
    got = []
    reader = threading.Thread(target=lambda: got.append(r[0].page(0, 3)))
    reader.start()
    assert blocking.entered.wait(5)
    r.close()  # returns at once, for its caller
    assert r.closed and not holder.closed
    with pytest.raises(RunStateError):
        r[0].column(1)
    blocking.release.set()
    reader.join(5)
    assert len(got) == 1 and len(got[0]) == 3
    assert holder.closed and r.holders == ()


def test_a_lease_keeps_storage_valid_after_close_until_it_is_released():
    from cendat.engine.store import ResultLease, lease_result

    f_seg = Segment.from_rows([("9", "10", "001")], range(3), partition="p000001", work="w000003")
    cols = (Column(index=0, name="B"), Column(index=1, name="state", role="geography"), Column(index=2, name="county", role="geography"))
    frag = StoredFragment("w000003", "p000001", cols, f_seg)
    s = StoredSet(target=TARGET, columns=COLUMNS, segments=make_set().segments, fragments=(frag,))
    holder = Holder()
    r = result_of([s], holders=(holder,))
    lease = lease_result(r)
    assert isinstance(lease, ResultLease) and lease.active and "active=True" in repr(lease) and lease.run_id == r.run_id
    r.close()
    assert not holder.closed
    with pytest.raises(RunStateError):
        r[0].page(0, 1)
    with pytest.raises(RunStateError):
        r[0].fragments[0].page(0, 1)
    with pytest.raises(RunStateError):
        lease_result(r)  # a closed result cannot be leased again
    assert lease.segments_of("p000002")[0].n_rows == 4 and lease.columns(0) == COLUMNS
    (held,) = lease.fragments()
    assert lease.fragment_rows(held) == (["B", "state", "county"], [("9", "10", "001")])
    assert lease.features(0) is None and lease.holders == (holder,)
    lease.release()
    lease.release()
    assert holder.closed and not lease.active
    with pytest.raises(RunStateError):
        lease.segments_of("p000001")


def test_a_result_that_offers_no_lease_is_refused_for_retry():
    from cendat.engine.store import lease_result

    class Imitation:
        pass

    with pytest.raises(RunStateError) as info:
        lease_result(Imitation())
    assert info.value.codes == ("retry.incompatible",)


def test_a_shared_fragment_is_read_under_each_results_own_guard():
    f_seg = Segment.from_rows([("9", "10", "001")], range(3), partition="p000001", work="w000003")
    cols = (Column(index=0, name="B"), Column(index=1, name="state", role="geography"), Column(index=2, name="county", role="geography"))
    frag = StoredFragment("w000003", "p000001", cols, f_seg)
    parent = result_of([StoredSet(target=TARGET, columns=COLUMNS, segments=make_set().segments, fragments=(frag,))])
    child = result_of([StoredSet(target=TARGET, columns=COLUMNS, segments=make_set().segments, fragments=parent[0].fragments)])
    assert child[0].fragments[0] is not parent[0].fragments[0] and child[0].fragments[0].segment is f_seg
    parent.close()
    with pytest.raises(RunStateError):
        parent[0].fragments[0].cells("B")
    assert child[0].fragments[0].page(0, 1).rows == (("9", "10", "001"),)


def test_saving_and_estimating_are_reads_too():
    r = result_of([make_set()])
    assert r.estimate_archive_bytes() > 0 and r.retained_bytes > 0
    r.close()
    assert r.retained_bytes == 0  # what the memory holds is not a read of the rows: it never raises
    for call in (lambda: r.estimate_archive_bytes(), lambda: r.save("/nowhere")):
        with pytest.raises(RunStateError):
            call()


# --------------------------------------------------------------------------
# A whole-number measure served with decimals
# --------------------------------------------------------------------------

WHOLE = (Column(index=0, name="PWSSWGT", declared_type="int", effective_type="string"),)
DECIMAL = (Column(index=0, name="RATE", declared_type="float", effective_type="string"),)
#: The values the Bureau sends for a figure it does not publish.
NO_FIGURE = ("-999999999", "-888888888", "-666666666", "-555555555", "-333333333", "-222222222")


def one_column_forms(cells):
    """One column of ``cells`` as a segment in each form the store holds it:
    encoded in the smallest form, as text and offsets, as a dictionary
    (when the cells allow one) and as the blocks a segment is written in."""
    from array import array
    from itertools import accumulate

    from cendat.engine import store as S

    n = len(cells)
    blocks = S._one_column_blocks(list(cells))
    starts = array("q", accumulate((b.n_rows for b in blocks), initial=0))
    out = [Segment((encode_column(list(cells)),), n), Segment((TextColumn.encode(list(cells)),), n),
           Segment((S.BlockColumn(blocks, starts, 0),), n)]
    values = tuple(dict.fromkeys(cells))
    if len(values) <= 256:
        out.append(Segment((DictColumn(values, array("B", map(values.index, cells))),), n))
    return out


class Ints:
    """A segment the store holds as 64-bit integers (as sealing makes of a
    column of whole numbers), in the one form."""

    def __init__(self, values):
        self.values = values

    def cells(self):
        return [None if v is None else str(v) for v in self.values]

    def forms(self):
        from array import array

        from cendat.engine.store import INT64_NULL

        data = array("q", [INT64_NULL if v is None else v for v in self.values])
        return [Segment((IntColumn(data, INT64_NULL),), len(self.values))]


@pytest.mark.parametrize(
    "columns, parts, effective, widened, fallbacks",
    [
        (WHOLE, [["1", "2", None, "-3", "0" * 30 + "7"]], "int", (), ()),
        (WHOLE, [["1", "912.0584", "3", "1500.25"]], "float", (("PWSSWGT", 2),), ()),
        (WHOLE, [["1", "1e3", "2E-2", "7"]], "float", (("PWSSWGT", 2),), ()),
        (WHOLE, [[None, "2.5", None, ".5", "-0.0"]], "float", (("PWSSWGT", 3),), ()),
        (WHOLE, [[*NO_FIGURE, "12", "0.5"]], "float", (("PWSSWGT", 1),), ()),
        (WHOLE, [["1.5", "9" * 25, "2"]], "string", (), (("PWSSWGT", 0, 1),)),
        (WHOLE, [["1.5", "-" + "9" * 19, "2"]], "string", (), (("PWSSWGT", 0, 1),)),
        (WHOLE, [["1.5", "n/a", "2", "3.25"]], "string", (), (("PWSSWGT", 1, 0),)),
        (WHOLE, [["1.5", "n/a", "9" * 25, "9" * 30]], "string", (), (("PWSSWGT", 1, 2),)),
        (WHOLE, [["1.5", "1e999", "inf", "nan", "2"]], "string", (), (("PWSSWGT", 3, 0),)),
        (WHOLE, [[None, None]], "int", (), ()),
        (DECIMAL, [["1", "2.5", "1e3"]], "float", (), ()),
        (DECIMAL, [["1", "2.5", "n/a"]], "string", (), (("RATE", 1, 0),)),
        (WHOLE, [["1", "2", "3"], ["4", "5.5"], ["6"]], "float", (("PWSSWGT", 1),), ()),
        (WHOLE, [["1", "2", "3"], ["4.5", "n/a"]], "string", (), (("PWSSWGT", 1, 0),)),
        (WHOLE, [[str(2**53), "0.5"]], "float", (("PWSSWGT", 1),), ()),
        (WHOLE, [[str(2**53 + 1), "0.5"]], "string", (), (("PWSSWGT", 0, 1),)),
        (WHOLE, [[str(-(2**53 + 1)), "0.5"]], "string", (), (("PWSSWGT", 0, 1),)),
        (WHOLE, [["0" * 20 + str(2**53 + 1), "0.5"]], "string", (), (("PWSSWGT", 0, 1),)),
        (WHOLE, [[str(2**53 + 1), "7"]], "int", (), ()),
        (WHOLE, [Ints([2**53 + 1, None, 3]), ["0.5"]], "string", (), (("PWSSWGT", 0, 1),)),
        (WHOLE, [Ints([2**53, None, 3]), ["0.5"]], "float", (("PWSSWGT", 1),), ()),
        (WHOLE, [Ints([2**53 + 1, 3]), ["4"]], "int", (), ()),
    ],
    ids=["all-whole", "with-decimals", "with-exponents", "with-nulls", "no-figure-values", "oversized-whole",
         "oversized-negative", "not-a-number", "not-a-number-and-oversized", "not-finite", "all-null", "declared-decimal", "declared-decimal-text",
         "decimal-in-a-later-segment", "text-in-a-later-segment", "2**53-and-a-decimal", "2**53+1-and-a-decimal", "-(2**53+1)-and-a-decimal",
         "zeros-then-2**53+1-and-a-decimal", "2**53+1-all-whole", "integer-segment-2**53+1-then-a-decimal",
         "integer-segment-2**53-then-a-decimal", "integer-segment-2**53+1-all-whole"],
)
def test_a_whole_number_measure_served_with_decimals_reads_as_decimal(columns, parts, effective, widened, fallbacks):
    for form in range(4):
        segs = []
        for cells in parts:
            forms = cells.forms() if isinstance(cells, Ints) else one_column_forms(cells)
            segs.append(forms[min(form, len(forms) - 1)])
        got, fell = effective_columns(columns, segs)
        assert got[0].effective_type == effective, (form, parts)
        assert fell == fallbacks
        said = []
        again, _ = effective_columns(columns, segs, widened=said)
        assert again == got and tuple(said) == widened
        cells = [c for cells in parts for c in (cells.cells() if isinstance(cells, Ints) else cells)]
        s = StoredSet(target=Target(product=ACS5, level=COUNTY, measures=Variables(names=(columns[0].name,))),
                      columns=got, segments=segs)
        assert s.column(0) == tuple(cells)  # no cell changes; only how the column is read
        typed = s.column(0, typed=True)
        if effective == "float":
            assert typed == tuple(None if c is None else float(c) for c in cells)
            assert all(v is None or type(v) is float for v in typed)


def test_a_widened_column_counts_only_the_rows_of_its_pieces():
    from cendat.engine.store import Piece

    seg = Segment.from_rows([("1",), ("2",), ("3.5",), ("4",)], [0], partition="p000001", work="w000001")
    whole = Piece(seg, 0, 2, "p000001", "w000001")
    rest = Piece(seg, 2, 2, "p000002", "w000001")
    assert effective_columns(WHOLE, [whole])[0][0].effective_type == "int"
    said = []
    columns, fell = effective_columns(WHOLE, [whole, rest], widened=said)
    assert columns[0].effective_type == "float" and fell == () and said == [("PWSSWGT", 1)]
    assert seg.int_misfits(0) == (1, 0, 0) and whole.int_misfits(0) == (0, 0, 0) and rest.int_misfits(0) == (1, 0, 0)


def test_misfits_by_encoding_say_what_each_cell_is():
    cells = ["1", "2.5", "1e3", "9" * 25, "n/a", None, "-4"]
    for seg in one_column_forms(cells * 3):
        assert seg.int_misfits(0) == (6, 3, 3), type(seg.columns[0]).__name__
        assert seg.int_misfits(0, 7, 14) == (2, 1, 1)
    assert Segment((encode_column([str(i) for i in range(300)]),), 300).int_misfits(0) == (0, 0, 0)


def test_whole_numbers_a_float_cannot_hold_are_counted_in_every_encoding():
    cells = [str(2**53), str(2**53 + 1), "-" + str(2**53 + 1), "0" * 20 + "3", "1.5", None, "9" * 25, "n/a"]
    for seg in one_column_forms(cells * 3):
        assert seg.inexact_ints(0) == 6, type(seg.columns[0]).__name__
        assert seg.inexact_ints(0, 8, 16) == 2
    ints = Ints([2**53, 2**53 + 1, None, -(2**53 + 1), 2**63 - 1, 7]).forms()[0]
    assert ints.inexact_ints(0) == 3 and ints.inexact_ints(0, 0, 1) == 0  # 2**63 - 1 reads back as 2**63
    assert Segment((encode_column([str(i) for i in range(300)]),), 300).inexact_ints(0) == 0  # 32-bit integers


def test_a_widened_set_beside_a_whole_number_set_stacks_as_decimal():
    import dataclasses

    target = Target(product=ACS5.__class__(dataset="acs/acs5", vintage=2022), level=COUNTY, measures=Variables(names=("POP",)))
    cols = (Column(index=0, name="POP", declared_type="int", effective_type="string"),
            Column(index=1, name="state", role="geography"), Column(index=2, name="county", role="geography"))
    widened_rows = [("912.0584", "10", "001"), ("3", "10", "003")]
    whole_rows = [("7", "10", "001"), ("8", "10", "003")]
    sets = []
    for t, data in ((target, widened_rows), (dataclasses.replace(target, product=ACS5), whole_rows)):
        seg = Segment.from_rows(data, range(3), partition="p000001", work="w000001")
        columns, _ = effective_columns(cols, [seg])
        sets.append(StoredSet(target=t, columns=columns, segments=[seg]))
    assert [s.columns[0].effective_type for s in sets] == ["float", "int"]
    v = result_of(sets).view()
    pop = next(j for j, c in enumerate(v.columns) if c.name == "POP")
    assert v.columns[pop].effective_type == "float"
    assert v.column("POP", typed=True) == (912.0584, 3.0, 7.0, 8.0)
    assert [type(x) for x in v.column("POP", typed=True)] == [float] * 4
