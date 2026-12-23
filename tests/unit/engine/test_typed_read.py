"""Typed reads of stored columns give exactly what converting each cell
gives, in every column form, across any number of segments and pieces,
and do not parse each cell again when the column holds its values once.

The reference is the reader that converts every cell it reads with
:func:`cendat.engine.store.convert` (``reference_read`` below): each test
reads the same rows with it and with the store's own reader, and compares
the values type for type (``repr`` tells ``-0.0`` from ``0.0`` and a float
from an int), the records, and the frames of polars and pandas cell for
cell and dtype for dtype. The cells are drawn from the store's grammar of
whole and decimal numbers, at random and from a table of awkward forms,
with forms the grammar refuses placed inside and outside the rows read.
"""

import random
from array import array

import pytest

from cendat.contracts import Column, ConversionError, Target, Variables
from cendat.engine import store as S
from cendat.engine.store import (
    INT64_MAX,
    INT64_MIN,
    Block,
    DictColumn,
    IntColumn,
    Piece,
    Segment,
    StoredSet,
    TextColumn,
    convert,
    encode_column,
)

from .helpers import ACS5, COUNTY
from .test_store import result_of

# --------------------------------------------------------------------------
# The grammar of cells
# --------------------------------------------------------------------------

#: Whole numbers the store reads as 64-bit integers, in every spelling it
#: accepts.
WHOLE = [
    "0", "7", "-7", "+7", "007", "-0", "+0", "-007", "+007", "0000",
    str(INT64_MAX), str(INT64_MIN), "+" + str(INT64_MAX), "000" + str(INT64_MAX), "-000" + str(-INT64_MIN),
    str(INT64_MAX - 1), str(INT64_MIN + 1), str(2**53 + 1), str(-(2**31)), str(2**31), "-666666666",
    "0" * 40 + "5", "-" + "0" * 40,
]
#: Whole numbers outside 64 bits: decimal numbers to the store, never
#: integers.
OVERSIZED = [str(INT64_MAX + 1), str(INT64_MIN - 1), "1" * 25, "-" + "9" * 30, "1" + "0" * 400]
#: Finite decimal numbers that are not whole numbers in the grammar.
DECIMAL = [
    "1e3", "1E3", ".5", "5.", "-0.0", "+.5e+2", "1.5", "-666666666.0", "1e-300", "1e308", "0.1", "00.5",
    "-.0", "+5.e-1", "1.7976931348623157e308", "4.9e-324", "123456789012345678901.5",
]
#: Text the grammar refuses as a number. ``float`` reads some of them
#: (``"inf"``, ``" 7"``, ``"1_000"``, ``"1e999"``), which is what
#: :func:`convert` gives for a decimal column; the integer grammar
#: refuses them all.
REFUSED = [
    "", " ", " 7", "7 ", "\t7", "7\n", "1_000", "\u0661\u0662", "\uff11", "0x10", "0b1", "inf", "-inf", "nan",
    "NaN", "Infinity", "1e", "--1", "+-1", "1.2.3", "abc", "1e999", ".", "e5", "1,000", "\u00b2", "7\x00",
]


def whole(rng):
    sign = rng.choice(("", "", "-", "+"))
    zeros = "0" * rng.choice((0, 0, 0, 1, 2, 19))
    digits = str(rng.randrange(min(10 ** rng.randint(1, 19), INT64_MAX)))
    return sign + zeros + digits


def decimal(rng):
    sign = rng.choice(("", "-", "+"))
    left = str(rng.randrange(10 ** rng.randint(1, 8))) if rng.random() < 0.8 else ""
    right = str(rng.randrange(10 ** rng.randint(1, 8))) if rng.random() < 0.6 or not left else ""
    body = left + "." + right if rng.random() < 0.8 or not left else left
    exponent = rng.choice(("", "", "e" + str(rng.randint(-30, 30)), "E+" + str(rng.randint(0, 9))))
    if body == left and not exponent:
        exponent = "e1"
    return sign + body + exponent


