"""A column that is an integer in some stacked sets and a decimal in the
others is a decimal in the combined view: every typed read of the view
hands it out as floats, the integer sets' rows too. Any other difference
of type (a number with text) is still text. A set's own reads keep its own
type, and untyped reads are the text received."""

import csv

import pytest

from cendat.contracts import Column, Group, OrderKey, ProductRef, Target
from cendat.engine.store import DictColumn, IntColumn, Segment, StoredSet, TextColumn

from .helpers import COUNTY
from .test_store import result_of

ACS23 = ProductRef(dataset="acs/acs5", vintage=2023)
ACS22 = ProductRef(dataset="acs/acs5", vintage=2022)
ACS21 = ProductRef(dataset="acs/acs5", vintage=2021)

#: Beyond 2**53: not exactly a float.
BIG = 2**53 + 1


def a_set(product, kind, cells):
    """A set of one measure ``PCT`` of type ``kind`` (its cells as given,
    text or None) and a county code."""
    target = Target(product=product, level=COUNTY, measures=Group(name="B01001"))
    cols = (
        Column(index=0, name="PCT", declared_type=None if kind == "string" else kind, effective_type=kind),
        Column(index=1, name="county", role="geography"),
    )
    rows = [(c, f"{i + 1:03d}") for i, c in enumerate(cells)]
    seg = Segment.from_rows(rows, range(2), partition="p000001", work="w000001")
    return StoredSet(target=target, columns=cols, segments=[seg])


#: The integer set's cells in each of the three sealed forms a column takes.
INT_FORMS = {
    "text": ["2", None, "+7"],  # not canonical, so not held as integers
    "dictionary": ["2", None, "7"] * 100,
    "integers": [str(i) for i in range(300)] + [None, "2"],
}
FORM_CLASS = {"text": TextColumn, "dictionary": DictColumn, "integers": IntColumn}


@pytest.fixture(params=sorted(INT_FORMS))
def form(request):
    return request.param


def int_and_float(form):
    ints = a_set(ACS23, "int", INT_FORMS[form])
    assert isinstance(ints.segments[0].segment.columns[0], FORM_CLASS[form])
    floats = a_set(ACS22, "float", ["1.5", None, "2.5"])
    return result_of([ints, floats]), INT_FORMS[form]


def as_float(cells):
    return [None if c is None else float(c) for c in cells]


def test_the_view_types_integer_with_float_as_float_and_still_names_the_difference(form):
    r, _ = int_and_float(form)
    (col,) = [c for c in r.view().columns if c.name == "PCT"]
    assert col.effective_type == "float"
    assert "declared_type" in col.conflicts and col.declared_type is None
    # each set alone keeps its own type
    assert [c.effective_type for c in r.view([0]).columns if c.name == "PCT"] == ["int"]
    assert r.sets[0].columns[0].effective_type == "int"


def test_every_typed_read_of_the_view_gives_floats_for_the_integer_rows_too(form):
    r, cells = int_and_float(form)
    v = r.view()
    want = as_float(cells) + [1.5, None, 2.5]
    n = len(want)
    assert v.n_rows == n
    column = v.column("PCT", typed=True)
    assert list(column) == want and all(type(x) is float for x in column if x is not None)
    page = v.page(0, n, columns=["PCT"], typed=True)
    assert [row[0] for row in page.rows] == want
    assert all(type(row[0]) is float for row in page.rows if row[0] is not None)
    assert [row[0] for p in v.batches(2, columns=["PCT"], typed=True) for row in p.rows] == want
    # by position: one row of a segment (one read per cell), and many
    for positions in ([0], [2, 0], list(range(n - 1, -1, -1))):
        taken = v.take(positions, columns=["PCT"], typed=True)
        got = [row[0] for row in taken.rows]
        assert got == [want[p] for p in positions], positions
        assert all(type(x) is float for x in got if x is not None)
    # a part of the column, across the two sets
    assert list(v.column("PCT", n - 4, n, typed=True)) == want[n - 4:]


def test_untyped_reads_and_a_sets_own_reads_are_unchanged(form):
    r, cells = int_and_float(form)
    v = r.view()
    assert list(v.column("PCT")) == cells + ["1.5", None, "2.5"]
    assert [row[0] for row in v.take([0, len(cells)], columns=["PCT"]).rows] == [cells[0], "1.5"]
    own = r.sets[0].column(0, typed=True)
    assert list(own) == [None if c is None else int(c) for c in cells]
    assert all(type(x) is int for x in own if x is not None)
    assert [row[0] for row in r.view([0]).page(0, 3, columns=["PCT"], typed=True).rows] == list(own[:3])