def cell(rng, kind, refused=0.0):
    """A cell of a column whose type is ``kind``; with probability
    ``refused``, one the grammar may refuse for it."""
    r = rng.random()
    if r < 0.05:
        return None
    if r < 0.05 + refused:
        return rng.choice(REFUSED + OVERSIZED + (DECIMAL if kind == "int" else []))
    if rng.random() < 0.15:
        return rng.choice(WHOLE + (DECIMAL + OVERSIZED if kind == "float" else []))
    if kind == "float" and rng.random() < 0.5:
        return decimal(rng)
    return whole(rng)


def shown(values):
    """Values compared type for type."""
    return [(type(v).__name__, repr(v)) for v in values]


def deep(value):
    """``value`` with every number or text in it shown type for type."""
    if isinstance(value, (tuple, list)):
        return [deep(v) for v in value]
    return (type(value).__name__, repr(value))


def converted(cells, kind):
    """What :func:`convert` gives for ``cells``, or the error class."""
    try:
        return shown(convert(list(cells), kind))
    except (ValueError, OverflowError):
        return ConversionError


# --------------------------------------------------------------------------
# The reader that converts every cell
# --------------------------------------------------------------------------


def _failed(kind, j):
    from cendat.contracts import Issue
    from cendat.contracts.errors import shown_text

    return ConversionError(Issue(code="convert.failed", message=f"A cell of column {j:d} is not a {shown_text(kind)}, "
                                                                  "which the column's type says it is."))


def _converting(cells, kind, j):
    if kind not in ("int", "float"):
        return cells
    try:
        return convert(cells, kind)
    except (ValueError, OverflowError):
        raise _failed(kind, j) from None


def reference_read(segment, j, a, b, kind):
    column = segment.columns[j]
    if isinstance(column, IntColumn) and kind in ("int", "float"):
        ints = column.ints(a, b)
        return ints if kind == "int" else [None if v is None else float(v) for v in ints]
    return _converting(column.cells(a, b), kind, j)


def reference_read_at(segment, j, rows, kind):
    column = segment.columns[j]
    if isinstance(column, IntColumn) and kind in ("int", "float"):
        ints = column.ints_at(rows)
        return ints if kind == "int" else [None if v is None else float(v) for v in ints]
    return _converting(column.at(rows), kind, j)


@pytest.fixture
def reference(monkeypatch):
    """Run a function with the store reading through the converting reader."""

    def run(fn):
        with monkeypatch.context() as m:
            m.setattr(S, "_read", reference_read)
            m.setattr(S, "_read_at", reference_read_at)
            return outcome(fn)

    return run


def outcome(fn):
    try:
        return fn()
    except ConversionError as e:
        return ("ConversionError", e.issues[0].code, e.issues[0].message)


# --------------------------------------------------------------------------
# Columns in every form
# --------------------------------------------------------------------------

FORMS = ("text", "dict", "block", "encoded")


def dict_column(cells):
    values = tuple(dict.fromkeys(cells))
    index = {v: i for i, v in enumerate(values)}
    code = "B" if len(values) <= 256 else "H"
    return DictColumn(values, array(code, [index[c] for c in cells]))


def segment_of(cells, form, rng):
    """A sealed one-column segment of ``cells`` in ``form``."""
    if form == "text":
        return Segment((TextColumn.encode(cells),), len(cells))
    if form == "dict":
        return Segment((dict_column(cells),), len(cells))
    if form == "encoded":
        return Segment((encode_column(cells),), len(cells))
    seg = Segment.open(1)
    a = 0
    while a < len(cells):
        part = cells[a:a + rng.randint(1, 40)]
        seg.add(Block.of(len(part), [part], [S._utf8(part)]))
        a += len(part)
    seg.seal_plain()
    return seg


def set_of(kind, pieces):
    column = Column(index=0, name="X", declared_type=kind, effective_type=kind)
    target = Target(product=ACS5, level=COUNTY, measures=Variables(names=("X",)))
    return StoredSet(target=target, columns=(column,), segments=pieces)


def build(rng, kind, form, n_segments, refused_inside=0.0, refused_outside=0.3, few=False):
    """A set of a ``kind`` column held in ``n_segments`` segments of
    ``form``, each read through one to three pieces; the rows around and
    between the pieces belong to no piece and hold forms the grammar may
    refuse. With ``few``, each segment's cells repeat a handful of values,
    so that a read covers more rows than a dictionary has values. Returns
    the set and its cells in order."""
    pieces, expected = [], []
    for k in range(n_segments):
        if few:
            pools = {True: [cell(rng, kind, refused_inside) for _ in range(rng.randint(1, 6))],
                     False: [cell(rng, kind, refused_outside) for _ in range(3)]}

            def draw(inside, pools=pools):
                return rng.choice(pools[inside])
        else:

            def draw(inside):
                return cell(rng, kind, refused_inside if inside else refused_outside)
        layout = []
        for _ in range(rng.randint(1, 3)):
            layout.append(("gap", rng.randint(0, 5)))
            layout.append(("piece", rng.randint(0, 60)))
        layout.append(("gap", rng.randint(0, 5)))
        cells, spans = [], []
        for what, n in layout:
            if what == "gap":
                cells += [draw(False) for _ in range(n)]
            else:
                spans.append((len(cells), n))
                cells += [draw(True) for _ in range(n)]
        seg = segment_of(cells, form, rng)
        for first, n in spans:
            pieces.append(Piece(seg, first, n, f"p{k:06d}", f"w{k:06d}"))
            expected += cells[first:first + n]
    return set_of(kind, pieces), expected


CASES = [(kind, form, n) for kind in ("int", "float") for form in FORMS for n in (1, 2, 7)]


@pytest.mark.parametrize("kind, form, n_segments", CASES)
def test_every_reader_of_a_set_gives_what_converting_each_cell_gives(reference, kind, form, n_segments):
    rng = random.Random(f"{kind}-{form}-{n_segments}")
    for trial in range(12):
        s, cells = build(rng, kind, form, n_segments, refused_inside=0.02 if trial % 3 == 0 else 0.0, few=trial % 2 == 1)
        n = s.n_rows
        assert s.column(0) == tuple(cells)
        want = converted(cells, kind)
        got = outcome(lambda: s.column(0, typed=True))
        assert deep(got) == deep(reference(lambda: s.column(0, typed=True)))
        if want is ConversionError:
            assert got[0] == "ConversionError"
        else:
            assert shown(got) == want
        a = rng.randint(0, n)
        b = rng.randint(a, n)
        positions = [rng.randrange(n) for _ in range(rng.randint(0, 30))] if n else []
        view = result_of([s]).view()
        readers = [
            lambda: s.column(0, a, b, typed=True),
            lambda: s.page(a, b, typed=True).rows,
            lambda: s.take(positions, typed=True).rows,
            lambda: view.column(4, typed=True),
            lambda: view.page(a, b, typed=True).rows,
            lambda: view.take(positions, typed=True).rows,
            lambda: [tuple(r.values()) for r in view.to_records()],
        ]
        for read in readers:
            assert deep(outcome(read)) == deep(reference(read))