def test_records_and_csv_of_the_stacked_view_hold_floats(form, tmp_path):
    r, cells = int_and_float(form)
    want = as_float(cells) + [1.5, None, 2.5]
    assert [rec["PCT"] for rec in r.to_records()] == want
    assert [rec["PCT"] for rec in r.view().to_records()] == want
    assert [rec["PCT"] for rec in r.to_records(typed=False)] == cells + ["1.5", None, "2.5"]
    chosen = [len(cells), 0, 2]
    assert [rec["PCT"] for rec in r.view().to_records(rows=chosen)] == [want[p] for p in chosen]
    path = tmp_path / "stacked.csv"
    r.to_csv(path)
    with open(path, encoding="utf-8", newline="") as f:
        written = [row["PCT"] for row in csv.DictReader(f)]
    assert written == ["" if x is None else repr(x) for x in want]
    assert written[0] == f"{int(cells[0])}.0"  # an integer set's value written as a decimal
    r.view().to_csv(path, rows=chosen)
    with open(path, encoding="utf-8", newline="") as f:
        assert [row["PCT"] for row in csv.DictReader(f)] == ["" if want[p] is None else repr(want[p]) for p in chosen]


def test_an_integer_sets_value_orders_between_the_float_sets_values(form):
    r, cells = int_and_float(form)
    v = r.view()
    n = v.n_rows
    order = list(v.order(["PCT"]))
    values = v.column("PCT", typed=True)
    valued = [values[i] for i in order if values[i] is not None]
    assert valued == sorted(valued)
    first_two = n - 3  # the float set's 1.5 and 2.5
    two = cells.index("2")
    assert order.index(first_two) < order.index(two) < order.index(first_two + 2)
    down = list(v.order([OrderKey(column="PCT", descending=True)]))
    assert down.index(first_two + 2) < down.index(two) < down.index(first_two)


def test_the_order_compares_the_floats_the_view_hands_out():
    """2**53 + 1 as a float is 2**53: equal to the float set's 2**53, so the
    stable order keeps the integer set's row first."""
    for form, cells in (("integers", [str(BIG + 2 * i) for i in range(300)]), ("text", ["+" + str(BIG)])):
        ints = a_set(ACS23, "int", cells)
        assert isinstance(ints.segments[0].segment.columns[0], FORM_CLASS[form])
        floats = a_set(ACS22, "float", [repr(float(2**53))])
        r = result_of([ints, floats])
        v = r.view()
        n = v.n_rows
        assert v.column("PCT", 0, 1, typed=True) == (float(BIG),) and float(BIG) == float(2**53)
        assert v.column("PCT", 0, 1) == (cells[0],)  # the digits, read untyped
        order = list(v.order(["PCT"]))
        assert order.index(0) < order.index(n - 1), form


@pytest.mark.parametrize("cells", [["N/A", "3"], ["1.5", "N"]])
def test_an_integer_with_text_is_still_text(cells):
    ints = a_set(ACS23, "int", ["2", "7"])
    second = a_set(ACS22, "string", cells)
    r = result_of([ints, second])
    v = r.view()
    (col,) = [c for c in v.columns if c.name == "PCT"]
    assert col.effective_type == "string"
    assert list(v.column("PCT", typed=True)) == ["2", "7"] + cells


def test_float_with_text_is_text_and_three_sets_mixing_all_three_are_text():
    floats = a_set(ACS23, "float", ["1.5"])
    text = a_set(ACS22, "string", ["x"])
    ints = a_set(ACS21, "int", ["4"])
    for sets in ([floats, text], [ints, floats, text]):
        v = result_of(sets).view()
        assert [c.effective_type for c in v.columns if c.name == "PCT"] == ["string"]
    v = result_of([floats, ints, a_set(ProductRef(dataset="acs/acs1", vintage=2023), "int", ["5"])]).view()
    assert [c.effective_type for c in v.columns if c.name == "PCT"] == ["float"]
    assert list(v.column("PCT", typed=True)) == [1.5, 4.0, 5.0]


def test_a_set_lacking_the_column_does_not_change_its_type():
    ints = a_set(ACS23, "int", ["2"])
    floats = a_set(ACS22, "float", ["0.5"])
    target = Target(product=ACS21, level=COUNTY, measures=Group(name="B01001"))
    lacking = StoredSet(target=target, columns=(Column(index=0, name="county", role="geography"),),
                        segments=[Segment.from_rows([("001",)], range(1), partition="p000001", work="w000001")])
    v = result_of([ints, lacking, floats]).view()
    assert list(v.column("PCT", typed=True)) == [2.0, None, 0.5]
    assert v.present("PCT") == (True, False, True)