def test_a_dictionary_value_outside_the_rows_read_is_never_converted_into_an_error(reference):
    """A segment's dictionary may hold values of rows that are not the set's:
    only the values the rows read use matter, as when each cell is read."""
    cells = ["1", "2", "x", "3", "2.5", "1", None, "2"]
    seg = Segment((dict_column(cells),), len(cells))
    s = set_of("int", [Piece(seg, 0, 2, "p000001", "w000001"), Piece(seg, 5, 3, "p000001", "w000001")])
    assert s.column(0, typed=True) == (1, 2, 1, None, 2)
    assert s.take([4, 0], typed=True).rows == ((2,), (1,))
    for a, b in ((0, 5), (1, 3), (2, 2), (4, 5)):
        assert s.column(0, a, b, typed=True) == reference(lambda: s.column(0, a, b, typed=True))
    bad = set_of("int", [Piece(seg, 1, 3, "p000001", "w000001")])
    for read in (lambda: bad.column(0, typed=True), lambda: bad.page(0, 3, typed=True), lambda: bad.take([1], typed=True),
                 lambda: bad.column(0, 1, 2, typed=True)):
        assert outcome(read) == reference(read)
        assert outcome(read)[:2] == ("ConversionError", "convert.failed")
    assert bad.column(0, 0, 1, typed=True) == (2,) and bad.take([2], typed=True).rows == ((3,),)


def test_a_short_read_of_a_large_dictionary_converts_only_the_values_it_uses(monkeypatch):
    values = [str(i) for i in range(5_000)]
    seg = Segment((dict_column(values * 2),), 10_000)
    s = set_of("int", [Piece(seg, 0, 10_000, "p000001", "w000001")])
    given = []
    real = S._typed
    monkeypatch.setattr(S, "_typed", lambda cells, kind, j: given.append(len(cells)) or real(cells, kind, j))
    assert s.column(0, 10, 13, typed=True) == (10, 11, 12)
    assert s.take([7, 5_007, 7], typed=True).rows == ((7,), (7,), (7,))
    assert sum(given) == 4
    given.clear()
    assert s.column(0, typed=True) == tuple(range(5_000)) * 2
    assert sum(given) == 5_000


# --------------------------------------------------------------------------
# The integer reader of text
# --------------------------------------------------------------------------


def test_reading_text_as_integers_gives_what_convert_gives_for_every_cell():
    rng = random.Random(11)
    awkward = WHOLE + OVERSIZED + DECIMAL + REFUSED + ["9" * 4400, "1" * 21, "-" + "0" * 20, "+" + "1" * 19]
    sample = awkward + [cell(rng, rng.choice(("int", "float")), 0.3) for _ in range(20_000)]
    for c in sample:
        assert converted([c], "int") == _int_cells_outcome([c]), c
    rng.shuffle(sample)
    good = [c for c in sample if converted([c], "int") is not ConversionError]
    assert len(good) > 10_000
    assert shown(S._int_cells(good)) == converted(good, "int")


def _int_cells_outcome(cells):
    try:
        return shown(S._int_cells(cells))
    except (ValueError, OverflowError):
        return ConversionError


# --------------------------------------------------------------------------
# What a typed read costs, counted
# --------------------------------------------------------------------------


def many_dictionary_segments(n_segments=40, rows=500, distinct=20):
    rng = random.Random(5)
    pool = [str(rng.randrange(-5_000, 5_000)) for _ in range(distinct - 1)] + [None]
    pieces = []
    for k in range(n_segments):
        cells = [rng.choice(pool) for _ in range(rows)]
        seg = Segment((dict_column(cells),), rows)
        assert isinstance(seg.columns[0], DictColumn)
        pieces.append(Piece(seg, 0, rows, f"p{k:06d}", f"w{k:06d}"))
    return set_of("int", pieces)


def test_a_typed_read_of_many_dictionary_segments_converts_each_distinct_value_once_a_segment(monkeypatch):
    """Converting cells one by one hands every row to the parser (20,000
    here); the store hands it each segment's distinct values (800 at most)."""
    s = many_dictionary_segments()
    given = []
    real = S._typed
    monkeypatch.setattr(S, "_typed", lambda cells, kind, j: given.append(len(cells)) or real(cells, kind, j))
    assert len(s.column(0, typed=True)) == s.n_rows == 20_000
    assert sum(given) <= 40 * 20
    given.clear()
    view = result_of([s]).view()
    assert sum(1 for _ in view.to_records()) == 20_000
    assert sum(len(p.rows) for p in view.batches(3_000, typed=True)) == 20_000
    assert sum(given) <= 2 * 40 * 20 + 8 * 20


def test_reading_canonical_text_as_integers_does_not_call_the_grammar_parser_per_cell(monkeypatch):
    calls = []
    real = S._int_value
    monkeypatch.setattr(S, "_int_value", lambda text: calls.append(text) or real(text))
    cells = [str(i - 3_000) for i in range(6_000)] + [None]
    s = set_of("int", [Piece(segment_of(cells, "text", random.Random(1)), 0, len(cells), "p000001", "w000001")])
    assert s.column(0, typed=True) == tuple(range(-3_000, 3_000)) + (None,)
    assert calls == []
    odd = set_of("int", [Piece(segment_of(["+7", "007", "-0", "5"], "block", random.Random(2)), 0, 4, "p000001", "w000001")])
    assert odd.column(0, typed=True) == (7, 7, 0, 5) and calls == ["+7", "007", "-0"]


# --------------------------------------------------------------------------
# Frames
# --------------------------------------------------------------------------


def stacked_result(rng):
    """Three sets: an int column, a float column and one that is text in a
    set (so the view reads the column as float, then as text), each in
    several segments of mixed forms, with "no figure" values among them."""
    sets = []
    for kind in ("int", "float", "int"):
        pieces = []
        for k in range(5):
            cells = [cell(rng, kind) for _ in range(rng.randint(30, 90))]
            cells += ["-666666666", "-999999999", None] if kind == "int" else ["-666666666.0", "-222222222"]
            seg = segment_of(cells, FORMS[k % len(FORMS)], rng)
            pieces.append(Piece(seg, 0, len(cells), f"p{k:06d}", f"w{k:06d}"))
        sets.append(set_of(kind, pieces))
    return sets


@pytest.mark.parametrize("library", ["polars", "pandas"])
@pytest.mark.parametrize("sentinels", ["keep", "null"])
def test_frames_equal_the_frames_of_the_converting_reader(monkeypatch, library, sentinels):
    lib = pytest.importorskip(library)
    rng = random.Random(f"{library}-{sentinels}")
    sets = stacked_result(rng)
    r = result_of(sets)
    method = getattr(r, "to_" + library)
    calls = [dict(concat=True), dict(concat=False), dict(concat=True, sets=[0, 1]), dict(concat=True, sets=[0, 2]),
             dict(concat=True, typed=False), dict(concat=False, sets=[1])]
    for kwargs in calls:
        mine = method(sentinels=sentinels, **kwargs)
        with monkeypatch.context() as m:
            m.setattr(S, "_read", reference_read)
            m.setattr(S, "_read_at", reference_read_at)
            theirs = method(sentinels=sentinels, **kwargs)
        mine = mine if isinstance(mine, list) else [mine]
        theirs = theirs if isinstance(theirs, list) else [theirs]
        assert len(mine) == len(theirs)
        for a, b in zip(mine, theirs):
            if library == "polars":
                assert a.schema == b.schema
                assert a.equals(b, null_equal=True)
            else:
                lib.testing.assert_frame_equal(a, b, check_exact=True)
                assert list(a.dtypes) == list(b.dtypes)
    typed = method(concat=True, sentinels=sentinels)
    assert len(typed) == sum(s.n_rows for s in sets)


def test_a_widened_column_read_through_a_view_gives_floats_like_each_cell():
    """A set's int column stacked with a float one is read as floats from
    a dictionary, exactly as ``float`` reads each cell's text."""
    rng = random.Random(3)
    ints = [cell(rng, "int") for _ in range(400)]
    floats = [cell(rng, "float") for _ in range(50)]
    a = set_of("int", [Piece(Segment((dict_column(ints),), 400), 0, 400, "p000001", "w000001")])
    b = set_of("float", [Piece(Segment((TextColumn.encode(floats),), 50), 0, 50, "p000002", "w000002")])
    view = result_of([a, b]).view()
    assert view.columns[4].effective_type == "float"
    assert shown(view.column(4, typed=True)) == converted(ints + floats, "float")


# --------------------------------------------------------------------------
# Ordering by a typed column
# --------------------------------------------------------------------------


def reference_key_cells(segment, j, a, b, kind, cache):
    """The key values of rows ``a`` to ``b`` read cell by cell (the numbers
    of an integer column copied out as they are)."""
    column = segment.columns[j]
    if isinstance(column, IntColumn) and kind in ("int", "float"):
        return reference_read(segment, j, a, b, kind), 0
    return _converting(column.cells(a, b), kind, j), 0


def ordered(view, keys, reference=None):
    if reference is None:
        return outcome(lambda: list(view.order(keys)))
    with reference.context() as m:
        m.setattr(S, "_key_cells", reference_key_cells)
        return outcome(lambda: list(view.order(keys)))


def test_ordering_by_a_column_ignores_a_dictionary_value_only_rows_outside_the_set_use(monkeypatch):
    """A segment's dictionary may hold a value that only rows outside the
    set use; ordering the set by the column orders it as a reading of each
    of its cells would, and an error comes only from a cell of the set."""
    cells = ["30", "x", "10", None, "2.5", "20", "x"]
    seg = Segment((dict_column(cells),), len(cells))
    s = set_of("int", [Piece(seg, 2, 2, "p000001", "w000001"), Piece(seg, 5, 1, "p000001", "w000001"),
                       Piece(seg, 0, 1, "p000001", "w000001")])
    view = result_of([s]).view()
    assert view.column(4, typed=True) == (10, None, 20, 30)
    want = ordered(view, ["X"], monkeypatch)
    assert want == [0, 2, 3, 1] and ordered(view, ["X"]) == want
    from cendat.contracts import OrderKey

    assert ordered(view, [OrderKey(column="X", descending=True)]) == ordered(view, [OrderKey(column="X", descending=True)], monkeypatch)
    bad = set_of("int", [Piece(seg, 0, 2, "p000001", "w000001")])
    bad_view = result_of([bad]).view()
    assert ordered(bad_view, ["X"])[:2] == ("ConversionError", "convert.failed")
    assert ordered(bad_view, ["X"]) == ordered(bad_view, ["X"], monkeypatch)


@pytest.mark.parametrize("kind, form, n_segments", CASES)
def test_key_values_and_orders_equal_those_of_reading_each_cell(monkeypatch, kind, form, n_segments):
    rng = random.Random(f"order-{kind}-{form}-{n_segments}")
    for trial in range(10):
        s, _ = build(rng, kind, form, n_segments, refused_inside=0.02 if trial % 3 == 0 else 0.0, few=trial % 2 == 1)
        cache, theirs_cache = {}, {}
        for seg, x, y in s._rows.spans(0, s.n_rows):
            mine = outcome(lambda: S._key_cells(seg, 0, x, y, kind, cache)[0])
            theirs = outcome(lambda: reference_key_cells(seg, 0, x, y, kind, theirs_cache)[0])
            assert deep(mine) == deep(theirs)
        view = result_of([s]).view()
        from cendat.contracts import OrderKey

        for keys in (["X"], [OrderKey(column="X", descending=True)]):
            assert ordered(view, keys) == ordered(view, keys, monkeypatch)


def test_ordering_a_widened_column_through_a_view_equals_reading_each_cell(monkeypatch):
    """A set's int column stacked with a float one is ordered by the floats
    of its cells; nulls sort where the per-cell reading puts them."""
    from cendat.contracts import OrderKey

    rng = random.Random(9)
    for trial in range(6):
        a, _ = build(rng, "int", "dict", 3, few=trial % 2 == 1)
        b, _ = build(rng, "float", FORMS[trial % len(FORMS)], 2)
        view = result_of([a, b]).view()
        assert view.columns[4].effective_type == "float"
        for keys in (["X"], [OrderKey(column="X", descending=True)]):
            got = ordered(view, keys)
            assert got == ordered(view, keys, monkeypatch) and isinstance(got, list)
